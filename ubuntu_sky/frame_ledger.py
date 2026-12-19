"""Remembers what the model last saw, so a click is never aimed at a screen that changed.

Gemini picks click coordinates (0-1000) from the last frame it received. If the
screen changed around that point before the click is sent (a popup, a page that
scrolled, the user switched tabs), the click lands on something else. This module
keeps a small grayscale thumbnail of the last frame sent to the model and compares
the region around a target with a frame captured just before acting.

Only tiny grayscale thumbnails are kept in memory. Nothing is written to disk.
"""

from __future__ import annotations

import io
import threading
import time
from dataclasses import dataclass
from typing import Any, Optional, Tuple

THUMB_WIDTH = 192
# Half-size of the compared box, as a fraction of the frame (about 9% x 9% box).
REGION_HALF = 0.045
# A region counts as changed when the average brightness difference or the share
# of clearly different pixels is above these limits. Tuned to ignore JPEG noise and
# small blinking carets, and to catch dialogs, scrolling and tab changes.
MEAN_LIMIT = 14.0
PIXEL_DELTA = 40
FRACTION_LIMIT = 0.22


@dataclass(frozen=True)
class TargetCheck:
    changed: Optional[bool]  # None = cannot tell (no reference or no current frame)
    mean_diff: float = 0.0
    changed_fraction: float = 0.0
    reference_age_s: float = 0.0
    reason: str = ""


def _thumb_from_pil(image: Any, size: Optional[Tuple[int, int]] = None):
    from PIL import Image

    gray = image.convert("L")
    if size is None:
        w, h = gray.size
        size = (THUMB_WIDTH, max(1, round(h * THUMB_WIDTH / float(w or 1))))
    return gray.resize(size, Image.Resampling.BILINEAR)


def _thumb_from_jpeg(jpeg: bytes):
    from PIL import Image

    img = Image.open(io.BytesIO(jpeg))
    # draft() lets the JPEG decoder downscale cheaply while decoding.
    img.draft("L", (THUMB_WIDTH, THUMB_WIDTH))
    return _thumb_from_pil(img)


class FrameLedger:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._thumb = None
        self._sent_at = 0.0

    def clear(self) -> None:
        with self._lock:
            self._thumb = None
            self._sent_at = 0.0

    def record_sent_jpeg(self, jpeg: bytes) -> None:
        try:
            thumb = _thumb_from_jpeg(jpeg)
        except Exception:
            return
        with self._lock:
            self._thumb = thumb
            self._sent_at = time.monotonic()

    def has_reference(self) -> bool:
        with self._lock:
            return self._thumb is not None

    def check_target(self, nx: float, ny: float, current_image: Any) -> TargetCheck:
        """Compare the area around normalized (nx, ny) between the model's view and now."""
        with self._lock:
            ref = self._thumb
            sent_at = self._sent_at
        if ref is None:
            return TargetCheck(None, reason="no frame has been sent to the model")
        if current_image is None:
            return TargetCheck(None, reason="no current frame")
        try:
            cur = _thumb_from_pil(current_image, ref.size)
        except Exception as exc:
            return TargetCheck(None, reason=f"current frame unreadable: {exc}")
        w, h = ref.size
        cx = max(0.0, min(1000.0, float(nx))) / 1000.0 * w
        cy = max(0.0, min(1000.0, float(ny))) / 1000.0 * h
        rx = max(3, int(REGION_HALF * w))
        ry = max(3, int(REGION_HALF * h))
        box = (max(0, int(cx) - rx), max(0, int(cy) - ry), min(w, int(cx) + rx + 1), min(h, int(cy) + ry + 1))
        a = ref.crop(box).tobytes()
        b = cur.crop(box).tobytes()
        n = min(len(a), len(b))
        if n == 0:
            return TargetCheck(None, reason="empty region")
        total = 0
        big = 0
        for i in range(n):
            d = a[i] - b[i]
            if d < 0:
                d = -d
            total += d
            if d > PIXEL_DELTA:
                big += 1
        mean = total / n
        frac = big / n
        changed = mean >= MEAN_LIMIT or frac >= FRACTION_LIMIT
        return TargetCheck(changed, round(mean, 2), round(frac, 3), round(time.monotonic() - sent_at, 2),
                           "target area changed" if changed else "target area unchanged")
