#!/usr/bin/env python3
"""SeeMore terminal: talk to the base station and save images it receives.

    pip3 install pyserial
    python3 seemore_term.py                 # finds the base station's USB port by itself
    python3 seemore_term.py /dev/cu.usbmodem101

Type JSON commands and press Enter, same as the Arduino Serial Monitor (close that first:
only one program can hold the port). Images from {"cmd":"img",...} are saved to ./images/
and the long base64 text is hidden.
"""
import base64, glob, json, os, sys, threading, time

try:
    import serial
except ImportError:
    sys.exit("pyserial is missing: run  pip3 install pyserial")

def find_port():
    ports = sorted(glob.glob("/dev/cu.usbmodem*") + glob.glob("/dev/ttyACM*") + glob.glob("/dev/ttyUSB*"))
    if not ports:
        sys.exit("No base station found. Plug it in, or give the port, e.g. /dev/cu.usbmodem101")
    return ports[0]

def handle_line(line, outdir):
    """Returns the text to show for one line from the base station."""
    if not line.startswith("< {") or '"jpg":"' not in line:
        return line
    body, _, tail = line[2:].rpartition("}")
    try:
        msg = json.loads(body + "}")
    except ValueError:
        return line[:200] + "...  (could not parse image line)"
    data = base64.b64decode(msg.pop("jpg"))
    os.makedirs(outdir, exist_ok=True)
    path = os.path.join(outdir, time.strftime("img%Y%m%d-%H%M%S") + f"_{msg.get('img', 0)}.jpg")
    with open(path, "wb") as f:
        f.write(data)
    msg["saved"] = path
    return "< " + json.dumps(msg, separators=(",", ":")) + tail

def main():
    port = sys.argv[1] if len(sys.argv) > 1 else find_port()
    outdir = os.path.join(os.getcwd(), "images")
    ser = serial.Serial(port, 115200, timeout=0.2)
    print(f"Connected to {port}. Images go to {outdir}. Ctrl-C to quit.")

    def reader():
        buf = b""
        while True:
            buf += ser.read(4096)
            while b"\n" in buf:
                raw, buf = buf.split(b"\n", 1)
                print(handle_line(raw.decode(errors="replace").rstrip("\r"), outdir), flush=True)

    threading.Thread(target=reader, daemon=True).start()
    try:
        for cmd in sys.stdin:
            cmd = cmd.strip()
            if cmd:
                ser.write((cmd + "\n").encode())
    except KeyboardInterrupt:
        pass

if __name__ == "__main__":
    main()
