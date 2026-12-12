import tempfile
import time
import unittest
from collections import deque
from pathlib import Path
from queue import Queue, SimpleQueue
from threading import Event
from unittest.mock import Mock, patch
from types import SimpleNamespace

from backend import database, parking_sessions
from camera.alpr_engine import ALPREngine
from camera.recognition_worker import RecognitionAttempt, RecognitionWorker
from hardware.arduino_bridge import SpotSerialMonitor
from hardware.barrier_controller import BarrierBench, BarrierController
from hardware.sync_sensors import publish_readings


class SimulatedSerial:
    def __init__(self):
        self.frames = deque()

    def write(self, data):
        command = data.decode("ascii").strip()
        _, barrier_id, action = command.split()
        self.frames.append(f"OK B {barrier_id} {90 if action == 'OPEN' else 0}\n".encode("ascii"))
        return len(data)

    def read_until(self, delimiter, size):
        return self.frames.popleft() if self.frames else b""


class BarrierTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "simulation.sqlite3"
        database.initialize_database(path)
        self.db = database.connect(path)
        self.addCleanup(self.db.close)
        publish_readings(self.db, {"P1": False})
        self.commands = []
        self.controller = BarrierController(self.db, lambda *args: self.commands.append(args))
        clock = patch("hardware.barrier_controller.time.monotonic", return_value=100)
        self.clock = clock.start()
        self.addCleanup(clock.stop)

    def open_auto_attempt(self, lane):
        recognizer = SimpleNamespace(submit=lambda _: True, results=SimpleQueue())
        bench = BarrierBench(self.db, Queue(), max_age=8, recognizer=recognizer)
        readings = {"entry": False, "exit": False}
        monitor = SimpleNamespace(
            stop=Event(), refresh_lanes=lambda: bench.on_snapshot(readings.copy()),
            command_barrier=lambda *command: self.commands.append(command),
        )
        bench.attach(monitor)
        monitor.refresh_lanes()
        bench._operate(["rearm"])
        plate = "CJ12ABC"
        if lane == "exit":
            session = self.db.execute(
                "INSERT INTO parking_sessions (license_plate, spot_id, entry_time, status) "
                "VALUES (?, 1, unixepoch() - 60, 'paid')", (plate,),
            ).lastrowid
            self.db.execute(
                "INSERT INTO payments (session_id, amount, paid_at, valid_until) "
                "VALUES (?, 9, unixepoch(), unixepoch() + 60)", (session,),
            )
        readings[lane] = True
        bench.on_lane(lane, True)
        recognizer.results.put((bench.recognition_attempt, plate))
        bench.cycle()
        readings[lane] = False
        bench.on_lane(lane, False)
        return bench, monitor, readings

    def test_auto_entry_confirms_at_three_seconds_and_only_once(self):
        bench, _, _ = self.open_auto_attempt("entry")
        self.clock.return_value += 2.9
        bench.cycle()
        self.assertIsNone(parking_sessions.find_unfinished_session(self.db, "CJ12ABC"))
        self.clock.return_value = 103
        bench.cycle()
        self.assertEqual(bench.controller.lanes["entry"].phase, "confirmed")
        bench.cycle()
        bench.cycle()
        self.assertEqual(self.commands, [(0, "OPEN", 90), (0, "CLOSE", 0)])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM parking_sessions").fetchone()[0], 1)

    def test_auto_exit_rechecks_clearance_and_restarts_delay_on_detection(self):
        bench, _, readings = self.open_auto_attempt("exit")
        self.clock.return_value = 103
        readings["exit"] = True  # Fresh snapshot catches a pending detection.
        bench.cycle()
        self.assertEqual(parking_sessions.find_unfinished_session(self.db, "CJ12ABC")["status"], "paid")
        readings["exit"] = False
        bench.on_lane("exit", False)
        self.clock.return_value = 106
        bench.cycle()
        self.assertIsNone(parking_sessions.find_unfinished_session(self.db, "CJ12ABC"))
        bench.cycle()
        self.assertEqual(self.commands, [(1, "OPEN", 90), (1, "CLOSE", 0)])

    def test_auto_confirmation_denies_unknown_or_reconnected_lane(self):
        for fault in ("unknown", "reconnect"):
            with self.subTest(fault=fault):
                bench, monitor, readings = self.open_auto_attempt("entry")
                self.clock.return_value += 3
                if fault == "unknown":
                    readings["entry"] = None
                else:
                    bench.attach(monitor)
                    monitor.refresh_lanes()
                bench.cycle()
                self.assertEqual(bench.armed, fault == "unknown")
                self.assertEqual(bench.controller.lanes["entry"].phase, "fault")
                self.assertIsNone(parking_sessions.find_unfinished_session(self.db, "CJ12ABC"))
        self.assertEqual(self.commands, [(0, "OPEN", 90)] * 2)

    def test_auto_confirmation_denies_exact_deadline_even_during_refresh(self):
        bench, monitor, readings = self.open_auto_attempt("entry")
        self.clock.return_value += 3
        deadline = bench.controller.lanes["entry"].permit["expires_at"]
        with patch("hardware.barrier_controller.time.time", return_value=deadline - 1) as wall_clock:
            def refresh():
                bench.on_snapshot(readings.copy())
                wall_clock.return_value = deadline

            monitor.refresh_lanes = refresh
            bench.cycle()
        self.assertTrue(bench.armed)
        self.assertEqual(bench.controller.lanes["entry"].phase, "fault")
        self.assertIsNone(parking_sessions.find_unfinished_session(self.db, "CJ12ABC"))
        self.assertEqual(self.commands, [(0, "OPEN", 90)])

    def test_denied_exit_and_duplicate_detection_do_not_send_commands(self):
        self.controller.on_lane("exit", True)
        with self.assertRaises(parking_sessions.ExitConflict):
            self.controller.submit_plate("exit", "CJ12ABC")
        self.controller.on_lane("exit", True)
        with self.assertRaisesRegex(ValueError, "fresh detection"):
            self.controller.submit_plate("exit", "CJ12ABC")
        self.assertEqual(self.commands, [])

    def test_entry_requires_manual_confirmation_and_stable_clear_for_close(self):
        self.controller.on_lane("entry", True)
        self.controller.submit_plate("entry", "CJ12ABC")
        self.controller.on_lane("entry", False)
        with self.assertRaisesRegex(ValueError, "continuously clear"):
            self.controller.confirm_passage("entry")
        self.assertIsNone(parking_sessions.find_unfinished_session(self.db, "CJ12ABC"))
        self.clock.return_value += 3
        self.controller.confirm_passage("entry")
        with self.assertRaises(ValueError):
            self.controller.confirm_passage("entry")
        self.controller.on_lane("entry", True)
        self.controller.tick()
        self.assertEqual(self.commands, [(0, "OPEN", 90)])
        self.controller.on_lane("entry", False)
        self.clock.return_value += 3
        self.controller.tick()
        self.assertEqual(self.commands[-1], (0, "CLOSE", 0))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM parking_sessions").fetchone()[0], 1)

    def test_paid_exit_releases_allocation_only_after_confirmation(self):
        session = self.db.execute(
            "INSERT INTO parking_sessions (license_plate, spot_id, entry_time, status) "
            "VALUES ('B12ABC', 1, unixepoch() - 60, 'paid')"
        ).lastrowid
        self.db.execute(
            "INSERT INTO payments (session_id, amount, paid_at, valid_until) VALUES (?, 9, unixepoch(), unixepoch() + 60)",
            (session,),
        )
        self.controller.on_lane("exit", True)
        self.controller.submit_plate("exit", "B12ABC")
        self.assertIsNone(parking_sessions.select_guest_spot(self.db))
        self.controller.on_lane("exit", False)
        self.clock.return_value += 3
        self.controller.confirm_passage("exit")
        self.controller.tick()
        self.assertEqual(self.commands, [(1, "OPEN", 90), (1, "CLOSE", 0)])
        self.assertEqual(parking_sessions.select_guest_spot(self.db)["id"], 1)

    def test_timeout_and_disconnect_never_close_or_confirm(self):
        self.controller.on_lane("entry", True)
        self.controller.submit_plate("entry", "CJ12ABC")
        deadline = self.controller.lanes["entry"].permit["expires_at"]
        with patch("hardware.barrier_controller.time.time", return_value=deadline):
            self.controller.tick()
            with self.assertRaisesRegex(ValueError, "Authorization expired"):
                self.controller.confirm_passage("entry")
        self.controller.link_lost()
        self.controller.on_lane("entry", True)
        with self.assertRaises(ValueError):
            self.controller.submit_plate("entry", "CJ12ABC")
        self.assertEqual(self.commands, [(0, "OPEN", 90)])
        self.assertIsNone(parking_sessions.find_unfinished_session(self.db, "CJ12ABC"))

    def test_confirmed_passage_can_close_after_permit_expiry(self):
        self.controller.on_lane("entry", True)
        self.controller.submit_plate("entry", "CJ12ABC")
        self.controller.on_lane("entry", False)
        self.clock.return_value += 3
        session_id = self.controller.confirm_passage("entry")
        deadline = self.controller.lanes["entry"].permit["expires_at"]
        with patch("hardware.barrier_controller.time.time", return_value=deadline):
            self.assertTrue(self.controller.describe("entry").startswith("confirmed:"))
            self.controller.on_lane("entry", True)
            self.controller.tick()
            self.assertEqual(self.commands, [(0, "OPEN", 90)])
            self.controller.on_lane("entry", False)
            self.clock.return_value += 3
            self.controller.tick()
        self.assertEqual(self.commands[-1], (0, "CLOSE", 0))
        self.assertEqual(self.controller.describe("entry"), "idle")
        self.assertEqual(parking_sessions.find_unfinished_session(self.db, "CJ12ABC")["id"], session_id)

    def test_late_clear_explains_why_confirmation_cannot_fit(self):
        self.controller.on_lane("entry", True)
        self.controller.submit_plate("entry", "CJ12ABC")
        self.controller.on_lane("entry", False)
        deadline = self.controller.lanes["entry"].permit["expires_at"]
        with patch("hardware.barrier_controller.time.time", return_value=deadline - 2):
            with self.assertRaisesRegex(ValueError, "before the continuously clear delay can finish"):
                self.controller.confirm_passage("entry")
            self.assertEqual(self.controller.lanes["entry"].phase, "open")

    def test_bench_starts_disarmed_and_reconnect_requires_fresh_rearm(self):
        recognizer = SimpleNamespace(submit=lambda _: True, results=SimpleQueue())
        bench = BarrierBench(self.db, Queue(), max_age=8, recognizer=recognizer)

        class Monitor:
            stop = Event()
            readings = {"entry": True, "exit": False}

            def refresh_lanes(self):
                bench.on_snapshot(self.readings)

            def command_barrier(self, *args):
                commands.append(args)

        commands = []
        monitor = Monitor()
        bench.attach(monitor)
        monitor.refresh_lanes()
        with self.assertRaisesRegex(ValueError, "both lanes clear"):
            bench._operate(["rearm"])
        self.assertEqual(bench.controller.lanes["entry"].phase, "fault")
        monitor.readings = {"entry": False, "exit": False}
        monitor.refresh_lanes()
        bench._operate(["rearm"])
        monitor.readings = {"entry": True, "exit": False}
        monitor.on_lane("entry", True)
        with self.assertRaisesRegex(ValueError, "Commands:"):
            bench._operate(["plate", "entry", "CJ12ABC"])
        self.assertEqual(commands, [])
        recognizer.results.put((bench.recognition_attempt, "CJ12ABC"))
        bench.cycle()
        self.assertEqual(commands, [(0, "OPEN", 90)])
        bench.commands.put("rearm")
        bench.attach(monitor)
        self.assertTrue(bench.commands.empty())
        monitor.refresh_lanes()
        bench.cycle()
        self.assertFalse(bench.armed)
        self.assertEqual(commands, [(0, "OPEN", 90)])
        self.assertIsNone(parking_sessions.find_unfinished_session(self.db, "CJ12ABC"))

    def test_unknown_faults_one_lane_but_stale_snapshot_disarms_both(self):
        for unknown in (True, False):
            with self.subTest(unknown=unknown):
                bench = BarrierBench(self.db, Queue(), max_age=8, recognizer=SimpleNamespace(results=SimpleQueue()))
                monitor = SimpleNamespace(
                    stop=Event(), refresh_lanes=lambda: bench.on_snapshot({"entry": False, "exit": False}),
                )
                bench.attach(monitor)
                monitor.refresh_lanes()
                bench._operate(["rearm"])
                if unknown:
                    bench.on_lane("exit", None)
                else:
                    self.clock.return_value += 8
                bench.cycle()
                self.assertEqual(bench.armed, unknown)
                self.assertEqual(bench.snapshot_at is None, not unknown)
                self.assertEqual(bench.controller.lanes["exit"].phase, "fault")
                self.assertEqual(bench.controller.lanes["entry"].phase, "idle" if unknown else "fault")

    def test_unknown_entry_does_not_interrupt_authorized_exit(self):
        bench, _, readings = self.open_auto_attempt("exit")
        readings["entry"] = None
        deadline = bench.controller.lanes["exit"].permit["expires_at"]
        self.clock.return_value += 3
        bench.cycle()
        self.assertEqual(bench.controller.lanes["entry"].phase, "fault")
        self.assertEqual(bench.controller.lanes["exit"].phase, "confirmed")
        self.assertEqual(bench.controller.lanes["exit"].permit["expires_at"], deadline)
        with self.assertRaisesRegex(ValueError, "recover after three seconds"):
            bench._operate(["rearm", "entry"])
        bench.cycle()
        self.assertEqual(self.commands, [(1, "OPEN", 90), (1, "CLOSE", 0)])

    def test_unknown_exit_and_automatic_recovery_preserve_pending_entry(self):
        bench, _, readings = self.open_auto_attempt("entry")
        permit = bench.controller.lanes["entry"].permit
        readings["exit"] = None
        bench.on_lane("exit", None)
        with self.assertRaisesRegex(ValueError, "unknown"):
            bench.controller.confirm_passage("exit")
        with self.assertRaisesRegex(ValueError, "Commands:"):
            bench._operate(["passed", "entry"])
        self.assertIsNone(parking_sessions.find_unfinished_session(self.db, "CJ12ABC"))
        readings["exit"] = False
        bench.on_lane("exit", False)
        self.clock.return_value += 3
        bench.cycle()
        self.assertIs(bench.controller.lanes["entry"].permit, permit)
        self.assertEqual(bench.controller.lanes["exit"].phase, "idle")
        # A later unknown exit snapshot still permits the other lane to close.
        readings["exit"] = None
        bench.cycle()
        bench.cycle()
        self.assertEqual(bench.controller.lanes["exit"].phase, "fault")
        self.assertEqual(self.commands, [(0, "OPEN", 90), (0, "CLOSE", 0)])

    def test_recovery_restarts_clear_delay_and_requires_fresh_recognition_detection(self):
        bench, monitor, recognizer, requests, commands = self.recognition_bench()
        bench.on_lane("entry", True)
        attempt = requests[-1]
        bench.on_lane("entry", None)
        self.assertTrue(attempt.cancelled.is_set())
        bench.on_lane("entry", False)
        self.clock.return_value += 2
        bench.on_lane("entry", True)
        self.assertIsNone(bench.controller.lanes["entry"].clear_since)
        bench.on_lane("entry", False)
        self.clock.return_value += 2.9
        bench.cycle()
        self.assertEqual(bench.controller.lanes["entry"].phase, "fault")
        self.clock.return_value = 105
        monitor.readings = {"entry": None, "exit": False}
        bench.cycle()
        self.assertEqual(bench.controller.lanes["entry"].phase, "fault")
        self.assertIsNone(bench.controller.lanes["entry"].clear_since)
        monitor.readings = {"entry": False, "exit": False}
        bench.on_snapshot(monitor.readings)
        self.clock.return_value = 108
        recognizer.results.put((attempt, "CJ12ABC"))
        bench.cycle()
        self.assertEqual(bench.controller.lanes["entry"].phase, "idle")
        self.assertEqual(requests, [attempt])
        self.assertEqual(commands, [])
        bench.on_lane("entry", True)
        self.assertEqual(len(requests), 2)

    def test_barrier_fault_remains_manual_after_clear_delay(self):
        bench, monitor, readings = self.open_auto_attempt("entry")
        bench.on_lane("entry", None)
        bench.on_lane("entry", False)
        self.clock.return_value += 3
        bench.cycle()
        self.assertEqual(bench.controller.lanes["entry"].phase, "fault")
        self.assertEqual(self.commands, [(0, "OPEN", 90)])
        bench._operate(["rearm", "entry"])
        self.assertEqual(bench.controller.lanes["entry"].phase, "idle")
        bench.on_lane("exit", None)
        bench.on_lane("exit", False)
        bench.link_lost("Disconnected")
        monitor.refresh_lanes()
        self.clock.return_value += 3
        bench.cycle()
        self.assertFalse(bench.armed)
        self.assertTrue(all(state.phase == "fault" for state in bench.controller.lanes.values()))

    def recognition_bench(self):
        requests, commands = [], []
        recognizer = SimpleNamespace(
            results=SimpleQueue(), submit=lambda attempt: requests.append(attempt) or True,
        )
        bench = BarrierBench(self.db, Queue(), max_age=8, recognizer=recognizer)

        class Monitor:
            stop = Event()
            readings = {"entry": False, "exit": False}

            def refresh_lanes(self):
                bench.on_snapshot(self.readings)

            def command_barrier(self, *args):
                commands.append(args)

        monitor = Monitor()
        bench.attach(monitor)
        monitor.refresh_lanes()
        bench._operate(["rearm"])
        return bench, monitor, recognizer, requests, commands

    def test_alpr_result_requires_current_detection_after_clear_timeout_and_reconnect(self):
        bench, monitor, recognizer, requests, commands = self.recognition_bench()
        bench.on_lane("entry", True)
        bench.cycle()
        self.assertEqual(requests[-1].lane, "entry")
        for outcome in ("clear", "timeout", "reconnect"):
            with self.subTest(outcome=outcome):
                attempt = requests[-1]
                if outcome == "timeout":
                    self.clock.return_value += 15
                    bench.on_snapshot({"entry": True, "exit": False})
                    recognizer.results.put((attempt, "CJ12ABC"))
                    bench.cycle()
                    self.assertEqual(commands, [])
                elif outcome == "reconnect":
                    bench.attach(monitor)
                bench.on_lane("entry", False)
                if outcome == "reconnect":
                    monitor.refresh_lanes()
                    bench._operate(["rearm"])
                bench.on_lane("entry", True)
                recognizer.results.put((attempt, "CJ12ABC"))
                bench.cycle()
                self.assertEqual(commands, [])
                self.assertIsNot(requests[-1], attempt)
        monitor.readings = {"entry": True, "exit": False}
        recognizer.results.put((requests[-1], "CJ12ABC"))
        bench.cycle()
        self.assertEqual(commands, [(0, "OPEN", 90)])
        self.assertIsNone(parking_sessions.find_unfinished_session(self.db, "CJ12ABC"))

    def test_simultaneous_detection_requires_both_clear_and_fresh_exit_detection(self):
        bench, monitor, recognizer, requests, commands = self.recognition_bench()
        bench.on_lane("entry", True)
        first = requests[-1]
        bench.on_lane("exit", True)
        self.assertTrue(first.cancelled.is_set())
        bench.on_lane("entry", False)
        recognizer.results.put((first, "CJ12ABC"))
        bench.cycle()
        self.assertEqual(requests, [first])
        self.assertEqual(commands, [])

        bench.on_lane("exit", False)
        session_id = self.db.execute(
            "INSERT INTO parking_sessions (license_plate, spot_id, entry_time, status) "
            "VALUES ('B12ABC', 1, unixepoch() - 60, 'paid')"
        ).lastrowid
        self.db.execute(
            "INSERT INTO payments (session_id, amount, paid_at, valid_until) "
            "VALUES (?, 9, unixepoch(), unixepoch() + 60)", (session_id,),
        )
        monitor.readings = {"entry": False, "exit": True}
        bench.on_lane("exit", True)
        self.assertEqual(requests[-1].lane, "exit")
        notifications = []
        bench.notify = lambda *event: notifications.append(event)
        publish_readings(self.db, {"P1": True})
        recognizer.results.put((requests[-1], "B12ABC"))
        bench.cycle()
        self.assertIn(("spot_occupied", "exit", "B12ABC"), notifications)
        self.assertEqual(commands, [])

        publish_readings(self.db, {"P1": False})
        monitor.readings["exit"] = False
        bench.on_lane("exit", False)
        monitor.readings["exit"] = True
        bench.on_lane("exit", True)
        recognizer.results.put((requests[-1], "B12ABC"))
        bench.cycle()
        self.assertEqual(commands, [(1, "OPEN", 90)])
        self.assertEqual(parking_sessions.find_unfinished_session(self.db, "B12ABC")["id"], session_id)

    def test_alpr_fresh_snapshot_rejects_late_peer_detection(self):
        bench, monitor, recognizer, requests, commands = self.recognition_bench()
        bench.on_lane("entry", True)
        # The second lane became occupied before its event was read.
        monitor.readings = {"entry": True, "exit": True}
        recognizer.results.put((requests[-1], "CJ12ABC"))
        bench.cycle()
        self.assertTrue(requests[-1].cancelled.is_set())
        self.assertEqual(commands, [])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM entry_authorizations").fetchone()[0], 0)


