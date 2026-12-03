"""Export offline training JPEGs using the camera firmware's native preview codec."""

import argparse
import io
import json
import math
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "setup-app"))
from preview_profiles import GAUGE_DETAIL, PREVIEWS
from vision import _crop_jpeg


VGA = (640, 480)
PHOTO_EXTENSIONS = {
    ".jpg", ".jpeg", ".jpe", ".jfif", ".png", ".bmp", ".webp", ".tif", ".tiff",
    ".gif", ".avif", ".heic", ".heif", ".ppm", ".pgm", ".pbm",
}


def jpeg_header(data):
    """Return SOF marker, precision, dimensions and component layout without decoding."""
    if not data.startswith(b"\xff\xd8"):
        return None
    pos = 2
    while pos < len(data) and data[pos] == 0xff:
        while pos < len(data) and data[pos] == 0xff:
            pos += 1
        if pos + 3 > len(data):
            return None
        marker = data[pos]
        if marker in (0xda, 0xd9):
            return None
        pos += 1
        length = int.from_bytes(data[pos:pos + 2], "big")
        if length < 2 or pos + length > len(data):
            return None
        if 0xc0 <= marker <= 0xcf and marker not in (0xc4, 0xc8, 0xcc):
            if length < 8:
                return None
            h = int.from_bytes(data[pos + 3:pos + 5], "big")
            w = int.from_bytes(data[pos + 5:pos + 7], "big")
            count = data[pos + 7]
            if length != 8 + 3 * count:
                return None
            layout = tuple((data[pos + 8 + i * 3], data[pos + 9 + i * 3]) for i in range(count))
            return marker, data[pos + 2], (w, h), layout
        pos += length
    return None


def camera_input(path, prepare):
    data = path.read_bytes()
    header = jpeg_header(data)
    baseline = header and header[:3] == (0xc0, 8, VGA)
    compatible = False
    if baseline:
        layout = header[3]
        compatible = (len(layout) == 1 or
                      (len(layout) == 3 and layout[0][0] == 1 and
                       layout[1:] == ((2, 0x11), (3, 0x11))))
        compatible = compatible and layout[0][1] in (0x11, 0x12, 0x21, 0x22)
    native = dict(prepared_vga=False, source_size=VGA, oriented_size=VGA,
                  exif_orientation_applied=1, vga_active_xywh=(0, 0, *VGA))
    if compatible and (not prepare or b"Exif\x00\x00" not in data):
        return data, native
    if not prepare:
        raise ValueError("expected a camera-compatible 640 x 480 baseline JPEG. Train directly on received "
                         "previews, or use --prepare-vga for original photos")
    try:
        from PIL import Image, ImageOps
    except ImportError as exc:
        raise ValueError("--prepare-vga requires Pillow (python -m pip install Pillow)") from exc
    with Image.open(io.BytesIO(data)) as original:
        if getattr(original, "n_frames", 1) != 1:
            raise ValueError("select one frame from this multi-frame image before exporting")
        orientation = original.getexif().get(274, 1)
        if compatible and orientation in (None, 1):
            return data, native
        oriented = ImageOps.exif_transpose(original)
        width, height = oriented.size
        scale = min(VGA[0] / width, VGA[1] / height)
        active_w = min(VGA[0], max(1, round(width * scale)))
        active_h = min(VGA[1], max(1, round(height * scale)))
        left, top = (VGA[0] - active_w) // 2, (VGA[1] - active_h) // 2
        photo = oriented.convert("RGBA").resize(
            (active_w, active_h), getattr(Image, "Resampling", Image).LANCZOS)
        canvas = Image.new("RGB", VGA, "black")
        canvas.paste(photo, (left, top), photo.getchannel("A"))
        buf = io.BytesIO()
        canvas.save(buf, "JPEG", quality=90, subsampling=2, progressive=False)
        return buf.getvalue(), dict(
            prepared_vga=True, source_size=original.size, oriented_size=oriented.size,
            exif_orientation_applied=orientation if orientation in range(1, 9) else 1,
            vga_active_xywh=(left, top, active_w, active_h))


def codec_path(explicit):
    if explicit is not None:
        codec = explicit.expanduser().resolve()
    else:
        if sys.platform not in ("win32", "linux") or platform.machine().lower() not in (
                "amd64", "x86_64"):
            raise ValueError("build the native codec on this platform and pass --codec PATH")
        name = "seemore-codec.exe" if sys.platform == "win32" else "seemore-codec"
        codec = Path(__file__).resolve().with_name(name)
    if not codec.is_file() or not os.access(str(codec), os.X_OK):
        raise ValueError("missing or non-executable native codec {} (use --codec PATH)".format(codec))
    return codec


def input_files(source):
    if source.is_file():
        return [Path(source.name)]
    if not source.is_dir():
        raise ValueError("input must be an image file or directory")
    images = []
    # Explicit traversal reports unreadable directories. Do not follow symlinked directories.
    def raise_error(exc):
        raise exc
    for directory, folders, files in os.walk(str(source), onerror=raise_error):
        for folder in sorted(folders):
            child = Path(directory, folder)
            if child.is_symlink():
                print("Ignoring linked directory {}".format(child.relative_to(source)), file=sys.stderr)
        for name in sorted(files):
            rel = Path(directory, name).relative_to(source)
            if rel.suffix.lower() in PHOTO_EXTENSIONS:
                images.append(rel)
            else:
                print("Ignoring unrecognized file {}".format(rel), file=sys.stderr)
    if not images:
        raise ValueError("no supported image files found")
    return sorted(images)


