import os
import tempfile
import unittest
from collections import deque
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch

from backend import database, parking_sessions
from backend.app import create_app
from hardware.arduino_bridge import SpotSerialMonitor, UnoLedLink
from hardware.sync_sensors import IndicatorSync, UNKNOWN_SPOTS, check_distinct_ports, publish_readings, run_worker


NOW = 1_800_000_000


class FakeSerial:
    def __init__(self, respond):
        self.respond = respond
        self.frames = deque()
        self.commands = []
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        self.closed = True

    def reset_input_buffer(self):
        self.frames.clear()

    def write(self, data):
        command = data.decode("ascii").strip()
        self.commands.append(command)
        self.frames.extend(self.respond(command))
        return len(data)

    def read_until(self, delimiter, size):
        return self.frames.popleft() if self.frames else b""

    def read(self, size):
        return self.read_until(b"\n", size)


def snapshot(command, readings="1 0 ? 0"):
    request_id = command.split()[1]
    return f"OK STATE {request_id} {readings}\r\n".encode("ascii")


class SerialMonitorTests(unittest.TestCase):
    def test_contextual_lcd_messages_fit_sixteen_characters(self):
        readings = [{"id": 19, "spot_number": "P2", "status": "reserved"}]
        port = FakeSerial(lambda _: [b"OK LCD\n"])
        monitor = SpotSerialMonitor(port, lambda _: None, Event(), snapshot_interval=2, reply_timeout=1)
        indicators = IndicatorSync(monitor, lambda: readings)
        cases = [
            (("waiting", "entry"), "ENTRY|Show plate"),
            (("authorized", "entry", "CJ123ABC", 19), "ENTRY CJ123ABC|Welcome! Park P2"),
            (("authorized", "exit", "CJ123ABC"), "EXIT CJ123ABC|Have a nice day!"),
            (("parking_full", "entry", "CJ123ABC"), "ENTRY CJ123ABC|Parking full"),
            (("payment_required", "exit", "CJ123ABC"), "EXIT CJ123ABC|Payment required"),
            (("extra_fee", "exit", "CJ123ABC"), "EXIT CJ123ABC|Extra fee due"),
            (("spot_occupied", "exit", "CJ123ABC"), "EXIT CJ123ABC|Spot occupied"),
            (("spot_unknown", "exit", "CJ123ABC"), "EXIT CJ123ABC|Spot unknown"),
            (("no_session", "exit", "CJ123ABC"), "EXIT CJ123ABC|No session"),
            (("timeout", "exit"), "EXIT|Scan timed out"),
            (("ambiguous", None), "ENTRY / EXIT|One lane at time"),
            (("unspecified", "entry", "CJ123ABC"), "ENTRY CJ123ABC|Access denied"),
        ]
        with patch("hardware.sync_sensors.time.monotonic", return_value=100) as clock:
            for args, lines in cases:
                with self.subTest(event=args[0]):
                    indicators.notify(*args)
                    indicators.cycle()
                    self.assertEqual(port.commands[-1], f"LCD {lines}")
                    self.assertTrue(all(len(line) <= 16 for line in lines.split("|")))
                    monitor.poll_once()
                    clock.return_value += 5

    def test_lcd_final_messages_hold_from_ack_and_restore_latest_count(self):
        readings = [{"id": 1, "spot_number": "P1", "status": "available"}]
        with patch("hardware.sync_sensors.time.monotonic", return_value=100) as clock:
            def respond(command):
                if command.startswith("LCD "):
                    clock.return_value += 0.2
                    return [b"OK LCD\n"]
                return [f"OK {command}\n".encode()]

            port = FakeSerial(respond)
            monitor = SpotSerialMonitor(port, lambda _: None, Event(), snapshot_interval=2, reply_timeout=1)
            led_link = Mock()
            indicators = IndicatorSync(monitor, lambda: readings, led_link)
            for _ in range(5):
                indicators.cycle()
            clock.return_value = 101
            indicators.notify("authorized", "entry", "CJ12ABC", 1)
            indicators.cycle()
            monitor.poll_once()
            indicators.notify("extra_fee", "exit", "B12ABC")
            readings[0]["status"] = "reserved"
            for now in (103, 106.1):
                clock.return_value = now
                indicators.cycle()
            self.assertEqual([cmd for cmd in port.commands if cmd.startswith("LCD ")][-1],
                             "LCD ENTRY CJ12ABC|Welcome! Park P1")
            led_link.cycle.assert_called_with(("ASSIGNED", "OFF", "OFF", "OFF"))
            clock.return_value = 106.2
            indicators.cycle()
            self.assertEqual(port.commands[-1], "LCD EXIT B12ABC|Extra fee due")
            monitor.poll_once()
            clock.return_value = 112
            indicators.cycle()
            self.assertEqual(port.commands[-1], "LCD Smart Parking|0 / 4 available")

    def test_lcd_queue_is_bounded_and_new_connection_has_no_pending_messages(self):
        indicators = IndicatorSync(None, lambda: [])
        indicators.notify("waiting", "entry")
        indicators.notify("cancelled", "entry")
        self.assertFalse(indicators.messages)
        for _ in range(20):
            indicators.notify("denied", "entry", "CJ12ABC")
        self.assertEqual(len(indicators.messages), 8)
        self.assertFalse(IndicatorSync(None, lambda: []).messages)

    def test_barrier_command_can_run_while_lcd_acknowledgment_is_pending(self):
        def respond(command):
            if command == "B 0 OPEN":
                return [b"OK LCD\n", b"OK B 0 90\n"]
            return []

        port = FakeSerial(respond)
        monitor = SpotSerialMonitor(port, lambda _: None, Event(), snapshot_interval=2, reply_timeout=1)
        indicators = IndicatorSync(monitor, lambda: [])
        indicators.notify("waiting", "entry")
        indicators.cycle()
        self.assertTrue(indicators.message_in_flight)
        monitor.command_barrier(0, "OPEN", 90)
        self.assertFalse(indicators.message_in_flight)
        self.assertEqual(port.commands, ["LCD ENTRY|Show plate", "B 0 OPEN"])

    def test_indicators_send_only_changes_and_resend_after_reconnect(self):
        readings = dict(zip(("P1", "P2", "P3", "P4"), ("available", "reserved", "occupied", "unknown")))

        def respond(command):
            return [b"PONG LED\n"] if command == "PING" else [f"OK {command}\n".encode()]

        port, reconnect = FakeSerial(respond), FakeSerial(respond)
        link = UnoLedLink(Mock(side_effect=[port, reconnect]), boot_delay=0, reply_timeout=1, retry_interval=1)
        mega = FakeSerial(lambda _: [b"OK LCD\n"])
        monitor = SpotSerialMonitor(mega, lambda _: None, Event(), snapshot_interval=2, reply_timeout=1)
        indicators = IndicatorSync(
            monitor, lambda: [{"spot_number": key, "status": value} for key, value in readings.items()], link
        )
        with patch("hardware.sync_sensors.time.monotonic", return_value=100) as clock:
            for _ in range(7):
                indicators.cycle()
            self.assertEqual(port.commands, [
                "PING", "SPOT 0 FREE", "SPOT 1 ASSIGNED", "SPOT 2 TAKEN", "SPOT 3 OFF",
            ])
            self.assertEqual(mega.commands, ["LCD Smart Parking|1 / 4 available"])
            readings["P1"] = "reserved"
            clock.return_value += 1
            for _ in range(3):
                indicators.cycle()
            self.assertEqual(port.commands[5:], ["SPOT 0 ASSIGNED"])
            self.assertEqual(mega.commands[-1], "LCD Smart Parking|0 / 4 available")
            with patch.object(port, "read", side_effect=OSError("Uno disconnected")), self.assertLogs():
                indicators.cycle()
            self.assertTrue(port.closed)
            self.assertFalse(mega.closed)
            indicators.notify("waiting", "entry")
            indicators.cycle()
            self.assertEqual(mega.commands[-1], "LCD ENTRY|Show plate")
            monitor.poll_once()
            clock.return_value += 1
            for _ in range(7):
                indicators.cycle()
            self.assertEqual(reconnect.commands, [
                "PING", "SPOT 0 ASSIGNED", "SPOT 1 ASSIGNED", "SPOT 2 TAKEN", "SPOT 3 OFF",
            ])

    def test_indicator_requires_matching_acknowledgment_before_caching(self):
        port = FakeSerial(lambda cmd: [b"PONG LED\n" if cmd == "PING" else b"OK SPOT 1 OFF\n"])
        link = UnoLedLink(lambda: port, boot_delay=0, reply_timeout=1, retry_interval=1)
        with patch("hardware.sync_sensors.time.monotonic", return_value=100) as clock:
            for _ in range(5):
                link.cycle(("OFF",) * 4)
            self.assertEqual(link.applied, {})
            self.assertFalse(port.closed)
            clock.return_value += 1
            with self.assertLogs() as log:
                link.cycle(("OFF",) * 4)
            self.assertIn("Timed out", log.output[0])
        self.assertTrue(port.closed)
        self.assertEqual(port.commands, ["PING", "SPOT 0 OFF"])

    def test_uno_watchdog_notification_invalidates_cached_states(self):
        port = FakeSerial(lambda cmd: [b"PONG LED\n" if cmd == "PING" else f"OK {cmd}\n".encode()])
        link = UnoLedLink(lambda: port, boot_delay=0, reply_timeout=1, retry_interval=1)
        with patch("hardware.sync_sensors.time.monotonic", return_value=100):
            for _ in range(7):
                link.cycle(("FREE",) * 4)
            self.assertEqual(len(link.applied), 4)
            port.frames.append(b"READY LED\n")
            with self.assertLogs():
                link.cycle(("FREE",) * 4)
        self.assertTrue(port.closed)
        self.assertEqual(link.applied, {})

    def test_serial_port_aliases_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            mega, alias, uno = (Path(directory) / name for name in ("mega", "alias", "uno"))
            mega.touch()
            uno.touch()
            check_distinct_ports(str(mega), str(uno))
            os.link(mega, alias)
            with self.assertRaisesRegex(OSError, "different physical devices"):
                check_distinct_ports(str(mega), str(alias))
            alias.unlink()
            try:
                alias.symlink_to(mega)
            except OSError:
                # Windows may restrict symlink creation for regular users.
                with patch.object(Path, "resolve", return_value=mega):
                    with self.assertRaisesRegex(OSError, "different physical devices"):
                        check_distinct_ports(str(mega), str(alias))
            else:
                with self.assertRaisesRegex(OSError, "different physical devices"):
                    check_distinct_ports(str(mega), str(alias))

    def test_bench_lane_snapshots_route_events_without_blocking_bay_updates(self):
        updates, lane_updates, lane_events, cycles = [], [], [], []
        stop = Event()

        def respond(command):
            if command == "PING":
                return [b"PONG\n"]
            if command.startswith("STATE "):
                return [snapshot(command)]
            tag = command.split()[1]
            return [b"OK LANES 00000000 0 0\n", f"OK LANES {tag} 1 ?\n".encode(),
                    b"EVT SPOT 0 0\n", b"EVT EXIT 1\n"]

        def cycle():
            cycles.append(True)
            if len(cycles) == 2:
                stop.set()

        port = FakeSerial(respond)
        monitor = SpotSerialMonitor(
            port, updates.append, stop, snapshot_interval=2, reply_timeout=1,
            on_lane=lambda *args: lane_events.append(args), on_lane_snapshot=lane_updates.append, on_cycle=cycle,
        )
        monitor.run()
        self.assertEqual(lane_updates, [{"entry": True, "exit": None}])
        self.assertEqual(lane_events, [("exit", True)])
        self.assertEqual(updates[-1], {"P1": False})
        self.assertRegex(port.commands[-1], r"^LANES [0-9a-f]{8}$")

    def test_initial_snapshot_decodes_all_bays_and_ignores_startup_events(self):
        def respond(command):
            if command == "PING":
                return [b"EVT SPOT 0 0\r\n", b"PO", b"NG\r\n"]
            return [b"OK STATE 00000000 0 0 0 0\r\n",
                    snapshot(command, "1 0 7 0"), snapshot(command)]

        updates, stop = [], Event()
        port = FakeSerial(respond)

        def publish(readings):
            updates.append(readings)
            stop.set()

        SpotSerialMonitor(port, publish, stop, snapshot_interval=2, reply_timeout=1).run()
        self.assertEqual(updates, [{"P1": True, "P2": False, "P3": None, "P4": False}])
        self.assertEqual(port.commands[0], "PING")
        self.assertRegex(port.commands[1], r"^STATE [0-9a-f]{8}$")
        self.assertEqual(len(port.commands), 2)

    def test_live_events_ignore_invalid_frames_and_snapshot_repairs_missed_event(self):
        snapshots = 0

        def respond(command):
            nonlocal snapshots
            if command == "PING":
                return [b"PONG\n"]
            snapshots += 1
            if snapshots == 1:
                return [
                    snapshot(command, "0 0 0 0"),
                    b"X" * 64, b"EVT SPOT 3 1\n",
                    b"EVT SPOT -1 1\n", b"EVT SPOT 1 11\n", b"EVT SPOT 1 \xff\n",
                    b"EVT BEAM 1\n", b"EVT EXIT 1\n",
                    b"EVT SPOT 0 1\n", b"EVT SPOT 0 1\n", b"EVT SPOT 0 ?\n",
                ]
            return [b"EVT SPOT 1 1\n", snapshot(command, "1 0 1 0")]

        updates, stop = [], Event()

        def publish(readings):
            updates.append(readings)
            if snapshots == 2 and len(readings) == 4:
                stop.set()

        port = FakeSerial(respond)
        ticks = iter(value / 10 for value in range(1000))
        with patch("hardware.arduino_bridge.time.monotonic", side_effect=lambda: next(ticks)):
            SpotSerialMonitor(port, publish, stop, snapshot_interval=2, reply_timeout=1).run()
        self.assertEqual(updates, [
            {"P1": False, "P2": False, "P3": False, "P4": False},
            {"P1": True}, {"P1": True}, {"P1": None}, {"P2": True},
            {"P1": True, "P2": False, "P3": True, "P4": False},
        ])

    def test_silent_port_times_out_without_publishing(self):
        ticks = iter((0, 0.1, 0.4, 1))
        updates = []
        with patch("hardware.arduino_bridge.time.monotonic", side_effect=lambda: next(ticks)):
            with self.assertRaisesRegex(OSError, "Timed out"):
                SpotSerialMonitor(
                    FakeSerial(lambda _: []), updates.append, Event(), snapshot_interval=2, reply_timeout=1
                ).run()
        self.assertEqual(updates, [])

    def test_worker_reopens_after_disconnect_and_requires_new_snapshot_after_reset(self):
        reset_port = FakeSerial(lambda command: [b"PONG\n"] if command == "PING" else [
            snapshot(command, "1 0 0 0"), b"READY\n", b"EVT SPOT 0 0\n",
        ])
        recovered_port = FakeSerial(lambda command: [b"PONG\n"] if command == "PING" else [
            snapshot(command, "0 1 0 0"),
        ])
        attempts = 0
        ports = iter((reset_port, recovered_port))

        def open_port():
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise OSError("USB disconnected")
            return next(ports)

        updates, stop = [], Event()

        def publish(readings):
            updates.append(readings)
            if readings.get("P2") is True:
                stop.set()

        with self.assertLogs("hardware.sync_sensors", level="WARNING") as logs:
            run_worker(
                open_port, publish, stop, boot_delay=0, snapshot_interval=2, reply_timeout=1,
                retry_interval=0, retry_max=0,
            )
        self.assertEqual(attempts, 3)
        self.assertTrue(reset_port.closed and recovered_port.closed)
        self.assertIn("USB disconnected", " ".join(logs.output))
        self.assertIn("Arduino restarted", " ".join(logs.output))
        first = updates.index({"P1": True, "P2": False, "P3": False, "P4": False})
        second = updates.index({"P1": False, "P2": True, "P3": False, "P4": False})
        self.assertIn(UNKNOWN_SPOTS, updates[first + 1:second])
        self.assertNotIn({"P1": False}, updates)
        self.assertEqual(updates[-1], UNKNOWN_SPOTS)

    def test_worker_keeps_mega_running_when_uno_is_absent_at_startup(self):
        stop = Event()
        updates = []

        def respond(command):
            if command == "PING":
                return [b"PONG\n"]
            if command.startswith("STATE "):
                return [snapshot(command, "0 0 0 0")]
            return [b"OK LCD\n", b"EVT SPOT 0 1\n"]

        def publish(readings):
            updates.append(readings)
            if readings == {"P1": True}:
                stop.set()

        mega = FakeSerial(respond)
        open_mega = Mock(return_value=mega)
        open_uno = Mock(side_effect=FileNotFoundError("Uno unplugged"))
        with self.assertLogs("hardware.arduino_bridge", level="WARNING"):
            run_worker(
                open_mega, publish, stop, boot_delay=0, snapshot_interval=2, reply_timeout=1,
                retry_interval=1, retry_max=1, open_led_port=open_uno,
                read_statuses=lambda: [{"spot_number": "P1", "status": "available"}],
            )
        open_mega.assert_called_once()
        open_uno.assert_called_once()
        self.assertIn("LCD Smart Parking|1 / 4 available", mega.commands)
        self.assertIn({"P1": True}, updates)


class SensorDatabaseTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "parking.sqlite3"
        database.initialize_database(self.path)
        self.db = database.connect(self.path)
        self.addCleanup(self.db.close)
        self.db.executescript("""
            INSERT INTO users (username, email, password_hash, created_at)
            VALUES ('Alice', 'alice@example.test', 'mock', 1);
            INSERT INTO vehicles (user_id, license_plate, created_at) VALUES (1, 'CJ12ABC', 1);
        """)
        environment = patch.dict(os.environ, {"SMART_PARKING_SENSOR_MAX_AGE_SECONDS": "8"})
        environment.start()
        self.addCleanup(environment.stop)
        clock = patch("backend.database.time.time", return_value=NOW)
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        self.client = create_app(self.path).test_client()

    def spots(self):
        response = self.client.get("/api/parking/spots")
        self.assertEqual(response.status_code, 200)
        return response.get_json()["spots"]

    def test_existing_denials_provide_display_reasons(self):
        with self.assertRaises(parking_sessions.EntryConflict) as full:
            parking_sessions.authorize_entry(self.db, "B12ABC")
        self.assertEqual(full.exception.reason, "parking_full")
        with self.assertRaises(parking_sessions.ExitConflict) as missing:
            parking_sessions.authorize_exit(self.db, "B12ABC")
        self.assertEqual(missing.exception.reason, "no_session")
        session_id = self.db.execute(
            "INSERT INTO parking_sessions (license_plate, spot_id, entry_time, status) "
            "VALUES ('B12ABC', 1, ?, 'active')", (NOW - 30,),
        ).lastrowid
        with self.assertRaises(parking_sessions.ExitConflict) as unpaid:
            parking_sessions.authorize_exit(self.db, "B12ABC")
        self.assertEqual(unpaid.exception.reason, "payment_required")
        self.db.execute(
            "INSERT INTO payments (session_id, amount, paid_at, valid_until) VALUES (?, 9, ?, ?)",
            (session_id, NOW - 10, NOW),
        )
        self.db.execute("UPDATE parking_sessions SET status = 'paid' WHERE id = ?", (session_id,))
        with self.assertRaises(parking_sessions.ExitConflict) as expired:
            parking_sessions.authorize_exit(self.db, "B12ABC")
        self.assertEqual(expired.exception.reason, "extra_fee")

    def test_indicator_source_matches_web_and_releases_expired_reservations(self):
        publish_readings(self.db, {"P1": False, "P2": True, "P4": False})
        database.reserve_for_account(self.db, 1, "P1", 4, vehicle_id=1)
        for now, expected in ((NOW, ["reserved", "occupied", "unknown", "available"]),
                              (NOW + 4, ["available", "occupied", "unknown", "available"])):
            self.clock.return_value = now
            shared = database.parking_spot_statuses(self.db, now)
            self.assertEqual(shared, self.spots())
            self.assertEqual([spot["status"] for spot in shared], expected)

    def test_snapshot_updates_only_sensors_and_invalidating_keeps_allocation(self):
        publish_readings(self.db, {"P1": False, "P2": True, "P3": None, "P4": False})
        reservation = database.reserve_for_account(self.db, 1, "P1", 60, vehicle_id=1)
        self.assertEqual([spot["status"] for spot in self.spots()], ["reserved", "occupied", "unknown", "available"])
        publish_readings(self.db, UNKNOWN_SPOTS)
        self.assertEqual([spot["status"] for spot in self.spots()], ["reserved", "unknown", "unknown", "unknown"])
        self.assertTrue(all(spot["updated_at"] is None for spot in self.spots()))
        self.assertEqual(self.db.execute("SELECT status FROM reservations WHERE id = ?", (reservation,)).fetchone()[0],
                         "active")

    def test_exact_freshness_boundary_applies_to_map_and_reservation_and_guest(self):
        publish_readings(self.db, {"P1": False, "P2": True})
        self.clock.return_value = NOW + 7
        self.assertEqual(parking_sessions.select_guest_spot(self.db)["spot_number"], "P1")
        self.assertEqual(self.spots()[0]["status"], "available")
        self.clock.return_value = NOW + 8
        self.assertEqual([spot["status"] for spot in self.spots()[:2]], ["unknown", "unknown"])
        self.assertIsNone(parking_sessions.select_guest_spot(self.db))
        with self.assertRaisesRegex(database.ReservationConflict, "confirmed free"):
            database.reserve_for_account(self.db, 1, "P1", 60, vehicle_id=1)

    def test_stale_reserved_spot_withholds_entry_until_new_snapshot(self):
        publish_readings(self.db, {"P1": False})
        reservation = database.reserve_for_account(self.db, 1, "P1", 60, vehicle_id=1)
        self.clock.return_value = NOW + 8
        with self.assertRaisesRegex(parking_sessions.EntryConflict, "reserved spot"):
            parking_sessions.authorize_entry(self.db, "CJ12ABC")
        publish_readings(self.db, {"P1": False})
        self.assertEqual(parking_sessions.authorize_entry(self.db, "CJ12ABC")["reservation_id"], reservation)

    def test_duplicate_snapshot_refreshes_timestamp_and_unknown_clears_it(self):
        publish_readings(self.db, {"P1": True})
        self.clock.return_value = NOW + 2
        publish_readings(self.db, {"P1": True})
        self.assertEqual(self.spots()[0]["updated_at"], NOW + 2)
        publish_readings(self.db, {"P1": None})
        spot = self.spots()[0]
        self.assertEqual((spot["is_occupied"], spot["updated_at"]), (None, None))
