# SeeMore setup app

Use a laptop or phone browser to aim the camera head and mark a gauge in its latest grayscale image. The app runs locally on your PC or Jetson and uses the existing image-capable SeeMore firmware. The computer talks to the base-station Heltec over USB, and the base station talks to the camera head over LoRa.

## Run on a laptop

From the repository root, run the following commands. Use `python3` on Linux and macOS. The first command lists serial devices and prepares a local environment with pySerial.

```sh
python setup-app/launch.py --list
python setup-app/launch.py --serial COM4
```

Replace `COM4` with your base station port. If both Heltecs are connected and you cannot tell them apart, compare the list with just the base plugged in. Close Arduino Serial Monitor or any other app holding that port. Power the camera head separately for the demo and keep the motor supply connected.

On Ubuntu, the foreground launcher needs permission to open the serial port. See the [USB access instructions](../Firmware/README.md#2-upload-each-role) if the app reports **Permission denied**. The Jetson service installer grants serial access to the service automatically.

Open the [camera console](http://127.0.0.1:8765/). **Node online** means the camera answered over the radio. An advancing **Last frame** time confirms image transfer. **Ctrl+C** in the terminal stops the app.

## Pair the radios and switch encryption

For a fresh pair, follow the [firmware and USB provisioning guide](../Firmware/README.md). Pairing requires both physical USB connections. Once paired, the server needs only the base USB connection. Moving a paired base from a laptop to a Jetson preserves the pairing.

**Encrypt LoRa traffic** switches between AES-128-CCM and readable radio traffic. Both settings authenticate commands, replies, and JPEG chunks and reject replayed packets. The switch waits for the camera to confirm the change. Restarting the base restores encryption. The laptop generates the key and keeps no key file. The boards store it in unencrypted flash on this prototype.

## Run on the Jetson

Use these commands on the Jetson, either at its terminal or through SSH. Clone or copy the whole repository there, connect the paired base to a USB host port, and power the camera. The bench deployment was verified on a Jetson Orin Nano with Ubuntu and Python 3.10. If Ubuntu reports that it cannot create a virtual environment, install `python3-venv` with `sudo apt install python3-venv`, then rerun the installer.

From the repository root:

```sh
ls -l /dev/serial/by-id/
bash setup-app/install-jetson.sh /dev/serial/by-id/YOUR_BASE_STATION
```

Replace the final argument with the full path for your base from the first command. Run the installer as your regular Jetson user. It uses sudo to install and start the `seemore-console` system service. Keep the checkout in its installed location. After updating the checkout, rerun the installer.

Run `hostname -I` on the Jetson and open `http://<Jetson-LAN-IP>:8765/` on a laptop on the same trusted network. The service listens on the Jetson's network interfaces. Anyone who can reach the console can view the camera and operate the motors. Radio encryption applies to the Heltec-to-Heltec link.

| Task | Command on the Jetson |
| --- | --- |
| Stop until the next boot | `sudo systemctl stop seemore-console` |
| Start now | `sudo systemctl start seemore-console` |
| Stop and disable startup | `sudo systemctl disable --now seemore-console` |
| Check service status | `systemctl status seemore-console` |
| Read recent logs | `journalctl -u seemore-console -n 40 --no-pager` |

## Aim and select a gauge

1. Choose **Wide** to find the gauge. Select **1°** for the first move, then tap an arrow to move one axis. Wait for the head and the next image before adjusting again.
2. Choose **Telephoto** and aim until the entire dial is visible. Wait for the head to stop and a fresh telephoto frame to arrive.
3. Choose **Select gauge**. Drag a box around the entire dial, including its outer scale. You can mark the dial before installing the reader or trained weights. A jog, **Stop**, a lens change, or restarting the app clears the target and its scale. Select again when you finish aiming.

**Last frame** shows when the latest still arrived over the radio. Both cameras capture VGA (640 × 480). Wide uses a 240-pixel long edge at JPEG quality 40, and Telephoto uses a 288-pixel long edge at quality 45. **Pause updates** pauses further image requests.

The firmware estimates angles from motor steps relative to power-up. Its travel limits are software limits, and the physical limit-switch inputs are disabled in this build. Keep the head and cables in view. **Stop** sends a deceleration command when the current radio transfer finishes.

## Enable the optional gauge reading

The [team's gauge reader](../JetsonGaugeDetection) is included in this checkout. To get numbers from the dial, obtain the matching **gauge-trained YOLO pose weights** (typically `best.pt`) from the vision team. This repository does not include the trained weights or labeled training dataset. Camera aiming, image transfer, and selecting a dial work immediately with the paired hardware.

Run the server in the vision team's Python environment with pySerial, OpenCV, NumPy, Ultralytics and a PyTorch build compatible with your Jetson. If the boot service is running, stop it first to release the radio and port 8765. From the repository root:

```sh
python3 -m pip install -r setup-app/requirements.txt
python3 setup-app/server.py --serial /dev/serial/by-id/YOUR_BASE_STATION --host 0.0.0.0 --weights /path/to/best.pt
```

The server locates the reader next to the `setup-app` directory. Use `--reader /path/to/JetsonGaugeDetection` to override it. After a foreground session, press **Ctrl+C** and use `sudo systemctl start seemore-console` to return to the installed service.

After selecting a dial, enter its printed minimum, maximum and unit and save the scale. The reader checks only the area inside the box. The gauge panel shows a value when the reader accepts a single detection within the registered range. Multiple detections, an unreadable image, or a flagged result leave the value blank. The current reader reports issues in words and omits a numeric confidence score.