def export_plan(files):
    targets = {}
    dirs = set()
    for rel in files:
        dest = rel.with_suffix(".jpg")
        key = dest.as_posix().casefold()
        if key in targets:
            raise ValueError("{} and {} both map to {}".format(rel, targets[key], dest))
        targets[key] = rel
        dirs.update(p.as_posix().casefold() for p in dest.parents)
    conflicts = (set(targets) | {"manifest.jsonl"}) & dirs
    if conflicts:
        raise ValueError("output file and directory share the name {}".format(min(conflicts)))
    return [(rel, rel.with_suffix(".jpg")) for rel in files]


def preview(codec, profile, data):
    result = subprocess.run([str(codec), str(profile["out"]), str(profile["q"])],
                            input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if result.returncode:
        reason = result.stderr.decode("utf-8", errors="replace").strip()
        raise ValueError("codec failed (exit {}): {}".format(result.returncode, reason))
    header = jpeg_header(result.stdout)
    if not header or not result.stdout.endswith(b"\xff\xd9"):
        raise ValueError("codec did not return a complete JPEG")
    return result.stdout, header[2]


def export(args):
    source = args.input.expanduser().resolve()
    output = args.output.expanduser()
    if os.path.lexists(str(output)):
        raise ValueError("choose a new output directory ({} already exists)".format(output))
    output = output.resolve()
    if source in output.parents:
        raise ValueError("output must be outside the input")
    plan = export_plan(input_files(source))
    codec = codec_path(args.codec)
    profile = GAUGE_DETAIL if args.gauge_detail else PREVIEWS[args.lens]
    region = tuple(args.region) if args.region else None
    if region is not None:
        x, y, w, h = region
        if (args.lens != "tele" or not all(math.isfinite(v) and 0 <= v <= 1 for v in region)
                or min(w, h) < 0.02 or x + w > 1.0000001 or y + h > 1.0000001):
            raise ValueError("--region needs a telephoto rectangle inside [0, 1], at least 0.02 on each side")

    output.parent.mkdir(parents=True, exist_ok=True)
    input_root = source if source.is_dir() else source.parent
    prepared = 0
    # Stage the whole batch so an invalid later image cannot leave a partial training set.
    stage = Path(tempfile.mkdtemp(dir=str(output.parent), prefix=".seemore-export-"))
    try:
        with (stage / "manifest.jsonl").open("x", encoding="utf-8") as manifest:
            for rel, dest in plan:
                try:
                    data, row = camera_input(input_root / rel, args.prepare_vga)
                    jpeg, size = preview(codec, profile, data)
                    cropped = _crop_jpeg(jpeg, region)
                except ImportError as exc:
                    raise ValueError("{}: --region requires OpenCV and NumPy ({})".format(rel, exc)) from exc
                except (ValueError, OSError) as exc:
                    raise ValueError("{}: {}".format(rel, exc)) from exc
                final_size = jpeg_header(cropped)[2]
                left, top = (math.floor(region[0] * size[0]), math.floor(region[1] * size[1])) if region else (0, 0)
                row.update(source=rel.as_posix(), output=dest.as_posix(), lens=args.lens,
                           long_edge=profile["out"], jpeg_quality=profile["q"], preview_size=size,
                           region=region, preview_crop_xywh=(left, top, *final_size), output_size=final_size)
                target = stage / dest
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open("xb") as handle:
                    handle.write(cropped)
                manifest.write(json.dumps(row) + "\n")
                prepared += int(row["prepared_vga"])
        if os.name == "nt":
            stage.rename(output)  # Windows refuses an existing destination.
        else:
            output.mkdir()  # Atomically reserve this name, even against another exporter.
            try:
                stage.replace(output)
            except OSError:
                output.rmdir()
                raise
    finally:
        if stage.exists():
            shutil.rmtree(str(stage))
    print("Wrote {} {} JPEG(s) to {}. {} used approximate VGA preparation.".format(
        len(plan), args.lens, output, prepared))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, help="a baseline VGA JPEG or a directory of images")
    parser.add_argument("output", type=Path, help="a new directory outside the input")
    parser.add_argument("--lens", choices=sorted(PREVIEWS), default="tele")
    parser.add_argument("--gauge-detail", action="store_true", help="match the app's higher-detail image for a selected gauge")
    parser.add_argument("--codec", type=Path, help="path to the native firmware codec executable")
    parser.add_argument("--prepare-vga", action="store_true",
                        help="approximate camera VGA input from other photos (requires Pillow)")
    parser.add_argument("--region", type=float, nargs=4, metavar=("X", "Y", "W", "H"),
                        help="telephoto gauge rectangle in normalized preview coordinates")
    args = parser.parse_args()
    try:
        export(args)
    except (OSError, ValueError) as exc:
        parser.exit(1, "export failed: {}\n".format(exc))


if __name__ == "__main__":
    main()
