"""Synchronize Arduino parking readings into an existing local database."""

import argparse
import json
import logging
import math
import os
import signal
import sqlite3
import stat
import sys
import time
from collections import deque
from contextlib import closing
from pathlib import Path
from queue import Full, Queue
from threading import Event, Thread

from backend import database

from .arduino_bridge import SPOT_NUMBERS, SpotSerialMonitor, UnoLedLink


LOG = logging.getLogger(__name__)
UNKNOWN_SPOTS = dict.fromkeys(SPOT_NUMBERS)
COMMAND_MAX_AGE_SECONDS = 30
LED_STATES = {"available": "FREE", "reserved": "ASSIGNED", "occupied": "TAKEN", "unknown": "OFF"}
LCD_MESSAGES = {
    "waiting": "Show plate",
    "parking_full": "Parking full",
    "payment_required": "Payment required",
    "extra_fee": "Extra fee due",
    "spot_occupied": "Spot occupied",
    "spot_unknown": "Spot unknown",
    "no_session": "No session",
    "timeout": "Scan timed out",
    "ambiguous": "One lane at time",
    "denied": "Access denied",
}


class IndicatorSync:
    """Reconcile the desired outputs against acknowledgments for this connection."""

    def __init__(self, monitor, read_statuses, led_link=None):
        self.monitor = monitor
        self.read_statuses = read_statuses
        self.led_link = led_link
        self.next_read = 0
        self.desired = ()
        self.displayed_count = None
        self.spot_names = {}
        self.messages = deque(maxlen=8)
        self.message_until = 0
        self.waiting_lane = None
        self.message_in_flight = False

    def notify(self, event, lane, plate=None, spot_id=None):
        if event == "cancelled":
            waiting = ("waiting", lane, None, None)
            if waiting in self.messages:
                self.messages.remove(waiting)
            if self.waiting_lane == lane:
                self.waiting_lane = None
            return
        self.messages.append((event, lane, plate, spot_id))

    def show_custom_message(self, first, second):
        self.messages.append(("custom", first, second, None))

    def show_message(self, now):
        if self.message_in_flight or now < self.message_until or not self.messages:
            return False
        event, lane, plate, spot_id = self.messages.popleft()
        if event == "custom":
            first, second = lane, plate
        else:
            first = lane.upper() if lane else "ENTRY / EXIT"
            if plate:
                first = f"{first} {plate}"
            if event == "authorized":
                spot = self.spot_names.get(spot_id)
                if lane == "exit":
                    second = "Have a nice day!"
                elif spot in SPOT_NUMBERS:
                    second = f"Welcome! Park {spot}"
                else:
                    second = "Entry authorized"
            else:
                second = LCD_MESSAGES.get(event, LCD_MESSAGES["denied"])
        def acknowledge():
            self.message_in_flight = False
            if event != "waiting":
                self.message_until = time.monotonic() + 5

        self.monitor.send_lcd_message(first, second, acknowledge)
        self.message_in_flight = True
        self.displayed_count = None
        self.waiting_lane = lane if event == "waiting" else None
        return True

    def cycle(self):
        if self.message_in_flight:
            self.monitor.check_lcd_reply()
        now = time.monotonic()
        if now >= self.next_read:
            statuses = self.read_statuses()
            spots = {spot["spot_number"]: spot["status"] for spot in statuses}
            self.spot_names = {spot.get("id"): spot["spot_number"] for spot in statuses}
            self.desired = tuple(spots.get(number, "unknown") for number in SPOT_NUMBERS)
            self.next_read = now + 1
        if self.led_link is not None:
            self.led_link.cycle(tuple(LED_STATES[status] for status in self.desired))
        if self.show_message(now):
            return
        count = self.desired.count("available")
        if (not self.message_in_flight and now >= self.message_until and self.waiting_lane is None
                and self.displayed_count != count):
            self.monitor.set_available_count(count, len(self.desired))
            self.displayed_count = count


def publish_readings(connection, readings):
    now = int(time.time())
    with database.write_transaction(connection):
        connection.executemany(
            """
            UPDATE parking_spots SET is_occupied = ?1, updated_at = ?2
            WHERE spot_number = ?3 AND (is_occupied IS NOT ?1 OR updated_at IS NOT ?2)
            """,
            [(reading, now if reading is not None else None, spot) for spot, reading in readings.items()],
        )


