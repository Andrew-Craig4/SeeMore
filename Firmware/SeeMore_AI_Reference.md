# SeeMore — AI Reference (camera unit, LoRa link, firmware)

**Purpose of this file:** complete technical context for an AI assistant helping the SeeMore team. Optimised for machines: dense, exact, no marketing. If this file conflicts with the code, the code wins; tell the user about the conflict.

**As of:** 2026-11-29 (USB pairing and authenticated LoRa added). Status: Test 1 bench rig. Both cameras and the LoRa link verified working on 2026-11-09. Motor moves partially verified (one brownout reset seen when Heltec and motors shared a 5 V breadboard rail; fix = Heltec on USB, motors on their own supply).

The current sketches are in [CameraNode](CameraNode/) and [BaseStation](BaseStation/). The [firmware setup guide](README.md) covers a fresh installation.

---

## 1. Project in one paragraph

SeeMore is a senior-design (CpE, 5 students, $500 budget) battery-powered pan-tilt camera that turns to face analog pressure/temperature gauges in a plant, photographs them, and sends small crops over its own LoRa link to a base station. The base station (Jetson Nano + a LoRa radio) runs the vision model that reads the gauge and forwards readings to a PLC (Arduino + Ethernet stand-in, Modbus TCP). Differentiators: one unit covers a whole room, readings go straight to a PLC, no plant Wi-Fi needed, reports a fault instead of a wrong number, low cost.

## 2. System architecture (current bench state)

```
[Laptop or Jetson]  --USB serial 115200-->  [Base station: Heltec V4-R8, BaseStation.ino]
                                                     |  LoRa 915 MHz, SF7, BW500, CR4/5
                                                     v
                                     [Camera unit: Heltec V4-R8, CameraNode.ino]
                                       |-- HSPI bus --> Arducam Mega 5MP "tele" (CS GPIO39)
                                       |            \-> Arducam Mega 5MP "wide" (CS GPIO42)
                                       |-- 4 GPIO --> ULN2003 --> 28BYJ-48 PAN  (11.5:1 gearing)
                                       \-- 4 GPIO --> ULN2003 --> 28BYJ-48 TILT (3:1 gearing)
```

- The **setup app** sends JSON to the **base station's USB serial port**. The base authenticates radio traffic and reassembles images. USB service commands beginning with `!SM` stay on the board.
- Everything the setup app can control on the camera unit = the JSON command set in §4. Anything not in §4 does not exist yet in firmware (see §9 for gaps).

## 3. Serial interface of the base station (what the setup app talks to)

- Port: native USB CDC, appears on macOS as `/dev/cu.usbmodemXXXX` (name can change after a reset, e.g. `usbmodem1101` ↔ `usbmodem101`). Baud setting is irrelevant for USB CDC but use 115200.
- **Write:** one JSON object per line, terminated by `\n` (`\r` is ignored). Max 231 bytes per JSON command. Oversize lines are rejected. **Never put two JSON objects on one line** — the camera node parses only the first; the rest is silently dropped.
- Send one command at a time and wait for its reply. The base can hold one pending radio command.
- **Read:** lines printed by the base station:
  - `> <the line you sent>` — echo, printed when the packet is handed to the radio.
  - `< <json>  (rssi <int>, snr <int>)` — a packet received from the camera node. Strip the leading `< ` and the trailing `  (rssi …, snr …)` to get the JSON. RSSI in dBm (−15…−20 on a bench; worse than about −115 is near the limit), SNR in dB.
  - `! tx timeout` — the radio failed to send.
  - `SeeMore base station ready (SF7, 500 kHz). Type a JSON command.` — printed once at boot.
  - `> {"cmd":"resend",...}  (auto)` — the base station itself asking the camera for missing image packets.
  - `< {"evt":"img","img":N,"ok":true,"bytes":B,"pkts":P,"resent":R,"ms":T,"jpg":"<base64 JPEG>"}  (rssi, snr)` — a complete image (can be several KB long). `ok:false,"err":"incomplete","have":H` if packets were still missing after 8 resend rounds. `tools/seemore_term.py` saves these as .jpg.
