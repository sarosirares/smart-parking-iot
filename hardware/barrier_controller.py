"""Terminal-only barrier simulator. This module's CLI never opens a serial port."""

import shlex
import sqlite3
import time
from collections import deque
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event

from backend import database, parking_sessions

from .arduino_bridge import SpotSerialMonitor
from .sync_sensors import publish_readings


LANES = {
    "entry": (0, parking_sessions.authorize_entry, parking_sessions.confirm_entry),
    "exit": (1, parking_sessions.authorize_exit, parking_sessions.confirm_exit),
}


@dataclass
class LaneState:
    detected: bool | None = None
    phase: str = "idle"
    detected_at: float = 0
    clear_since: float | None = None
    permit: sqlite3.Row | None = None
    fault_reason: str | None = None


class BarrierController:
    """Track a single permit per lane; confirmation is an explicit test input."""

    def __init__(self, connection, command, *, clear_delay=3.0, detection_timeout=15.0):
        self.connection = connection
        self.command = command
        self.clear_delay = clear_delay
        self.detection_timeout = detection_timeout
        self.lanes = {lane: LaneState() for lane in LANES}

    def on_lane(self, lane, detected):
        state = self.lanes[lane]
        if detected == state.detected:
            return
        state.detected = detected
        state.clear_since = None
        if state.phase in ("open", "confirmed") and not detected:
            state.clear_since = time.monotonic()
        if state.phase == "idle" and detected:
            state.phase = "waiting"
            state.detected_at = time.monotonic()
        elif state.phase == "waiting" and not detected:
            state.phase = "idle"

    def link_lost(self, reason="Serial link lost"):
        """Inhibit commands after reset or communication loss."""
        for state in self.lanes.values():
            state.phase = "fault"
            state.fault_reason = reason
            state.detected = None
            state.clear_since = None

    def submit_plate(self, lane, plate):
        state = self.lanes[lane]
        self._expire(state)
        if state.phase != "waiting":
            raise ValueError("A fresh detection is required before submitting a plate")
        # Consume this detection even if the backend denies the plate.
        state.phase = "idle"
        barrier_id, authorize, _ = LANES[lane]
        state.permit = authorize(self.connection, plate)
        if time.time() >= state.permit["expires_at"]:
            state.phase = "fault"
            state.fault_reason = "Authorization expired before opening"
            raise ValueError("Authorization expired before opening")
        state.phase = "opening"
        try:
            self.command(barrier_id, "OPEN", 90)
        except OSError as error:
            self.link_lost(str(error))
            raise
        state.phase = "open"
        self._expire(state)
        return state.permit["id"]

    def confirm_passage(self, lane):
        state = self.lanes[lane]
        self._expire(state)
        if state.phase == "fault":
            raise ValueError(state.fault_reason)
        if state.phase != "open":
            raise ValueError("No open attempt is waiting for passage confirmation")
        if state.clear_since is None:
            raise ValueError("The lane sensor must be continuously clear before confirming")
        if not self._stably_clear(state):
            raise ValueError(self.describe(lane))
        try:
            result = LANES[lane][2](self.connection, state.permit["id"])
        except (ValueError, sqlite3.Error) as error:
            state.phase = "fault"
            state.fault_reason = f"Passage confirmation failed: {error}"
            raise
        state.phase = "confirmed"
        return result

    def tick(self):
        for lane, state in self.lanes.items():
            self._expire(state)
            if state.phase == "confirmed" and self._stably_clear(state):
                try:
                    self.command(LANES[lane][0], "CLOSE", 0)
                except OSError as error:
                    self.link_lost(str(error))
                    raise
                state.phase = "idle" if state.detected is False else "fault"
                if state.phase == "fault":
                    state.fault_reason = "Lane detection returned during simulated closing"
                state.permit = None

    def _expire(self, state):
        if state.phase == "waiting" and time.monotonic() - state.detected_at >= self.detection_timeout:
            state.phase = "idle"
        # The deadline governs accepting passage, not closing after passage.
        if state.phase == "open" and time.time() >= state.permit["expires_at"]:
            state.phase = "fault"
            state.fault_reason = "Authorization expired before passage was confirmed"

    def describe(self, lane):
        state = self.lanes[lane]
        self._expire(state)
        if state.phase == "fault":
            return f"fault: {state.fault_reason}"
        if state.phase == "confirmed":
            return "confirmed: waiting for tick and a continuously clear sensor to close"
        if state.phase != "open":
            return state.phase
        remaining = max(0, state.permit["expires_at"] - time.time())
        if state.clear_since is None:
            return f"open: waiting for a clear sensor; permit expires in {remaining:.1f}s"
        wait = max(0, self.clear_delay - (time.monotonic() - state.clear_since))
        if wait >= remaining:
            return f"open: permit expires in {remaining:.1f}s, before the continuously clear delay can finish ({wait:.1f}s)"
        if wait:
            return f"open: keep the sensor continuously clear for another {wait:.1f}s; permit expires in {remaining:.1f}s"
        return f"open: ready to confirm passage; permit expires in {remaining:.1f}s"

    def _stably_clear(self, state):
        return (
            state.detected is False and state.clear_since is not None
            and time.monotonic() - state.clear_since >= self.clear_delay
        )


