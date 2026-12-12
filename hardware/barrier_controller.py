"""Terminal-only barrier simulator. This module's CLI never opens a serial port."""

import shlex
import sqlite3
import time
from collections import deque
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from queue import Empty
from tempfile import TemporaryDirectory
from threading import Event

from backend import database, parking_sessions
from camera.recognition_worker import RecognitionAttempt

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
    recover_when_clear: bool = False


class LaneCommandBlocked(ValueError):
    """Local lane checks blocked a command without losing the serial link."""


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
        if detected is False and (state.phase in ("open", "confirmed") or state.recover_when_clear):
            state.clear_since = time.monotonic()
        if state.phase == "idle" and detected:
            state.phase = "waiting"
            state.detected_at = time.monotonic()
        elif state.phase == "waiting" and detected is False:
            state.phase = "idle"

    def fault_lane(self, lane, reason, *, recover_when_clear=False):
        state = self.lanes[lane]
        state.phase = "fault"
        state.fault_reason = reason
        state.clear_since = None
        state.recover_when_clear = recover_when_clear

    def link_lost(self, reason="Serial link lost"):
        """Inhibit commands after reset or communication loss."""
        for lane, state in self.lanes.items():
            self.fault_lane(lane, reason)
            state.detected = None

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
        if state.phase == "fault":
            raise ValueError(state.fault_reason)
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
                except LaneCommandBlocked:
                    continue
                except OSError as error:
                    self.link_lost(str(error))
                    raise
                if state.phase != "fault":
                    state.phase = "idle" if state.detected is False else "fault"
                    if state.phase == "fault":
                        state.fault_reason = "Lane detection returned during closing"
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