- Each base pairs with one camera through the wired laptop tool. AES-128-CCM is the power-up default. In the app's encryption-off mode, data is readable over the air and still carries an authentication tag. A paired, authenticated camera status reply reports the current setting in `enc`. See the [pairing workflow](../setup-app/README.md#pair-the-radios-and-switch-encryption).
- Radio is half-duplex. A reply cannot be received while the base station is transmitting. There are **no retries and no acknowledgement at the radio layer**: the app must implement timeouts and resends (see §5).

## 4. JSON command protocol (camera node)

### 4.1 General rules
- Request: `{"id": <int, optional>, "cmd": "<name>", ...args}`. Keys are case-sensitive.
- `id` is echoed in the reply if present and ≥ 0. Use a unique increasing id per request to match replies.
- Every request produces exactly **one** immediate reply, except `move`/`jog`, which also produce a later `{"evt":"done",...}` event.
- Standard reply ("pose reply"): `{"id":N,"ok":true|false,"err":"<text, only if any>","pan":<deg, 0.1 resolution>,"tilt":<deg>,"busy":<bool>}`.
- Unparseable JSON → `{"ok":false,"err":"bad json","pan":..,"tilt":..,"busy":..}` (no id).
- Unknown `cmd` → pose reply with `"ok":false,"err":"unknown cmd"`.
- Replies are queued (max 6; oldest dropped if full) and sent when the radio is free.
- Angles are **output-shaft degrees** (after gearing), relative to the zero set by `zero` or to the position at power-up. There is no absolute position sensing yet: position is dead-reckoned from step counts and is lost on reboot (it resets to 0,0 wherever the head is).

### 4.2 Commands

| cmd | args | effect | reply |
|---|---|---|---|
| `ping` | — | link check | `{"id","ok":true,"ms":<uptime ms>}` |
| `status` | — | report state | `{"id","ok":true,"pan","tilt","busy","lim","limMv","tele":<bool>,"wide":<bool>,"speed":<half-steps/s>,"enc":<bool>}`. `lim` = `"none"` while limit switches are disabled (current build), else `"open"`/`"pan"`/`"tilt"`; `limMv` = −1 when disabled. |
| `move` | `pan`?: number, `tilt`?: number (absolute deg) | start move; either axis may be omitted (that axis keeps its target) | pose reply, `busy:true`; `err:"clipped to soft limit"` if a target exceeded the limits (move still runs, to the limit). Later: done event. |
| `jog` | `pan`?: number, `tilt`?: number (relative deg) | same as move, relative to current position | same as move |
| `stop` | — | decelerate both axes to a halt (uses acceleration, not instant) | pose reply. The done event follows when stopped. |
| `zero` | — | define current position as pan 0, tilt 0 | pose reply; `ok:false,err:"busy"` if moving |
| `speed` | `v`: number (half-steps/s) | set max speed for both axes, clamped 100–1000 (default 800) | pose reply |
| `release` | — | de-energise all coils | pose reply. (Coils are released automatically at the end of every move.) |
| `img` | `cam` (tele/wide), `res` (default `"5MP"`), `x`,`y`,`w`,`h` crop in full-image px (omit = whole frame), `out` longest side 16–320 (default 160), `q` JPEG quality 1–100 (default 35) | capture, crop, resize, grayscale JPEG, **send it** as binary packets | `{"id","ok":true,"img":<id 0-255>,"cam","res","full":<full JPEG bytes>,"crop":[x,y,w,h actually used],"w","h","q","bytes","pkts","ms":[capture,read,decode,encode]}`; errors: camera not found, busy, capture failed, bad jpeg from camera, bad crop, out of memory, decode failed, image too big, lower q. Then the packets; the base station prints one `evt:"img"` line (§3). |
| `resend` | `img`: id, `seq`: [packet numbers] (omit = all) | resend packets of the last image | no reply; `err:"image gone"` if id isn't the last image. Sent automatically by the base station. |
| `snap` | `cam`: `"tele"`(default) \| `"wide"`; `res`: see below (default `"VGA"`) | capture one JPEG into the camera's FIFO and report it. Nothing is transmitted (use `img`). | `{"id","ok":<valid JPEG>,"cam","res","bytes":<JPEG size>,"ms":<capture time>}`; or pose reply with `err:"camera not found"` or `err:"busy"` (refused while moving) |

