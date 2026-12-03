"""Read known needle positions with the bundled checkpoint and the app's JPEG path."""

from importlib.util import find_spec
import math
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))
from vision import GaugeVision


@unittest.skipUnless(all(find_spec(pkg) for pkg in ("cv2", "numpy", "ultralytics")), "requires the vision environment")
class GaugeReading(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cache = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cache.cleanup)
        settings = patch.dict(os.environ, {"YOLO_CONFIG_DIR": cache.name})
        settings.start()
        cls.addClassCleanup(settings.stop)
        cls.vision = GaugeVision()
        cls.vision._load()
        cls.cv, cls.np = cls.vision._reader.cv2, cls.vision._reader.np
        cls.examples = APP.parent / "training/compression/examples"

    def test_both_scales_and_single_inference_on_received_jpeg(self):
        for lens in ("wide", "tele"):
            with self.subTest(lens=lens):
                data = (self.examples / ("expected-" + lens + ".jpg")).read_bytes()
                detection = self.vision._evaluate(1, data, None, None, None, None)["detections"][0]
                with patch.object(self.vision, "_model", wraps=self.vision._model) as model:
                    up = self.vision._evaluate(2, data, 0, 30, "psi", detection["region"])
                    down = self.vision._evaluate(3, data, 30, 0, "psi", detection["region"])
                    self.assertEqual(model.call_count, 2)
                self.assertEqual((up["state"], down["state"]), ("reading", "reading"))
                self.assertAlmostEqual(up["value"], 18, delta=1)
                self.assertAlmostEqual(down["value"], 12, delta=1)
                self.assertAlmostEqual(up["value"] + down["value"], 30)
                self.assertEqual(down["compression"]["bytes"], len(data))
                self.assertEqual(down["compression"]["format"], "jpeg")

    def _frame_at(self, degrees, reverse_labels=False):
        cv, np = self.cv, self.np
        original = cv.imread(str(self.examples / "gauge.jpg"))
        if reverse_labels:
            # Exchange printed labels across the centerline without mirroring
            # the glyphs, needle, or scale marks on the source dial.
            for x0, x1, y in ((238, 403, 324), (205, 437, 240), (242, 402, 159)):
                left = original[y-11:y+12, x0-14:x0+15]
                right = original[y-11:y+12, x1-14:x1+15]
                saved = left.copy()
                left[:], right[:] = right, saved
        # Replace only the colored pointer and pivot. Preserve the dial, all ticks,
        # numerals and background. The printed ends are at 225 and 315 degrees.
        face = tuple(map(float, original[230, 290]))
        old_pointer = np.array([[302, 271], [386, 103], [393, 101], [328, 248]], np.int32)
        cv.fillPoly(original, [old_pointer], face)
        theta = math.radians(degrees)
        ray = np.array([math.cos(theta), -math.sin(theta)])
        normal = np.array([-ray[1], ray[0]])
        center = np.array([320, 240])
        shape = np.rint([center + ray * 141, center + normal * 7,
                         center - ray * 23, center - normal * 7]).astype(np.int32)
        cv.fillPoly(original, [shape], (20, 29, 115), lineType=cv.LINE_AA)
        cv.circle(original, (320, 240), 10, (48, 48, 48), -1, cv.LINE_AA)
        cv.circle(original, (320, 240), 5, (125, 125, 125), -1, cv.LINE_AA)
        frame = cv.resize(original, (288, 216), interpolation=cv.INTER_AREA)
        return cv.imencode(".jpg", frame, [cv.IMWRITE_JPEG_QUALITY, 45])[1].tobytes()

    def test_descending_scale_at_both_ends_and_across_the_sweep(self):
        for degrees, expected in ((225, 30), (157.5, 22.5), (90, 15), (22.5, 7.5), (315, 0)):
            with self.subTest(needle_degrees=degrees):
                data = self._frame_at(degrees, reverse_labels=True)
                result = self.vision._evaluate(1, data, 30, 0, "psi", (.18, .04, .65, .92))
                self.assertEqual(result["state"], "reading", result["message"])
                self.assertAlmostEqual(result["value"], expected, delta=1.1)

    def test_light_needle_near_right_end(self):
        # The previous second inference and dark-only refinement withheld a
        # reading here despite clear landmarks in the received preview.
        data = self._frame_at(330)
        dark_dial = 255 - self.cv.imdecode(self.np.frombuffer(data, self.np.uint8), self.cv.IMREAD_COLOR)
        encoded = self.cv.imencode(".jpg", dark_dial, [self.cv.IMWRITE_JPEG_QUALITY, 55])[1].tobytes()
        result = self.vision._evaluate(1, encoded, 100, 0, "psi", (.18, .04, .65, .92))
        self.assertEqual(result["state"], "reading", result["message"])
        self.assertAlmostEqual(result["value"], 5.56, delta=2.0)

    def test_needle_well_past_mark_does_not_produce_zero(self):
        data = self._frame_at(292)
        result = self.vision._evaluate(1, data, 100, 0, "psi", (.18, .04, .65, .92))
        self.assertEqual(result["state"], "review")
        self.assertIsNone(result["value"])

    def _dial_with_offset_landmarks(self, pointer_angles, inverted=False):
        """A lit dial face, one broad reflection and deliberately imperfect pose output."""
        from torch import tensor
        from ultralytics.engine.results import Results

        cv, np = self.cv, self.np
        center = (65, 65)
        def point(radius, degrees):
            angle = math.radians(degrees)
            return (round(center[0] + radius * math.cos(angle)),
                    round(center[1] - radius * math.sin(angle)))

        face = np.full((130, 130), 225, dtype=np.uint8)
        cv.circle(face, center, 52, 30, -1, cv.LINE_AA)
        cv.circle(face, center, 48, 160, -1, cv.LINE_AA)
        for degrees in range(225, -46, -15):
            start = 40 if degrees % 45 == 0 else 44
            cv.line(face, point(start, degrees), point(47, degrees), 80, 1, cv.LINE_AA)
        cv.line(face, (53, 76), (47, 90), 45, 2, cv.LINE_AA)  # printed stroke below the hub
        cv.ellipse(face, (83, 69), (11, 5), 25, 0, 360, 245, -1, cv.LINE_AA)
        for angle in pointer_angles:
            cv.line(face, center, point(36, angle), 65, 1, cv.LINE_AA)
        if pointer_angles:
            cv.line(face, center, point(12, 215), 30, 6, cv.LINE_AA)  # counterweight
        cv.circle(face, center, 4, 85, -1, cv.LINE_AA)
        if inverted:
            face = 255 - face

        # Freeze a plausible but inaccurate prediction so this test exercises the
        # pixel measurement even when the bundled checkpoint is replaced later.
        coords = [(60, 57), point(35, 35), point(40, 225), point(40, 315)]
        box = tensor([[10.0, 10.0, 120.0, 120.0, 0.99, 0.0]])
        landmarks = tensor([[[x, y, 0.99] for x, y in coords]])
        detection = Results(face, "generated-dial.jpg", {0: "dial"}, boxes=box, keypoints=landmarks)
        jpeg = cv.imencode(".jpg", face, [cv.IMWRITE_JPEG_QUALITY, 75])[1].tobytes()
        with patch.object(self.vision, "_model", return_value=[detection]):
            return self.vision._evaluate(1, jpeg, 270, 0, "units", (.077, .077, .846, .846))

    def test_offset_pivot_still_measures_visible_shaft(self):
        # A 270-degree sweep makes the scale equal to degrees above the zero
        # endpoint (-45). A 35-degree pointer therefore reads 80 units.
        for inverted in (False, True):
            with self.subTest(light_pointer=inverted):
                result = self._dial_with_offset_landmarks((35,), inverted=inverted)
                self.assertEqual(result["state"], "reading", result["message"])
                self.assertAlmostEqual(result["value"], 80, delta=9)

    def test_offset_pivot_and_reflection_alone_cannot_supply_a_reading(self):
        for inverted in (False, True):
            with self.subTest(light_pointer=inverted):
                result = self._dial_with_offset_landmarks((), inverted=inverted)
                self.assertEqual(result["state"], "review", result["message"])
                self.assertIsNone(result["value"])

    def test_two_plausible_shafts_keep_the_box_but_withhold_the_value(self):
        result = self._dial_with_offset_landmarks((35, 60))
        self.assertEqual(len(result["detections"]), 1)
        self.assertEqual(result["state"], "review")
        self.assertIsNone(result["value"])


if __name__ == "__main__":
    unittest.main()
