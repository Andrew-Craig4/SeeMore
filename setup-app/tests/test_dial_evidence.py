"""Gauge-box regressions on public synthetic fixtures, with the bundled model."""

from importlib.util import find_spec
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
class DialEvidence(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cache = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cache.cleanup)
        settings = patch.dict(os.environ, {"YOLO_CONFIG_DIR": cache.name})
        settings.start()
        cls.addClassCleanup(settings.stop)
        cls.vision = GaugeVision()
        cls.vision._load()
        cls.cv = cls.vision._reader.cv2
        cls.np = cls.vision._reader.np
        examples = APP.parent / "training/compression/examples"
        cls.wide = cls.cv.imread(str(examples / "expected-wide.jpg"))
        cls.tele = cls.cv.imread(str(examples / "expected-tele.jpg"))

    def test_full_dial_and_false_dial_with_needle_erased(self):
        for frame in (self.wide, self.tele):
            with self.subTest(size=frame.shape):
                self.assertEqual(len(self.vision._detections(frame)), 1)
                disk = frame.copy()
                h, w = disk.shape[:2]
                # This empty center still produced a >0.91 gauge box and confident
                # pose points on the telephoto checkpoint before pixel verification.
                self.cv.circle(disk, (w // 2, h // 2), round(h * .35), (170, 170, 170), -1)
                self.assertEqual(self.vision._detections(disk), [])

    def test_two_small_dials_near_opposite_edges(self):
        scene = self.np.full_like(self.wide, 95)
        small = self.cv.resize(self.wide, None, fx=0.4, fy=0.4, interpolation=self.cv.INTER_AREA)
        h, w = small.shape[:2]
        scene[:h, :w] = small
        scene[-h:, -w:] = small
        detections = self.vision._detections(scene)
        self.assertEqual(len(detections), 2)
        centers = [x + width / 2 for x, _, width, _ in (d["region"] for d in detections)]
        self.assertLess(centers[0], .35)
        self.assertGreater(centers[1], .65)

    def test_bright_pointer_glare_and_oblique_view(self):
        h, w = self.tele.shape[:2]
        glare = self.tele.copy()
        self.cv.circle(glare, (int(w * .62), int(h * .23)), int(h * .09), (254, 254, 254), -1)
        corners = self.np.float32([[0, 0], [w-1, 0], [0, h-1], [w-1, h-1]])
        tilted = self.np.float32([[w*.28, 0], [w-1, w*.08], [0, h-1], [w*.72, h*.88]])
        oblique = self.cv.warpPerspective(self.tele, self.cv.getPerspectiveTransform(corners, tilted),
                                          (w, h), borderValue=(96, 96, 96))
        for name, frame in (("bright", 255 - self.tele), ("glare", glare), ("oblique", oblique),
                            ("rotated", self.cv.rotate(self.tele, self.cv.ROTATE_180))):
            with self.subTest(name=name):
                self.assertEqual(len(self.vision._detections(frame)), 1)


if __name__ == "__main__":
    unittest.main()
