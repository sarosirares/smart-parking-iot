import re
import time
from collections import Counter, deque

# Standard Romanian plate formats:
# - Bucharest: B + 2 or 3 digits + 3 letters (e.g., B123ABC)
# - Counties:  2 letters + 2 digits + 3 letters (e.g., CJ12ABC)
RO_PLATE_RE = re.compile(r"^(B\d{2,3}[A-Z]{3}|[A-Z]{2}\d{2}[A-Z]{3})$")


class ALPREngine:
    def __init__(
        self,
        detector_model: str = "yolo-v9-t-384-license-plate-end2end",
        ocr_model: str = "cct-xs-v2-global-model",
        strict_ro: bool = True,
        min_ocr_conf: float = 0.70,
        confirm_frames: int = 3,
        cooldown_sec: float = 10.0,
    ):
        from fast_alpr import ALPR

        self.alpr = ALPR(detector_model=detector_model, ocr_model=ocr_model)
        self.strict_ro = strict_ro
        self.min_ocr_conf = min_ocr_conf
        self.confirm_frames = confirm_frames
        self.cooldown_sec = cooldown_sec

        # Sliding window of recent valid reads for multi-frame consensus
        self._window = deque(maxlen=confirm_frames + 2)
        self._last_confirmed: dict[str, float] = {}

    @staticmethod
    def normalize(text: str) -> str:
        return re.sub(r"[^A-Z0-9]", "", text.upper())

    def is_valid_plate(self, text: str) -> bool:
        if not text or len(text) < 6:
            return False
        if self.strict_ro:
            return bool(RO_PLATE_RE.match(text))
        return True

    def reset_attempt(self):
        self._window.clear()

    def process_frame(self, frame):
        """
        Runs ALPR on a single RGB/BGR frame.
        Returns: (raw_results, confirmed_plate_or_None, infer_ms)
        """
        t0 = time.perf_counter()
        results = self.alpr.predict(frame)
        infer_ms = (time.perf_counter() - t0) * 1000.0

        confirmed_plate = None
        now = time.time()

        candidates = set()
        for r in results:
            if not r.ocr or not r.ocr.text:
                continue

            # fast-alpr confidence can be a float or list of per-char floats
            conf = r.ocr.confidence
            if isinstance(conf, (list, tuple)):
                conf = min(conf) if conf else 0.0
            if conf < self.min_ocr_conf:
                continue

            plate = self.normalize(r.ocr.text)
            if not self.is_valid_plate(plate):
                continue

            candidates.add(plate)

        if len(candidates) > 1:
            self.reset_attempt()
        else:
            plate = next(iter(candidates), None)
            self._window.append(plate)
            counts = Counter(self._window)
            if plate is not None and counts[plate] >= self.confirm_frames:
                last_seen = self._last_confirmed.get(plate, 0.0)
                if now - last_seen >= self.cooldown_sec:
                    self._last_confirmed[plate] = now
                    self._window.clear()
                    confirmed_plate = plate

        return results, confirmed_plate, infer_ms
