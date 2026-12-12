"""Synchronize Arduino parking readings into an existing local database."""

import argparse
import logging
import math
import os
import signal
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from queue import Full, Queue
from threading import Event, Thread

from backend import database

from .arduino_bridge import SPOT_NUMBERS, SpotSerialMonitor


LOG = logging.getLogger(__name__)
UNKNOWN_SPOTS = dict.fromkeys(SPOT_NUMBERS)
LED_STATES = {"available": "FREE", "reserved": "ASSIGNED", "occupied": "TAKEN", "unknown": "OFF"}


class IndicatorSync:
    """Reconcile the desired outputs against acknowledgments for this connection."""

    def __init__(self, monitor, read_statuses):
        self.monitor = monitor
        self.read_statuses = read_statuses
        self.next_read = 0
        self.desired = ()
        self.applied = {}
        self.displayed_count = None

    def cycle(self):
        now = time.monotonic()
        if now >= self.next_read:
            spots = {spot["spot_number"]: spot["status"] for spot in self.read_statuses()}
            self.desired = tuple(spots.get(number, "unknown") for number in SPOT_NUMBERS)
            self.next_read = now + 1
        for spot_id, status in enumerate(self.desired):
            if self.applied.get(spot_id) != status:
                self.monitor.set_spot_indicator(spot_id, LED_STATES[status])
                self.applied[spot_id] = status
                return  # Poll serial and service barrier work before the next write.
        count = self.desired.count("available")
        if self.displayed_count != count:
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


def run_worker(open_port, publish, stop, *, boot_delay, snapshot_interval, reply_timeout,
               retry_interval, retry_max, bench=None, read_statuses=None):
    delay = retry_interval

    def publish_live(readings):
        nonlocal delay
        publish(readings)
        delay = retry_interval

    while not stop.is_set():
        reason = "Serial worker stopped"
        try:
            publish(UNKNOWN_SPOTS)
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
                if read_statuses is not None:
                    indicators = IndicatorSync(monitor, read_statuses)

                    def cycle():
                        if bench is not None:
                            bench.cycle()
                        if not stop.is_set():
                            indicators.cycle()

                    monitor.on_cycle = cycle
                monitor.run()
        except (OSError, sqlite3.Error) as error:
            reason = str(error)
            LOG.warning("Sensor link unavailable: %s", error)
        finally:
            if bench is not None:
                bench.link_lost(reason)
            try:
                publish(UNKNOWN_SPOTS)
            except sqlite3.Error:
                LOG.warning("Could not clear sensor readings; backend freshness checks still apply")
        if stop.wait(delay):
            return
        delay = min(delay * 2, retry_max)


def positive_seconds(raw):
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError("Use a positive number of seconds")
    return value


def read_bench_commands(commands, stop):
    """Keep terminal reads off the serial and SQLite worker thread."""
    while not stop.is_set():
        try:
            line = input("bench> ").strip()
        except EOFError:
            stop.set()
            return
        if line == "quit":
            stop.set()
            return
        try:
            commands.put_nowait(line)
        except Full:
            print("Bench command queue is full. Try again after the worker responds.", flush=True)


