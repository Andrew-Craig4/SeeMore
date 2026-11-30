#!/usr/bin/env python3
"""Install Arduino dependencies, compile both SeeMore sketches, or upload one role."""

import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys


FIRMWARE = Path(__file__).resolve().parents[1]
INDEX_URL = "https://resource.heltec.cn/download/package_heltec_esp32_index.json"
CORE = "Heltec-esp32:esp32@3.3.8"
BOARD = ("Heltec-esp32:esp32:heltec_wifi_lora_32_V4_R8:"
         "PSRAM=opi,USBMode=hwcdc,CDCOnBoot=default,UploadMode=default,"
         "UploadSpeed=921600,LORAWAN_REGION=3,EraseFlash=none")
SKETCHES = {"base": "BaseStation", "camera": "CameraNode"}
LIBRARIES = (
    "Adafruit BusIO@1.17.4", "Adafruit GFX Library@2.0.0", "heltec-eink-modules@4.6.0",
    "Heltec ESP32 Dev-Boards@2.1.6", "ArduinoJson@7.4.3", "AccelStepper@1.64.0",
    "JPEGDEC@1.8.5",
)


def find_cli(explicit_path):
    if explicit_path:
        return shutil.which(os.path.expanduser(explicit_path))
    cli = shutil.which("arduino-cli")
    if cli:
        return cli
    if os.name == "nt":
        ide_locations = [
            Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Arduino IDE",
            Path(os.environ.get("ProgramFiles", "")) / "Arduino IDE",
        ]
        for location in ide_locations:
            bundled = location / "resources/app/lib/backend/resources/arduino-cli.exe"
            if bundled.is_file():
                return str(bundled)
    return None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cli", metavar="PATH", help="path to arduino-cli if it is outside PATH")
    actions = parser.add_subparsers(dest="action")
    actions.add_parser("install", help="install pinned board and library packages")
    actions.add_parser("build", help="compile the base and camera sketches")
    upload = actions.add_parser("upload", help="compile and upload one role to the specified board")
    upload.add_argument("role", choices=("base", "camera"))
    upload.add_argument("--port", required=True, help="USB serial port, such as COM4 or /dev/ttyACM0")
    args = parser.parse_args(argv)
    if args.action is None:
        parser.error("choose install, build, or upload")
    if args.action == "upload" and not args.port.strip():
        parser.error("--port must name a USB serial port")
    cli = find_cli(args.cli)
    if not cli:
        parser.error("Arduino CLI was not found. Install Arduino CLI 1.6.0 or supply --cli PATH.")

    def run(*arguments):
        subprocess.run([cli, "--additional-urls", INDEX_URL, *map(str, arguments)], check=True)

    try:
        if args.action == "install":
            run("core", "update-index")
            run("core", "install", CORE)
            run("lib", "update-index")
            # All build dependencies are pinned here. JPEGDEC's display examples use an extra library.
            run("lib", "install", "--no-deps", *LIBRARIES)
        else:
            roles = ("base", "camera") if args.action == "build" else (args.role,)
            for role in roles:
                sketch = FIRMWARE / SKETCHES[role]
                options = ["compile", "--fqbn", BOARD, "--library", FIRMWARE / "libraries/SeeMoreSecure"]
                if args.action == "upload":
                    options.extend(["--upload", "--port", args.port, "--protocol", "serial"])
                    print("Building and uploading {} on {}".format(sketch.name, args.port), flush=True)
                else:
                    print("Building {}".format(sketch.name), flush=True)
                run(*options, sketch)
    except subprocess.CalledProcessError as error:
        return error.returncode
    except OSError as error:
        print("Could not run Arduino CLI: {}".format(error), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
