"""
Camera based flame monitoring for the PTI/CTI test assistant.

Works with any camera OpenCV can open: a USB camera or the built-in laptop camera
(camera index 0, 1, 2 ...). For testing, a video file path can be used instead of an index.

IMPORTANT: this is a vision heuristic (bright orange/yellow area that flickers), NOT a
certified fire detector. It supports the engineer, it does not replace the continuous
supervision that the SOP requires (section 6.5).
"""
import queue
import sys
import threading
import time
from collections import deque
from datetime import datetime

try:
    import cv2
    import numpy as np
    HAVE_CV = True
except Exception:          # opencv not installed
    cv2 = np = None
    HAVE_CV = False

# sensitivity -> (min. flame area as fraction of the picture, hits needed in the last WINDOW frames)
PRESETS = {"low": (0.004, 8), "medium": (0.002, 6), "high": (0.001, 4)}


class FlameAnalyzer:
    """Pure image analysis, no camera access (easy to test)."""
    WINDOW = 12            # frames (~1.2 s at 10 fps)
    MIN_FLICKER = 0.08     # share of flame pixels that change between two frames

    def __init__(self, sensitivity="medium"):
        self.set_sensitivity(sensitivity)
        self.reset()

    def set_sensitivity(self, sensitivity):
        self.min_area, self.need = PRESETS.get(sensitivity, PRESETS["medium"])

    def reset(self):
        self.prev = None
        self.hist = deque(maxlen=self.WINDOW)

    def process(self, frame):
        h, w = frame.shape[:2]
        small = cv2.resize(frame, (320, max(1, int(h * 320 / w))), interpolation=cv2.INTER_AREA)
        hsv = cv2.cvtColor(small, cv2.COLOR_BGR2HSV)
        # flame colours: red-orange ... yellow, saturated, very bright
        mask = cv2.inRange(hsv, (0, 90, 200), (40, 255, 255))
        mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
        area = cv2.countNonZero(mask) / mask.size

        flicker = 0.0
        if self.prev is not None and self.prev.shape == mask.shape:
            union = cv2.countNonZero(cv2.bitwise_or(mask, self.prev))
            if union:
                flicker = cv2.countNonZero(cv2.bitwise_xor(mask, self.prev)) / union
        self.prev = mask

        hit = area >= self.min_area and flicker >= self.MIN_FLICKER
        self.hist.append(hit)
        alarm = len(self.hist) == self.WINDOW and sum(self.hist) >= self.need

        overlay = small.copy()
        overlay[mask > 0] = (0, 0, 255)
        overlay = cv2.addWeighted(overlay, 0.6, small, 0.4, 0)
        cv2.putText(overlay, f"area {area * 100:.2f}%  flicker {flicker:.2f}", (6, 16),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.45, (0, 255, 255), 1, cv2.LINE_AA)
        if alarm:
            cv2.rectangle(overlay, (0, 0), (overlay.shape[1] - 1, overlay.shape[0] - 1), (0, 0, 255), 4)
        return dict(alarm=alarm, hit=hit, area=area, flicker=flicker, overlay=overlay)


class FlameDetector:
    """Runs the camera in a background thread. Poll snapshot() and pop_alarms() from the UI thread."""

    def __init__(self, camera=0, sensitivity="medium", cooldown_s=60):
        self.camera = camera
        self.analyzer = FlameAnalyzer(sensitivity)
        self.cooldown_s = cooldown_s
        self.error = None
        self._stop = threading.Event()
        self._thread = None
        self._lock = threading.Lock()
        self._png = None
        self._info = dict(area=0.0, flicker=0.0, hit=False)
        self._alarms = queue.Queue()

    # --- control ---------------------------------------------------------
    @property
    def running(self):
        return self._thread is not None and self._thread.is_alive()

    def start(self):
        if self.running:
            return
        self.error = None
        self._stop.clear()
        self.analyzer.reset()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)

    def set_sensitivity(self, sensitivity):
        self.analyzer.set_sensitivity(sensitivity)

    # --- data for the UI -------------------------------------------------
    def snapshot(self):
        with self._lock:
            return dict(png=self._png, error=self.error, running=self.running, **self._info)

    def pop_alarms(self):
        out = []
        while True:
            try:
                out.append(self._alarms.get_nowait())
            except queue.Empty:
                return out

    # --- thread ----------------------------------------------------------
    def _open(self):
        if isinstance(self.camera, int) and sys.platform == "win32":
            cap = cv2.VideoCapture(self.camera, cv2.CAP_DSHOW)   # opens much faster on Windows
        else:
            cap = cv2.VideoCapture(self.camera)
        if isinstance(self.camera, int):
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)
        return cap

    def _run(self):
        if not HAVE_CV:
            self.error = "OpenCV missing: pip install opencv-python"
            return
        cap = self._open()
        if not cap.isOpened():
            self.error = f"Camera {self.camera} could not be opened"
            return
        last_alarm = 0.0
        failures = 0
        try:
            while not self._stop.is_set():
                ok, frame = cap.read()
                if not ok:
                    failures += 1
                    if isinstance(self.camera, str):         # video file ended -> loop it
                        cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
                    if failures > 30:
                        self.error = "Camera connection lost"
                        return
                    time.sleep(0.1)
                    continue
                failures = 0
                res = self.analyzer.process(frame)
                ov = res["overlay"]
                ov = cv2.resize(ov, (280, max(1, int(ov.shape[0] * 280 / ov.shape[1]))))
                okp, png = cv2.imencode(".png", ov)
                with self._lock:
                    if okp:
                        self._png = png.tobytes()
                    self._info = dict(area=res["area"], flicker=res["flicker"], hit=res["alarm"])
                if res["alarm"] and time.time() - last_alarm >= self.cooldown_s:
                    last_alarm = time.time()
                    self._alarms.put(dict(time=datetime.now(), area=res["area"], frame=frame.copy()))
                time.sleep(0.08)
        finally:
            cap.release()


def probe_cameras(max_index=4):
    """Return the camera indices that deliver a picture."""
    found = []
    if not HAVE_CV:
        return found
    for i in range(max_index + 1):
        cap = cv2.VideoCapture(i, cv2.CAP_DSHOW) if sys.platform == "win32" else cv2.VideoCapture(i)
        try:
            if cap.isOpened() and cap.read()[0]:
                found.append(i)
        finally:
            cap.release()
    return found