class BarrierRoutingTests(unittest.TestCase):
    def test_alpr_counts_distinct_frames_and_resets_ambiguous_consensus(self):
        def result(plate):
            return SimpleNamespace(ocr=SimpleNamespace(text=plate, confidence=0.95))

        one = result("CJ12ABC")
        prediction = SimpleNamespace(predict=lambda frame: frame)
        with patch.dict("sys.modules", {"fast_alpr": SimpleNamespace(ALPR=lambda **_: prediction)}):
            engine = ALPREngine(confirm_frames=2, cooldown_sec=0)
        self.assertIsNone(engine.process_frame([one, one])[1])
        self.assertIsNone(engine.process_frame([one, result("B12ABC")])[1])
        self.assertIsNone(engine.process_frame([one])[1])
        self.assertEqual(engine.process_frame([one])[1], "CJ12ABC")
        engine.reset_attempt()
        self.assertIsNone(engine.process_frame([one])[1])

    def test_camera_captures_without_browser_and_inference_does_not_block_serial(self):
        inference_started, release_inference, camera_closed = Event(), Event(), Event()
        captured = []
        camera = SimpleNamespace(
            capture_array=lambda: captured.append("camera frame") or captured[-1],
            close=camera_closed.set,
        )

        def inference(frame):
            self.assertEqual(frame, "camera frame")
            inference_started.set()
            release_inference.wait(3)
            return [], "CJ12ABC", 0

        worker = RecognitionWorker(
            camera_factory=lambda: camera,
            engine_factory=lambda: SimpleNamespace(reset_attempt=lambda: None, process_frame=inference),
        )
        try:
            attempt = RecognitionAttempt("entry", time.monotonic() + 5)
            self.assertTrue(worker.submit(attempt))
            self.assertTrue(inference_started.wait(2))
            updates, port = [], SimulatedSerial()
            port.frames.append(b"EVT SPOT 0 1\n")
            monitor = SpotSerialMonitor(port, updates.append, Event(), snapshot_interval=2, reply_timeout=1)
            monitor.poll_once()
            self.assertEqual(updates, [{"P1": True}])
            release_inference.set()
            self.assertEqual(worker.results.get(timeout=2), (attempt, "CJ12ABC"))
        finally:
            release_inference.set()
            worker.close()
        self.assertTrue(camera_closed.is_set())

    def test_recognition_limits_inference_starts_and_cancels_during_wait(self):
        clock = Mock(return_value=100.0)
        starts = []

        def inference(_frame):
            starts.append(clock())
            return [], None if len(starts) == 1 else "CJ12ABC", 0

        def advance_clock(seconds):
            clock.return_value += seconds

        camera = SimpleNamespace(capture_array=Mock(return_value="frame"), close=lambda: None)
        with patch("camera.recognition_worker.time", SimpleNamespace(monotonic=clock)):
            worker = RecognitionWorker(
                camera_factory=lambda: camera,
                engine_factory=lambda: SimpleNamespace(reset_attempt=lambda: None, process_frame=inference),
            )
            try:
                first = RecognitionAttempt("entry", 105)
                first.cancelled.wait = advance_clock
                self.assertTrue(worker.submit(first))
                self.assertEqual(worker.results.get(timeout=2), (first, "CJ12ABC"))

                cancelled = RecognitionAttempt("exit", 105)
                cancellation_checked = Event()

                def cancel_during_wait(_seconds):
                    cancelled.cancelled.set()
                    cancellation_checked.set()

                cancelled.cancelled.wait = cancel_during_wait
                self.assertTrue(worker.submit(cancelled))
                self.assertTrue(cancellation_checked.wait(2))
                self.assertEqual(camera.capture_array.call_count, 2)

                last = RecognitionAttempt("exit", 105)
                last.cancelled.wait = advance_clock
                self.assertTrue(worker.submit(last))
                self.assertEqual(worker.results.get(timeout=2), (last, "CJ12ABC"))
            finally:
                worker.close()

        self.assertEqual(camera.capture_array.call_count, 3)
        self.assertEqual(len(starts), 3)
        for earlier, later in zip(starts, starts[1:]):
            self.assertGreaterEqual(later, earlier + 0.2)

    def test_interleaved_sensor_frames_and_wrong_reply_do_not_consume_ack(self):
        lane_events, bay_updates = [], []
        port = SimulatedSerial()
        port.frames.extend((b"OK B 1 90\n", b"EVT EXIT 1\n", b"EVT SPOT 0 1\n"))
        monitor = SpotSerialMonitor(
            port, bay_updates.append, Event(), snapshot_interval=2, reply_timeout=1,
            on_lane=lambda *args: lane_events.append(args),
        )
        monitor.command_barrier(0, "OPEN", 90)
        self.assertEqual(lane_events, [("exit", True)])
        self.assertEqual(bay_updates, [{"P1": True}])
        self.assertFalse(port.frames)

    def test_missing_ack_and_reset_are_reported(self):
        port = SimulatedSerial()
        with patch.object(port, "write", side_effect=len):
            monitor = SpotSerialMonitor(port, lambda _: None, Event(), snapshot_interval=2, reply_timeout=0.01)
            port.frames.append(b"OK B 1 90\n")
            with self.assertRaisesRegex(OSError, "Timed out"):
                monitor.command_barrier(0, "OPEN", 90)
            port.frames.append(b"READY\n")
            with self.assertRaisesRegex(OSError, "restarted"):
                monitor.command_barrier(0, "OPEN", 90)