class BarrierBench:
    """Run operator commands, serial I/O and database work on the worker thread."""

    def __init__(self, connection, commands, *, max_age, clear_delay=3.0, detection_timeout=15.0,
                 recognizer=None, auto_confirm=False):
        self.commands = commands
        self.max_age = max_age
        self.controller = BarrierController(
            connection, self._command, clear_delay=clear_delay, detection_timeout=detection_timeout,
        )
        self.armed = False
        self.snapshot_at = None
        self.monitor = None
        self.recognizer = recognizer
        self.recognition_attempt = None
        self.recognition_ambiguous = False
        self.auto_confirm = auto_confirm
        self.notify = lambda *args: None

    def attach(self, monitor):
        self.link_lost("Awaiting lane snapshot and explicit operator re-arm")
        self.monitor = monitor
        monitor.on_lane = self.on_lane
        monitor.on_lane_snapshot = self.on_snapshot
        monitor.on_cycle = self.cycle

    def link_lost(self, reason):
        self._cancel_recognition()
        self.recognition_ambiguous = False
        self.armed = False
        self.snapshot_at = None
        self.controller.link_lost(reason)
        while True:
            try:
                self.commands.get_nowait()
            except Empty:
                break

    def on_lane(self, lane, detected):
        previous = self.controller.lanes[lane].detected
        self._apply_lane(lane, detected)
        self._update_recognition(lane if previous is False and detected is True else None)

    def _apply_lane(self, lane, detected):
        if detected is None and self.armed:
            state = self.controller.lanes[lane]
            if state.phase != "fault":
                reason = f"{lane} lane reading became unknown"
                recoverable = state.phase in ("idle", "waiting") and (
                    state.permit is None or time.time() >= state.permit["expires_at"]
                )
                self.controller.fault_lane(lane, reason, recover_when_clear=recoverable)
                print(f"Lane inhibited: {reason}", flush=True)
        self.controller.on_lane(lane, detected)

    def on_snapshot(self, readings):
        rising = [
            lane for lane, detected in readings.items()
            if self.controller.lanes[lane].detected is False and detected is True
        ]
        for lane, detected in readings.items():
            self._apply_lane(lane, detected)
        self.snapshot_at = time.monotonic()
        self._update_recognition(rising[0] if len(rising) == 1 else None)

    def _fresh(self):
        return self.snapshot_at is not None and time.monotonic() - self.snapshot_at < self.max_age

    def _rearm(self, lane=None):
        if lane is not None:
            if not self.armed:
                raise ValueError("Serial interlock is disarmed. Use global rearm first.")
            if self.controller.lanes[lane].phase != "fault":
                raise ValueError(f"{lane} lane is not faulted")
            if self.controller.lanes[lane].recover_when_clear:
                raise ValueError(f"{lane} lane will recover after three seconds continuously clear")
        elif self.armed:
            raise ValueError("Already armed. Use rearm entry or rearm exit for a faulted lane.")
        states = self.controller.lanes.values() if lane is None else (self.controller.lanes[lane],)
        clear_condition = "both lanes clear" if lane is None else f"{lane} lane clear"
        if not self._fresh() or any(state.detected is not False for state in states):
            raise ValueError(f"Re-arm requires a fresh snapshot with {clear_condition}")
        self.monitor.refresh_lanes()
        if any(state.detected is not False for state in states):
            raise ValueError(f"Re-arm requires {clear_condition}")
        for state in states:
            state.phase = "idle"
            state.permit = state.fault_reason = state.clear_since = None
            state.recover_when_clear = False
        self.armed = True
        print(f"{lane or 'Both lanes'} armed for fresh lane detections.", flush=True)

    def _command(self, barrier_id, action, angle):
        self.monitor.refresh_lanes()
        lane = "entry" if barrier_id == 0 else "exit"
        state = self.controller.lanes[lane]
        allowed = state.detected is True if action == "OPEN" else self.controller._stably_clear(state)
        if action == "OPEN" and self.recognizer is not None:
            allowed = self._unambiguous(lane)
        if not self.armed or not self._fresh() or self.monitor.stop.is_set():
            raise OSError("Serial interlock does not permit barrier commands")
        if (state.phase == "fault" or not allowed
                or (action == "OPEN" and time.time() >= state.permit["expires_at"])):
            reason = state.fault_reason or f"{lane} {action} blocked by lane or permit state"
            self.controller.fault_lane(lane, reason)
            print(f"Lane inhibited: {reason}", flush=True)
            raise LaneCommandBlocked(f"{lane} {action} blocked; inspect the lane before re-arming")
        self.monitor.command_barrier(barrier_id, action, angle)

    def cycle(self):
        if self.armed and not self._fresh():
            self.link_lost("Lane snapshot is stale")
        try:
            try:
                line = self.commands.get_nowait()
            except Empty:
                line = ""
            self._operate(shlex.split(line))
            if self.armed:
                self.controller.tick()
            if self.armed and self.auto_confirm:
                self._confirm_clear_lanes()
            if self.armed:
                self._recover_clear_lanes()
            if self.recognizer is not None:
                self._recognize()
        except ValueError as error:
            print(error, flush=True)

    def _recover_clear_lanes(self):
        def ready(state):
            return (state.phase == "fault" and state.recover_when_clear and state.detected is False
                    and state.clear_since is not None and time.monotonic() - state.clear_since >= 3)

        candidates = [lane for lane, state in self.controller.lanes.items() if ready(state)]
        if not candidates or self.monitor.stop.is_set():
            return
        self.monitor.refresh_lanes()
        if not self.armed or not self._fresh() or self.monitor.stop.is_set():
            return
        for lane in candidates:
            state = self.controller.lanes[lane]
            if ready(state):
                state.phase = "idle"
                state.permit = state.fault_reason = state.clear_since = None
                state.recover_when_clear = False
                print(f"{lane}: recovered after sustained clearance; waiting for fresh detection.", flush=True)

    def _confirm_clear_lanes(self):
        for lane, state in self.controller.lanes.items():
            if not self.armed or self.monitor.stop.is_set():
                return
            if state.phase != "open" or not self.controller._stably_clear(state):
                continue
            self.monitor.refresh_lanes()
            self.controller._expire(state)
            if (self.armed and self._fresh() and not self.monitor.stop.is_set()
                    and state.phase == "open" and self.controller._stably_clear(state)):
                # This is inferred passage for the supervised prototype.
                result = self.controller.confirm_passage(lane)
                print(f"{lane}: prototype passage assumed from sustained clearance: {result}", flush=True)

    def _cancel_recognition(self):
        if self.recognition_attempt is not None:
            self.recognition_attempt.cancelled.set()
            self.notify("cancelled", self.recognition_attempt.lane)
            self.recognition_attempt = None

    def _unambiguous(self, lane):
        other = "exit" if lane == "entry" else "entry"
        return (not self.recognition_ambiguous and self.controller.lanes[lane].detected is True
                and self.controller.lanes[other].detected is False)

    def _waiting_for_recognition(self, lane):
        return (self.armed and self._fresh() and self.controller.lanes[lane].phase == "waiting"
                and self._unambiguous(lane))

    def _update_recognition(self, rising_lane):
        if self.recognizer is None or not self.armed:
            return
        detections = tuple(state.detected for state in self.controller.lanes.values())
        if all(detected is True for detected in detections):
            if not self.recognition_ambiguous:
                print("Both lanes detected. Clear both lanes before another recognition attempt.", flush=True)
                self.notify("ambiguous", None)
            self.recognition_ambiguous = True
        elif all(detected is False for detected in detections):
            self.recognition_ambiguous = False
        attempt = self.recognition_attempt
        if attempt is not None and not self._waiting_for_recognition(attempt.lane):
            self._cancel_recognition()
        if rising_lane is not None and self.recognition_attempt is None and self._waiting_for_recognition(rising_lane):
            state = self.controller.lanes[rising_lane]
            attempt = RecognitionAttempt(rising_lane, state.detected_at + self.controller.detection_timeout)
            if self.recognizer.submit(attempt):
                self.recognition_attempt = attempt
                self.notify("waiting", rising_lane)

    def _recognize(self):
        attempt = self.recognition_attempt
        if attempt is not None and (not attempt.is_current() or not self._waiting_for_recognition(attempt.lane)):
            timed_out = not attempt.is_current() and self.armed and self._fresh() and self._unambiguous(attempt.lane)
            self._cancel_recognition()
            if timed_out:
                self.notify("timeout", attempt.lane)
        try:
            attempt, plate = self.recognizer.results.get_nowait()
        except Empty:
            return
        if attempt is not self.recognition_attempt:
            return
        self.monitor.refresh_lanes()
        if (attempt is self.recognition_attempt and attempt.is_current()
                and not self.monitor.stop.is_set() and self._waiting_for_recognition(attempt.lane)):
            # Only this thread can authorize or access serial and SQLite.
            self._cancel_recognition()
            self.notify("verifying", attempt.lane, plate)
            try:
                authorization = self.controller.submit_plate(attempt.lane, plate)
            except ValueError as error:
                self.notify(getattr(error, "reason", None) or "denied", attempt.lane, plate)
                raise
            state = self.controller.lanes[attempt.lane]
            if state.phase == "open":
                self.notify("authorized", attempt.lane, plate,
                            state.permit["spot_id"] if attempt.lane == "entry" else None)
            else:
                self.notify("denied", attempt.lane, plate)
            print("ALPR authorization:", authorization, flush=True)

    def _operate(self, args):
        if not args:
            return
        if args == ["status"]:
            print("Armed" if self.armed else "Disarmed", flush=True)
            for lane, state in self.controller.lanes.items():
                print(f"{lane}: sensor={state.detected}; {self.controller.describe(lane)}", flush=True)
            return
        if args == ["rearm"] or (len(args) == 2 and args[0] == "rearm" and args[1] in LANES):
            self._rearm(args[1] if len(args) == 2 else None)
            return
        if not self.armed:
            raise ValueError("Disarmed. Inspect both barriers before explicit re-arm.")
        if self.recognizer is not None:
            raise ValueError("Commands: status, rearm [LANE], quit")
        if len(args) == 3 and args[0] == "plate" and args[1] in LANES:
            print("Authorized:", self.controller.submit_plate(args[1], args[2]), flush=True)
        elif len(args) == 2 and args[0] == "passed" and args[1] in LANES:
            self.monitor.refresh_lanes()
            print("Confirmed:", self.controller.confirm_passage(args[1]), flush=True)
        else:
            raise ValueError("Commands: status, rearm [LANE], plate LANE PLATE, passed LANE, quit")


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
