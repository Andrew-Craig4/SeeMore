# SeeMore

Use a browser to aim a pan-and-tilt camera at an analog gauge and receive images over LoRa. The laptop or Jetson connects by USB to the **base Heltec**. The **camera Heltec** controls the motors and the wide and telephoto lenses.

## Run the team's already-paired kit

Power the camera head and connect the base Heltec to the computer with a USB data cable. Close any serial monitor using the base. The kit remembers its pairing across power cycles.

1. Install Python 3.10, 3.11 or 3.12 for gauge detection and reading. Clone this version with `git clone --branch fix/saved-gauges-camera-readout https://github.com/Andrew-Craig4/SeeMore.git`, or select that branch on GitHub before choosing **Code → Download ZIP**.
2. Open a terminal in the extracted repository, the folder containing this README. On Windows, run:

   ```powershell
   python setup-app/launch.py --list
   python setup-app/launch.py --vision --serial COM4
   ```

   Replace `COM4` with the port for **your base**. On Linux or macOS use `python3` and the device path printed by `--list`. The first vision run downloads CPU inference packages into a local environment. Later runs reuse it offline. For camera aiming and previews alone, omit `--vision`.
3. Open the [camera console](http://127.0.0.1:8765/). Look for **Node online**, **Encrypt LoRa traffic · On**, and a new **Last frame** time. Switch to **Telephoto** to see the second lens. To end a foreground session, press **Ctrl+C** in the terminal.

| What you have | Where to start |
| --- | --- |
| A Jetson already running the demo | Open `http://<Jetson-LAN-IP>:8765/` in a browser on the same trusted network. On the Jetson, `hostname -I` lists its addresses and `sudo systemctl start seemore-console` starts a stopped demo. |
| A Jetson you want to set up | Use the [one-command Jetson service installer](setup-app/README.md#run-on-the-jetson). It starts the server at boot and grants the service access to the base USB port. |
| New or replacement Heltecs | Follow [build, flash, and USB pairing](Firmware/README.md). The sketches and radio settings are specific to the WiFi LoRa 32 V4 R8. |
| A gauge to register | Click its detected box on Wide or Telephoto, choose **Set scale & save**, then enter its name, left endpoint, right endpoint and unit. The scale can increase or decrease. [Aim the head and select the dial](setup-app/README.md#aim-and-select-a-gauge). |
| Just a laptop, with no boards | Start the console with an example port to explore the interface. It shows the disconnected state until a base and camera are available. Firmware compilation also works without hardware. |

## Project files

- [Setup app](setup-app/) — browser UI, USB controller, lens selection, gauge selection and optional vision integration.
- [Firmware](Firmware/) — both Heltec sketches, image compression and transfer, authenticated radio protocol, and USB provisioning tool.
- [Offline compression for training images](training/compression/README.md) — turn gauge photos into the grayscale JPEGs used by the wide-angle preview or the telephoto gauge reader.
- [Gauge reader, compressor and trained model](MLGaugeReader/) — the setup app uses the bundled `best.pt` on the computer attached to the base. [Enable automatic readings](setup-app/README.md#enable-the-optional-gauge-reading).
- [LoRa receive](LoRaCodeRx/) and [transmit](LoRaCodeTx/) examples and the [original Arduino toolchain notes](docs/arduino-toolchain.md) document the earlier bring-up work.
