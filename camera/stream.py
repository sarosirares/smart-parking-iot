"""Optional camera diagnostic. Run separately from the serial worker camera."""

import threading
import time
import cv2
from fastapi import FastAPI
from fastapi.responses import StreamingResponse
from picamera2 import Picamera2

from .alpr_engine import ALPREngine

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


def lpr_worker():
    global latest_frame, latest_results, last_plate
    while True:
        frame = picam2.capture_array()
        results, confirmed, _ = engine.process_frame(frame)
        with lock:
            latest_frame = frame
            latest_results = results
            if confirmed:
                last_plate = confirmed
        time.sleep(0.5)


threading.Thread(target=lpr_worker, daemon=True).start()


def generate_frames():
    while True:
        with lock:
            frame = None if latest_frame is None else latest_frame.copy()
            results = list(latest_results)
            plate = last_plate
        if frame is None:
            time.sleep(0.08)
            continue

        for r in results:
            box = r.detection.bounding_box
            x1, y1, x2, y2 = int(box.x1), int(box.y1), int(box.x2), int(box.y2)
            text = r.ocr.text if (r.ocr and r.ocr.text) else "..."
            cv2.rectangle(frame, (x1, y1), (x2, y2), (0, 255, 0), 2)
            cv2.putText(
                frame, text, (x1, max(y1 - 10, 25)),
                cv2.FONT_HERSHEY_SIMPLEX, 0.8, (0, 255, 0), 2,
            )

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
            "alpr_active": latest_frame is not None,
            "last_plate": last_plate,
        }