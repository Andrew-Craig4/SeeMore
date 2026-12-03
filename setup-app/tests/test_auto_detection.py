"""Exercise selection and inference races without moving a head or loading weights."""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from server import Console


LEFT = [0.10, 0.20, 0.27, 0.35]
RIGHT = [0.65, 0.18, 0.25, 0.33]


class Camera:
    def __init__(self):
        self.data = dict(online=True, busy=False, camera="wide", queued=None, motion_direction=None,
                         phase="idle", last_motion=1, pan=0, tilt=0)
        self.deliver(1)

    def deliver(self, version):
        self.data.update(frame_version=version, frame_camera=self.data["camera"],
                         frame_motion=self.data["last_motion"], frame_pose={"pan": 0, "tilt": 0},
                         frame_time=version + 0.25)

    def state(self):
        return dict(self.data)

    def latest_frame(self, version):
        latest = self.data["frame_version"]
        return latest, bytes([latest]) if version == latest else None

    def set_camera(self, camera):
        self.data.update(camera=camera, frame_camera=None)

    def set_gauge_detail(self, enabled):
        self.detail = enabled

    def connect(self, port): pass
    def set_viewing(self, value): pass
    def close(self): pass


class Vision:
    def __init__(self):
        self.clear()

    def clear(self):
        self.result = dict(state="idle", message="", frame_id=None, detection_frame_id=None, detections=[])
        self.job = None

    def snapshot(self):
        return self.result.copy()

    def submit(self, version, jpeg, **selection):
        self.job = version, selection

    def finish(self, *regions, reading=None):
        version, selection = self.job
        self.result = dict(state="detected" if reading is None else "reading", frame_id=version,
                           detection_frame_id=version, message="", value=reading, unit=selection.get("unit"),
                           detections=[dict(region=r, score=0.9) for r in regions])

    def close(self): pass


