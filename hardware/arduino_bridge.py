import glob
import re
import secrets
import threading
import time


class ArduinoBridge:
    def __init__(self, port: str | None = None, baud: int = 115200, on_beam=None):
        import serial

        self.port = port or self._find_port()
        self.baud = baud
        self.on_beam = on_beam
        self._lock = threading.Lock()
        self._ser = serial.Serial(self.port, self.baud, timeout=0.2)
        time.sleep(2.0)  # Wait for Mega auto-reset
        self._ser.reset_input_buffer()

        self._stop = False
        self._thread = threading.Thread(target=self._reader_loop, daemon=True)
        self._thread.start()

    @staticmethod
    def _find_port() -> str:
        ports = sorted(glob.glob("/dev/ttyACM*") + glob.glob("/dev/ttyUSB*"))
        if not ports:
            raise RuntimeError("No Arduino Mega found on /dev/ttyACM* or /dev/ttyUSB*")
        return ports[0]

    def send(self, cmd: str) -> None:
        with self._lock:
            self._ser.write((cmd.strip() + "\n").encode())

    def _reader_loop(self) -> None:
        while not self._stop:
            try:
                line = self._ser.readline().decode(errors="ignore").strip()
            except OSError:
                time.sleep(0.5)
                continue

            if not line:
                continue

            if line.startswith("EVT BEAM ") and self.on_beam:
                broken = line.endswith("1")
                self.on_beam(broken)
            else:
                print(f"[MEGA] {line}")

    def close(self) -> None:
        self._stop = True
        self._ser.close()


SPOT_NUMBERS = ("P1", "P2", "P3", "P4")
READINGS = {"0": False, "1": True, "?": None}
SPOT_EVENT = re.compile(r"EVT SPOT ([0-3]) ([01?])")


