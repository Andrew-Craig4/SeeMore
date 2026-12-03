import base64
import io
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from controller import Controller
from preview_quality import PreviewExposure


def jpeg(level, detail=True):
    frame = Image.new("L", (240, 180), level)
    if detail:
        frame.paste(level + 12, (60, 45, 180, 135))
    buffer = io.BytesIO()
    frame.save(buffer, format="JPEG", quality=40)
    return buffer.getvalue()


class PreviewQuality(unittest.TestCase):
    def test_flash_is_reduced_and_reset_after_motion(self):
        meter = PreviewExposure()
        first, _ = meter.measure(jpeg(125), ("wide", 0))
        second, gain = meter.measure(jpeg(137), ("wide", 0))
        self.assertLess(abs(second * gain - first), abs(second - first) * 0.2)
        with self.assertRaisesRegex(ValueError, "black"):
            meter.measure(jpeg(1, False), ("wide", 0))
        self.assertEqual(meter.measure(jpeg(137), ("wide", 1))[1], 1)
        self.assertEqual(meter.measure(jpeg(45), ("tele", 1))[1], 1)
        self.assertGreater(meter.measure(jpeg(7), ("wide", 1))[0], 0)

    def test_failed_exposure_keeps_last_usable_pixels_and_advances_radio_sequence(self):
        radio = Controller()
        self.addCleanup(radio.close)
        def deliver(sequence, image, metadata):
            radio._wait = dict(cmd="img", cam="wide", motion=0, pose={"pan": 0, "tilt": 0},
                               metadata={"img": sequence, "bytes": len(image)} if metadata else None)
            radio._image(dict(img=sequence, ok=True, bytes=len(image),
                              jpg=base64.b64encode(image)), 1)
        with radio._lock:
            good = jpeg(120)
            deliver(1, good, True)
            first = radio.state()
            for sequence in range(2, 5):
                deliver(sequence, jpeg(1, False), False)
            state = radio.state()
            self.assertEqual(state["frame_version"], first["frame_version"])
            self.assertEqual(state["frame_time"], first["frame_time"])
            self.assertEqual(state["preview_reject_streak"], 3)
            self.assertEqual(radio.latest_frame()[1], good)
            deliver(5, jpeg(127), False)
            self.assertEqual(radio.state()["frame_version"], first["frame_version"] + 1)
            self.assertIsNone(radio.state()["preview_issue"])

    def test_status_reply_starts_the_wide_camera_rest_interval(self):
        radio = Controller()
        self.addCleanup(radio.close)
        stream = io.BytesIO()
        with radio._lock:
            radio._s.update(online=True, connected=True, busy=False, cameras={"wide": True, "tele": True})
            radio._need_status = False
            radio._wait = dict(cmd="status", id=7)
            with patch("controller.time.monotonic", return_value=100.129):
                radio._line('< {"id":7,"ok":true,"wide":true,"tele":true,"enc":true}')
            with patch("controller.time.monotonic", return_value=100.180):
                radio._tick(stream)
            self.assertEqual(stream.getvalue(), b"")
            with patch("controller.time.monotonic", return_value=101.530):
                radio._tick(stream)
            self.assertEqual(json.loads(stream.getvalue())["cmd"], "img")

    def test_selected_gauge_requests_more_detail_without_changing_the_field_of_view(self):
        radio = Controller()
        self.addCleanup(radio.close)
        with radio._lock:
            radio._s.update(online=True, connected=True, busy=False, cameras={"wide": True, "tele": True})
            radio._need_status = False
            radio._next_status = float("inf")
            for enabled, width, quality in [(False, 240, 40), (True, 320, 75), (False, 240, 40)]:
                radio.set_gauge_detail(enabled)
                radio._wait = None
                radio._next_send = 0
                stream = io.BytesIO()
                radio._tick(stream)
                command = json.loads(stream.getvalue())
                self.assertEqual((command["cam"], command["out"], command["q"]), ("wide", width, quality))
                self.assertFalse({"x", "y", "w", "h"}.intersection(command))
