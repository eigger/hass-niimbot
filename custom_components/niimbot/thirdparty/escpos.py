"""ESC/POS label printers over BLE (tested: MPT-II, 58 mm, 203 dpi).

The MPT-II takes the same ESC/POS byte stream over BLE that it takes over
classic Bluetooth: service ``18f0``, characteristic ``2af1`` (write with
response). It sends nothing back, so the job is written and then given a
moment to leave the printer's buffer before the link is closed.

Its text mode cannot print umlauts (fixed Chinese double-byte mode), so the
label always goes as a raster image (``GS v 0``) in strips of 64 rows; larger
single blocks overflowed its buffer. Two NUL bytes go first: the printer drops
the first byte after a connect, which would otherwise print the ``@`` of
``ESC @``.

Labels with gaps (label type 1): ``GS FF`` after each copy makes the printer
feed to the start of the next label (it finds the gap itself), so each copy
starts at the top edge wherever the paper stood. After the job, ``ESC J``
feeds the gap to the tear bar. Continuous paper (label type 3): only the final
feed. The printer has no density command, so the density range is 1-1.
"""

from __future__ import annotations

import asyncio
import logging

from PIL import Image

from ..niimprint.model import LabelType, PrintDirection, PrintGeneration, PrinterModel
from .base import PrinterLink, ThirdPartyPrinterDevice

_LOGGER = logging.getLogger(__name__)

SERVICE_UUID = "000018f0-0000-1000-8000-00805f9b34fb"
WRITE_UUID = "00002af1-0000-1000-8000-00805f9b34fb"

PRINTHEAD_PIXELS = 384  # 48 mm at 203 dpi
DOTS_PER_MM = 8
STRIP_ROWS = 64
MAX_WRITE = 512
# Measured on an MPT-II with 40 mm labels and a 2 mm gap: after the last
# GS FF the gap stands 8 mm before the tear bar.
TEAR_FEED_MM = 8
# Time for the last packets to leave the printer's buffer before disconnect.
SETTLE_SECONDS = 1.0

PRELUDE = b"\x00\x00\x1b@"
FEED_TO_NEXT_LABEL = b"\x1d\x0c"

LABEL_WITH_GAPS = 1
LABEL_CONTINUOUS = 3


def raster(image: Image.Image) -> bytes:
    """``GS v 0`` in strips of ``STRIP_ROWS`` rows; MSB left, 1 = black."""
    mono = image.convert("1")
    width_bytes = (mono.width + 7) // 8
    # Pillow packs "1" images with 1 = white; ESC/POS wants 1 = black.
    data = bytes(255 - b for b in mono.tobytes())
    out = []
    for top in range(0, mono.height, STRIP_ROWS):
        rows = min(STRIP_ROWS, mono.height - top)
        out.append(
            b"\x1dv0\x00"
            + bytes([width_bytes & 0xFF, width_bytes >> 8, rows & 0xFF, rows >> 8])
            + data[top * width_bytes : (top + rows) * width_bytes]
        )
    return b"".join(out)


def feed(dots: int) -> bytes:
    """``ESC J n`` in steps of at most 255 dots."""
    out = []
    while dots > 0:
        step = min(dots, 255)
        out.append(b"\x1bJ" + bytes([step]))
        dots -= step
    return b"".join(out)


def job(image: Image.Image, copies: int = 1, label_type: int | None = None) -> bytes:
    """The complete byte stream for ``copies`` labels of ``image``."""
    if image.width > PRINTHEAD_PIXELS:
        raise ValueError(
            f"Image width {image.width}px exceeds the {PRINTHEAD_PIXELS}px printhead"
        )
    gaps = label_type in (None, LABEL_WITH_GAPS)
    body = raster(image)
    parts = [PRELUDE]
    for _ in range(copies):
        parts.append(body)
        if gaps:
            parts.append(FEED_TO_NEXT_LABEL)
    parts.append(feed(TEAR_FEED_MM * DOTS_PER_MM))
    return b"".join(parts)


class EscPosLabelPrinter(ThirdPartyPrinterDevice):
    """MPT-II and other ESC/POS printers on service 18f0 / characteristic 2af1."""

    FAMILY = "escpos"
    MANUFACTURER = "ESC/POS"
    MODEL = "MPT-II"
    META = {
        "model": PrinterModel.UNKNOWN,
        "id": [],
        "dpi": 203,
        "printDirection": PrintDirection.TOP,
        "printheadPixels": PRINTHEAD_PIXELS,
        "paperTypes": [LabelType.WITH_GAPS, LabelType.CONTINUOUS],
        "generation": PrintGeneration.V5,
        "densityMin": 1,
        "densityMax": 1,
        "densityDefault": 1,
    }

    async def _print_job(
        self,
        link: PrinterLink,
        image: Image.Image,
        *,
        density: int,
        label_type: int | None,
        copies: int,
    ) -> None:
        data = job(image, copies, label_type)
        size = min(MAX_WRITE, link.write_size)
        total = len(data)
        for start in range(0, total, size):
            await link.client.write_gatt_char(
                WRITE_UUID, data[start : start + size], response=True
            )
            self._set_progress(min(start + size, total), total)
        _LOGGER.debug("ESC/POS job sent: %d bytes in %d-byte writes", total, size)
        await asyncio.sleep(SETTLE_SECONDS)