def main():
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog="Set SMART_PARKING_SENSOR_MAX_AGE_SECONDS in both the worker and Flask environments "
               "to enable crash-safe freshness checks. Start with 8 seconds for the default timings.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--port", default=os.environ.get("SMART_PARKING_SERIAL_PORT"), help="Arduino serial device")
    parser.add_argument("--database", type=Path, default=database.DEFAULT_DATABASE_PATH, help="Existing SQLite file")
    parser.add_argument("--baud", type=int, default=115200, help="Serial baud rate")
    parser.add_argument("--boot-delay", type=positive_seconds, default=2.0, help="Board reset wait in seconds")
    parser.add_argument("--read-timeout", type=positive_seconds, default=0.1, help="Serial read timeout in seconds")
    parser.add_argument("--reply-timeout", type=positive_seconds, default=1.0, help="Command reply timeout in seconds")
    parser.add_argument("--snapshot-interval", type=positive_seconds, default=2.0,
                        help="Seconds between heartbeat and snapshot cycles")
    parser.add_argument("--retry-interval", type=positive_seconds, default=1.0, help="Initial reconnect delay in seconds")
    parser.add_argument("--retry-max", type=positive_seconds, default=5.0, help="Maximum reconnect delay in seconds")
    parser.add_argument("--barrier-bench", action="store_true",
                        help="Enable terminal barrier tests with BOTH barrier arms disconnected")
    parser.add_argument("--auto-confirm", action="store_true",
                        help="Assume prototype passage after the clear delay in barrier bench mode")
    parser.add_argument("--alpr-lane", choices=("entry", "exit"), nargs="?", const="entry",
                        help="Enable camera recognition for one verified lane (entry when omitted)")
    parser.add_argument("--lane-max-age", type=positive_seconds, default=8.0,
                        help="Barrier bench lane snapshot freshness limit in seconds")
    parser.add_argument("--clear-delay", type=positive_seconds, default=3.0,
                        help="Continuously clear delay before passage confirmation and closing")
    args = parser.parse_args()
    if args.alpr_lane and not args.barrier_bench:
        parser.error("--alpr-lane requires --barrier-bench")
    if args.auto_confirm and not args.barrier_bench:
        parser.error("--auto-confirm requires --barrier-bench")
    if not args.port:
        parser.error("Set --port or SMART_PARKING_SERIAL_PORT")
    if args.baud <= 0 or args.read_timeout > args.reply_timeout or args.retry_interval > args.retry_max:
        parser.error("Require a positive baud rate, read timeout <= reply timeout, and retry interval <= retry max")
    if not args.database.is_file():
        parser.error("Initialize the parking database before starting sensor synchronization")
    try:
        cutoff = database.sensor_cutoff(0)
    except ValueError as error:
        parser.error(str(error))
    cycle_bound = args.snapshot_interval + (3 if args.barrier_bench else 2) * args.reply_timeout
    if cutoff is None or -cutoff <= cycle_bound:
        parser.error("Set SMART_PARKING_SENSOR_MAX_AGE_SECONDS above the heartbeat and snapshot cycle bound")
    if args.barrier_bench and args.lane_max_age <= cycle_bound:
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

        def open_port():
            return serial.Serial(
                args.port, args.baud, timeout=args.read_timeout, write_timeout=args.reply_timeout,
                exclusive=True if os.name == "posix" else None,
            )

        bench = recognizer = None
        if args.barrier_bench:
            from .barrier_controller import BarrierBench

            print("BARRIER BENCH: disconnect both barrier arms before operating. "
                  "Commands: status, rearm, plate LANE PLATE, passed LANE, quit", flush=True)
            commands = Queue(maxsize=16)
            if args.alpr_lane:
                from camera.recognition_worker import RecognitionWorker

                recognizer = RecognitionWorker()
            bench = BarrierBench(
                connection, commands, max_age=args.lane_max_age, clear_delay=args.clear_delay,
                recognizer=recognizer, recognition_lane=args.alpr_lane or "entry", auto_confirm=args.auto_confirm,
            )
            Thread(target=read_bench_commands, args=(commands, stop), daemon=True).start()

        try:
            run_worker(
                open_port, lambda readings: publish_readings(connection, readings), stop,
                boot_delay=args.boot_delay, snapshot_interval=args.snapshot_interval, reply_timeout=args.reply_timeout,
                retry_interval=args.retry_interval, retry_max=args.retry_max, bench=bench,
                read_statuses=lambda: database.parking_spot_statuses(connection, int(time.time())),
            )
        except KeyboardInterrupt:
            pass
        finally:
            stop.set()
            if recognizer is not None:
                recognizer.close()


if __name__ == "__main__":
    main()
