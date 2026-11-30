"""Serve SeeMore's local camera console and bridge it to the USB base station."""

import argparse
import json
import math
import mimetypes
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from socketserver import ThreadingMixIn
from urllib.parse import parse_qs, unquote, urlsplit

from controller import Controller
from vision import GaugeVision


STATIC = Path(__file__).resolve().parent / "static"


class Console:
    def __init__(self, port, vision):
        self.radio = Controller()
        self.radio.set_viewing(False)
        self.vision = vision
        self.available = vision.snapshot()["state"] != "unavailable"
        self.lock = threading.Lock()
        self.gauge = self.pose = self.target = self.reading = self.submitted = None
        self.selectable_frames = deque(maxlen=240)
        self.last_view = None
        self.closed = threading.Event()
        self.radio.connect(port)
        self.worker = threading.Thread(target=self._maintain, daemon=True)
        self.worker.start()

    def _forget_gauge(self, forget_target=True):
        if self.gauge is not None:
            self.vision.clear()
        self.gauge = self.reading = self.submitted = None
        if forget_target:
            self.pose = self.target = None
            self.selectable_frames.clear()

    def _update_vision(self, s):
        pose = (s["pan"], s["tilt"], s["last_motion"])
        settled = (s["online"] and s["camera"] == "tele" and s["busy"] is False
                   and not s["queued"] and not s["motion_direction"]
                   and s["phase"] not in ("moving", "stopping"))
        # The node only captures at rest. A missing status reply can leave absolute
        # angles unknown even though the completed JPEG confirms this motion revision.
        changed = self.pose is None or any(a != b for a, b in zip(self.pose, pose)
                                           if a is not None and b is not None)
        if not settled or changed:
            if self.pose is not None:
                self._forget_gauge()
            if not settled:
                return
            self.pose = pose
        else:
            self.pose = tuple(old if new is None else new for old, new in zip(self.pose, pose))
        if self._has_gauge_frame(s):
            version = s["frame_version"]
            if not self.selectable_frames or version != self.selectable_frames[-1]:
                self.selectable_frames.append(version)
        if self.gauge is None:
            return
        result = self.vision.snapshot()
        if result["state"] == "reading":
            self.reading = {key: result[key] for key in ("frame_id", "value", "unit")}
        elif result["state"] in ("fault", "review"):
            self.reading = None
        version = s["frame_version"]
        if (result["state"] != "processing" and self.submitted != version
                and self._has_gauge_frame(s)):
            _, jpeg = self.radio.latest_frame(version)
            if jpeg:
                self.submitted = version
                self.vision.submit(version, jpeg, region=self.target["region"], **self.gauge)

    @staticmethod
    def _has_gauge_frame(s):
        pose = s["frame_pose"] or {}
        return (s["camera"] == s["frame_camera"] == "tele" and s["online"]
                and s["busy"] is False and not s["queued"] and s["phase"] not in ("moving", "stopping")
                and not s["motion_direction"] and s["frame_motion"] is not None
                and all(pose.get(k) in (None, s[k]) or s[k] is None for k in ("pan", "tilt"))
                and s["frame_motion"] == s["last_motion"])

    def _maintain(self):
        while not self.closed.wait(0.45):
            with self.lock:
                if self.last_view is not None and time.monotonic() - self.last_view > 8:
                    self.last_view = None
                    self.radio.set_viewing(False)
                if self.pose is not None:
                    self._update_vision(self.radio.state())

    def _state(self):
        s = self.radio.state()
        self._update_vision(s)
        s.update(vision_available=self.available, gauge=self.gauge, target=self.target, reading=self.reading,
                 vision_message=self.vision.snapshot()["message"])
        return s

    def _set_target(self, data):
        region = data.get("region")
        if "region" not in data:
            raise ValueError("A gauge region is required.")
        if region is None:
            self._forget_gauge()
            return
        s = self.radio.state()
        self._update_vision(s)
        if (not self._has_gauge_frame(s) or type(data.get("motion")) is not int
                or data["motion"] != s["last_motion"] or type(data.get("frame_version")) is not int
                or data["frame_version"] not in self.selectable_frames):
            raise RuntimeError("The view changed. Select the gauge again on a settled telephoto frame.")
        if (not isinstance(region, list) or len(region) != 4
                or any(type(x) not in (int, float) or not math.isfinite(x) or not 0 <= x <= 1 for x in region)):
            raise ValueError("Select a rectangle inside the camera image.")
        x, y, width, height = region
        if (min(width, height) < 0.02 or x + width > 1.0000001 or y + height > 1.0000001):
            raise ValueError("Draw a rectangle around the entire gauge inside the image.")
        self._forget_gauge(forget_target=False)
        self.target = {"region": region, "motion": s["last_motion"]}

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
                self._forget_gauge()
            elif action == "stop":
                self.radio.stop()
                self._forget_gauge()
            elif action == "lens":
                previous = self.radio.state()["camera"]
                self.radio.set_camera(data.get("lens"))
                if previous != data["lens"]:
                    self._forget_gauge()
            elif action == "live":
                self.radio.set_live(data.get("live"))
            elif action == "encryption":
                self.radio.set_encryption(data.get("enabled"))
            elif action == "target":
                self._set_target(data)
            elif action == "gauge":
                if not self.available:
                    raise RuntimeError("The gauge reader and its trained weights are required.")
                s = self.radio.state()
                self._update_vision(s)
                if (not self._has_gauge_frame(s) or data.get("motion", s["last_motion"]) != s["last_motion"]):
                    raise RuntimeError("Wait for a new telephoto frame after the head stops, then set the scale.")
                current_region = self.target["region"] if self.target else None
                if data.get("region", current_region) != current_region:
                    raise RuntimeError("The gauge selection changed. Reopen the scale settings.")
                low, high, unit = (data.get(k) for k in ("minimum", "maximum", "unit"))
                if (any(type(x) not in (int, float) or not math.isfinite(x) for x in (low, high))
                        or low >= high or not isinstance(unit, str) or not 1 <= len(unit.strip()) <= 24):
                    raise ValueError("Enter a finite scale minimum, a larger maximum and a unit.")
                self._forget_gauge(forget_target=False)
                if self.target is None:
                    self.target = {"region": [0, 0, 1, 1], "motion": s["last_motion"]}
                self.gauge = dict(minimum=low, maximum=high, unit=unit.strip())
            return self._state()

    def close(self):
        self.closed.set()
        self.worker.join()
        self.radio.close()
        self.vision.close()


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
                version = int(parse_qs(target.query)["v"][0])
            except (KeyError, ValueError):
                return self._json(400, {"error": "A frame version is required."})
            _, jpeg = app.radio.latest_frame(version)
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
        actions = ("/api/jog", "/api/stop", "/api/lens", "/api/live", "/api/gauge", "/api/target", "/api/encryption")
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
    parser.add_argument("--reader", help="Override the bundled JetsonGaugeDetection reader path")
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
