"""Capture and recognize plates directly, independently of HTTP streaming."""

import logging
import time
from dataclasses import dataclass, field
from queue import Empty, Full, Queue, SimpleQueue
from threading import Event, Thread

from .alpr_engine import ALPREngine


LOG = logging.getLogger(__name__)


@dataclass(eq=False)
class RecognitionAttempt:
    lane: str
    deadline: float
    cancelled: Event = field(default_factory=Event)

    def is_current(self):
        return not self.cancelled.is_set() and time.monotonic() < self.deadline


def open_camera():
    from picamera2 import Picamera2

    camera = Picamera2()
    try:
        camera.configure(camera.create_video_configuration(main={"size": (640, 480), "format": "RGB888"}))
        camera.start()
    except Exception:
        camera.close()
        raise
    return camera


class RecognitionWorker:
    def __init__(self, *, camera_factory=open_camera, engine_factory=None):
        self.camera_factory = camera_factory
        self.engine_factory = engine_factory or (lambda: ALPREngine(
            detector_model="yolo-v9-t-256-license-plate-end2end", cooldown_sec=0,
        ))
        self.jobs = Queue(maxsize=1)
        self.results = SimpleQueue()
        self.stop = Event()
        self.thread = Thread(target=self._run, name="parking-alpr", daemon=True)
        self.thread.start()

    def submit(self, attempt):
        if not self.thread.is_alive():
            return False
        try:
            self.jobs.put_nowait(attempt)
        except Full:
            return False
        return True

    def close(self):
        self.stop.set()
        self.thread.join(timeout=2)
        if self.thread.is_alive():
            LOG.warning("Camera is still finishing a capture or inference during shutdown")

    def _run(self):
        camera = None
        try:
            engine = self.engine_factory()
            camera = self.camera_factory()
            next_inference = 0.0
            while not self.stop.is_set():
                try:
                    attempt = self.jobs.get(timeout=0.1)
                except Empty:
                    continue
                engine.reset_attempt()
                while not self.stop.is_set() and attempt.is_current():
                    now = time.monotonic()
                    if now < next_inference:
                        attempt.cancelled.wait(min(next_inference - now, attempt.deadline - now, 0.05))
                        continue
                    frame = camera.capture_array()
                    if self.stop.is_set() or not attempt.is_current():
                        break
                    next_inference = time.monotonic() + 0.2
                    _, plate, _ = engine.process_frame(frame)
                    if plate:
                        if not self.stop.is_set() and attempt.is_current():
                            self.results.put((attempt, plate))
                        break
        except Exception as error:
            LOG.warning("ALPR stopped. Automatic plate submission is disabled: %s", error)
        finally:
            if camera is not None:
                camera.close()
