# SeeMore setup app

Use a laptop or phone browser to aim the cameras, choose a detected gauge and read its value. The Python app runs on the PC or Jetson plugged into the base Heltec. The base talks to the camera head over LoRa.

## Run on a laptop

From the repository root, run the following commands. Use `python3` on Linux and macOS. The first command lists serial devices and prepares a local environment with pySerial and Pillow.

```sh
python setup-app/launch.py --list
python setup-app/launch.py --vision --serial COM4
```

Replace `COM4` with your base station port. If both Heltecs are connected and you cannot tell them apart, compare the list with just the base plugged in. Close Arduino Serial Monitor or any other app holding that port. Power the camera head separately for the demo and keep the motor supply connected.

For detection and readings, use Python 3.10, 3.11 or 3.12. On Windows, `py -3.12` can select that interpreter. On first use, `--vision` installs the CPU inference packages in their own environment under `setup-app`, such as `.venv-vision-312` for Python 3.12. Allow time, disk space and internet access for the PyTorch download. Later launches with the same command reuse the installation offline. For camera aiming and previews alone, omit `--vision`. If the team has already prepared an ML environment, use `--vision-python /path/to/env/bin/python` in place of `--vision` (on Windows, use its `Scripts/python.exe`).

On Ubuntu, the foreground launcher needs permission to open the serial port. See the [USB access instructions](../Firmware/README.md#2-upload-each-role) if the app reports **Permission denied**. The Jetson service installer grants serial access to the service automatically.

Open the [camera console](http://127.0.0.1:8765/). **Node online** means the camera answered over the radio. An advancing **Last frame** time confirms image transfer. **Ctrl+C** in the terminal stops the app.

## Pair the radios and switch encryption

For a fresh pair, follow the [firmware and USB provisioning guide](../Firmware/README.md). Pairing requires both physical USB connections. Once paired, the server needs only the base USB connection. Moving a paired base from a laptop to a Jetson preserves the pairing.

**Encrypt LoRa traffic** switches between AES-128-CCM and readable radio traffic. Both settings authenticate commands, replies, and JPEG chunks and reject replayed packets. The switch waits for the camera to confirm the change. Restarting the base restores encryption. The laptop generates the key and keeps no key file. The boards store it in unencrypted flash on this prototype.

## Run on the Jetson

Use these commands on the Jetson, either at its terminal or through SSH. Clone or copy the whole repository there, connect the paired base to a USB host port, and power the camera. The bench deployment was verified on a Jetson Orin Nano with Ubuntu and Python 3.10. If Ubuntu reports that it cannot create a virtual environment, install `python3-venv` with `sudo apt install python3-venv`, then rerun the installer.

From the repository root, list the USB devices and install the service with CPU gauge detection.

```sh
ls -l /dev/serial/by-id/
bash setup-app/install-jetson.sh --vision /dev/serial/by-id/YOUR_BASE_STATION
```

Replace the final argument with your base's full path. Run the installer as your regular Jetson user. It creates a private environment, verifies the bundled model, then uses sudo to start the `seemore-console` service at boot. The automatic CPU installation targets Python 3.10–3.12. For a first installation of camera control alone, omit `--vision`. Keep the checkout at its installed location. After updating the checkout, rerun the installer. A service previously configured for vision keeps its ML interpreter on a plain rerun.

On an offline Jetson with a preloaded environment, or a Jetson with a working JetPack CUDA build of PyTorch, pass that environment's Python as an absolute path. This uses its installed packages directly. For example, a Python 3.10 CPU installation on the team’s Jetson uses the following command.

```sh
bash setup-app/install-jetson.sh --vision-python "$HOME/.local/share/seemore-console/vision-cpu-310/bin/python" /dev/serial/by-id/YOUR_BASE_STATION
```

To install from a local wheel collection instead, supply all wheels for the Jetson's Linux ARM64 architecture and Python version, including dependencies, and run `PIP_NO_INDEX=1 PIP_FIND_LINKS=/path/to/wheels bash setup-app/install-jetson.sh --vision /dev/serial/by-id/YOUR_BASE_STATION`.

Run `hostname -I` on the Jetson and open `http://<Jetson-LAN-IP>:8765/` on a laptop on the same trusted network. The service listens on the Jetson's network interfaces. Anyone who can reach the console can view the camera and operate the motors. Radio encryption applies to the Heltec-to-Heltec link.

| Task | Command on the Jetson |
| --- | --- |
| Stop until the next boot | `sudo systemctl stop seemore-console` |
| Start now | `sudo systemctl start seemore-console` |
| Stop and disable startup | `sudo systemctl disable --now seemore-console` |
| Check service status | `systemctl status seemore-console` |
| Read recent logs | `journalctl -u seemore-console -n 40 --no-pager` |

## Aim and select a gauge

1. Choose **Wide** to see the surrounding area. Select **1°** for the first move, then tap an arrow. Wait for the head to settle and a new image to arrive. Choose **Telephoto** if the dial looks small. Keep the entire scale in frame.
2. With vision enabled, the app looks for dials in each settled frame from either lens. Click the box around your dial or its numbered gauge button. Check the location visually. A box score describes the detector’s confidence that the area contains a gauge.
3. Choose **Set scale & save**. Name the gauge and enter the values at the left and right ends of the scale and its unit. For a dial that runs from 100 down to 0, enter **100** for the left endpoint and **0** for the right. The panel shows the value and the image dimensions and byte count used for that reading.
4. If the dial briefly disappears, the panel holds its calibration and resumes readings when exactly one dial matches its previous position. After a move, lens change or restart, choose the name under **Saved gauges**, click **Use gauge**, then click the dial’s box. You can also select the box first. The Jetson stores named gauges in the service account’s `~/.local/share/seemore-console/gauges.sqlite3` by default and shares them across browsers. If a dial remains too small to read, try the telephoto lens with the whole scale in view.

**Last frame** identifies the last usable preview. Wide uses a 240-pixel long edge at JPEG quality 40 and telephoto uses 288 pixels at quality 45 during aiming. Selecting a dial requests a full-field 320-pixel image at quality 75 from the camera. More detail takes longer to transmit. If an image exceeds the camera’s JPEG buffer, the app resumes the aiming quality. In an uncropped request, `frame_info.crop` reports the source dimensions decoded on the camera head.

The app waits at least 1.4 seconds after the last camera reply before requesting a wide image. On the bench, requesting a wide capture roughly 50 milliseconds after a status reply repeatedly produced uniformly black images or a camera-side JPEG error. The longer interval restored image detail. The wait applies only when scheduling a wide capture.

Within a stationary view the browser smooths small exposure changes. Inference and the JPEG endpoint use the original camera pixels. When the camera returns an unusable black image, the app shows a retry status and withholds gauge readings until a usable capture arrives. **Pause updates** pauses further image requests.

The firmware estimates angles from motor steps relative to power-up. Its travel limits are software limits, and the physical limit-switch inputs are disabled in this build. Keep the head and cables in view. **Stop** sends a deceleration command when the current radio transfer finishes.

## Enable the optional gauge reading

The repository ships the team's [reader, compressor and trained weights](../MLGaugeReader/). The host uses one pose-model pass on the JPEG received over LoRa. It reads the selected dial from its verified scale marks and the visible needle in those same pixels. The separate 2,048-byte compressor is available for offline training experiments.

The model estimates the pivot, tip and two scale marks. The reader checks for a continuous light or dark needle with visible contrast on both sides and refines its direction from those pixels. If competing directions fit the image, the panel withholds the value and keeps the saved scale. A small or blurry dial can also be difficult to read. The bundled model comes from a telephoto training run.

For a custom model or a preconfigured environment, run `python setup-app/server.py --serial COM4 --weights /path/to/best.pt` directly in that environment. Replace `COM4` with the base's device path on Linux. The bundled checkpoint uses Ultralytics 8.4.190. The environment also needs pySerial, OpenCV, NumPy and compatible PyTorch and torchvision builds. Stop an existing service before a foreground session so it releases the USB and HTTP ports. Press **Ctrl+C** to end that session, then run `sudo systemctl start seemore-console` to resume the installed service.
