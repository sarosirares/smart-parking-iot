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
from threading import Event

from backend import database

from .arduino_bridge import SPOT_NUMBERS, SpotSerialMonitor


LOG = logging.getLogger(__name__)
UNKNOWN_SPOTS = dict.fromkeys(SPOT_NUMBERS)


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
               retry_interval, retry_max):
    delay = retry_interval

    def publish_live(readings):
        nonlocal delay
        publish(readings)
        delay = retry_interval

    while not stop.is_set():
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
                monitor.run()
        except (OSError, sqlite3.Error) as error:
            LOG.warning("Sensor link unavailable: %s", error)
        finally:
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
    args = parser.parse_args()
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
    if cutoff is None or -cutoff <= args.snapshot_interval + 2 * args.reply_timeout:
        parser.error("Set SMART_PARKING_SENSOR_MAX_AGE_SECONDS above the snapshot interval plus two reply timeouts")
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

        try:
            run_worker(
                open_port, lambda readings: publish_readings(connection, readings), stop,
                boot_delay=args.boot_delay, snapshot_interval=args.snapshot_interval, reply_timeout=args.reply_timeout,
                retry_interval=args.retry_interval, retry_max=args.retry_max,
            )
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
