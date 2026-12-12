import time
from picamera2 import Picamera2
from alpr_engine import ALPREngine

picam2 = Picamera2()
picam2.configure(
    picam2.create_video_configuration(main={"size": (1280, 720), "format": "RGB888"})
)
picam2.start()

engine = ALPREngine(strict_ro=True, confirm_frames=3)
print("Point the camera at a license plate (Ctrl+C to stop)...")

try:
    while True:
        frame = picam2.capture_array()
        results, confirmed, ms = engine.process_frame(frame)

        raw = [r.ocr.text for r in results if r.ocr and r.ocr.text]
        if raw:
            print(f"[{ms:.0f} ms] Raw: {raw}")
        if confirmed:
            print(f">>> CONFIRMED PLATE: {confirmed} <<<")

        time.sleep(0.5)
except KeyboardInterrupt:
    pass
finally:
    picam2.stop()