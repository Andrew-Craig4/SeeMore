# SeeMore

Use a browser to aim a pan-and-tilt camera at an analog gauge and receive images over LoRa. The laptop or Jetson connects by USB to the **base Heltec**. The **camera Heltec** controls the motors and the wide and telephoto lenses.

## Run the team's already-paired kit

Power the camera head and connect the base Heltec to the computer with a USB data cable. Close any serial monitor using the base. The kit remembers its pairing across power cycles.

1. Install Python 3.8+ and get the code with `git clone https://github.com/Andrew-Craig4/SeeMore.git`. You can also download and extract the ZIP from GitHub's **Code** menu.
2. Open a terminal in the extracted repository, the folder containing this README. On Windows, run:

   ```powershell
   python setup-app/launch.py --list
   python setup-app/launch.py --serial COM4
   ```

   Replace `COM4` with the port for **your base**. On Linux or macOS use `python3` and the device path printed by `--list`. The launcher installs pySerial into a local environment on first use. That first run needs internet access.
3. Open the [camera console](http://127.0.0.1:8765/). Look for **Node online**, **Encrypt LoRa traffic · On**, and a new **Last frame** time. Switch to **Telephoto** to see the second lens. To end a foreground session, press **Ctrl+C** in the terminal.

| What you have | Where to start |
| --- | --- |
| A Jetson already running the demo | Open `http://<Jetson-LAN-IP>:8765/` in a browser on the same trusted network. On the Jetson, `hostname -I` lists its addresses and `sudo systemctl start seemore-console` starts a stopped demo. |
| A Jetson you want to set up | Use the [one-command Jetson service installer](setup-app/README.md#run-on-the-jetson). It starts the server at boot and grants the service access to the base USB port. |
| New or replacement Heltecs | Follow [build, flash, and USB pairing](Firmware/README.md). The sketches and radio settings are specific to the WiFi LoRa 32 V4 R8. |
| A gauge to register | [Aim the head and select the dial](setup-app/README.md#aim-and-select-a-gauge). Automatic reading also requires the vision team's trained weights. |
| Just a laptop, with no boards | Start the console with an example port to explore the interface. It shows the disconnected state until a base and camera are available. Firmware compilation also works without hardware. |

## Project files

- [Setup app](setup-app/) — browser UI, USB controller, lens selection, gauge selection and optional vision integration.
- [Firmware](Firmware/) — both Heltec sketches, image compression and transfer, authenticated radio protocol, and USB provisioning tool.
- [Offline compression for training images](training/compression/README.md) — turn gauge photos into the grayscale JPEGs used by the wide-angle preview or the telephoto gauge reader.
- [Gauge reader](JetsonGaugeDetection) — the team's Python implementation. See [enabling automatic readings](setup-app/README.md#enable-the-optional-gauge-reading) for the required model.
- [LoRa receive](LoRaCodeRx/) and [transmit](LoRaCodeTx/) examples and the [original Arduino toolchain notes](docs/arduino-toolchain.md) document the earlier bring-up work.
