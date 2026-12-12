import glob
import threading
import time
import serial


class ArduinoBridge:
    def __init__(self, port: str | None = None, baud: int = 115200, on_beam=None):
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
            except serial.SerialException:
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