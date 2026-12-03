"""List serial ports or run SeeMore using a private Python environment."""

import argparse
import errno
import os
from pathlib import Path
import platform
import subprocess
import sys
import time


APP = Path(__file__).resolve().parent

# Run this check in the target environment. Use pip's own version rules for
# minimums and CPU-build suffixes without contacting an index on startup.
CHECK_REQUIREMENTS = """
import sys
from importlib.metadata import PackageNotFoundError, version
from pip._vendor.packaging.requirements import Requirement
for text in sys.argv[1:]:
    req = Requirement(text)
    try:
        if req.specifier.contains(version(req.name), prereleases=True):
            continue
    except PackageNotFoundError:
        pass
    print(text)
"""


def lock_setup(lock):
    # Closing the file releases the lock even when installation is interrupted.
    if os.name == "nt":
        import msvcrt
        while True:
            lock.seek(0)
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                return
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                time.sleep(0.2)
    else:
        import fcntl
        fcntl.flock(lock, fcntl.LOCK_EX)


def app_python(vision=False, env=None):
    requirements = [APP / "requirements.txt"]
    if vision:
        requirements.append(APP / "requirements-vision.txt")
    pins = {line.partition("#")[0].strip().lower() for path in requirements
            for line in path.read_text(encoding="utf-8").splitlines()}
    pins.discard("")
    if env is None:
        # A camera-only installation may already use a different Python version.
        env = APP / (".venv-vision-{}{}".format(*sys.version_info[:2]) if vision else ".venv")
    env.mkdir(parents=True, exist_ok=True)
    python = env / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    pip = [str(python), "-I", "-m", "pip", "--disable-pip-version-check"]
    with (env / ".launch-lock").open("a+b") as lock:
        lock_setup(lock)
        config = env / "pyvenv.cfg"
        configured = config.is_file()
        if not configured and any(path.name != ".launch-lock" for path in env.iterdir()):
            raise OSError("{} already exists and is not a Python virtual environment".format(env))
        if configured:
            settings = dict(line.lower().replace(" ", "").split("=", 1)
                            for line in config.read_text(encoding="utf-8").splitlines() if "=" in line)
            if settings.get("include-system-site-packages") == "true":
                raise OSError("{} shares system packages; use an isolated environment here".format(env))
        if not configured or not python.is_file():
            print("Creating SeeMore's Python environment in {}".format(env), flush=True)
            subprocess.check_call([sys.executable, "-I", "-m", "venv", str(env)])
        # Checking installed pins is local; a configured app starts offline.
        check = subprocess.run([str(python), "-I", "-c", CHECK_REQUIREMENTS] + sorted(pins), stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, universal_newlines=True)
        if check.returncode:
            subprocess.check_call([str(python), "-I", "-m", "ensurepip"])
        missing = pins if check.returncode else set(check.stdout.splitlines())
        if missing:
            if vision:
                subprocess.check_call([str(python), "-I", "-c",
                    "import sys; sys.exit(0 if (3,10) <= sys.version_info[:2] <= (3,12) else "
                    "'The automatic CPU vision install needs Python 3.10–3.12. "
                    "You can also pass --vision-python with an existing compatible environment.')"])
                cpu_pins = sorted(p for p in missing if p.startswith(("torch==", "torchvision==")))
                if (cpu_pins and sys.platform in ("win32", "linux")
                        and platform.machine().lower() in ("amd64", "x86_64")
                        and not os.getenv("PIP_NO_INDEX") and not os.getenv("PIP_FIND_LINKS")):
                    subprocess.check_call(pip + ["install", "--index-url", "https://download.pytorch.org/whl/cpu"] + cpu_pins)
            print("Installing SeeMore's pinned dependencies.", flush=True)
            subprocess.check_call(pip + ["install"] + [item for path in requirements for item in ("-r", str(path))])
    return str(python)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--list", action="store_true", help="List serial ports and their USB details")
    mode.add_argument("--serial", help="Base station port, e.g. COM4 or /dev/ttyACM0")
    ml = parser.add_mutually_exclusive_group()
    ml.add_argument("--vision", action="store_true", help="Install and reuse the CPU gauge detector and reader")
    ml.add_argument("--vision-python", type=Path, help="Use an existing ML environment's Python executable")
    parser.add_argument("--host", default="127.0.0.1", help="Server bind address (default: this computer)")
    parser.add_argument("--port", type=int, default=8765, help="Server port (default: 8765)")
    args = parser.parse_args()
    try:
        if args.vision_python:
            # Keep the venv path: resolving its symlink can select the system interpreter.
            python = os.path.abspath(str(args.vision_python.expanduser()))
            subprocess.check_call([python, "-E", "-s", "-B", "-c",
                                   "import cv2, numpy, serial, torch, torchvision, ultralytics, sys; "
                                   "ultralytics.YOLO(sys.argv[1], task='pose')",
                                   str(APP.parent / "MLGaugeReader" / "best.pt")])
        else:
            python = app_python(vision=args.vision)
    except (OSError, subprocess.CalledProcessError) as exc:
        print("Could not prepare SeeMore's Python environment: {}".format(exc), file=sys.stderr)
        if (sys.platform.startswith("linux") and isinstance(exc, subprocess.CalledProcessError)
                and ("venv" in exc.cmd or "ensurepip" in exc.cmd)):
            print("Ubuntu needs the python3-venv package for your Python version.", file=sys.stderr)
        return 1
    if args.list:
        command = [python, "-I", "-m", "serial.tools.list_ports", "-v"]
    else:
        command = [python, "-E", "-s", str(APP / "server.py"), "--serial", args.serial,
                   "--host", args.host, "--port", str(args.port)]
    if os.name != "nt":
        os.execv(python, command)
    # Keep Windows shells waiting on the launcher. Ctrl+C reaches both console processes.
    with subprocess.Popen(command) as child:
        try:
            return child.wait()
        except KeyboardInterrupt:
            try:
                return child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.terminate()
                return child.wait()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
