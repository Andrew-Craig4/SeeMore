"""SeeMore USB/LoRa controller. One worker owns the port and schedules every command."""

import base64
import binascii
import copy
import json
import math
import re
import threading
import time

import serial
from preview_profiles import GAUGE_DETAIL, PREVIEWS
from preview_quality import PreviewExposure


MAX_LINE = 65536  # The node returns up to 32 KiB of JPEG, base64-encoded.
# The bench wide camera loses exposure when the next capture follows the
# previous radio exchange too closely. Count from receipt of the last reply.
WIDE_CAPTURE_REST = 1.4
RADIO_METRICS = re.compile(r"\(rssi (-?\d+), snr (-?\d+)\)")
MODE_REPLY = re.compile(r"!SM MODE (ON|OFF) (READY|WAIT)")


def _close_port(stream):
    if stream is not None:
        try:
            stream.close()
        except OSError:
            pass  # An unplugged USB device may already have lost its handle.


class Controller:
    def __init__(self):
        self._lock = threading.RLock()
        self._wake = threading.Event()
        self._closed = False
        self._generation = 0
        self._request_id = int(time.time()) % 1000000000
        self._frame_version = 0
        self._motion_serial = 0
        self._s = {"camera": "wide", "live": True, "viewing": True}
        self._reset(None, "Choose the base station's USB port.")
        self._worker = threading.Thread(target=self._run, name="seemore-serial", daemon=True)
        self._worker.start()

    def _clear_frame(self):
        self._jpeg = None
        self._exposure = PreviewExposure()
        self._s.update(frame_version=self._frame_version, frame_camera=None,
                       frame_time=None, frame_pose=None, frame_motion=None, frame_info=None,
                       frame_gain=1.0, frame_luma=None, preview_issue=None, preview_reject_streak=0)

    def _reject_preview(self, reason):
        self._s["preview_reject_streak"] += 1
        self._s["preview_rejected"] += 1
        self._s.update(preview_issue=reason, message=reason + " Waiting for a usable image.")

    def _reset(self, port, message):
        if self._s.get("connected"):
            # The board's zero can change across boots, even if it reports the same angles.
            self._motion_serial += 1
        self._wait = None
        self._queue = None
        self._mode_change = None
        self._unconfirmed_mode = None
        self._mode_check_required = False
        self._move_id = None
        self._last_image = None
        self._gauge_detail = False
        self._detail_too_large = False
        self._last_contact = 0
        self._probe_motion_at = 0
        self._need_status = True
        self._next_send = 0
        self._next_status = 0
        self._next_image = 0
        self._s.update(port=port, connected=False, online=False, preview_rejected=0, pan=None, tilt=None,
                       busy=None, cameras={"wide": None, "tele": None}, queued=None,
                       phase="connecting" if port else "disconnected", message=message,
                       motion_direction=None, last_motion=self._motion_serial, limits=None,
                       rssi=None, snr=None, encryption=None, encryption_supported=None,
                       encryption_pending=None, encryption_error=None)
        self._clear_frame()

    def connect(self, port):
        if not isinstance(port, str) or not port.strip():
            raise ValueError("Choose a serial port.")
        with self._lock:
            if self._closed:
                raise RuntimeError("The controller is closed.")
            if self._s["port"] == port:
                return
            self._generation += 1
            self._reset(port, "Opening the base station port.")
            self._wake.set()

    def disconnect(self):
        with self._lock:
            self._generation += 1
            self._reset(None, "Disconnected.")
            self._wake.set()

    def close(self):
        self.disconnect()
        with self._lock:
            self._closed = True
            self._wake.set()
        self._worker.join(timeout=3)

    def state(self):
        with self._lock:
            return copy.deepcopy(self._s)

    def latest_frame(self, expected_version=None):
        with self._lock:
            version = self._frame_version
            return version, self._jpeg if expected_version in (None, version) else None

    def set_camera(self, camera):
        if camera not in ("wide", "tele"):
            raise ValueError("Choose wide or tele.")
        with self._lock:
            if camera != self._s["camera"]:
                self._s["camera"] = camera
                self._gauge_detail = False
                self._last_image = None
                self._clear_frame()
                if self._wait and self._wait["cmd"] == "img":
                    self._wait["discard"] = True
                self._next_image = 0
                self._wake.set()

    def set_gauge_detail(self, enabled):
        """Keep the full field of view and request more optical detail for a selected dial."""
        with self._lock:
            if enabled != self._gauge_detail:
                self._detail_too_large = False
            self._gauge_detail = enabled

    def set_live(self, live):
        if type(live) is not bool:
            raise ValueError("Preview mode must be true or false.")
        with self._lock:
            self._s["live"] = live
            if not live and self._wait and self._wait["cmd"] == "img":
                self._wait["discard"] = True
            self._wake.set()

    def set_viewing(self, viewing):
        """The server can pause preview traffic when no browser is watching."""
        with self._lock:
            self._s["viewing"] = bool(viewing)
            self._wake.set()

    def _require_node(self):
        if not self._s["online"]:
            raise RuntimeError("Wait for a reply from the camera node.")

    def set_encryption(self, enabled):
        if type(enabled) is not bool:
            raise ValueError("Choose on or off for LoRa encryption.")
        with self._lock:
            self._require_node()
            if self._mode_change is not None:
                raise RuntimeError("A radio encryption change is already in progress.")
            if self._s["encryption_supported"] is not True:
                raise RuntimeError("Wait for camera firmware that reports its radio encryption mode.")
            if (self._queue or self._move_id is not None or self._s["busy"] is not False
                    or self._s["phase"] in ("moving", "stopping")):
                raise RuntimeError("Wait for the camera head to stop before changing radio encryption.")
            if self._s["encryption"] is enabled and not self._mode_check_required:
                return
            self._mode_change = {"enabled": enabled, "stage": "queued"}
            self._unconfirmed_mode = None
            self._s.update(encryption_pending=enabled, encryption_error=None)
            self._wake.set()

    def _mode_failed(self, message):
        self._unconfirmed_mode = self._mode_change["enabled"]
        self._mode_change = None
        self._s.update(encryption=None, encryption_pending=None, encryption_error=message)
        self._mode_check_required = True
        self._need_status = True

    def _report_encryption(self, packet, wait, now):
        mode = packet.get("enc")
        if self._mode_change is not None:
            # Only a status requested after the matching local mode acknowledgement
            # can verify this transition. An in-flight status may describe the old mode.
            if not wait.get("check_encryption"):
                return
            if type(mode) is not bool or mode != self._mode_change["enabled"]:
                self._mode_change["next_probe"] = now + 0.8
                return
            self._mode_change = None
            self._s["encryption_pending"] = None
        supported = type(mode) is bool
        self._s.update(encryption=mode if supported else None, encryption_supported=supported)
        if supported:
            if self._unconfirmed_mode is not None and mode != self._unconfirmed_mode:
                self._s["encryption_error"] = "Previous change did not take effect."
            else:
                self._s["encryption_error"] = None
                self._unconfirmed_mode = None
            self._mode_check_required = False

    def jog(self, pan=0, tilt=0):
        for angle in (pan, tilt):
            if type(angle) not in (int, float) or not math.isfinite(angle) or abs(angle) > 10:
                raise ValueError("Use a jog of up to 10 degrees.")
        if bool(pan) == bool(tilt):
            raise ValueError("Jog one axis at a time.")
        with self._lock:
            self._require_node()
            if self._mode_change is not None:
                raise RuntimeError("Wait for the radio encryption change to finish.")
            stopping = self._wait and self._wait["cmd"] == "stop"
            if self._queue or stopping or self._move_id is not None or self._s["busy"] is not False:
                raise RuntimeError("Wait for the current movement to finish.")
            # The mounted head tilts up on a negative motor step. The UI uses positive for up.
            self._queue = {"cmd": "jog", "pan": pan} if pan else {"cmd": "jog", "tilt": -tilt}
            self._motion_serial += 1
            self._s.update(queued="jog", motion_direction={"pan": pan, "tilt": tilt},
                           last_motion=self._motion_serial, message="Jog queued for the next radio opening.")
            self._wake.set()

    def stop(self):
        with self._lock:
            if not self._s["connected"]:
                raise RuntimeError("Connect the base station before sending a stop.")
            self._queue = {"cmd": "stop"}
            self._motion_serial += 1
            self._s.update(queued="stop", last_motion=self._motion_serial, motion_direction=None,
                           message="Stop queued for the next radio opening.")
            self._wake.set()

    def _run(self):
        stream = None
        generation = -1
        reopen_at = 0
        buf = bytearray()
        try:
            while True:
                with self._lock:
                    if self._closed:
                        return
                    port = self._s["port"]
                    current = self._generation
                if generation != current:
                    _close_port(stream)
                    stream = None
                    generation = current
                    reopen_at = 0
                    buf.clear()
                if port is None or (stream is None and time.monotonic() < reopen_at):
                    self._wake.wait(0.2)
                    self._wake.clear()
                    continue
                try:
                    if stream is None:
                        stream = serial.Serial(port, 115200, timeout=0.06, write_timeout=0.5)
                        with self._lock:
                            if generation != self._generation:
                                continue
                            self._s.update(connected=True, phase="checking",
                                           message="USB connected. Checking the camera node.")
                            self._next_send = time.monotonic() + 0.5
                    data = stream.read(min(stream.in_waiting or 1, 8192))
                    with self._lock:
                        if generation != self._generation:
                            continue
                        buf.extend(data)
                        while b"\n" in buf:
                            line, _, rest = buf.partition(b"\n")
                            buf = bytearray(rest)
                            self._line(line.decode("ascii", errors="replace").strip())
                        if len(buf) > MAX_LINE:
                            buf.clear()
                        self._tick(stream)
                except (OSError, serial.SerialException) as exc:
                    _close_port(stream)
                    stream = None
                    buf.clear()
                    reopen_at = time.monotonic() + 2
                    with self._lock:
                        if generation == self._generation:
                            self._reset(port, "USB unavailable. Retrying: " + str(exc))
        finally:
            _close_port(stream)

    def _tick(self, stream):
        now = time.monotonic()
        change = self._mode_change
        if change and change["stage"] != "queued" and now >= change["deadline"]:
            self._mode_failed("Radio encryption change unconfirmed. Checking the camera.")
            change = None
        if self._wait and now >= self._wait["deadline"]:
            cmd = self._wait["cmd"]
            self._wait = None
            self._need_status = True
            if cmd == "status":
                self._need_status = False
                recent_frame = self._last_contact and now - self._last_contact < 10
                self._next_status = now + (12 if recent_frame and self._move_id is None else 4)
                if not self._last_contact or now - self._last_contact > 20:
                    if self._s["online"]:
                        self._motion_serial += 1
                        self._last_image = None
                    self._s.update(online=False, busy=None, pan=None, tilt=None,
                                   encryption=None, encryption_supported=None,
                                   last_motion=self._motion_serial, phase="checking",
                                   message="Status reply missing. Waiting for a camera response.")
                    if self._queue and self._queue["cmd"] == "jog":
                        self._queue = None
                        self._s.update(queued=None, motion_direction=None)
            elif cmd == "img":
                self._last_image = None
                if self._queue and self._queue["cmd"] == "jog":
                    self._queue = None
                    self._s.update(queued=None, motion_direction=None)
                self._s.update(message="Image timed out. Checking the link before another capture.")
            else:
                self._s.update(busy=None, message="Motion reply missing. Checking position.")
        if now < self._next_send:
            return
        # A stop can interrupt the wait for a jog ACK. The radio must finish an image first.
        if self._wait and not (self._queue and self._queue["cmd"] == "stop"
                               and self._wait["cmd"] in ("jog", "status")):
            return
        if self._queue and self._queue["cmd"] == "jog" and self._s["busy"] is not False:
            self._queue = None
            self._s.update(queued=None, motion_direction=None, message="Jog canceled. Head position is changing.")
        if self._queue and (self._s["online"] or self._queue["cmd"] == "stop"):
            cmd = self._queue
            self._queue = None
            self._s["queued"] = None
        elif change:
            if change["stage"] == "queued":
                if not self._s["connected"] or not self._s["online"] or self._s["busy"] is not False:
                    self._mode_failed("Camera not ready. Radio encryption change canceled.")
                    return
                stream.write(b"!SM MODE ON\n" if change["enabled"] else b"!SM MODE OFF\n")
                change.update(stage="local", deadline=now + 3)
                self._s["encryption"] = None
                self._next_send = now + 0.18
                return
            if change["stage"] != "verify" or now < change["next_probe"]:
                return
            cmd = {"cmd": "status"}
        elif self._need_status or now >= self._next_status:
            cmd = {"cmd": "status"}
        elif (not self._mode_check_required and self._s["viewing"] and self._s["live"] and now >= self._next_image
              and (self._s["camera"] != "wide" or now - self._last_contact >= WIDE_CAPTURE_REST)
              and ((self._move_id is None and self._s["busy"] is not True)
                   or now >= self._probe_motion_at)
              and self._s["cameras"][self._s["camera"]] is not False):
            camera = self._s["camera"]
            settings = GAUGE_DETAIL if self._gauge_detail and not self._detail_too_large else PREVIEWS[camera]
            cmd = dict(settings, cmd="img", cam=camera, res="VGA")
        else:
            return
        self._request_id += 1
        cmd["id"] = self._request_id
        stream.write((json.dumps(cmd, separators=(",", ":")) + "\n").encode("ascii"))
        self._next_send = now + 0.18
        self._wait = dict(cmd, deadline=now + (22 if cmd["cmd"] == "img" else 2.5))
        if change and change["stage"] == "verify" and cmd["cmd"] == "status":
            self._wait["check_encryption"] = True
            change["next_probe"] = now + 0.8
        if cmd["cmd"] == "img":
            self._wait["motion"] = self._motion_serial
            pan, tilt = self._s["pan"], self._s["tilt"]
            self._wait["pose"] = ({"pan": pan, "tilt": tilt} if self._s["busy"] is False
                                  and self._move_id is None and None not in (pan, tilt) else None)
            self._s.update(phase="capturing", message="Receiving a camera frame.")
        elif cmd["cmd"] == "jog":
            self._move_id = cmd["id"]
            self._probe_motion_at = now + 6
            self._s.update(phase="moving", message="Jog sent. Waiting for the head.")
        elif cmd["cmd"] == "stop":
            self._s.update(phase="stopping", message="Stop sent. Waiting for the head.")
        else:
            self._need_status = False
            if not self._s["online"]:
                self._s["phase"] = "checking"

    def _line(self, line):
        now = time.monotonic()
        local_mode = MODE_REPLY.fullmatch(line)
        if local_mode:
            change = self._mode_change
            if (change and change["stage"] == "local"
                    and (local_mode.group(1) == "ON") == change["enabled"]):
                delay = 0.15 if local_mode.group(2) == "READY" else 0.55
                change.update(stage="verify", deadline=now + 15, next_probe=now + delay)
            return
        if line.startswith("SeeMore base station ready"):
            self._reset(self._s["port"], "Base station started. Checking the camera node.")
            self._s.update(connected=True, phase="checking")
            return
        if line.startswith('> {"cmd":"resend"') and self._wait and self._wait["cmd"] == "img":
            self._wait["deadline"] = now + 8
            return
        if not line.startswith("< {"):
            return
        try:
            packet, end = json.JSONDecoder().raw_decode(line[2:])
        except ValueError:
            return
        metrics = RADIO_METRICS.search(line[2 + end:])
        if metrics:
            self._s.update(rssi=int(metrics.group(1)), snr=int(metrics.group(2)))
        event = packet.get("evt")
        if event == "boot":
            self._reset(self._s["port"], "Camera node restarted. Checking its new position.")
            self._s.update(connected=True, phase="checking")
            return
        if event == "img":
            self._image(packet, now)
            return
        if event == "done":
            if self._move_id is None or packet.get("id") != self._move_id:
                return
            self._pose(packet)
            self._last_contact = now
            self._move_id = None
            if self._wait and self._wait["cmd"] in ("jog", "status"):
                self._wait = None
            self._s.update(online=True, phase="idle", motion_direction=None, message="Movement complete.")
            self._next_image = now + 0.12
            return
        wait = self._wait
        if not wait or packet.get("id") != wait["id"]:
            return
        self._s["online"] = True
        self._last_contact = now
        self._pose(packet)
        if not packet.get("ok"):
            reason = str(packet.get("err", "Command failed"))
            if (reason == "image too big, lower q" and wait["cmd"] == "img" and not wait.get("discard")
                    and wait.get("q") == GAUGE_DETAIL["q"]):
                self._detail_too_large = True
                reason = "Gauge image exceeds the camera buffer. Resuming standard image quality."
            if wait["cmd"] == "img" and reason == "camera not found":
                self._s["cameras"][wait["cam"]] = False
            if wait["cmd"] == "jog":
                self._move_id = None
                self._s["motion_direction"] = None
            self._wait = None
            self._need_status = True
            self._next_image = now + 1.5
            if self._s["busy"] is True:
                self._probe_motion_at = now + 6
            self._s.update(phase="moving" if self._s["busy"] else "idle", message=reason)
            if wait["cmd"] == "img" and not wait.get("discard") and reason in (
                    "capture failed", "bad jpeg from camera", "decode failed"):
                self._reject_preview("Camera capture failed ({0}).".format(reason))
            return
        if wait["cmd"] == "img":
            if packet.get("cam") == wait["cam"] and type(packet.get("img")) is int:
                wait["metadata"] = packet
                count = packet.get("pkts")
                if type(count) is not int:
                    count = 132
                wait["deadline"] = now + 6 + 0.12 * min(132, max(1, count))
            return
        self._wait = None
        if wait["cmd"] == "status":
            self._report_encryption(packet, wait, now)
            for camera in ("wide", "tele"):
                if type(packet.get(camera)) is bool:
                    self._s["cameras"][camera] = packet[camera]
            if self._s["busy"] is False:
                self._move_id = None
                if not self._queue:
                    self._s["motion_direction"] = None
            elif self._s["busy"] is True:
                self._probe_motion_at = now + 6
            self._next_status = now + (1.4 if self._s["busy"] else 15)
            if not self._s["cameras"].get(self._s["camera"]):
                self._s["message"] = "Selected camera was not detected."
            elif self._s["phase"] in ("checking", "connecting"):
                self._s["message"] = "Camera node connected."
        else:
            self._next_status = now + 1.5
            self._s["message"] = str(packet.get("err") or "Command acknowledged.")
        self._s["phase"] = "moving" if self._s["busy"] else "idle"

    def _pose(self, packet):
        for key in ("pan", "tilt"):
            value = packet.get(key)
            if type(value) in (int, float) and math.isfinite(value):
                self._s[key] = value
        if type(packet.get("busy")) is bool:
            self._s["busy"] = packet["busy"]
        if "lim" in packet:
            self._s["limits"] = packet["lim"]  # "none" on the Rev E rig.

    def _image(self, packet, now):
        wait = self._wait
        image_id = packet.get("img")
        if not wait or wait["cmd"] != "img" or type(image_id) is not int or not 0 <= image_id <= 255:
            return
        metadata = wait.get("metadata")
        if metadata and image_id != metadata["img"]:
            return
        view = (wait["cam"], wait["motion"], wait["pose"])
        if not metadata:
            # An image event has no camera or command ID. Continue a confirmed sequence
            # only on the same lens and at the same pose, including its motion generation.
            anchor = self._last_image
            if anchor and image_id == anchor[0]:
                return  # A duplicate must not complete the current request.
            if not anchor or view != anchor[1] or image_id != (anchor[0] + 1) % 256:
                # A late image may precede the real metadata/results of this capture.
                # Keep waiting rather than assigning the late event to this request.
                self._s["message"] = "Waiting for an image with matching capture details."
                if not wait.get("unmatched"):
                    wait["unmatched"] = True
                    wait["deadline"] = min(wait["deadline"], now + 6)
                return
        self._wait = None
        self._last_image = None
        self._next_image = now + 0.22
        self._next_send = now + 0.08
        self._last_contact = now
        self._s.update(online=True, phase="idle")
        if wait.get("discard") or wait["cam"] != self._s["camera"]:
            return
        if not packet.get("ok"):
            self._reject_preview("Incomplete image.")
            return
        try:
            jpeg = base64.b64decode(packet["jpg"], validate=True)
        except (TypeError, KeyError, ValueError, binascii.Error):
            jpeg = b""
        if (not jpeg.startswith(b"\xff\xd8") or not jpeg.endswith(b"\xff\xd9")
                or len(jpeg) != packet.get("bytes")
                or (metadata and metadata.get("bytes") != len(jpeg))):
            self._reject_preview("Invalid camera frame.")
            return
        # A correctly transported but unusable exposure still acknowledges
        # capture and advances the camera's packet sequence.
        self._last_image = (image_id, view)
        if self._move_id is not None or self._s["busy"] is True:
            # If the done packet was lost, a successful capture confirms rest, not the pose.
            self._s.update(pan=None, tilt=None, motion_direction=None)
            self._need_status = True
        self._move_id = None
        self._s["cameras"][wait["cam"]] = True
        self._s["busy"] = False
        try:
            level, gain = self._exposure.measure(jpeg, (wait["cam"], wait["motion"]))
        except ValueError as error:
            self._reject_preview(str(error))
            return
        self._jpeg = jpeg
        self._frame_version += 1
        self._s.update(frame_version=self._frame_version, frame_camera=wait["cam"],
                       frame_time=time.time(), frame_pose=wait["pose"],
                       frame_motion=wait["motion"], frame_info=metadata, message="Camera frame received.",
                       frame_luma=level, frame_gain=gain, preview_issue=None, preview_reject_streak=0)