class HardwareBridge:
    """Publish live worker telemetry and process queued admin commands on the worker thread."""

    def __init__(self, connection, *, supervised=False, status_interval=1.0, command_interval=0.5,
                 command_max_age=COMMAND_MAX_AGE_SECONDS):
        self.connection = connection
        self.supervised = bool(supervised)
        self.status_interval = status_interval
        self.command_interval = command_interval
        self.command_max_age = command_max_age
        self.last_event = None
        self.next_status = 0.0
        self.next_poll = 0.0

    def record_event(self, text):
        self.last_event = text
        self.next_status = 0.0

    def publish_status(self, *, worker_online, mega_connected, uno_connected, bench=None, force=False):
        mono = time.monotonic()
        if not force and mono < self.next_status:
            return
        self.next_status = mono + self.status_interval
        armed = bool(bench.armed) if bench is not None else False
        entry_sensor = exit_sensor = None
        entry_phase = exit_phase = "idle"
        entry_fault = exit_fault = None
        if bench is not None:
            entry = bench.controller.lanes["entry"]
            exit_lane = bench.controller.lanes["exit"]
            entry_sensor = None if entry.detected is None else int(entry.detected)
            entry_phase = entry.phase
            entry_fault = entry.fault_reason
            exit_sensor = None if exit_lane.detected is None else int(exit_lane.detected)
            exit_phase = exit_lane.phase
            exit_fault = exit_lane.fault_reason
        now = int(time.time())
        try:
            with database.write_transaction(self.connection):
                self.connection.execute(
                    """
                    INSERT INTO hardware_status (
                        id, worker_online, supervised, armed, mega_connected, uno_connected,
                        entry_sensor, entry_phase, entry_fault,
                        exit_sensor, exit_phase, exit_fault,
                        last_event, updated_at
                    )
                    VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        worker_online = excluded.worker_online,
                        supervised = excluded.supervised,
                        armed = excluded.armed,
                        mega_connected = excluded.mega_connected,
                        uno_connected = excluded.uno_connected,
                        entry_sensor = excluded.entry_sensor,
                        entry_phase = excluded.entry_phase,
                        entry_fault = excluded.entry_fault,
                        exit_sensor = excluded.exit_sensor,
                        exit_phase = excluded.exit_phase,
                        exit_fault = excluded.exit_fault,
                        last_event = excluded.last_event,
                        updated_at = excluded.updated_at
                    """,
                    (
                        int(bool(worker_online)), int(self.supervised), int(armed),
                        int(bool(mega_connected)), int(bool(uno_connected)),
                        entry_sensor, entry_phase, entry_fault,
                        exit_sensor, exit_phase, exit_fault,
                        self.last_event, now,
                    ),
                )
        except sqlite3.Error as error:
            LOG.warning("Could not publish hardware status: %s", error)

    def _finish_command(self, command_id, created_at, status, message):
        now = max(int(time.time()), created_at)
        try:
            with database.write_transaction(self.connection):
                self.connection.execute(
                    """
                    UPDATE hardware_commands
                    SET status = ?, result_message = ?, processed_at = ?
                    WHERE id = ? AND status = 'pending'
                    """,
                    (status, message, now, command_id),
                )
        except sqlite3.Error as error:
            LOG.warning("Could not update hardware command %s: %s", command_id, error)

    def process_commands(self, *, monitor, indicators=None, bench=None):
        mono = time.monotonic()
        if mono < self.next_poll:
            return
        self.next_poll = mono + self.command_interval
        try:
            pending = self.connection.execute(
                """
                SELECT id, command, payload, created_at
                FROM hardware_commands
                WHERE status = 'pending'
                ORDER BY id ASC
                LIMIT 8
                """
            ).fetchall()
        except sqlite3.Error as error:
            LOG.warning("Could not poll hardware commands: %s", error)
            return

        for row in pending:
            if monitor.stop.is_set():
                return
            now = int(time.time())
            if now - row["created_at"] > self.command_max_age:
                self._finish_command(
                    row["id"], row["created_at"], "expired",
                    "Command expired before the hardware worker processed it.",
                )
                continue
            try:
                message = self._execute_command(row, monitor=monitor, indicators=indicators, bench=bench)
            except OSError as error:
                self._finish_command(row["id"], row["created_at"], "failed", str(error))
                raise
            except (ValueError, sqlite3.Error) as error:
                self._finish_command(row["id"], row["created_at"], "failed", str(error))
                self.record_event(f"{row['command']} failed: {error}")
            else:
                self._finish_command(row["id"], row["created_at"], "executed", message)
                self.record_event(message)

    def _execute_command(self, row, *, monitor, indicators, bench):
        cmd = row["command"]
        payload = json.loads(row["payload"]) if row["payload"] else {}

        if cmd in ("rearm", "rearm_entry", "rearm_exit"):
            if bench is None:
                raise ValueError("Supervised barrier mode is not enabled on the hardware worker.")
            lane = None if cmd == "rearm" else cmd.split("_", 1)[1]
            bench._rearm(lane)
            return f"Rearmed {lane or 'both lanes'}."

        if cmd in ("barrier_open", "barrier_close"):
            lane = payload.get("lane")
            if lane not in ("entry", "exit"):
                raise ValueError("Invalid barrier lane.")
            if bench is not None and not bench.armed:
                raise ValueError("Disarmed. Rearm lanes before commanding barriers.")
            barrier_id = 0 if lane == "entry" else 1
            action = "OPEN" if cmd == "barrier_open" else "CLOSE"
            angle = 90 if action == "OPEN" else 0
            monitor.command_barrier(barrier_id, action, angle)
            return f"Barrier {lane} {action.lower()} commanded."

        if cmd == "lcd_message":
            line1 = payload.get("line1", "")
            line2 = payload.get("line2", "")
            SpotSerialMonitor._lcd_command(line1, line2)
            if indicators is not None:
                indicators.show_custom_message(line1, line2)
            else:
                monitor.set_lcd(line1, line2)
            return f"LCD queued: {line1} | {line2}"

        if cmd == "submit_plate":
            if bench is None:
                raise ValueError("Supervised barrier mode is not enabled on the hardware worker.")
            if not bench.armed:
                raise ValueError("Disarmed. Rearm lanes before submitting plates.")
            lane = payload.get("lane")
            plate = payload.get("license_plate", "")
            if lane not in ("entry", "exit"):
                raise ValueError("Invalid lane.")
            try:
                auth_id = bench.controller.submit_plate(lane, plate)
            except ValueError as error:
                bench.notify(getattr(error, "reason", None) or "denied", lane, plate)
                raise
            state = bench.controller.lanes[lane]
            if state.phase == "open":
                bench.notify("authorized", lane, plate,
                             state.permit["spot_id"] if lane == "entry" else None)
            else:
                bench.notify("denied", lane, plate)
            return f"Authorized {lane} plate {plate} ({auth_id[:8]})."

        if cmd == "confirm_passage":
            if bench is None:
                raise ValueError("Supervised barrier mode is not enabled on the hardware worker.")
            if not bench.armed:
                raise ValueError("Disarmed. Rearm lanes before confirming passage.")
            lane = payload.get("lane")
            if lane not in ("entry", "exit"):
                raise ValueError("Invalid lane.")
            result = bench.controller.confirm_passage(lane)
            return f"Confirmed {lane} passage: {result}"

        raise ValueError(f"Unsupported hardware command: {cmd}")


