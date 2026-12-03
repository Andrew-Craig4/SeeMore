#!/usr/bin/env bash
set -euo pipefail

usage() {
  echo "Usage: bash setup-app/install-jetson.sh [--vision | --vision-python /absolute/path/to/python] /dev/serial/by-id/BASE-STATION" >&2
  echo "You may also use the fixed USB socket's /dev/serial/by-path/ entry." >&2
}

vision_mode=keep
runner=
serial=
while (( $# )); do
  case "$1" in
    --help) usage; exit 0 ;;
    --vision) [[ "$vision_mode" == keep ]] || { usage; exit 2; }; vision_mode=install ;;
    --vision-python)
      [[ "$vision_mode" == keep && "${2:-}" == /* ]] || { usage; exit 2; }
      vision_mode=existing; runner=$2; shift ;;
    -*) usage; exit 2 ;;
    *) [[ -z "$serial" ]] || { usage; exit 2; }; serial=$1 ;;
  esac
  shift
done
case "${serial%/*}" in
  /dev/serial/by-id|/dev/serial/by-path) ;;
  *) usage; exit 2 ;;
esac
name=${serial##*/}
if [[ -z "$name" || "$name" == . || "$name" == .. ]]; then
  usage; exit 2
fi
if (( EUID == 0 )); then
  echo "Run as the Jetson account that will own the app. The installer invokes sudo for systemd." >&2
  exit 1
fi

app_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
owner=$(id -un)
venv="$HOME/.local/share/seemore-console/venv"
unit=seemore-console.service
unit_path="/etc/systemd/system/$unit"
marker='# Managed by SeeMore setup-app/install-jetson.sh'
work=$(mktemp -d)
trap 'rm -f -- "$work/unit" "$work/previous"; rmdir -- "$work"' EXIT

for file in server.py controller.py gauge_store.py preview_profiles.py preview_quality.py vision.py launch.py requirements.txt static/index.html static/app.js static/style.css; do
  [[ -f "$app_dir/$file" ]] || { echo "Missing app file: $file" >&2; exit 1; }
done
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 8) else "Python 3.8 or newer is required.")'
getent group dialout >/dev/null || { echo "The Linux serial-access group dialout is missing." >&2; exit 1; }
# Query the system manager before creating anything on a non-systemd machine.
systemctl show --property=Version --value >/dev/null
fragment=$(systemctl show --property=FragmentPath --value "$unit" || true)
dropins=$(systemctl show --property=DropInPaths --value "$unit" || true)
if [[ -L "$unit_path" || -n "$dropins" || -n "$fragment" && "$fragment" != "$unit_path" ]]; then
  echo "Review the existing unit or its overrides before installing: $unit" >&2
  exit 1
fi
if [[ -e "$unit_path" ]]; then
  if [[ ! -f "$unit_path" ]] || ! grep -Fxq "User=$owner" "$unit_path" ||
     ! grep -Fxq 'Description=SeeMore camera setup console' "$unit_path" ||
     { ! grep -Fxq "$marker" "$unit_path" &&
       ! grep -Eq '^ExecStart=/usr/bin/python3 -B -u /[^[:cntrl:]]*/setup-app/server\.py --serial /dev/[^[:cntrl:]]* --host 0\.0\.0\.0 --port 8765[[:space:]]*$' "$unit_path"; }; then
    echo "The existing $unit is not a recognized SeeMore installation for $owner." >&2
    exit 1
  fi
  cp -- "$unit_path" "$work/previous"
  if [[ "$vision_mode" == keep ]]; then
    runner=$(sed -n 's/^# Vision interpreter: //p' "$work/previous")
    if [[ -n "$runner" ]]; then vision_mode=existing; fi
  fi
fi

if [[ "$vision_mode" != existing ]]; then
  if [[ "$vision_mode" == install ]]; then
    version=$(python3 -c 'import sys; print("%d%d" % sys.version_info[:2])')
    venv="$HOME/.local/share/seemore-console/vision-cpu-$version"
  fi
  python3 -B - "$app_dir" "$venv" "$vision_mode" <<'PY'
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from launch import app_python
app_python(vision=sys.argv[3] == "install", env=Path(sys.argv[2]))
PY
  runner="$venv/bin/python"