Resolutions for `snap.res`: `QVGA`(320×240) `VGA`(640×480) `SVGA`(800×600) `HD`(1280×720) `UXGA`(1600×1200) `FHD`(1920×1080) `QXGA`(2048×1536) `5MP`(2592×1944). Unknown strings fall back to VGA. The first capture after a resolution change is taken twice (first frame can be stale), so it takes longer. `snap` blocks the camera node's main loop for the capture time (≈0.1–2 s; 5MP not yet measured): the node cannot receive radio packets during it, so don't send another command until the reply arrives.

Image packets (binary, never start with `{`): byte0 `0xA5`, byte1 image id, bytes2-3 seq (LE), bytes4-5 total packets (LE), then ≤225 JPEG data bytes inside the authenticated radio frame. Camera sends JSON replies first, then packets back-to-back (~105 ms each at SF7/BW500). Base station reassembles, waits until the round should be over (packets_left × 105 ms + 300 ms), then requests up to 40 missing packets per `resend`, max 8 rounds. Measured in a PC simulation of both sketches: 160 px crop ≈ 2–3 KB ≈ 0.7–1.1 s; 240×180 whole-frame preview ≈ 6 KB ≈ 2.5 s; recovers fully at 10–40 % packet loss. Crop pipeline (`imgpipe.h`): full JPEG read from FIFO (8 MHz bursts) into PSRAM → JPEGDEC grayscale decode (crop window to the right image edge, MCU-aligned, because JPEGDEC 1.8.5 corrupts narrower windows; crops can't touch the last partial 16-px MCU row; whole-frame uses 1/2–1/8 DCT scaling) → box resize → own baseline grayscale JPEG encoder. On-board timings not yet measured.

### 4.3 Asynchronous events (no request)

| event | when | payload |
|---|---|---|
| `{"evt":"boot","tele":<bool>,"wide":<bool>}` | camera node (re)started | camera detection results. **An unexpected boot event mid-session = the node rebooted** (usually a brownout from motor current). Position is now 0,0 wherever the head physically is. |
| `{"evt":"done","id":<id of the move/jog that started it>,"pan","tilt","busy":false,"lim"}` | both axes reached target (or stopped) | final pose. If a second move was sent before the first finished, only one done event arrives, carrying the id of the most recent move. |

### 4.4 Example session
```
> {"id":1,"cmd":"ping"}
< {"id":1,"ok":true,"ms":52311}  (rssi -16, snr 13)
> {"id":2,"cmd":"zero"}
< {"id":2,"ok":true,"pan":0,"tilt":0,"busy":false}  (rssi -16, snr 12)
> {"id":3,"cmd":"move","pan":30,"tilt":-10}
< {"id":3,"ok":true,"pan":0,"tilt":0,"busy":true}  (rssi -17, snr 12)
< {"evt":"done","id":3,"pan":30,"tilt":-10,"busy":false,"lim":"none"}  (rssi -17, snr 13)
> {"id":4,"cmd":"snap","cam":"tele","res":"VGA"}
< {"id":4,"ok":true,"cam":"tele","res":"VGA","bytes":38211,"ms":412}  (rssi -16, snr 13)
```
(Numbers illustrative.)

### 4.5 Motion facts the app needs
- Half-steps per motor turn: 64 × 63.68395 ≈ 4075.8. Pan ratio 184/16 = 11.5 → ≈130.2 half-steps per pan degree. Tilt ratio 48/16 = 3 → ≈34.0 half-steps per tilt degree.
- Soft limits: pan ±170°, tilt ±60°.
- Default speed 800 half-steps/s, acceleration 1500 half-steps/s². At 800: pan ≈ 6.1°/s, tilt ≈ 23.5°/s (plus accel ramps). A 60° pan move ≈ 10 s. Above ~900 half-steps/s the 28BYJ-48 may skip steps.
- Pan and tilt move simultaneously; done fires when both finish.
- Gearboxes hold position unpowered, so releasing coils between moves is safe.

## 5. Recommendations for the setup app

- Use a request/response layer: assign `id`, wait for the matching reply with a timeout (≈2 s for most commands; for `snap` ≈5 s; for move completion, timeout = estimated move time from §4.5 + 3 s). Resend on timeout. Commands are idempotent enough to resend except `jog` (resending a jog moves twice) — prefer absolute `move` from the app.
- Treat any `evt:boot` as "position unknown": re-home (currently by having the user point the head straight ahead and sending `zero`).
- Watch RSSI/SNR to show link quality.
- For gauge setup today, the app can: jog/move the head to aim at a gauge, use `img` without a crop (`"out":240,"q":40`) as an aiming preview, then draw a box around the gauge and request `img` with that crop (scale the box from preview pixels to full-image pixels: ×2592/240 for 5MP), and **store (pan, tilt, camera, crop) per gauge on the app side**. Timeout for `img`: reply in ≈5 s, image line ≈ pkts × 0.12 s + 3 s after. The firmware has no stored presets and no schedule yet (§9).
- Keep packets ≤ 255 bytes.

## 6. Hardware

### 6.1 Heltec WiFi LoRa 32 V4-R8, "No Display" option (both camera node and base station)
- ESP32-S3R8 (8 MB octal PSRAM) + external 16 MB flash, SX1262 LoRa radio with KCT8103L PA front end, native USB-C (USB-Serial/JTAG + CDC).
- Internal (not on headers): SX1262 NSS 8, SCK 9, MOSI 10, MISO 11, RST 12, BUSY 13, DIO1 14; LoRa FEM enable 2, PA control 5, FEM power 7 (these three are on headers but owned by the radio). Display I2C 17/18 go only to the empty display connector.
- Heltec's LoRa driver (`LoRaWan_APP.h`, precompiled) uses the **global `SPI` object** on the radio pins. Never call `SPI.begin()` with other pins, and never use a library hard-wired to global `SPI` for other devices.

### 6.2 Header orientation — CRITICAL
With the board **component side up and USB-C on the left**: **top row = J3, bottom row = J2**. Pin 1 of both rows is at the USB end; positions count 1–18 away from USB. Verified 2026-11-09 by bridging top-row positions 5 and 6 → firmware reported GPIO46↔GPIO45. An earlier drawing had the rows swapped; all early wiring was on the wrong row, which is why the cameras failed for hours.

### 6.3 Full header map and Test 1 assignments

J3 (top row):

| pos | pin | Test 1 use |
|---|---|---|
| 1 | GND | ground (camera black, ULN2003 −) |
| 2 | 3V3 (always on) | camera red (bench) |
| 3 | 3V3 | — |
| 4 | GPIO37 | PSRAM — never use |
| 5 | GPIO46 | on-board LED, strapping pin — don't use |
| 6 | GPIO45 | strapping (VDD_SPI) — **must be empty**; anything here at power-up corrupts flash reads (checksum/invalid header boot loop) |
| 7 | GPIO42 | wide camera CS (pin also drives the GNSS power switch; idles HIGH, which suits CS) |
| 8 | GPIO41 | tilt IN1 |
| 9 | GPIO40 | Vext control (switches Ve pins) — board use |
| 10 | GPIO39 | tele camera CS |
| 11 | GPIO38 | camera MISO (shared) |
| 12 | GPIO1 | tilt IN4 (was the limit-switch pin; has a 390k/100k battery-sense divider to GND) |
| 13 | GPIO2 | LoRa FEM — never use |
| 14 | GPIO3 | pan IN1 |
| 15 | GPIO4 | pan IN2 |
| 16 | GPIO5 | LoRa PA — never use |
| 17 | GPIO6 | pan IN3 |
| 18 | GPIO7 | LoRa FEM power — never use |

J2 (bottom row):

| pos | pin | Test 1 use |
|---|---|---|
| 1 | GND | ground |
| 2 | 5V | 5 V input (4.7–6 V). Empty while USB is connected. Later fed by buck U1. |
| 3 | Ve | switched 3.3 V, 500 mA, off in deep sleep (future camera power) |
| 4 | Ve | same |
| 5 | GPIO44 (U0RXD) | tilt IN3 |
| 6 | GPIO43 (U0TXD) | tilt IN2 (toggles during boot ROM prints → firmware sets LOW first thing) |
| 7 | RST | — |
| 8 | GPIO0 | PRG button, strapping — don't use |
| 9–12 | GPIO36/35/34/33 | PSRAM — never use |
| 13 | GPIO47 | camera SCK (shared) |
| 14 | GPIO48 | camera MOSI (shared) |
| 15 | GPIO26 | PSRAM CS — never use |
| 16 | GPIO21 | pan IN4 (display reset on display boards; free here) |
| 17 | GPIO20 | USB D+ — never use (board disappears from USB) |
| 18 | GPIO19 | USB D− — never use |

Zero spare GPIOs in Test 1. The current pin assignments are in [pins.h](CameraNode/pins.h).

### 6.4 Cameras — Arducam Mega 5MP SPI (B0436-class), ×2, NoIR, M12 mount
- Cable colours, left→right at the connector: **red VCC, black GND, white SCK, brown MISO, yellow MOSI, orange CS** (verified 2026-11-09, matches Arducam's documented order).
- Both report sensor ID **0x85** and idle state 0x22.
- Supply 3.3 V or 5 V, 55–154 mA each; ≈100–150 mA each idle (they dominate idle current). Max SPI 8 MHz; firmware uses 4 MHz mode 0.
- Shared SCK/MOSI/MISO, separate CS. Both on one bus works (verified).
- Register protocol (from ArduCAM/Arducam_Mega source, implemented in `arducam.h`): write `[addr|0x80, val]`; read `[addr&0x7F, 0x00, 0x00]` → value is 3rd byte. Reset: write 0x07=0x40, wait idle `(read 0x44 & 0x03) == 0x02`. Sensor ID at 0x40 (0x81–0x87 valid; 0x85 = 5MP). Then write 0x0A=0x78. Format 0x20=0x01 (JPEG). Resolution 0x21 (codes for ID ≥0x85: QVGA 3, VGA 5, SVGA 6, HD 8, UXGA 0x0A, FHD 0x0B, QXGA 0x0C, 5MP 0x0D; legacy IDs ≤0x84 use QVGA 1, VGA 2, HD 4, UXGA 6, FHD 7, QXGA 8, 5MP 9). Capture: 0x04=0x01 (clear), 0x04=0x02 (start), poll 0x44 bit 0x04; length = 0x45 | 0x46<<8 | 0x47<<16. Burst read: send 0x3C, one dummy byte (first burst only), then data. Image settings (not exposed yet): 0x22 brightness, 0x23 contrast, 0x24 saturation, 0x25 EV, 0x26 white balance (0 auto,1 sunny,2 office,3 cloudy,4 home), 0x2A quality (0 high,1 default,2 low); level encoding 0→0, +n→2n−1, −n→2n; wait idle after each write.
- The stock `Arducam_Mega` Arduino library is NOT used: it is hard-wired to global `SPI` (owned by the LoRa radio), calls `SPI.begin()` with default pins from a global constructor, and loops forever if a camera does not answer.

### 6.5 Motors
- 2× 28BYJ-48, 5 V version, stock unipolar, each on its stock ULN2003 board. Half-step sequence (bit0=IN1…bit3=IN4): 0001, 0011, 0010, 0110, 0100, 1100, 1000, 1001.
- ULN2003 inputs accept 3.3 V logic directly. Board "+" = motor 5 V (never from the Heltec), "−" = common ground.
- ≈200 mA (≈1 W) per motor while stepping (measured). Coils de-energised after each move.
- AccelStepper `HALF4WIRE` pin order is IN1, IN3, IN2, IN4: pan `(3, 6, 4, 21)`, tilt `(41, 44, 43, 1)`.
- Gearing (CAD v4.1): pan 16T pinion → 184T ring (11.5:1); tilt 3:1.
- Fallbacks if torque is short: rewire bipolar + TMC2209; last resort NEMA17 100:1 planetary (17HS08-1004S-HG100).

### 6.6 Power
- Bench now: Heltec + both cameras on USB from the laptop (~0.35–0.5 A idle). Motors on a bench 5 V supply (1.5 A limit) with ground tied to Heltec GND. Never feed the Heltec 5V pin and USB at the same time.
- Known failure: Heltec and motors on the same breadboard 5 V rail → the board rebooted at motor start (brownout). Fix used: separate supplies; also recommended 470 µF electrolytic across the motor rail at the ULN2003 boards.
- Final design: 12.8 V 6 Ah LiFePO4 (≈77 Wh) → fuse → switch → INA219 → 12 V rail → Pololu D24V10F5 U1 (5 V logic, Heltec 5V pin) and U3 (5 V motors, 470 µF on output); Mean Well LDD-700H LED driver from 12 V. D24V10F5 pins VIN/GND/VOUT/SHDN/PG; SHDN/EN left unconnected (internal pull-up = always on). On a breadboard, keep PG and EN in different rows or the regulator won't start.
- Cameras move to Ve (switched by GPIO40; R8 datasheet says HIGH = on, not yet bench-verified) so they're off in deep sleep. Energy budget ≈7 Wh/day for 8 gauges every 15 min; motor moves add ≈0.5 Wh/day per second of average move time.

## 7. Firmware

### 7.1 Toolchain (verified working)
- Arduino IDE 2.3.10. Boards Manager URL: `https://resource.heltec.cn/download/package_heltec_esp32_index.json`. Package "Heltec ESP32 Series Dev-boards" 3.3.8.
- Libraries: Heltec ESP32 Dev-Boards 2.1.6 (+ its deps Adafruit BusIO, Adafruit GFX, heltec-eink-modules), ArduinoJson 7.4.3, AccelStepper 1.64.0, JPEGDEC 1.8.5 (installed without its bb_spi_lcd dependency, which is only for its examples).
- Board: **WiFi LoRa 32(V4 R8)** for both boards. **LoRaWan Region = REGION_US915** (defaults to EU868 every time the board is selected). PSRAM = OPI PSRAM. USB CDC On Boot = Enabled. Upload mode UART0/Hardware CDC, 921600.
- The IDE sometimes auto-switches the board to "ESP32 Family Device" when a port is picked; reselect.
- Each sketch must live in a folder named after it; two `.ino` files in one folder are compiled as one sketch (duplicate setup/loop).

### 7.2 Files
- `CameraNode/CameraNode.ino` — command handler (§4), AccelStepper motion, radio state machine (RX continuous; TX queue of 6; returns to RX after each TX), boot detection of both cameras, prints `tele camera 0x.., wide camera 0x..` and raw reads at boot.
- `CameraNode/pins.h` — single source of truth for pins (rev E): `PAN_PINS {3,4,6,21}`, `TILT_PINS {41,43,44,1}`, SPI 47/48/38, CS 39/42, `PIN_LIMITS = -1` (disabled), `PIN_VEXT 40`, `VEXT_ON HIGH`, LoRa pins, `HALF_STEP[]`.
- `CameraNode/arducam.h` — minimal Arducam Mega driver on its own `SPIClass` (HSPI): `begin()` returns sensor ID or 0, `ok()`, `capture(res, jpegOk)` returns length and checks the FF D8 header, `peek(addr)` raw register read.
- `CameraNode/camprobe.h` — wiring diagnostics, compiled in only when `#define CAM_PROBE 1` (default 0). `probe::run()`: pin pull-up/pull-down check on GPIO 47/48/38/39/42, then bit-banged SPI trying all 24 assignments of SCK/MOSI/MISO/CS over 47/38/48/39 and printing `CAMERA FOUND: …`. Also `pinFinder()` (touch, unreliable) and `bridgeFinder()` (prints which two GPIOs a jumper connects; used to discover the row swap).
- `CameraNode/imgpipe.h` — crop/resize/grayscale-JPEG pipeline (§4.2 img). Plain C++, tested on a PC against 36 random crops of a synthetic 5MP scene.
- `BaseStation/BaseStation.ino` — serial↔LoRa bridge (§3) + image reassembly and auto-resend.
- `tools/seemore_term.py` — PC terminal (pyserial) that sends commands and saves received images to ./images/.
- Radio settings identical in both: 915000000 Hz, TX power 14 dBm, BW index 2 (500 kHz; was 125 kHz before 2026-11-20), SF7, CR index 1 (4/5), preamble 8, IQ normal, variable length, CRC on.

### 7.3 setup() order (CameraNode)
1. All 8 motor pins OUTPUT LOW; both CS pins HIGH (before anything else, because GPIO43 toggles at boot).
2. `Serial.begin(115200)`; `Mcu.begin(HELTEC_BOARD, SLOW_CLK_TPYE)`.
3. Vext ON (GPIO40 = `VEXT_ON`), 100 ms.
4. (If `CAM_PROBE`: run probe forever.)
5. AccelStepper speed/accel; `camSPI.begin(47, 38, 48)`; `camTele.begin()`, `camWide.begin()`.
6. Radio init; send `{"evt":"boot",...}`.

## 8. Troubleshooting knowledge (all of these happened)

| symptom | cause | fix |
|---|---|---|
| Camera ID 0x00, every SPI read 0x00/0xFF | Wired to the wrong header row (J2/J3 swapped vs. drawing) | Use §6.2 orientation; run `CAM_PROBE 1` |
| One pin reads "held LOW" with nothing connected | Board sitting in a Raspberry Pi 40-pin breakout that ties GND/power positions together | Use direct jumpers / plain breadboard |
| Boot loop: `esp_image: Checksum failed`, `invalid segment length`, `invalid header: 0xffffff7f` | GPIO45 (VDD_SPI strap) pulled at power-up, or bad state after upload reset | Clear J3·6; full USB power cycle |
| Board not listed as a port | USB unplugged, something on J2·17/18, or power short | Check cable, clear USB pins, remove camera power |
| Reboot (`evt:boot`) at motor start | 5 V rail sag shared by Heltec and motors | Separate supplies; 470 µF on motor rail |
| No LoRa replies | Region not US915 on one board; or two JSON objects on one line | Fix Region; one object per line |
| 0.5 A at idle on 5 V | Normal: 2 cameras (~0.1–0.15 A each) + Heltec (~0.1–0.15 A) | Not a fault |
| `gpio_pullup_en` not declared | Not exposed in this core's Arduino headers | Use `pinMode(p, INPUT_PULLUP)` |
| Earlier: tilt IN4 on GPIO45 stopped boot | Strapping pin | Moved to GPIO1, limit switches disabled |

## 9. Not implemented yet (gaps relevant to the setup app)

- On-board gauge reading (classical needle-angle finder prototyped in Python on 2026-11-20; needs calibration per gauge from the setup app and a real gauge rig to test). Plan: send the reading + confidence normally, crop only on low confidence/setup/audit.
- Gauge presets stored on the node (pan/tilt/camera/res/focus per gauge), schedules, deep sleep cycle, Vext switching of cameras.
- Camera image settings (brightness/contrast/EV/WB/quality) — registers known (§6.4), not exposed as commands.
- Limit switches/homing (planned resistor ladder on one ADC pin: 10k pull-up to Ve; pan to GND, tilt to GND via 10k → ≈3.0 V open, ≈1.6 V tilt, ≈0 V pan), AS5600 encoders (both 0x36 → need two I2C buses), MPU-6050, INA219, IR/white LEDs, focus motor, HSM (Idemia; role TBD). All need pins freed by two SN74HC595N shift registers on the shared SPI bus (3.3 V, latch + /OE pins; 74HC on 5 V won't read 3.3 V logic).
- Addressing and enrollment for multiple cameras per base. The bench link pairs one authenticated camera to one base.
- Battery operation (bucks U1/U3 built per Build Book 1 but not used on the bench yet).

## 10. Rules for any AI modifying this system

1. Pins: only change `pins.h`, and update the pin map page and this file together. Never use GPIO 0, 2, 5, 7–14, 19, 20, 26, 33–37, 45, 46.
2. Never touch the global `SPI` object for anything but the LoRa radio.
3. Keep one JSON object per application payload, ≤231 bytes (255 bytes including the radio envelope). Add new commands as new `cmd` strings; don't change existing reply keys (the setup app parses them).
4. Set motor pins LOW at the very top of `setup()`.
5. Don't block `loop()` for long; motion and radio both rely on it being called often.
6. After any wiring change: power-cycle, confirm the boot line shows both cameras 0x85, then jog each axis ±5°.
7. Describe header positions as "J3 (top) / J2 (bottom), position N from the USB end", never just "pin N".

## 11. Other project facts (context)
- Optics: fixed 25 mm M12 telephoto on the 5 MP sensor → ≈124 px across a 2.5" dial at 30 ft (≈±1% reading). Focus by hand for the demo (sharp ≈25–39 ft when focused at 30 ft); later Commonlands CLA321 voice-coil autofocus.
- Lighting (planned): 3 W 850 nm IR LEDs + one white, 10–15° optics, LDD-700H driver; DIM floating = full on, so the drive stage must default off.
- Schedule: working demo month 4, final month 8. Deliverables so far include Build Book 1 (power) and Build Book 2 (mechanical), CAD v4.1, pin map page, test tools for Raspberry Pi (`combined_test.py`, `live_view.py`).
- Team style: plain language, credit sources.