class DetectionFlow(unittest.TestCase):
    def setUp(self):
        self.camera, self.vision = Camera(), Vision()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db_path = Path(self.temp.name) / "gauges.sqlite3"
        with patch("server.Controller", return_value=self.camera):
            self.app = Console("fake", self.vision, self.db_path)
        # All state transitions in this test run under explicit calls to state().
        self.app.closed.set()
        self.app.worker.join()
        self.addCleanup(self.app.close)

    def click(self, version, box):
        return self.app.act("target", dict(camera="wide", motion=1, frame_version=version,
                                          frame_time=version + 0.25, detection_id=box))

    def test_slow_inference_late_click_and_disappearing_selection(self):
        self.app.state()
        self.camera.deliver(2)
        self.vision.finish(LEFT, RIGHT)
        state = self.app.state()
        self.assertEqual(state["detection_frame"]["version"], 1)
        self.assertEqual(self.app.frame(1), bytes([1]))
        self.assertEqual(self.app.frame(1, 1.25), bytes([1]))
        self.assertIsNone(self.app.frame(1, 3.25))
        self.assertIsNone(self.app.frame(2, 1.25))
        self.assertEqual(self.vision.job[0], 2)
        with self.assertRaises(RuntimeError):
            self.app.act("target", dict(camera="wide", motion=1, frame_version=1, frame_time=0, detection_id=0))

        self.vision.finish(RIGHT, LEFT)
        self.app.state()
        target = self.click(1, 0)["target"]
        self.assertEqual(target["box_id"], 1)
        self.assertEqual(target["region"], LEFT)
        self.app.act("gauge", dict(minimum=0, maximum=30, unit="psi", target_id=target["id"], motion=1))
        self.vision.finish(RIGHT, LEFT, reading=18)
        self.assertEqual(self.app.state()["reading"]["value"], 18)

        self.camera.deliver(3)
        self.app.state()
        self.vision.finish(RIGHT)
        state = self.app.state()
        self.assertIsNone(state["reading"])
        self.assertEqual(state["target"]["id"], target["id"])
        self.assertIsNone(state["target"]["box_id"])
        self.assertEqual(state["gauge"]["unit"], "psi")
        self.assertTrue(self.camera.detail)
        with self.assertRaises(RuntimeError):
            self.click(1, 0)
        self.camera.deliver(4)
        self.app.state()
        self.vision.finish(LEFT, RIGHT, reading=17)
        state = self.app.state()
        self.assertEqual(state["reading"]["value"], 17)
        self.assertEqual(state["target"]["id"], target["id"])
        self.assertEqual(state["target"]["box_id"], 0)

    def test_lens_change_invalidates_boxes_and_scale(self):
        self.app.state()
        self.vision.finish(LEFT)
        self.app.state()
        target = self.click(1, 0)["target"]
        state = self.app.act("lens", {"lens": "tele"})
        self.assertFalse(self.camera.detail)
        self.assertIsNone(state["detection_frame"])
        with self.assertRaises(RuntimeError):
            self.click(1, 0)
        self.camera.deliver(2)
        self.app.state()
        self.vision.finish(LEFT)
        self.assertEqual(self.app.state()["detection_frame"]["camera"], "tele")
        with self.assertRaises(RuntimeError):
            self.app.act("gauge", dict(target_id=target["id"], motion=1, minimum=0, maximum=30, unit="psi"))

    def test_unusable_capture_cannot_supply_a_reading_or_box(self):
        self.app.state()
        self.vision.finish(LEFT)
        self.app.state()
        target = self.click(1, 0)["target"]
        self.app.act("gauge", dict(minimum=0, maximum=30, unit="psi", target_id=target["id"], motion=1))
        self.vision.finish(LEFT, reading=18)
        self.assertIsNotNone(self.app.state()["reading"])
        self.camera.data["preview_issue"] = "Camera returned a black frame."
        state = self.app.state()
        self.assertIsNone(state["detection_frame"])
        self.assertIsNone(state["reading"])
        with self.assertRaises(RuntimeError):
            self.click(1, 0)
        self.camera.deliver(2)
        self.camera.data["preview_issue"] = None
        self.app.state()
        self.vision.finish(LEFT, reading=19)
        self.assertEqual(self.app.state()["reading"]["frame_id"], 2)

    def test_saved_descending_scale_survives_miss_and_restart(self):
        self.app.state()
        self.vision.finish(LEFT)
        self.app.state()
        target = self.click(1, 0)["target"]
        self.camera.deliver(2)
        self.app.state()
        self.vision.finish()   # finish re-analysis of the original selected frame
        self.app.state()
        self.vision.finish()   # empty result for the newer frame
        self.assertIsNone(self.app.state()["target"]["box_id"])
        state = self.app.act("gauge", dict(target_id=target["id"], motion=1, minimum=100, maximum=0,
                                           unit="psi", name="Inlet"))
        pid = state["active_gauge_id"]
        self.assertEqual(state["saved_gauges"][0]["id"], pid)
        self.assertEqual(self.vision.job[1]["minimum"], 100)
        self.assertEqual(self.vision.job[1]["maximum"], 0)
        self.assertIsNone(state["reading"])
        self.vision.finish(LEFT, LEFT, reading=2)   # ambiguous overlap cannot produce a value
        self.assertIsNone(self.app.state()["reading"])

        # A fresh console never assumes where a gauge is after a restart.
        fresh_camera, fresh_vision = Camera(), Vision()
        with patch("server.Controller", return_value=fresh_camera):
            fresh = Console("fake", fresh_vision, self.db_path)
        fresh.closed.set()
        fresh.worker.join()
        self.addCleanup(fresh.close)
        fresh_state = fresh.state()
        self.assertIsNone(fresh_state["target"])
        self.assertIsNone(fresh_state["active_gauge_id"])
        self.assertEqual(fresh_state["saved_gauges"], state["saved_gauges"])
        fresh.act("profile", dict(action="use", id=pid, target_id=None))
        fresh_vision.finish(RIGHT)
        fresh.state()
        picked = fresh.act("target", dict(camera="wide", motion=1, frame_version=1, frame_time=1.25, detection_id=0))
        self.assertEqual(picked["gauge"], dict(minimum=100, maximum=0, unit="psi"))
        self.assertEqual(picked["target"]["region"], RIGHT)
        self.assertTrue(fresh_camera.detail)
        fresh_vision.finish(RIGHT, reading=42)
        self.assertEqual(fresh.state()["reading"]["value"], 42)
        fresh.act("profile", dict(action="delete", id=pid))
        self.assertEqual(self.app.state()["saved_gauges"], [])

    def test_stale_recall_invalid_endpoints_and_edit(self):
        self.app.state()
        self.vision.finish(LEFT, RIGHT)
        self.app.state()
        target = self.click(1, 0)["target"]
        fields = dict(target_id=target["id"], motion=1, minimum=100, maximum=0, unit="psi", name="Left")
        first = self.app.act("gauge", fields)
        pid = first["active_gauge_id"]
        with self.assertRaises(RuntimeError):
            self.app.act("gauge", dict(fields, profile_id=None, name="Stale dialog"))
        for bad in (float("nan"), float("inf"), 0):
            with self.assertRaises(ValueError):
                self.app.act("gauge", dict(fields, minimum=bad))
        updated = self.app.act("gauge", dict(fields, profile_id=pid, name="Right", minimum=-10))
        self.assertEqual([p["name"] for p in updated["saved_gauges"]], ["Right"])
        selected = self.click(1, 1)["target"]
        with self.assertRaises(RuntimeError):
            self.app.act("profile", dict(action="use", id=pid, target_id=target["id"], motion=1))
        restored = self.app.act("profile", dict(action="use", id=pid, target_id=selected["id"], motion=1))
        self.assertEqual(restored["gauge"], dict(minimum=-10, maximum=0, unit="psi"))
        self.assertEqual(restored["target"]["id"], selected["id"])
        self.assertEqual(self.click(1, 1)["active_gauge_id"], pid)


if __name__ == "__main__":
    unittest.main()