fi
[[ "$runner" == /* && -x "$runner" ]] || { echo "Missing service Python interpreter: $runner" >&2; exit 1; }
if [[ "$vision_mode" != keep ]]; then
  "$runner" -B - "$app_dir" <<'PY'
import sys
from pathlib import Path
import cv2, numpy, serial, torch, torchvision, ultralytics
app = Path(sys.argv[1])
for name in ("GaugeReader", "best.pt"):
    if not (app.parent / "MLGaugeReader" / name).is_file():
        sys.exit("Copy the repository's MLGaugeReader directory next to setup-app.")
ultralytics.YOLO(str(app.parent / "MLGaugeReader" / "best.pt"), task="pose")
print("Verified SeeMore gauge model with Ultralytics " + ultralytics.__version__)
PY
fi
"$runner" -B "$app_dir/server.py" --help >/dev/null

python3 - "$app_dir" "$runner" "$serial" "$owner" "$marker" "$vision_mode" >"$work/unit" <<'PY'
import hashlib
import sys
from pathlib import Path

app, runner, serial, owner, marker, vision_mode = sys.argv[1:]
if any(ord(c) < 32 or ord(c) == 127 for value in sys.argv[1:] for c in value):
    sys.exit("Paths and account names must be free of control characters.")
def argument(value):
    return '"' + value.replace('\\', '\\\\').replace('"', '\\"').replace('%', '%%').replace('$', '$$') + '"'

digest = hashlib.sha256()
for name in ('server.py', 'controller.py', 'gauge_store.py', 'preview_profiles.py', 'preview_quality.py', 'vision.py', 'requirements.txt'):
    digest.update((Path(app) / name).read_bytes())
print(marker)
if vision_mode != 'keep':
    print('# Vision interpreter: ' + runner)
    for name in ('GaugeReader', 'best.pt'):
        digest.update((Path(app).parent / 'MLGaugeReader' / name).read_bytes())
print('# App version: ' + digest.hexdigest())
print('[Unit]\nDescription=SeeMore camera setup console\nAfter=network.target')
print('[Service]\nType=simple\nUser=' + owner + '\nSupplementaryGroups=dialout')
args = [runner, '-B', '-u', app + '/server.py', '--serial', serial,
        '--host', '0.0.0.0', '--port', '8765']
print('ExecStart=/usr/bin/env ' + ' '.join(map(argument, args)))
print('NoNewPrivileges=yes\nUMask=0077\nRestart=on-failure\nRestartSec=3\n[Install]\nWantedBy=multi-user.target')
PY

wait_for_console() {
  # Match the listening socket to the service PID. Another web server can own 8765.
  python3 - "$unit" <<'PY'
import os
import subprocess
import sys
import time
from pathlib import Path

deadline = time.monotonic() + 15
while time.monotonic() < deadline:
    result = subprocess.run(['systemctl', 'show', '-p', 'MainPID', '--value', sys.argv[1]],
                            stdout=subprocess.PIPE, universal_newlines=True)
    pid = result.stdout.strip()
    if result.returncode == 0 and pid.isdigit() and int(pid) > 1:
        proc = Path('/proc') / pid
        try:
            sockets = {os.readlink(str(fd)) for fd in (proc / 'fd').iterdir()}
            for line in (proc / 'net/tcp').read_text().splitlines()[1:]:
                fields = line.split()
                if (fields[1].endswith(':%04X' % 8765) and fields[3] == '0A'
                        and 'socket:[' + fields[9] + ']' in sockets):
                    sys.exit(0)
        except (FileNotFoundError, PermissionError):
            pass
    time.sleep(0.3)
sys.exit("SeeMore did not listen on port 8765. Check journalctl -u " + sys.argv[1])
PY
}

# A package download may have taken some time. Recheck the unit before writing.
if [[ -L "$unit_path" ]] || { [[ -f "$work/previous" ]] && ! cmp -s "$unit_path" "$work/previous"; } ||
   { [[ ! -f "$work/previous" ]] && [[ -e "$unit_path" ]]; }; then
  echo "The service file changed during installation. Rerun to inspect its current state." >&2
  exit 1
fi
was_active=false; was_enabled=false
if systemctl is-active --quiet "$unit"; then was_active=true; fi
if systemctl is-enabled --quiet "$unit"; then was_enabled=true; fi

activate() {
  if cmp -s "$work/previous" "$work/unit"; then
    sudo systemctl start "$unit" || return 1
  else
    sudo install -o root -g root -m 0644 -- "$work/unit" "$unit_path" || return 1
    sudo systemctl daemon-reload || return 1
    sudo systemctl restart "$unit" || return 1
  fi
  wait_for_console || return 1
  sudo systemctl enable "$unit"
}

sudo -v
if ! activate; then
  sudo systemctl stop "$unit" || true
  if ! "$was_enabled"; then sudo systemctl disable "$unit" || true; fi
  if [[ -f "$work/previous" ]]; then
    sudo install -o root -g root -m 0644 -- "$work/previous" "$unit_path"
    sudo systemctl daemon-reload
    if "$was_enabled"; then sudo systemctl enable "$unit"; fi
    if "$was_active"; then sudo systemctl start "$unit"; fi
    echo "The previous SeeMore unit configuration was restored." >&2
  elif cmp -s "$work/unit" "$unit_path"; then
    sudo rm -- "$unit_path"
    sudo systemctl daemon-reload
  fi
  exit 1
fi
echo "SeeMore is running. Open http://<Jetson-LAN-IP>:8765 on the same trusted network."
echo "Service logs: journalctl -u $unit -n 30 --no-pager"
if [[ ! -e "$serial" ]]; then echo "Waiting for the base station at $serial."; fi
