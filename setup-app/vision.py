"""Detect gauges on a received preview and read the selected dial in the background."""

import copy
import math
import os
from importlib.machinery import SourceFileLoader
from importlib.util import find_spec, module_from_spec, spec_from_loader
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
        "detection_frame_id": None,
        "detections": [],
        "compression": None,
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


def match_detection(region, detections):
    """Index of the single clear spatial match to a box from a settled prior frame."""
    if region is None:
        return None
    x, y, w, h = region
    if not all(math.isfinite(v) for v in region) or w <= 0 or h <= 0:
        return None
    matches = []
    for index, item in enumerate(detections):
        left, top, width, height = item["region"]
        iw = max(0, min(x + w, left + width) - max(x, left))
        ih = max(0, min(y + h, top + height) - max(y, top))
        intersection = iw * ih
        union = w * h + width * height - intersection
        if union > 0:
            matches.append((intersection / union, index))
    matches.sort(reverse=True)
    if not matches or matches[0][0] < 0.50:
        return None
    if len(matches) > 1 and matches[0][0] - matches[1][0] <= 0.10:
        return None
    return matches[0][1]


def _load_source(name, path):
    # The two Python files in the team's repository have no .py suffix.
    loader = SourceFileLoader(name, str(path))
    module = module_from_spec(spec_from_loader(name, loader))
    loader.exec_module(module)
    return module


