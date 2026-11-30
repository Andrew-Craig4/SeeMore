# Camera node and base station: JSON control over LoRa

Two sketches:

- `BaseStation/` runs on the base Heltec WiFi LoRa 32 V4 R8. Type a JSON command in the Serial Monitor (115200 baud, line ending "Newline"), or use `tools/seemore_term.py`, which also saves images. The base station sends each command over LoRa and prints every reply.
- `CameraNode/` runs on the camera unit (Heltec WiFi LoRa 32 V4 R8). It carries out each command and replies with JSON. It also sends a `done` message when a move finishes.

Radio settings: 915 MHz, SF7, **500 kHz**, CR 4/5 (changed from 125 kHz on Nov 20, 2026: 4x faster, and 500 kHz is the cleaner fit for FCC 15.247). Both boards must match.

**Libraries** (Library Manager): ArduinoJson (v7), AccelStepper, and JPEGDEC (by Larry Bank, camera node only). The cameras use the small driver in `arducam.h` instead of the Arducam library. That library is hard-wired to the global `SPI` object, and Heltec's LoRa driver already uses that object for the radio.

**Wiring:** see `pins.h` (Test 1, direct drive).

Both sketches also need the project's `libraries/SeeMoreSecure` Arduino library. Install it in the sketchbook or add its parent directory with Arduino CLI's `--libraries`. Pair the boards over USB before first use. See the [setup and pairing instructions](../../setup-app/README.md#pair-the-radios-and-switch-encryption).

## Commands

| Command | Example | What it does |
|---|---|---|
| `ping` | `{"id":1,"cmd":"ping"}` | Link check |
| `status` | `{"id":2,"cmd":"status"}` | Position, busy flag, limit switches, cameras, speed |
| `move` | `{"id":3,"cmd":"move","pan":30,"tilt":-10}` | Go to absolute output angles in degrees. Either axis can be left out. |
| `jog` | `{"id":4,"cmd":"jog","pan":-5}` | Move relative to the current position |
| `stop` | `{"id":5,"cmd":"stop"}` | Decelerate to a stop |
| `zero` | `{"id":6,"cmd":"zero"}` | Set the current position as pan 0, tilt 0 |
| `speed` | `{"id":7,"cmd":"speed","v":600}` | Max speed in half-steps/s (100–1000) |
| `release` | `{"id":8,"cmd":"release"}` | Turn the coils off. Moves already do this when they finish. |
| `snap` | `{"id":9,"cmd":"snap","cam":"tele","res":"VGA"}` | Take a photo and report its size (nothing is sent). `cam`: `tele` or `wide`. `res`: QVGA, VGA, SVGA, HD, UXGA, FHD, QXGA, 5MP. |
| `img` | `{"id":10,"cmd":"img","x":1200,"y":800,"w":400,"h":400,"out":160,"q":35}` | Take a photo, cut out a crop, shrink it to grayscale and **send it**. See below. |
| `resend` | `{"cmd":"resend","img":3,"seq":[2,7]}` | Resend image packets. The base station sends this by itself; you don't need to. |

`id` is optional. Replies echo it back. Example reply and move-finished message:

```
{"id":3,"ok":true,"pan":0,"tilt":0,"busy":true}
{"evt":"done","id":3,"pan":30,"tilt":-10,"busy":false,"lim":"open"}
```

Soft limits are pan ±170° and tilt ±60°. Angles are tracked by step counting from wherever the head was when the board powered up. Use `zero` once the head is pointing straight ahead.

## Images (`img`)

`img` takes a full photo (default `res` 5MP = 2592×1944), cuts out the rectangle `x, y, w, h` (in full-photo pixels), shrinks it so its longest side is `out` pixels (16–320, default 160), and encodes it as a grayscale JPEG at quality `q` (1–100, default 35). Leave out `x/y/w/h` to get the whole frame, which is handy for aiming (try `"out":240,"q":40`). `cam` picks `tele` (default) or `wide`.

The camera replies first:

```
{"id":10,"ok":true,"img":4,"cam":"tele","res":"5MP","full":512345,"crop":[1200,800,400,400],"w":160,"h":160,"q":35,"bytes":2311,"pkts":10,"ms":[310,650,900,20]}
```

`full` is the size of the original photo, `crop` the rectangle actually used (nudged inward if it touched the bottom/right edge), `ms` the time for capture, reading it off the camera, decoding, and encoding. The JPEG follows as `pkts` authenticated packets, each carrying a 6-byte image header and up to 225 JPEG bytes. The base station puts them back together, asks for any missing ones, and prints one line with the JPEG in base64:

```
< {"evt":"img","img":4,"ok":true,"bytes":2311,"pkts":10,"resent":0,"ms":980,"jpg":"/9j/4AAQ..."}  (rssi -18, snr 12)
```

If packets are still missing after 8 tries it prints `"ok":false,"err":"incomplete"`. Rough send times at SF7/500 kHz: 128 px ≈ 0.7 s, 160 px ≈ 1 s, 240 px whole-frame preview ≈ 2.5 s (plus capture and decode on the camera).

Errors: `camera not found`, `busy` (moving), `capture failed`, `bad jpeg from camera`, `bad crop` (rectangle outside the photo), `out of memory`, `decode failed`, `image too big, lower q`.

After radio authentication and optional decryption, the image payload starts with `0xA5`, followed by the image ID, a two-byte packet number, a two-byte packet count (both little-endian), and JPEG data. A JSON payload starts with `{`. The setup app receives ordinary JSON and complete JPEGs over the base USB port.
