"""Optional background adapter for SeeMore's external JetsonGaugeDetection reader."""

import math
import os
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from threading import Condition, Thread


def _status(state, message, frame_id=None, unit=None, value=None, issues=()):
    return {
        "state": state,
        "message": message,
        "frame_id": frame_id,
        "unit": unit,
        "value": value,
        "confidence": None,  # The upstream reader does not return a confidence score.
        "issues": list(issues),
    }


def _crop_jpeg(data, region):
    if region is None or region == (0, 0, 1, 1):
        return data
    x, y, width, height = region
    if not all(math.isfinite(v) for v in region) or width <= 0 or height <= 0:
        raise ValueError("Select a rectangle around the gauge.")

    # Only the optional inference worker needs these packages.
    import cv2
    import numpy as np

    frame = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_GRAYSCALE)
    if frame is None:
        raise ValueError("Could not decode the telephoto image.")
    rows, columns = frame.shape
    left = max(0, math.floor(x * columns))
    top = max(0, math.floor(y * rows))
    right = min(columns, math.ceil((x + width) * columns))
    bottom = min(rows, math.ceil((y + height) * rows))
    if right <= left or bottom <= top:
        raise ValueError("The gauge selection falls outside the image.")
    ok, jpeg = cv2.imencode(".jpg", frame[top:bottom, left:right], [cv2.IMWRITE_JPEG_QUALITY, 95])
    if not ok:
        raise ValueError("Could not encode the selected gauge area.")
    return jpeg.tobytes()


class GaugeVision:
    """Read one selected gauge crop at a time, keeping only the latest request."""

    def __init__(self, reader_path=None, weights_path=None):
        reader_path = (reader_path or os.getenv("SEEMORE_VISION_READER")
                       or Path(__file__).resolve().parents[1] / "JetsonGaugeDetection")
        weights_path = weights_path or os.getenv("SEEMORE_VISION_WEIGHTS")
        self._reader_path = Path(reader_path).expanduser() if reader_path else None
        self._weights_path = Path(weights_path).expanduser() if weights_path else None
        self._condition = Condition()
        self._generation = 0
        self._pending = None
        self._closed = False
        self._thread = None
        self._reader = None
        if not self._reader_path or not self._weights_path:
            self._initial = _status("unavailable", "Gauge reader and trained weights are required.")
        elif not self._reader_path.is_file() or not self._weights_path.is_file():
            self._initial = _status("unavailable", "Check the configured reader and weights file paths.")
        else:
            self._initial = _status("idle", "Ready to read a registered gauge.")
        self._result = self._initial

    def snapshot(self):
        with self._condition:
            return {**self._result, "issues": self._result["issues"].copy()}

    def clear(self):
        """Forget a previous selection, including its queued or running inference."""
        with self._condition:
            self._generation += 1
            self._pending = None
            self._result = self._initial

    def submit(self, frame_id, jpeg_bytes, minimum, maximum, unit, region=None):
        """Read a telephoto frame with an optional normalized (x, y, width, height) region."""
        with self._condition:
            if self._closed or self._initial["state"] == "unavailable":
                return
            self._generation += 1
            self._pending = None
            try:
                low, high = float(minimum), float(maximum)
                valid_scale = math.isfinite(low) and math.isfinite(high) and low < high
            except (TypeError, ValueError, OverflowError):
                valid_scale = False
            if not valid_scale or not isinstance(unit, str) or not unit.strip():
                self._result = _status("fault", "Register the scale range and units first.", frame_id)
                return
            if not isinstance(jpeg_bytes, bytes) or not jpeg_bytes:
                self._result = _status("fault", "A telephoto image is required.", frame_id, unit)
                return
            unit = unit.strip()
            if isinstance(region, list):
                region = tuple(region)
            self._pending = (self._generation, frame_id, jpeg_bytes, (low, high), unit, region)
            self._result = _status("processing", "Reading the gauge.", frame_id, unit)
            if self._thread is None:
                self._thread = Thread(target=self._work, name="gauge-vision", daemon=True)
                self._thread.start()
            self._condition.notify()

    def close(self):
        """Stop accepting work and discard any late result without blocking camera shutdown."""
        with self._condition:
            self._closed = True
            self.clear()
            self._condition.notify()

    def _work(self):
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._closed or self._pending is not None)
                if self._closed:
                    return
                generation, frame_id, data, scale, unit, region = self._pending
                self._pending = None
            try:
                if self._reader is None:
                    # The team's source file has no .py suffix.
                    loader = SourceFileLoader("seemore_external_reader", str(self._reader_path))
                    module = module_from_spec(spec_from_loader(loader.name, loader))
                    loader.exec_module(module)
                    self._reader = module.read_gauge_bytes
                image, readings = self._reader(
                    _crop_jpeg(data, region), vrange=scale, unit=unit, weights=str(self._weights_path)
                )
                result = self._interpret(frame_id, unit, scale, image, readings)
            except (Exception, SystemExit) as error:
                result = _status("fault", "Gauge reader error: {}".format(error), frame_id, unit)
            with self._condition:
                if generation == self._generation and not self._closed:
                    self._result = result

    @staticmethod
    def _interpret(frame_id, unit, scale, image, readings):
        if image is None:
            return _status("fault", "The reader could not decode the image.", frame_id, unit)
        if not readings:
            return _status("fault", "No readable gauge was found.", frame_id, unit)
        if len(readings) != 1:
            return _status("review", "More than one gauge was detected. Select a tighter crop.", frame_id, unit)
        reading = readings[0]
        issues = reading["issues"]
        if issues:
            return _status("review", "Check the gauge image.", frame_id, unit, issues=issues)
        value = float(reading["value"])
        if not math.isfinite(value) or not scale[0] <= value <= scale[1]:
            return _status("review", "The reading is outside the registered scale.", frame_id, unit)
        return _status("reading", "Gauge reading available.", frame_id, unit, value=value)
