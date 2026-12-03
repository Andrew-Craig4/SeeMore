# SeeMore camera compression for model training

Use **telephoto** to prepare images for the gauge reader. The team’s firmware takes a color JPEG from the camera and produces the grayscale JPEG that travels over LoRa. This export runs the same `img::cropToJpeg` function and JPEGDEC 1.8.5 on your computer. You can run it with the demo stopped and both radios unplugged.

| App lens | Reference input for the exporter | Received frame | JPEG quality |
| --- | --- | --- | --- |
| Telephoto (`tele`) | 640 × 480 JPEG | 288 × 216 grayscale | 45 |
| Wide-angle (`wide`) | 640 × 480 JPEG | 240 × 180 grayscale | 40 |
| Selected gauge (either lens, `--gauge-detail`) | 640 × 480 JPEG | 320 × 240 grayscale | 75 |

The bench camera has also returned 1600 × 1200 originals when asked for VGA. The native codec accepts original baseline JPEGs of either size. Use actual received JPEGs for the closest match to a field capture.

## Convert photos

Open a terminal in the repository root, or extract the standalone ZIP and open a terminal in the folder containing `training`. Use Python 3.8 or newer. A prebuilt codec is included for Windows x64 and Linux x86-64 (tested on Ubuntu 20.04). On Linux use `python3` and, if needed, run `chmod +x training/compression/seemore-codec` once.

To try the included synthetic gauge, run this command and open `try-tele/gauge.jpg`. Use a **new output folder** for every run.

```sh
python training/compression/export_frames.py training/compression/examples/gauge.jpg try-tele --lens tele
```

For a folder of original **640 × 480 baseline camera JPEGs**, use the directory as the input. This path passes the source JPEG bytes straight to the firmware codec. Subfolder names and image stems are preserved. For images already saved from the app’s `/api/frame` endpoint, **train on those JPEGs directly**. They have already gone through this step.

```sh
python training/compression/export_frames.py original-camera-jpegs tele-training --lens tele
```

For ordinary photos, renders, or PNGs, install Pillow and use `--prepare-vga`. The tool fits the oriented photo inside 640 × 480, adds centered padding when needed, and makes a baseline JPEG. That first JPEG approximates the camera input. The optics, exposure, noise and the Arducam’s first JPEG encoding all affect real captures. Switching `--lens` changes the compression settings. To represent what the zoom lens sees, supply photos with corresponding framing.

```sh
python -m pip install Pillow
python training/compression/export_frames.py gauge-photos tele-training --lens tele --prepare-vga
```

## Prepare detector and reader examples

For the **detector**, keep the whole received wide or telephoto JPEG and annotate every visible dial. The live app searches the entire preview for gauge boxes. Preserve the scene around each dial when evaluating whether it can find multiple gauges.

For the **calibrated reader**, retain the original radio JPEG and mark the needle pivot, tip, and left and right scale endpoints. When starting from a camera original, add `--gauge-detail` to the exporter command to reproduce the selected-gauge settings. To compare the older cropped representation, pass the pixel edges of a labeled dial to the team's separate compressor. This example selects a dial in the bundled telephoto fixture.

```sh
python MLGaugeReader/compress_gauge training/compression/examples/expected-tele.jpg --box 44 11 245 201 --out selected-dial.webp
```

The compressor applies a square crop with a margin, masks the area outside the dial and chooses WebP or JPEG to fit its 2,048-byte default budget. Use the output name and actual extension it prints. A small dial can fall below the compressor's minimum 64-pixel candidate size.

### Reproduce legacy rectangular crops

The exporter's `--region` option reproduces the older rectangular crop of a telephoto JPEG, encoded at JPEG quality 95. It remains available for existing datasets. The four normalized values are **left, top, width, height**. This example crops the centered half from each image.

```sh
python -m pip install opencv-python-headless
python training/compression/export_frames.py original-camera-jpegs tele-crops --lens tele --region 0.25 0.25 0.5 0.5
```

Keep photos from the same physical gauge and capture session together when you split training and validation data. Normalized box and keypoint coordinates carry over from a native VGA image to a whole-frame preview. If you pad, rotate or crop a photo, apply the same geometry to its labels or annotate the output JPEGs. Each output folder includes a `manifest.jsonl` with the source-to-output geometry. The exporter produces images for training. Labels and model weights come from your dataset.

## What the firmware does

For both app profiles JPEGDEC half-decodes the VGA JPEG to grayscale at 320 × 240. The firmware averages the integer pixel bins for the final resize and uses its baseline, single-channel JPEG encoder. File size depends on scene detail. The camera reserves 32 KiB per encoded frame. Radio encryption, packet retries and USB transfer preserve the bytes of a successfully received image.

The host’s selected-dial compression is a second step after radio delivery. It does not change preview sizes, packet counts or radio airtime.

The `examples` folder includes `expected-wide.jpg` and `expected-tele.jpg`. Each came from an independent desktop harness calling the firmware function with the same synthetic input and scalar JPEGDEC 1.8.5. Use these files to compare output from a new build. A comparison against the ESP32 itself requires the same original camera JPEG and its corresponding transmitted frame.

## Build the codec from source

Use CMake 3.16+ and a C++ compiler. Both distributions include the original firmware header and the JPEGDEC sources and license. Run the following commands from the folder containing `training`. To use your installed copy of JPEGDEC **1.8.5**, add `-DJPEGDEC_DIR=/path/to/JPEGDEC` to the first command.

```sh
cmake -S training/compression -B build/compression -DCMAKE_BUILD_TYPE=Release
cmake --build build/compression --config Release
```

Pass the built executable to `export_frames.py` with `--codec build/compression/seemore-codec` on a single-configuration Linux build, or `--codec build/compression/Release/seemore-codec.exe` with Visual Studio. For integration into another language, the executable takes the longest side and JPEG quality as its two arguments, reads one original baseline JPEG on standard input, and writes the received-frame JPEG on standard output. It reports failures on standard error and returns a nonzero exit code.