class SpotSerialMonitor:
    """Read spot events and snapshots over an already opened serial link."""

    def __init__(self, port, publish, stop, *, snapshot_interval, reply_timeout, on_lane=None,
                 on_lane_snapshot=None, on_cycle=None):
        self.port = port
        self.publish = publish
        self.stop = stop
        self.snapshot_interval = snapshot_interval
        self.reply_timeout = reply_timeout
        self.buffer = bytearray()
        self.discard_frame = False
        self.on_lane = on_lane
        self.on_lane_snapshot = on_lane_snapshot
        self.on_cycle = on_cycle
        self.lcd_ack = None
        self.lcd_deadline = 0

    def poll_once(self):
        self._dispatch(self._read_line(), accept_events=True)

    def command_barrier(self, barrier_id, action, expected_angle):
        if barrier_id not in (0, 1) or action not in ("OPEN", "CLOSE"):
            raise ValueError("Invalid barrier command")
        self._send(f"B {barrier_id} {action}")
        expected = f"OK B {barrier_id} {expected_angle}"
        if self._await(lambda line: line == expected, True) is None:
            raise OSError("Barrier command was interrupted")

    def set_spot_indicator(self, spot_id, state):
        command = f"SPOT {spot_id} {state}"
        self._set_indicator(command, f"OK {command}")

    def set_available_count(self, available, total):
        self.set_lcd("Smart Parking", f"{available} / {total} available")

    def set_lcd(self, first, second):
        self._set_indicator(self._lcd_command(first, second), "OK LCD")

    def send_lcd_message(self, first, second, on_ack):
        self._send(self._lcd_command(first, second))
        self.lcd_ack = on_ack
        self.lcd_deadline = time.monotonic() + self.reply_timeout

    def check_lcd_reply(self):
        if self.lcd_ack is not None and time.monotonic() >= self.lcd_deadline:
            raise OSError("Timed out waiting for an LCD acknowledgment")

    @staticmethod
    def _lcd_command(first, second):
        for line in (first, second):
            if len(line) > 16 or "|" in line or any(not 32 <= ord(char) <= 126 for char in line):
                raise ValueError("LCD lines must contain at most 16 printable ASCII characters without a separator")
        return f"LCD {first}|{second}"

    def _set_indicator(self, command, expected_reply):
        self._send(command)
        if self._await(lambda line: line == expected_reply, True) is None:
            raise OSError("Indicator command was interrupted")

    def run(self):
        self._synchronize(accept_events=False)
        next_sync = time.monotonic() + self.snapshot_interval
        while not self.stop.is_set():
            if time.monotonic() >= next_sync:
                self._synchronize(accept_events=True)
                next_sync = time.monotonic() + self.snapshot_interval
            else:
                self.poll_once()
            if self.on_cycle and not self.stop.is_set():
                self.on_cycle()

    def _synchronize(self, *, accept_events):
        self._send("PING")
        if self._await(lambda line: line == "PONG", accept_events) is None:
            return
        request_id = secrets.token_hex(4)
        self._send(f"STATE {request_id}")
        prefix = f"OK STATE {request_id} "
        reply = self._await(
            lambda line: re.fullmatch(re.escape(prefix) + r"[01?]( [01?]){3}", line),
            accept_events,
        )
        if reply is not None:
            self.publish(dict(zip(SPOT_NUMBERS, (READINGS[token] for token in reply[len(prefix):].split()))))
        if self.on_lane_snapshot and not self.stop.is_set():
            self.refresh_lanes(accept_events=accept_events)

    def refresh_lanes(self, *, accept_events=True):
        request_id = secrets.token_hex(4)
        self._send(f"LANES {request_id}")
        prefix = f"OK LANES {request_id} "
        reply = self._await(
            lambda line: re.fullmatch(re.escape(prefix) + r"[01?] [01?]", line),
            accept_events,
        )
        if reply is None:
            raise OSError("Lane snapshot was interrupted")
        entry, exit_lane = (READINGS[token] for token in reply[len(prefix):].split())
        self.on_lane_snapshot({"entry": entry, "exit": exit_lane})

    def _send(self, command):
        data = (command + "\n").encode("ascii")
        if self.port.write(data) != len(data):
            raise OSError("Incomplete serial command write")

    def _await(self, matches, accept_events):
        deadline = time.monotonic() + self.reply_timeout
        while not self.stop.is_set() and time.monotonic() < deadline:
            line = self._read_line()
            if matches(line):
                return line
            if line == "ERR UNKNOWN_CMD":
                raise OSError("Arduino did not recognize a snapshot command")
            self._dispatch(line, accept_events)
        if not self.stop.is_set():
            raise OSError("Timed out waiting for an Arduino reply")
        return None

    def _dispatch(self, line, accept_events):
        if line == "READY":
            raise OSError("Arduino restarted; sensor synchronization required")
        if line == "OK LCD" and self.lcd_ack is not None:
            self.check_lcd_reply()
            on_ack, self.lcd_ack = self.lcd_ack, None
            on_ack()
            return
        event = SPOT_EVENT.fullmatch(line)
        if accept_events and event:
            spot_id, reading = event.groups()
            self.publish({SPOT_NUMBERS[int(spot_id)]: READINGS[reading]})
        if accept_events and self.on_lane:
            lane_event = re.fullmatch(r"EVT (BEAM|EXIT) ([01?])", line)
            if lane_event:
                sensor, state = lane_event.groups()
                self.on_lane("entry" if sensor == "BEAM" else "exit", READINGS[state])

    def _read_line(self):
        # A read timeout can split a line. Keep fragments, and discard an
        # oversized frame through its newline so a suffix cannot become an event.
        chunk = self.port.read_until(b"\n", size=64)
        complete = chunk.endswith(b"\n")
        if self.discard_frame or len(self.buffer) + len(chunk) > 64:
            self.buffer.clear()
            self.discard_frame = not complete
            return ""
        self.buffer.extend(chunk)
        if not complete:
            return ""
        frame = bytes(self.buffer)
        self.buffer.clear()
        try:
            return frame.decode("ascii").rstrip("\r\n")
        except UnicodeDecodeError:
            return ""
