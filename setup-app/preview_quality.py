"""Check the received grayscale preview and meter its display brightness."""

import io
from PIL import Image


class PreviewExposure:
    def __init__(self):
        self.view = None
        self.reference = None

    def measure(self, jpeg, view):
        if view != self.view:
            self.view, self.reference = view, None
        try:
            with Image.open(io.BytesIO(jpeg)) as image:
                if image.format != "JPEG" or max(image.size) > 320:
                    raise ValueError("Unexpected camera preview format or dimensions.")
                gray = image.convert("L")
                histogram = gray.histogram()
                count = gray.width * gray.height
        except (OSError, Image.DecompressionBombError) as error:
            raise ValueError("Camera preview could not be decoded.") from error
        # Allow ordinary dark backgrounds and small bright dials. A capture with
        # almost every pixel at the black floor has no usable scene detail.
        if sum(histogram[:9]) >= count * 0.999:
            raise ValueError("Camera returned a black frame.")

        # Meter the middle 60% of pixels so isolated lights and deep shadows
        # have little effect. Adapt slowly within a stationary view and reset
        # immediately on a lens or motion change. The model retains the raw JPEG.
        low, high = count * 0.20, count * 0.80
        total = position = 0
        for tone, frequency in enumerate(histogram):
            end = position + frequency
            total += tone * max(0, min(end, high) - max(position, low))
            position = end
            if end >= high:
                break
        level = total / (high - low)
        if self.reference is None:
            self.reference = level
        else:
            self.reference += 0.10 * (level - self.reference)
        gain = max(0.80, min(1.25, (self.reference + 1) / (level + 1)))
        return round(level, 2), round(gain, 4)