def run_worker(open_port, publish, stop, *, boot_delay, snapshot_interval, reply_timeout,
               retry_interval, retry_max, bench=None, read_statuses=None, open_led_port=None,
               bridge=None):
    delay = retry_interval

    def publish_live(readings):
        nonlocal delay
        publish(readings)
        delay = retry_interval

    try:
        while not stop.is_set():
            reason = "Serial worker stopped"
            led_link = None
            try:
                publish(UNKNOWN_SPOTS)
                if bridge is not None:
                    bridge.publish_status(
                        worker_online=True, mega_connected=False, uno_connected=False,
                        bench=bench, force=True,
                    )
                with open_port() as port:
                    # Opening USB serial can reset the board. Drop buffered data
                    # before requiring a new PONG and a correlated snapshot.
                    if stop.wait(boot_delay):
                        return
                    port.reset_input_buffer()
                    monitor = SpotSerialMonitor(
                        port, publish_live, stop, snapshot_interval=snapshot_interval, reply_timeout=reply_timeout,
                    )
                    if bench is not None:
                        bench.attach(monitor)
                    indicators = None
                    if read_statuses is not None:
                        if open_led_port is not None:
                            led_link = UnoLedLink(open_led_port, boot_delay=boot_delay, reply_timeout=reply_timeout,
                                                  retry_interval=retry_interval)
                        indicators = IndicatorSync(monitor, read_statuses, led_link)
                    if bench is not None and (indicators is not None or bridge is not None):
                        def notify(event, lane, plate=None, spot_id=None):
                            if indicators is not None:
                                indicators.notify(event, lane, plate, spot_id)
                            if bridge is not None and event != "cancelled":
                                parts = [event, lane, plate]
                                bridge.record_event(" ".join(str(p) for p in parts if p))
                        bench.notify = notify

                    if indicators is not None or bridge is not None:
                        def cycle():
                            if bench is not None:
                                bench.cycle()
                            if bridge is not None and not stop.is_set():
                                bridge.process_commands(monitor=monitor, indicators=indicators, bench=bench)
                            if indicators is not None and not stop.is_set():
                                indicators.cycle()
                            if bridge is not None and not stop.is_set():
                                uno_ok = bool(led_link is not None and led_link.port is not None
                                              and led_link.last_ack is not None)
                                bridge.publish_status(
                                    worker_online=True, mega_connected=True, uno_connected=uno_ok,
                                    bench=bench,
                                )

                        monitor.on_cycle = cycle
                    monitor.run()
            except (OSError, sqlite3.Error) as error:
                reason = str(error)
                LOG.warning("Sensor link unavailable: %s", error)
            finally:
                if led_link is not None:
                    led_link.close()
                if bench is not None:
                    bench.link_lost(reason)
                    bench.notify = lambda *args: None
                try:
                    publish(UNKNOWN_SPOTS)
                except sqlite3.Error:
                    LOG.warning("Could not clear sensor readings; backend freshness checks still apply")
                if bridge is not None:
                    bridge.publish_status(
                        worker_online=not stop.is_set(), mega_connected=False, uno_connected=False,
                        bench=bench, force=True,
                    )
            if stop.wait(delay):
                return
            delay = min(delay * 2, retry_max)
    finally:
        if bridge is not None:
            bridge.publish_status(
                worker_online=False, mega_connected=False, uno_connected=False,
                bench=bench, force=True,
            )