class SimulatedSerial:
    """Fake Arduino transport used only by the terminal simulator."""

    def __init__(self):
        self.frames = deque()

    def write(self, data):
        command = data.decode("ascii").strip()
        _, barrier_id, action = command.split()
        print(f"Simulated Arduino: {command}")
        self.frames.append(f"OK B {barrier_id} {90 if action == 'OPEN' else 0}\n".encode("ascii"))
        return len(data)

    def read_until(self, delimiter, size):
        return self.frames.popleft() if self.frames else b""


def main():
    """Run against disposable fixtures with no hardware or public input."""
    with TemporaryDirectory(prefix="smart-parking-barrier-") as directory:
        path = Path(directory) / "simulation.sqlite3"
        database.initialize_database(path)
        with closing(database.connect(path)) as connection:
            now = int(time.time())
            publish_readings(connection, dict.fromkeys(("P1", "P2", "P3", "P4"), False))
            session = connection.execute(
                "INSERT INTO parking_sessions (license_plate, spot_id, entry_time, status) "
                "VALUES ('B12ABC', 4, ?, 'paid')", (now - 60,),
            ).lastrowid
            connection.execute(
                "INSERT INTO payments (session_id, amount, paid_at, valid_until) VALUES (?, 9, ?, ?)",
                (session, now, now + 900),
            )
            _run_terminal(connection)


def _run_terminal(connection):
    port = SimulatedSerial()
    monitor = SpotSerialMonitor(
        port, lambda readings: publish_readings(connection, readings), Event(),
        snapshot_interval=2, reply_timeout=1,
    )
    controller = BarrierController(connection, monitor.command_barrier)
    monitor.on_lane = controller.on_lane
    print("Simulation only. Paid exit fixture: B12ABC. Entry example: CJ12ABC.")
    print("Commands: detect LANE, clear LANE, plate LANE PLATE, passed LANE, tick, status, reset, quit")
    while True:
        try:
            command, *args = shlex.split(input("barriers> "))
            if command == "quit":
                return
            if command == "status" and not args:
                for lane in LANES:
                    print(f"{lane}: {controller.describe(lane)}")
            elif command == "reset" and not args:
                port.frames.append(b"READY\n")
                monitor.poll_once()
            elif command == "tick" and not args:
                controller.tick()
            elif command in ("detect", "clear") and len(args) == 1 and args[0] in LANES:
                frame = "BEAM" if args[0] == "entry" else "EXIT"
                port.frames.append(f"EVT {frame} {int(command == 'detect')}\n".encode("ascii"))
                monitor.poll_once()
                if command == "clear":
                    print(controller.describe(args[0]))
            elif command == "plate" and len(args) == 2 and args[0] in LANES:
                print("Authorization:", controller.submit_plate(*args))
            elif command == "passed" and len(args) == 1 and args[0] in LANES:
                print("Confirmed:", controller.confirm_passage(*args))
            else:
                print("Invalid command. Use entry or exit for LANE.")
        except (EOFError, KeyboardInterrupt):
            return
        except OSError as error:
            controller.link_lost(str(error))
            print(f"{error}. Simulator latched in fault; restart to reconcile.")
        except (ValueError, sqlite3.Error) as error:
            print(error)


if __name__ == "__main__":
    main()
