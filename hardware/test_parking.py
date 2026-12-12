import glob
import sys
import time
import serial

BAUD = 115200


def find_port() -> str:
    if len(sys.argv) > 1:
        return sys.argv[1]
    ports = sorted(glob.glob("/dev/ttyACM*") + glob.glob("/dev/ttyUSB*"))
    if not ports:
        raise SystemExit("No Arduino found on /dev/ttyACM* or /dev/ttyUSB*")
    return ports[0]


def send_cmd(ser: serial.Serial, cmd: str) -> str:
    ser.write((cmd + "\n").encode())
    reply = ser.readline().decode(errors="ignore").strip()
    print(f"TX: {cmd:<18} | RX: {reply}")
    return reply


def main():
    port = find_port()
    print(f"Connecting to {port} at {BAUD} baud...")

    with serial.Serial(port, BAUD, timeout=1) as ser:
        time.sleep(2)  # Wait for Mega auto-reset
        ser.reset_input_buffer()

        if send_cmd(ser, "PING") != "PONG":
            print("No PONG received. Check sketch and wiring.")
            return

        print("\n--- Testing all 4 parking spots ---")
        for state in ("FREE", "ASSIGNED", "TAKEN", "OFF"):
            for spot in range(4):
                send_cmd(ser, f"SPOT {spot} {state}")
                time.sleep(0.25)

        send_cmd(ser, "ALL FREE")

        print("\n--- Testing both barriers ---")
        for barrier in (0, 1):
            send_cmd(ser, f"B {barrier} OPEN")
            time.sleep(1.0)
            send_cmd(ser, f"B {barrier} CLOSE")
            time.sleep(1.0)

        print("\n--- Interactive mode ---")
        print("Examples: 'SPOT 0 TAKEN', 'ALL FREE', 'B 0 OPEN', 'B 1 45', or 'q'")
        while True:
            cmd = input("> ").strip().upper()
            if cmd in ("Q", "QUIT", "EXIT"):
                break
            if cmd:
                send_cmd(ser, cmd)


if __name__ == "__main__":
    main()