def positive_seconds(raw):
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError("Use a positive number of seconds")
    return value


def serial_port_identity(port):
    if os.name == "nt":
        name = port.upper()
        if name.startswith(("\\\\.\\", "\\\\?\\")):
            name = name[4:]
        if name.startswith("COM") and name[3:].isdigit():
            return ("com", int(name[3:]))
    path = Path(port).resolve()
    try:
        info = path.stat()
    except FileNotFoundError:
        return ("path", os.path.normcase(str(path)))
    if stat.S_ISCHR(info.st_mode):
        if sys.platform.startswith("linux"):
            # Multiple tty interfaces can belong to a single physical USB board.
            device = (Path("/sys/class/tty") / path.name / "device").resolve()
            for parent in (device, *device.parents):
                if (parent / "idVendor").is_file() and (parent / "idProduct").is_file():
                    return ("usb", parent)
        return ("tty", info.st_rdev)
    return ("file", info.st_dev, info.st_ino)


def check_distinct_ports(mega_port, led_port):
    if serial_port_identity(mega_port) == serial_port_identity(led_port):
        raise OSError("The Mega and Uno serial ports must refer to different physical devices")


def read_operator_commands(commands, stop):
    """Keep terminal reads off the serial and SQLite worker thread."""
    while not stop.is_set():
        try:
            line = input("parking> ").strip()
        except EOFError:
            stop.set()
            return
        if line == "quit":
            stop.set()
            return
        try:
            commands.put_nowait(line)
        except Full:
            print("Operator command queue is full. Try again after the worker responds.", flush=True)


