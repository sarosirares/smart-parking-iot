import time
import serial

# Usually /dev/ttyACM0 (official Mega) or /dev/ttyUSB0 (CH340 clone)
ser = serial.Serial("/dev/ttyUSB0", 115200, timeout=1)
time.sleep(2)  # Wait for Mega auto-reset after opening serial

def send(cmd: str) -> str:
    ser.write((cmd + "\n").encode())
    return ser.readline().decode().strip()

print(send("PING"))      # PONG
print(send("S 0 90"))    # OK S 0 90
print(send("L 22 1"))    # OK L 22 1
print(send("ALL 0"))     # OK ALL 0