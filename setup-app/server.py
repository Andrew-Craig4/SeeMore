"""Serve SeeMore's local camera console and bridge it to the USB base station."""

import argparse
import json
import mimetypes
import secrets
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from socketserver import ThreadingMixIn
from urllib.parse import parse_qs, unquote, urlsplit

from controller import Controller
from gauge_store import GaugeStore
from vision import GaugeVision, match_detection


STATIC = Path(__file__).resolve().parent / "static"


class Console:
    def __init__(self, port, vision, profile_path=None):
        self.radio = Controller()
        self.radio.set_viewing(False)
        self.vision = vision
        self.store = GaugeStore(profile_path)
        self.active_gauge_id = None
        self.lock = threading.Lock()
        self.pose = self.target = self.gauge = self.reading = self.compression = None
        # A scale dialog may outlive a server restart in another browser tab.
        self.next_target_id = secrets.randbits(40)
        # Retain each analyzed JPEG with its boxes so browser clicks refer to the
        # exact pixels displayed, even when LoRa delivers frames faster than inference.
        self.analyzed = deque(maxlen=3)
        self.inflight = self.submitted = None
        self.last_view = None
        self.closed = threading.Event()
        self.radio.connect(port)
        self.worker = threading.Thread(target=self._maintain, daemon=True)
        self.worker.start()

    def _reset_work(self):
        self.vision.clear()
        self.inflight = self.submitted = self.reading = self.compression = None

    def _forget_view(self):
        self._reset_work()
        self.pose = self.target = self.gauge = self.active_gauge_id = None
        self.radio.set_gauge_detail(False)
        self.analyzed.clear()

    @staticmethod
    def _settled(s):
        return (s["online"] and s["busy"] is False and not s["queued"] and not s["motion_direction"]
                and s["phase"] not in ("moving", "stopping"))

    @classmethod
    def _current_frame(cls, s):
        pose = s["frame_pose"] or {}
        return (not s.get("preview_issue") and cls._settled(s) and s["frame_camera"] == s["camera"]
                and s["frame_motion"] is not None and s["frame_motion"] == s["last_motion"]
                and all(pose.get(k) in (None, s[k]) or s[k] is None for k in ("pan", "tilt")))

    def _accept_result(self, result):
        frame, jpeg = self.inflight
        self.inflight = self.reading = self.compression = None
        if result["detection_frame_id"] != frame["version"]:
            self.analyzed.clear()
            if self.target:
                self.target = dict(self.target, box_id=None)
            return
        boxes = [dict(detection, id=index) for index, detection in enumerate(result["detections"])]
        frame = dict(frame, boxes=boxes)
        if self.analyzed and self.analyzed[-1][0]["version"] == frame["version"]:
            self.analyzed.pop()
        self.analyzed.append((frame, jpeg))
        if self.target is None:
            return
        index = match_detection(self.target["region"], boxes)
        if index is None:
            # Preserve the last known region on this stationary view. Only a
            # unique spatial match can acquire a new reading for this target.
            self.target = dict(self.target, box_id=None)
            return
        self.target = dict(self.target, box_id=index, region=boxes[index]["region"])
        if self.gauge is not None:
            self.compression = result.get("compression")
            if result["state"] == "reading":
                self.reading = {key: result[key] for key in ("frame_id", "value", "unit")}

    def _update_vision(self, s):
        if not self._settled(s):
            if self.pose is not None:
                self._forget_view()
            return self.vision.snapshot()
        # A frame can confirm that a motion finished before angles are reported.
        pose = (s["camera"], s["last_motion"], s["pan"], s["tilt"])
        if self.pose and any(old != new for old, new in zip(self.pose, pose)
                             if old is not None and new is not None):
            self._forget_view()
        self.pose = tuple(new if new is not None else old
                          for old, new in zip(self.pose or pose, pose))
        if s.get("preview_issue"):
            if self.inflight or self.analyzed:
                self._reset_work()
                self.analyzed.clear()
                if self.target:
                    self.target = dict(self.target, box_id=None)
            return self.vision.snapshot()
        result = self.vision.snapshot()
        if self.inflight and (result["frame_id"] == self.inflight[0]["version"]
                              or result["state"] == "unavailable"):
            self._accept_result(result)
        version = s["frame_version"]
        if (self.inflight is None and self.submitted != version and self.last_view is not None
                and result["state"] != "unavailable" and self._current_frame(s)):
            _, jpeg = self.radio.latest_frame(version)
            if jpeg:
                self.submitted = version
                frame = dict(version=version, camera=s["camera"], motion=s["last_motion"],
                             time=s["frame_time"], pose=s["frame_pose"], gain=s.get("frame_gain", 1.0))
                self.inflight = (frame, jpeg)
                self.vision.submit(version, jpeg, region=self.target["region"] if self.target else None,
                                   **(self.gauge or {}))
                result = self.vision.snapshot()
        return result

    def _maintain(self):
        while not self.closed.wait(0.25):
            with self.lock:
                if self.last_view is not None and time.monotonic() - self.last_view > 8:
                    self.last_view = None
                    self.radio.set_viewing(False)
                if self.last_view is not None or self.inflight:
                    self._update_vision(self.radio.state())

    def _state(self):
        s = self.radio.state()
        result = self._update_vision(s)
        message = result["message"]
        if result.get("issues"):
            message += " " + ". ".join(result["issues"])
        try:
            profiles, store_error = self.store.profiles(), None
        except RuntimeError as exc:
            profiles, store_error = [], str(exc)
        s.update(server_time=time.time(), vision_available=result["state"] != "unavailable", vision_state=result["state"],
                 vision_message=message, gauge=self.gauge, target=self.target,
                 saved_gauges=profiles, active_gauge_id=self.active_gauge_id, saved_gauge_error=store_error,
                 reading=self.reading, compression=self.compression,
                 detection_frame=self.analyzed[-1][0] if self.analyzed else None)
        return s

    def _set_target(self, data):
        if "detection_id" not in data:
            raise ValueError("Choose a detected gauge.")
        box_id = data["detection_id"]
        if box_id is None:
            self._reset_work()
            self.target = self.gauge = self.active_gauge_id = None
            self.radio.set_gauge_detail(False)
            return
        if type(box_id) is not int or type(data.get("frame_version")) is not int:
            raise ValueError("Choose a box from a detected frame.")
        s = self.radio.state()
        self._update_vision(s)
        if (not self._current_frame(s) or data.get("camera") != s["camera"]
                or type(data.get("motion")) is not int or data["motion"] != s["last_motion"]):
            raise RuntimeError("The camera view changed. Choose a box on the current frame.")
        selected = next((frame for frame, _ in self.analyzed if frame["version"] == data["frame_version"]), None)
        if (selected is None or data.get("frame_time") != selected["time"]
                or not 0 <= box_id < len(selected["boxes"])):
            raise RuntimeError("That detection expired. Choose a box on the current frame.")
        # Follow a click through every newer analyzed frame. Never carry a scale
        # across a missed or ambiguous match between neighboring dials.
        for frame, _ in self.analyzed:
            if frame["version"] > selected["version"]:
                box_id = match_detection(selected["boxes"][box_id]["region"], frame["boxes"])
                if box_id is None:
                    raise RuntimeError("The gauge moved or disappeared. Choose a box again.")
                selected = frame
        # A profile explicitly armed while there was no target applies to the
        # next click. Choosing a different box starts an independent selection.
        if self.target:
            if match_detection(self.target["region"], selected["boxes"]) == box_id:
                return
            self.gauge = self.active_gauge_id = None
        self._reset_work()
        self.target = dict(id=self.next_target_id, box_id=box_id, region=selected["boxes"][box_id]["region"],
                           motion=s["last_motion"], camera=s["camera"])
        self.next_target_id += 1
        self.radio.set_gauge_detail(True)

    def _check_target(self, data):
        s = self.radio.state()
        self._update_vision(s)
        if (not self.target or not self._settled(s) or type(data.get("target_id")) is not int
                or type(data.get("motion")) is not int or self.target["id"] != data["target_id"]
                or self.target["motion"] != data["motion"] or self.target["camera"] != s["camera"]):
            raise RuntimeError("The selected gauge changed. Choose its box again.")

    def _apply_profile(self, profile):
        self._reset_work()
        self.active_gauge_id = profile["id"]
        self.gauge = {k: profile[k] for k in ("minimum", "maximum", "unit")}

    def _set_scale(self, data):
        self._check_target(data)
        profile_id = data.get("profile_id", self.active_gauge_id)
        if profile_id != self.active_gauge_id:
            raise RuntimeError("The active saved gauge changed. Reopen its scale to edit it.")
        profile = self.store.save(profile_id, data.get("name"), data.get("minimum"),
                                  data.get("maximum"), data.get("unit"))
        self._apply_profile(profile)

    def _profile_action(self, data):
        profile_id = data.get("id")
        if data.get("action") == "delete":
            self.store.delete(profile_id)
            if profile_id == self.active_gauge_id:
                self._reset_work()
                self.gauge = self.active_gauge_id = None
        elif data.get("action") == "use":
            if self.target or data.get("target_id") is not None:
                self._check_target(data)
            self._apply_profile(self.store.get(profile_id))
        else:
            raise ValueError("Choose a saved gauge action.")

    def frame(self, version, captured_at=None):
        with self.lock:
            if captured_at is None or self.radio.state()["frame_time"] == captured_at:
                _, jpeg = self.radio.latest_frame(version)
                if jpeg is not None:
                    return jpeg
            return next((jpg for frame, jpg in self.analyzed if frame["version"] == version
                         and captured_at in (None, frame["time"])), None)

    def state(self):
        with self.lock:
            if self.last_view is None:
                self.radio.set_viewing(True)
            self.last_view = time.monotonic()
            return self._state()

    def act(self, action, data):
        with self.lock:
            if action == "jog":
                self.radio.jog(data.get("pan", 0), data.get("tilt", 0))
                self._forget_view()
            elif action == "stop":
                self.radio.stop()
                self._forget_view()
            elif action == "lens":
                previous = self.radio.state()["camera"]
                self.radio.set_camera(data.get("lens"))
                if previous != data["lens"]:
                    self._forget_view()
            elif action == "live":
                self.radio.set_live(data.get("live"))
            elif action == "encryption":
                self.radio.set_encryption(data.get("enabled"))
            elif action == "target":
                self._set_target(data)
            elif action == "gauge":
                self._set_scale(data)
            elif action == "profile":
                self._profile_action(data)
            return self._state()

    def close(self):
        self.closed.set()
        self.worker.join()
        self.radio.close()
        self.vision.close()
        self.store.close()


class LocalServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class Handler(BaseHTTPRequestHandler):
    def log_request(self, code="-", size="-"):
        if isinstance(code, int) and code >= 400 and code != 409:
            super().log_request(code, size)

    def _send(self, code, data, media):
        self.send_response(code)
        self.send_header("Content-Type", media)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def _json(self, code, value):
        self._send(code, json.dumps(value, allow_nan=False).encode(), "application/json")

    def do_GET(self):
        target = urlsplit(self.path)
        app = self.server.console
        if target.path == "/api/state":
            self._json(200, app.state())
        elif target.path == "/api/frame":
            try:
                query = parse_qs(target.query)
                version = int(query["v"][0])
                captured_at = float(query["time"][0]) if "time" in query else None
            except (KeyError, ValueError):
                return self._json(400, {"error": "Use a numeric frame version and capture time."})
            jpeg = app.frame(version, captured_at)
            if jpeg is None:
                return self._json(409, {"error": "Frame superseded. Refresh the camera state."})
            self._send(200, jpeg, "image/jpeg")
        else:
            try:
                path = (STATIC / (unquote(target.path).lstrip("/") or "index.html")).resolve()
                path.relative_to(STATIC)
                if not path.is_file():
                    raise FileNotFoundError
                content = path.read_bytes()
            except (OSError, ValueError):
                return self._json(404, {"error": "File not found."})
            media = {".js": "application/javascript", ".css": "text/css", ".html": "text/html; charset=utf-8"}
            self._send(200, content, media.get(path.suffix) or mimetypes.guess_type(str(path))[0]
                       or "application/octet-stream")

    def do_POST(self):
        actions = ("/api/jog", "/api/stop", "/api/lens", "/api/live", "/api/gauge", "/api/target",
                   "/api/encryption", "/api/profile")
        if self.path not in actions:
            return self._json(404, {"error": "Unknown control."})
        origin = self.headers.get("Origin")
        if (self.headers.get("Sec-Fetch-Site") == "cross-site"
                or (origin and urlsplit(origin).netloc != self.headers.get("Host"))):
            return self._json(403, {"error": "Open the console directly to use the controls."})
        if self.headers.get_content_type() != "application/json":
            return self._json(415, {"error": "Use a JSON object."})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 4096:
                raise ValueError("Send a JSON object of at most 4096 bytes.")
            data = json.loads(self.rfile.read(length).decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("Use a JSON object.")
            result = self.server.console.act(self.path[5:], data)
        except (ValueError, OverflowError) as exc:
            return self._json(400, {"error": str(exc)})
        except RuntimeError as exc:
            return self._json(409, {"error": str(exc)})
        self._json(200, result)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serial", required=True, help="Base station serial port, e.g. COM4 or /dev/ttyACM0")
    parser.add_argument("--host", default="127.0.0.1", help="Bind address (default: local machine)")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--reader", help="Override the bundled MLGaugeReader/GaugeReader source")
    parser.add_argument("--weights", help="Path to trained gauge model weights")
    args = parser.parse_args()
    with LocalServer((args.host, args.port), Handler) as server:
        server.console = Console(args.serial, GaugeVision(args.reader, args.weights))
        print("SeeMore console on http://{}:{} using {}".format(args.host, args.port, args.serial), flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.console.close()


if __name__ == "__main__":
    main()