def main():
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog="Set SMART_PARKING_SENSOR_MAX_AGE_SECONDS in both the worker and Flask environments "
               "(8 seconds with the default timings). Set SMART_PARKING_SUPERVISED=1 only for supervised "
               "ALPR and automatic confirmation with both barrier arms disconnected.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--port", default=os.environ.get("SMART_PARKING_SERIAL_PORT"), help="Arduino serial device")
    parser.add_argument("--led-port", default=os.environ.get("SMART_PARKING_LED_PORT"), help="Uno LED serial device")
    parser.add_argument("--database", type=Path, default=database.DEFAULT_DATABASE_PATH, help="Existing SQLite file")
    parser.add_argument("--baud", type=int, default=115200, help="Serial baud rate")
    parser.add_argument("--boot-delay", type=positive_seconds, default=2.0, help="Board reset wait in seconds")
    parser.add_argument("--read-timeout", type=positive_seconds, default=0.1, help="Serial read timeout in seconds")
    parser.add_argument("--reply-timeout", type=positive_seconds, default=1.0, help="Command reply timeout in seconds")
    parser.add_argument("--snapshot-interval", type=positive_seconds, default=2.0,
                        help="Seconds between heartbeat and snapshot cycles")
    parser.add_argument("--retry-interval", type=positive_seconds, default=1.0, help="Initial reconnect delay in seconds")
    parser.add_argument("--retry-max", type=positive_seconds, default=5.0, help="Maximum reconnect delay in seconds")
    parser.add_argument("--lane-max-age", type=positive_seconds, default=8.0,
                        help="Lane snapshot freshness limit in seconds")
    parser.add_argument("--clear-delay", type=positive_seconds, default=3.0,
                        help="Continuously clear delay before passage confirmation and closing")
    args = parser.parse_args()
    supervised = os.environ.get("SMART_PARKING_SUPERVISED") == "1"
    if not args.port:
        parser.error("Set --port or SMART_PARKING_SERIAL_PORT")
    if not args.led_port:
        parser.error("Set --led-port or SMART_PARKING_LED_PORT")
    try:
        check_distinct_ports(args.port, args.led_port)
    except (OSError, RuntimeError) as error:
        parser.error(str(error))
    if args.baud <= 0 or args.read_timeout > args.reply_timeout or args.retry_interval > args.retry_max:
        parser.error("Require a positive baud rate, read timeout <= reply timeout, and retry interval <= retry max")
    if not args.database.is_file():
        parser.error("Initialize the parking database before starting sensor synchronization")
    try:
        cutoff = database.sensor_cutoff(0)
    except ValueError as error:
        parser.error(str(error))
    cycle_bound = args.snapshot_interval + (3 if supervised else 2) * args.reply_timeout
    if cutoff is None or -cutoff <= cycle_bound:
        parser.error("Set SMART_PARKING_SENSOR_MAX_AGE_SECONDS above the heartbeat and snapshot cycle bound")
    if supervised and args.lane_max_age <= cycle_bound:
        parser.error("Set --lane-max-age above the heartbeat and snapshot cycle bound")
    try:
        import serial
    except ImportError:
        parser.error("Install pyserial from hardware/requirements.txt")

    stop = Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    with closing(database.connect(args.database)) as connection:
        known_spots = {row["spot_number"] for row in connection.execute("SELECT spot_number FROM parking_spots")}
        if not set(SPOT_NUMBERS) <= known_spots:
            parser.error("The parking database must contain spots P1–P4")

        mega_identity = None

        def open_port():
            nonlocal mega_identity
            try:
                mega_identity = serial_port_identity(args.port)
            except RuntimeError as error:
                raise OSError(str(error)) from error
            return serial.Serial(
                args.port, args.baud, timeout=args.read_timeout, write_timeout=args.reply_timeout,
                exclusive=True if os.name == "posix" else None,
            )

        def open_led_port():
            # Recheck USB aliases on reconnect because device links can change.
            try:
                check_distinct_ports(args.port, args.led_port)
                if serial_port_identity(args.led_port) == mega_identity:
                    raise OSError("The Uno serial port points to the connected Mega")
            except RuntimeError as error:
                raise OSError(str(error)) from error
            return serial.Serial(
                args.led_port, args.baud, timeout=0, write_timeout=0,
                exclusive=True if os.name == "posix" else None,
            )

        bench = recognizer = None
        if supervised:
            from camera.recognition_worker import RecognitionWorker

            from .barrier_controller import BarrierBench

            print("SUPERVISED PROTOTYPE: keep both barrier arms disconnected. "
                  "Commands: status, rearm [entry|exit], quit", flush=True)
            commands = Queue(maxsize=16)
            recognizer = RecognitionWorker()
            bench = BarrierBench(
                connection, commands, max_age=args.lane_max_age, clear_delay=args.clear_delay,
                recognizer=recognizer,
            )
            Thread(target=read_operator_commands, args=(commands, stop), daemon=True).start()

        bridge = HardwareBridge(connection, supervised=supervised)
        try:
            run_worker(
                open_port, lambda readings: publish_readings(connection, readings), stop,
                boot_delay=args.boot_delay, snapshot_interval=args.snapshot_interval, reply_timeout=args.reply_timeout,
                retry_interval=args.retry_interval, retry_max=args.retry_max, bench=bench,
                read_statuses=lambda: database.parking_spot_statuses(connection, int(time.time())),
                open_led_port=open_led_port, bridge=bridge,
            )
        except KeyboardInterrupt:
            pass
        finally:
            stop.set()
            if recognizer is not None:
                recognizer.close()


if __name__ == "__main__":
    main()
