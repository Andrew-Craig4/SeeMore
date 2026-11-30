# Set up the two SeeMore radios

The **base station** plugs into the computer running the setup app and relays commands and images over LoRa. The **camera node** rides on the head and drives the two cameras and motors. Both boards are Heltec **WiFi LoRa 32 V4 R8**, but each runs a different sketch. Label the two boards before programming them. Attach a 915 MHz antenna to each board before applying power.

## 1. Install the tools and build both sketches

Use Python 3 and Arduino CLI on the computer you will use to program the boards. The project build used Arduino CLI **1.6.0**. On Windows the helper also finds the CLI bundled with a standard Arduino IDE 2 installation. For other installations, put the executable on your `PATH` or pass its path before the action, for example `python Firmware/tools/setup_firmware.py --cli "/path/to/arduino-cli" build`. [Arduino CLI 1.6.0 downloads](https://github.com/arduino/arduino-cli/releases/tag/v1.6.0)

From the root of this repository, run the following commands. Use `python3` wherever your system uses that command for Python 3.

```shell
python Firmware/tools/setup_firmware.py install
python Firmware/tools/setup_firmware.py build
```

`install` downloads the pinned board package and libraries into the Arduino CLI's configured directories. `build` compiles both sketches with the copy of `SeeMoreSecure` in this repository. Both steps work with the boards disconnected.

## 2. Upload each role

Connect the **base** by itself with a USB data cable. In Arduino IDE open **Tools → Port**, or run `arduino-cli board list`, and note which port appeared. Close any Serial Monitor, SeeMore terminal, or setup app using that port. The first command below writes the base firmware. Repeat the port check with the **camera** board and use the second command. Substitute your actual ports. Windows often assigns names such as `COM4` and `COM6`. On Linux they may be `/dev/ttyACM0` and `/dev/ttyACM1`.

```shell
python Firmware/tools/setup_firmware.py upload base --port COM4
python Firmware/tools/setup_firmware.py upload camera --port COM6
```

Each upload builds the selected sketch and programs the specified board with full-chip erase disabled. If a port changes after a reset, identify it again by connecting one board at a time. Leave the name labels on the boards so the same roles are easy to identify during pairing.

On Ubuntu, if an upload or pairing command reports **Permission denied**, run `ls -l /dev/ttyACM0` with your actual device. If the port belongs to the `dialout` group, run `sudo usermod -aG dialout "$USER"`, then sign out and back in before retrying.

## 3. Pair the radios over USB

Connect **both** boards to the same computer with USB data cables. During USB setup, disconnect any separate 5 V feed to the Heltec board's `5V` header. The camera bench rig uses a separate motor supply with a common ground. The uploader and Serial Monitor must have released both ports.

From the repository root, list the USB ports with the setup-app launcher. This also prepares the app's virtual environment with pySerial.

```shell
python setup-app/launch.py --list
```

Run the pairing command for your operating system, substituting the two ports you identified.

```powershell
.\setup-app\.venv\Scripts\python.exe Firmware/tools/provision_pair.py --base COM4 --camera COM6
```

```shell
setup-app/.venv/bin/python Firmware/tools/provision_pair.py --base /dev/ttyACM0 --camera /dev/ttyACM1
```

If you already have an active Python virtual environment for this project, you can instead install `pyserial==3.5` in it and run the pairing helper with that environment's Python. The tool checks both firmware roles and chip IDs, generates one random key and waits for a save confirmation from each board. The key persists across power cycles. To replace a board, rotate the key, or recover after an interrupted save, connect both intended boards and rerun the pairing command with `--replace`. This creates a fresh key for the pair. Keep both boards powered until you see **Both boards confirmed the new pairing.**

## 4. Verify the link

Keep the camera head powered. Connect the **base's USB data cable** to the computer that will run the setup app. For a quick check, open the base port in Arduino Serial Monitor at **115200** with **New Line** selected and send the following status command.

```json
{"id":1,"cmd":"status"}
```

Look for the camera's reply on a line beginning with `<`. It should echo `"id":1` with `"ok":true`. The `wide` and `tele` fields show which cameras the node detects. The `enc` field reports the current radio encryption mode. This check leaves the head stationary. Close Serial Monitor before opening the setup app on the same port. [Camera console instructions](../setup-app/README.md)

## Using Arduino IDE for builds and uploads

1. In **Preferences → Additional boards manager URLs**, add `https://resource.heltec.cn/download/package_heltec_esp32_index.json`. Install **Heltec ESP32 Series Dev-boards 3.3.8** in Boards Manager.
2. In Library Manager install the versions in the table below. The CLI install step can also do this if the CLI and IDE share the same sketchbook. Copy [SeeMoreSecure](libraries/SeeMoreSecure) into the IDE sketchbook's `libraries` directory so the path ends in `libraries/SeeMoreSecure/library.properties`. Use the repository copy again after updating the firmware.
3. Open [BaseStation](BaseStation/BaseStation.ino) or [CameraNode](CameraNode/CameraNode.ino). Select **WiFi LoRa 32(V4 R8)**, **OPI PSRAM**, **Hardware CDC and JTAG**, **USB CDC On Boot → Enabled**, **UART0 / Hardware CDC**, **Upload Speed → 921600**, **LoRaWAN Region → REGION_US915**, and **Erase All Flash Before Sketch Upload → Disabled**.
4. Select the matching USB port. Recheck the board name and region after selecting the port, then choose **Verify** or **Upload** for that sketch. Pair over USB using step 3 above.

| Arduino library | Version |
| --- | --- |
| Heltec ESP32 Dev-Boards | 2.1.6 |
| ArduinoJson | 7.4.3 |
| AccelStepper | 1.64.0 (library properties show 1.64) |
| JPEGDEC | 1.8.5 |
| Adafruit BusIO | 1.17.4 |
| Adafruit GFX Library | 2.0.0 |
| heltec-eink-modules | 4.6.0 |