class GaugeVision:
    """One worker and one replaceable pending frame per console, with one shared model."""

    def __init__(self, reader_path=None, weights_path=None):
        bundled = Path(__file__).resolve().parents[1] / "MLGaugeReader"
        reader = Path(reader_path or os.getenv("SEEMORE_VISION_READER") or bundled / "GaugeReader").expanduser()
        self._reader_path = reader / "GaugeReader" if reader.is_dir() else reader
        self._weights_path = Path(weights_path or os.getenv("SEEMORE_VISION_WEIGHTS") or bundled / "best.pt").expanduser()
        self._condition = Condition()
        self._generation = 0
        self._pending = self._active_generation = None
        self._thread = self._model = self._reader = None
        self._closed = False

        missing = [p.name for p in (self._reader_path, self._weights_path) if not p.is_file()]
        if missing:
            self._initial = _status("unavailable", "Missing gauge model files: {}.".format(", ".join(missing)))
        else:
            packages = [p for p in ("cv2", "numpy", "ultralytics") if find_spec(p) is None]
            if packages:
                self._initial = _status("unavailable", "Gauge detection needs {} in this Python environment.".format(
                    ", ".join(packages)))
            else:
                self._initial = _status("idle", "Waiting for a camera preview.")
        self._result = self._initial

    def snapshot(self):
        """IDs, detections and reading always describe the most recently completed job."""
        with self._condition:
            result = copy.deepcopy(self._result)
            result["processing"] = self._pending is not None or self._active_generation == self._generation
            if result["processing"] and result["state"] == "idle":
                result.update(state="processing", message="Looking for gauges.")
            return result

    def clear(self):
        """Invalidate any work for a previous lens, motion revision, selection or scale."""
        with self._condition:
            self._generation += 1
            self._pending = None
            self._result = self._initial

    def submit(self, frame_id, jpeg_bytes, minimum=None, maximum=None, unit=None, region=None):
        """Detect all gauges. To also read a dial, supply its normalized box and scale."""
        with self._condition:
            if self._closed or self._initial["state"] == "unavailable":
                return
            if region is not None:
                region = tuple(region)
            self._pending = (self._generation, frame_id, jpeg_bytes, minimum, maximum, unit, region)
            if self._thread is None:
                self._thread = Thread(target=self._work, name="gauge-vision", daemon=True)
                self._thread.start()
            self._condition.notify()

    def close(self):
        with self._condition:
            self._closed = True
            self.clear()
            self._condition.notify_all()

    def _load(self):
        self._reader = _load_source("seemore_gauge_reader", self._reader_path)
        self._model = self._reader.YOLO(str(self._weights_path), task="pose")

    def _work(self):
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._closed or self._pending is not None)
                if self._closed:
                    return
                generation, frame_id, data, low, high, unit, region = self._pending
                self._pending = None
                self._active_generation = generation
            if self._model is None:
                try:
                    self._load()
                except (Exception, SystemExit) as error:
                    with self._condition:
                        self._initial = _status("unavailable", "Could not load gauge model: {}".format(error))
                        self._result = self._initial
                        self._active_generation = self._pending = None
                    return
            try:
                result = self._evaluate(frame_id, data, low, high, unit, region)
            except (Exception, SystemExit) as error:
                result = _status("fault", "Gauge detection error: {}".format(error), frame_id)
            with self._condition:
                if generation == self._generation and not self._closed:
                    self._result = result
                self._active_generation = None

    def _detections(self, frame):
        height, width = frame.shape[:2]
        # One full-frame pass. A 320-pixel inference input preserves the landmarks
        # of smaller dials in the 240-pixel wide preview.
        prediction = self._model(frame, conf=0.50, imgsz=320, verbose=False)[0]
        if (prediction.boxes is None or not len(prediction.boxes)
                or prediction.keypoints is None or prediction.keypoints.conf is None):
            return []
        boxes = prediction.boxes.xyxy.cpu().numpy()
        scores = prediction.boxes.conf.cpu().numpy()
        points = prediction.keypoints.xy.cpu().numpy()
        confidence = prediction.keypoints.conf.cpu().numpy()
        if (points.shape != (len(boxes), 4, 2) or confidence.shape != (len(boxes), 4)):
            return []
        gray = self._reader._gray(frame)
        candidates = []
        measurements = []
        for i, box in enumerate(boxes):
            if not math.isfinite(scores[i]) or not (confidence[i] >= self._reader.KPT_CONF).all():
                continue
            measurement = self._measure_dial(gray, box, points[i])
            if measurement is not None:
                candidates.append(i)
                measurements.append(measurement)
        if not candidates:
            return []
        # A rejected box must not suppress a valid overlapping dial during deduplication.
        boxes, scores = boxes[candidates], scores[candidates]
        detections = []
        for i in self._reader.dedupe(boxes, scores):
            left, top, right, bottom = (float(v) for v in boxes[i])
            score = float(scores[i])
            left, top = max(0.0, left / width), max(0.0, top / height)
            right, bottom = min(1.0, right / width), min(1.0, bottom / height)
            if right > left and bottom > top:
                detections.append({"region": [left, top, right - left, bottom - top],
                                   "score": score, **measurements[i]})
        def center(item):
            x, y, w, h = item["region"]
            return x + w / 2, y + h / 2
        detections.sort(key=center)
        return detections

    def _measure_dial(self, gray, box, points):
        """Return the pointer position on the visible scale using the received pixels."""
        np = self._reader.np
        if not np.isfinite(box).all() or not np.isfinite(points).all():
            return None
        left, top, right, bottom = box
        if right <= left or bottom <= top:
            return None
        if not ((points[:, 0] >= left) & (points[:, 0] <= right)
                & (points[:, 1] >= top) & (points[:, 1] <= bottom)).all():
            return None
        center, tip, minimum, maximum = points
        radius = (math.dist(center, minimum) + math.dist(center, maximum)) / 2
        if self._reader.sanity_issues(center, tip, minimum, maximum, radius):
            return None
        if not self._has_rim(gray, center, (right - left) / 2, (bottom - top) / 2):
            return None

        return self._read_shaft(gray, center, tip, minimum, maximum, radius)

    def _read_shaft(self, gray, center, tip, minimum, maximum, radius):
        """Find a thin, continuous shaft near the predicted hub, in either contrast polarity."""
        np, cv2 = self._reader.np, self._reader.cv2
        model_angle = self._reader._angle_deg(center, tip)
        # Search the tip-facing half of the dial. An offset translates the entire
        # candidate line perpendicular to itself to accommodate a misplaced pivot.
        angles = model_angle + np.arange(-90, 90.1, 1.5, dtype=np.float32)
        radians = np.deg2rad(angles)[:, None, None]
        cos, sin = np.cos(radians), np.sin(radians)
        span = 0.24 * radius
        offsets = np.linspace(-span, span, 2 * math.ceil(span) + 1, dtype=np.float32)
        radii = np.linspace(0.23 * radius, 0.81 * radius, 32, dtype=np.float32)
        x = center[0] + cos * radii + sin * offsets[None, :, None]
        y = center[1] - sin * radii + cos * offsets[None, :, None]
        width = max(2.0, 0.075 * radius)

        def sample(xs, ys):
            values = cv2.remap(gray, xs.reshape(-1, len(radii)), ys.reshape(-1, len(radii)),
                               cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
            return values.reshape(xs.shape).astype(np.float32)

        middle = sample(x, y)
        flank_a = sample(x + sin * width, y + cos * width) - middle
        flank_b = sample(x - sin * width, y - cos * width) - middle
        # One polarity must contrast with BOTH sides along at least two thirds
        # of the shaft. A broad bright patch, single edge, or short printed tick
        # can win a darkest/brightest-ray scan without meeting this condition.
        def supported_contrast(a, b):
            both = np.minimum(a, b)
            k = len(radii) // 3
            both.partition(k, axis=2)
            return both[:, :, k]

        dark = supported_contrast(flank_a, flank_b)
        light = supported_contrast(-flank_a, -flank_b)
        scores = np.maximum(dark, light)
        best, shift = np.unravel_index(scores.argmax(), scores.shape)
        strength = scores[best, shift]
        if strength < 18:
            return None

        angle = float(angles[best])
        rivals = np.abs(angles - angle) > 15
        polarity = 1 if dark[best, shift] >= light[best, shift] else -1
        both_flanks = np.minimum(polarity * flank_a[best, shift], polarity * flank_b[best, shift])
        # A tip prediction can drift on low-detail images. Allow a larger
        # correction only for a well-supported shaft in the same 90° sector.
        angle_limit = 45 if np.mean(both_flanks >= 18) >= 0.85 else 30
        if abs(angle - model_angle) > angle_limit or np.any(scores[rivals] >= 0.8 * strength):
            return {"fraction": None}

        # Locate the shaft's center between its two edges at successive radii,
        # then fit its direction and project the hub onto that same centerline.
        forward = np.array([cos[best, 0, 0], -sin[best, 0, 0]], dtype=np.float32)
        normal = np.array([sin[best, 0, 0], cos[best, 0, 0]], dtype=np.float32)
        pivot = center + offsets[shift] * normal
        cross = np.linspace(-1.3 * width, 1.3 * width, 19, dtype=np.float32)[:, None]
        points = pivot + radii[:, None] * forward + cross[:, :, None] * normal
        profile = sample(points[:, :, 0], points[:, :, 1])
        baseline = profile[0] + (profile[-1] - profile[0]) * np.linspace(0, 1, len(cross))[:, None]
        weights = np.maximum(0, (baseline - profile) * polarity)
        usable = weights.max(axis=0) >= max(9, strength * 0.35)
        if np.count_nonzero(usable) < len(radii) // 2:
            return {"fraction": None}
        transverse = (weights * cross).sum(axis=0) / np.maximum(1, weights.sum(axis=0))
        slope, intercept = np.polyfit(radii[usable], transverse[usable], 1)
        refined = angle - math.degrees(math.atan(slope))
        pivot = pivot + intercept * normal
        if (abs(refined - model_angle) > angle_limit or abs(refined - angle) > 12
                or self._reader.sanity_issues(pivot, tip, minimum, maximum, radius)):
            return {"fraction": None}
        return {"fraction": self._reader.needle_fraction(pivot, refined, minimum, maximum)}

    def _has_rim(self, gray, center, rx, ry):
        """Look for a shared radial intensity edge around most of an elliptical dial."""
        np, cv2 = self._reader.np, self._reader.cv2
        angles = np.arange(96, dtype=np.float32)[:, None] * (2 * math.pi / 96)
        radii = np.linspace(0.55, 1.12, 40, dtype=np.float32)
        x = center[0] + rx * np.cos(angles) * radii
        y = center[1] + ry * np.sin(angles) * radii
        samples = cv2.remap(gray, x.astype(np.float32), y.astype(np.float32), cv2.INTER_LINEAR,
                            borderMode=cv2.BORDER_REPLICATE).astype(np.int16)
        changes = samples[:, 4:] - samples[:, :-4]
        sectors = np.median(changes.reshape(16, 6, -1), axis=1).astype(np.float32)
        # Allow nearby radii in each sector for perspective and imperfect centering.
        # Ten of sixteen sectors leave room for glare, printed labels and an obscured arc.
        for sign in (1, -1):
            edges = cv2.dilate(sign * sectors, np.ones((1, 5), np.uint8))
            if np.any(np.count_nonzero(edges >= 12, axis=0) >= 10):
                return True
        return False

    def _evaluate(self, frame_id, data, low, high, unit, region):
        cv2, np = self._reader.cv2, self._reader.np
        frame = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
        if frame is None:
            raise ValueError("Could not decode this preview.")
        dials = self._detections(frame)
        result = _status("detected", "Choose a gauge." if dials else "No gauges detected.", frame_id)
        results_boxes = [{"region": dial["region"], "score": dial["score"]} for dial in dials]
        result.update(detection_frame_id=frame_id, detections=results_boxes)
        if low is None and high is None and unit is None:
            return result

        try:
            if not all(type(v) in (float, int) and math.isfinite(v) for v in (low, high)) or low == high:
                raise ValueError("Enter two distinct finite scale endpoints.")
            if not isinstance(unit, str) or not unit.strip():
                raise ValueError("Enter the unit printed on the gauge.")
            unit = unit.strip()
            height, width = frame.shape[:2]
            result["compression"] = dict(format="jpeg", bytes=len(data), width=width, height=height,
                                         size=max(width, height))
            index = match_detection(region, dials)
            if index is None:
                result.update(state="review", message="Could not verify the selected dial at its saved position. "
                              "Keep its rim, needle and both scale ends in view.")
                return result
            result["unit"] = unit
            fraction = dials[index]["fraction"]
            if fraction is None:
                result.update(state="review", message="The needle direction is ambiguous in this image. "
                              "Keep the full dial in view and reduce glare or use the telephoto lens.")
                return result
            # A pointer on the actual end stop can project just past the model's
            # estimated mark. In the bundled dial fixture the error reaches 2.3%
            # of the sweep there. Flag larger overruns; label a bounded endpoint.
            if not -0.025 <= fraction <= 1.025:
                result.update(state="review", message="The visible needle points outside the two detected scale ends.")
                return result
            if not 0 <= fraction <= 1:
                side = "left" if fraction < 0 else "right"
                result.update(state="reading", value=low if fraction < 0 else high,
                              message="Needle is at the {} scale endpoint within image precision.".format(side))
                return result
            # The endpoint values are in dial order and may decrease clockwise.
            value = (1.0 - fraction) * low + fraction * high
            result.update(state="reading", message="Gauge reading available.", value=value)
        except (Exception, SystemExit) as error:
            result.update(state="fault", message="Gauge reading error: {}".format(error))
        return result
