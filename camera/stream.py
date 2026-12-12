import threading
import time
import cv2
from fastapi import FastAPI
from fastapi.responses import StreamingResponse
from picamera2 import Picamera2

from alpr_engine import ALPREngine
from arduino_bridge import ArduinoBridge

app = FastAPI()

# --- Camera ---
picam2 = Picamera2()
picam2.configure(
    picam2.create_video_configuration(main={"size": (640, 480), "format": "RGB888"})
)
picam2.start()

# --- ALPR Engine ---
engine = ALPREngine(
    detector_model="yolo-v9-t-256-license-plate-end2end",
    strict_ro=True,
    confirm_frames=2,
)

# --- Shared State ---
lock = threading.Lock()
latest_frame = None
latest_results = []
last_plate = None
alpr_active_until = 0.0
beam_broken = False


def on_beam_event(broken: bool):
    global alpr_active_until, beam_broken
    with lock:
        beam_broken = broken
        if broken:
            # Wake ALPR for 8 seconds when a car arrives
            alpr_active_until = time.time() + 10.0
            print("[BEAM] Car detected -> ALPR armed for 8s")


mega = ArduinoBridge(on_beam=on_beam_event)


def lpr_worker():
    global latest_results, last_plate, alpr_active_until
    while True:
        now = time.time()
        with lock:
            active = now < alpr_active_until
            frame_copy = None if (not active or latest_frame is None) else latest_frame.copy()

        if not active or frame_copy is None:
            time.sleep(0.1)  # ~0% CPU when idle
            continue

        results, confirmed, ms = engine.process_frame(frame_copy)

        with lock:
            latest_results = results
            if confirmed:
                last_plate = confirmed
                alpr_active_until = 0.0  # Stop scanning once confirmed

        if confirmed:
            print(f"[LPR] Confirmed: {confirmed} ({ms:.0f} ms) -> Opening Barrier 0")
            mega.send("SPOT 0 ASSIGNED")
            mega.send("B 0 OPEN")
            # Close barrier automatically after 5 seconds
            threading.Timer(5.0, lambda: mega.send("B 0 CLOSE")).start()

        time.sleep(0.5)  # Your 40%-load sweet spot while active


threading.Thread(target=lpr_worker, daemon=True).start()


def generate_frames():
    global latest_frame
    while True:
        frame = picam2.capture_array()

        with lock:
            latest_frame = frame
            results = list(latest_results)
            active = time.time() < alpr_active_until
            plate = last_plate

        for r in results:
            box = r.detection.bounding_box
            x1, y1, x2, y2 = int(box.x1), int(box.y1), int(box.x2), int(box.y2)
            text = r.ocr.text if (r.ocr and r.ocr.text) else "..."
            cv2.rectangle(frame, (x1, y1), (x2, y2), (0, 255, 0), 2)
            cv2.putText(
                frame, text, (x1, max(y1 - 10, 25)),
                cv2.FONT_HERSHEY_SIMPLEX, 0.8, (0, 255, 0), 2,
            )

        status = "SCANNING" if active else "IDLE"
        color = (0, 255, 255) if active else (200, 200, 200)
        cv2.putText(frame, f"ALPR: {status}", (15, 30), cv2.FONT_HERSHEY_SIMPLEX, 0.7, color, 2)
        if plate:
            cv2.putText(frame, f"LAST: {plate}", (15, 60), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (0, 255, 0), 2)

        ok, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 75])
        if ok:
            yield b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + buf.tobytes() + b"\r\n"

        time.sleep(0.08)  # Cap stream at ~12 FPS to save CPU


@app.get("/video")
def video_feed():
    return StreamingResponse(
        generate_frames(),
        media_type="multipart/x-mixed-replace; boundary=frame",
    )


@app.get("/status")
def get_status():
    with lock:
        return {
            "beam_broken": beam_broken,
            "alpr_active": time.time() < alpr_active_until,
            "last_plate": last_plate,
        }