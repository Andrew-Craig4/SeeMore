"""List serial ports or run SeeMore using a private Python environment."""

import argparse
import errno
import os
from pathlib import Path
import subprocess
import sys
import time


APP = Path(__file__).resolve().parent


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


def app_python():
    requirements = APP / "requirements.txt"
    pins = {line.partition("#")[0].strip().lower()
            for line in requirements.read_text(encoding="utf-8").splitlines()}
    pins.discard("")
    env = APP / ".venv"
    env.mkdir(exist_ok=True)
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
        check = subprocess.run(pip + ["freeze", "--local"], stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, universal_newlines=True)
        if check.returncode:
            subprocess.check_call([str(python), "-I", "-m", "ensurepip"])
        if check.returncode or not pins.issubset(check.stdout.lower().splitlines()):
            print("Installing SeeMore's pinned dependencies.", flush=True)
            subprocess.check_call(pip + ["install", "-r", str(requirements)])
    return str(python)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--list", action="store_true", help="List serial ports and their USB details")
    mode.add_argument("--serial", help="Base station port, e.g. COM4 or /dev/ttyACM0")
    parser.add_argument("--host", default="127.0.0.1", help="Server bind address (default: this computer)")
    parser.add_argument("--port", type=int, default=8765, help="Server port (default: 8765)")
    args = parser.parse_args()
    try:
        python = app_python()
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
