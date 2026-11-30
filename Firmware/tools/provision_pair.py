#!/usr/bin/env python3
"""Set a shared SeeMore key over two local USB serial connections."""

import argparse
from contextlib import ExitStack
import os
import re
import secrets
import sys
import time

import serial


STATUS = re.compile(rb"!SM1 (base|camera) (empty|paired) ([0-9A-Fa-f]{12})")
READY = re.compile(rb"!SM READY ([0-9a-f]{32})")
SAVED = re.compile(rb"!SM SAVED")


class PairingError(Exception):
    pass


def read_reply(port, pattern, seconds):
    """Accept a complete local response. Discard radio traffic and oversize lines."""
    deadline = time.monotonic() + seconds
    line = bytearray()
    discard = False
    while time.monotonic() < deadline:
        block = port.read(min(512, max(1, port.in_waiting)))
        for char in block:
            if char == 10:
                if not discard:
                    if line.endswith(b"\r"):
                        line.pop()
                    match = pattern.fullmatch(line)
                    if match:
                        return match.groups()
                line.clear()
                discard = False
            elif not discard:
                if len(line) >= 128:
                    line.clear()
                    discard = True
                else:
                    line.append(char)
    return None


def send(port, command):
    port.reset_input_buffer()
    data = command + b"\n"
    if port.write(data) != len(data):
        raise PairingError("Incomplete USB write.")


def identify(port, role):
    # A native USB board can still be starting when the host opens the port.
    for _ in range(5):
        send(port, b"!SM STATUS")
        reply = read_reply(port, STATUS, 1.5)
        if reply is not None:
            actual, state, device_id = reply
            if actual != role.encode("ascii"):
                raise PairingError("The {} port responded as the {} board. Check the port assignments."
                                   .format(role, actual.decode("ascii")))
            return state, device_id.upper()
    raise PairingError("No local provisioning status from the {} board. Check its port and firmware."
                       .format(role))


def provision(base_path, camera_path, replace):
    paths = [os.path.normcase(os.path.realpath(p)) for p in (base_path, camera_path)]
    if not base_path.strip() or not camera_path.strip() or paths[0] == paths[1]:
        raise PairingError("Specify two different local USB serial ports.")
    write_started = False
    try:
        with ExitStack() as stack:
            devices = []
            for role, path in (("base", base_path), ("camera", camera_path)):
                try:
                    port = stack.enter_context(serial.Serial(path, 115200, timeout=0.12,
                                                            write_timeout=2, exclusive=True))
                except (OSError, serial.SerialException, ValueError):
                    raise PairingError("Cannot open the {} USB port. Close other serial tools and check the device."
                                       .format(role)) from None
                devices.append((role, port))

            identities = [identify(port, role) for role, port in devices]
            if identities[0][1] == identities[1][1]:
                raise PairingError("Both ports reported the same chip ID. Check the USB connections.")
            for (role, _), (state, device_id) in zip(devices, identities):
                print("{}: {} ({})".format(role, device_id.decode("ascii"), state.decode("ascii")))
            if any(state == b"paired" for state, _ in identities):
                if not replace:
                    raise PairingError("A board already has a key. Use --replace only to rotate both boards together.")
                print("Replacing the key on both boards. Keep both USB connections powered until both saves finish.")

            challenges = []
            for (role, port), (state, _) in zip(devices, identities):
                send(port, b"!SM ARM REPLACE" if state == b"paired" else b"!SM ARM")
                reply = read_reply(port, READY, 3)
                if reply is None:
                    raise PairingError("No local arming challenge from the {} board.".format(role))
                challenges.append(reply[0])

            key = secrets.token_hex(16).encode("ascii")
            for (role, port), challenge in zip(devices, challenges):
                write_started = True
                send(port, b"!SM KEY " + challenge + b" " + key)
                if read_reply(port, SAVED, 4) is None:
                    raise PairingError("No save confirmation from the {} board.".format(role))
                print("{} confirmed its key was saved.".format(role))
            write_started = False
    finally:
        if write_started:
            print("A key write was attempted. The boards may now hold different keys. Reconnect both boards, "
                  "close other serial tools, and rerun this command with --replace to set a fresh key on both.",
                  file=sys.stderr)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True, metavar="PORT", help="base-station USB port, e.g. COM4")
    parser.add_argument("--camera", required=True, metavar="PORT", help="camera-node USB port, e.g. COM6")
    parser.add_argument("--replace", action="store_true", help="deliberately replace an existing key on both boards")
    args = parser.parse_args(argv)
    try:
        provision(args.base, args.camera, args.replace)
    except PairingError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Pairing interrupted.", file=sys.stderr)
        return 130
    except (OSError, serial.SerialException):
        print("USB connection failed during pairing. Check the connections and device power.", file=sys.stderr)
        return 1
    print("Both boards confirmed the new pairing.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
