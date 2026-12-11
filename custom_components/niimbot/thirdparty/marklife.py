"""Marklife P15 label printer over BLE (protocol family "L11").

The printer advertises the Niimbot service UUID, but that is not its data
path: the job goes to the (not advertised) service ``ff00``.

- ``ff02``: data to the printer, at most 95 bytes per write;
- ``ff03`` (notify): credits, ``01 n`` = n more writes may be sent (the first
  one sets the window), ``02 lo hi`` = the printer's MTU;
- ``ff01`` (notify): the result, ``AA`` or ``OK`` = printed, ``FF xx`` =
  error (01 paper, 02 lid open, 03 too hot, 04 battery low).

Job::

    [1F 70 02 D]            density 1-3
    00 x 15                 wake up
    10 FF F1 02             start
    1D 76 30 00 wL wH hL hH raster, w bytes per row, h rows (LE)
    <w*h bytes>             MSB = left dot, 1 = black
    1D 0C                   feed to the next gap (continuous: 1B 4A 64)
    10 FF F1 45             end

The head is 96 dots (12 mm). A 40 x 12 mm label is drawn 320 x 96 and
rendered with ``rotate: 90`` so it reaches the driver 96 px wide.

Known issue: over BLE, some jobs show white streaks or a damaged label end,
while the same bytes print clean over classic Bluetooth. What helps here:
the final piece goes as its own write only after the printer has returned
all credits, every write is acknowledged where ``ff02`` allows it, and two
writes start at least 0.3 s apart. The cause is not resolved.
"""

from __future__ import annotations

import asyncio
import logging

from PIL import Image

from ..niimprint.model import LabelType, PrintDirection, PrintGeneration, PrinterModel
from .base import PrinterLink, ThirdPartyPrinterDevice

_LOGGER = logging.getLogger(__name__)

TX_UUID = "0000ff02-0000-1000-8000-00805f9b34fb"
RESULT_UUID = "0000ff01-0000-1000-8000-00805f9b34fb"
CREDIT_UUID = "0000ff03-0000-1000-8000-00805f9b34fb"

PRINTHEAD_PIXELS = 96  # 12 mm at 203 dpi
MAX_WRITE = 95
MIN_INTERVAL = 0.3  # s from the start of one write to the start of the next
CREDIT_TIMEOUT = 1.0  # s without a credit, then send one write anyway
DRAIN_TIMEOUT = 5.0  # s at most for all credits to return before the end
RESULT_TIMEOUT = 30.0  # s for the result after the last write

WAKE = bytes(15)
START = b"\x10\xff\xf1\x02"
END = b"\x10\xff\xf1\x45"
FEED_GAP = b"\x1d\x0c"
FEED_CONTINUOUS = b"\x1b\x4a\x64"

LABEL_CONTINUOUS = 3

ERRORS = {
    1: "out of paper",
    2: "lid open",
    3: "printhead too hot",
    4: "battery low",
}


class MarklifePrinterError(Exception):
    """The printer reported an error or no result."""


def raster(image: Image.Image) -> tuple[int, int, bytes]:
    """``(bytes per row, rows, data)``, the image centred on the 96 dots."""
    mono = image.convert("1")
    if mono.width > PRINTHEAD_PIXELS:
        raise ValueError(
            f"Image width {mono.width}px exceeds the {PRINTHEAD_PIXELS}px printhead"
        )
    full = Image.new("1", (PRINTHEAD_PIXELS, mono.height), 1)
    full.paste(mono, ((PRINTHEAD_PIXELS - mono.width) // 2, 0))
    # Pillow packs "1" MSB-left with 1 = white; the printer wants 1 = black.
    return PRINTHEAD_PIXELS // 8, mono.height, bytes(255 - b for b in full.tobytes())


def label(
    image: Image.Image, density: int | None, label_type: int | None
) -> tuple[bytes, bytes]:
    """One label as ``(body, final piece)``; the final piece is sent separately."""
    width_bytes, rows, data = raster(image)
    parts = []
    if density is not None:
        if density not in (1, 2, 3):
            raise ValueError(f"Density {density} is not supported (1-3)")
        parts.append(bytes([0x1F, 0x70, 0x02, density]))
    parts += [
        WAKE,
        START,
        b"\x1d\x76\x30\x00"
        + width_bytes.to_bytes(2, "little")
        + rows.to_bytes(2, "little"),
        data,
    ]
    feed = FEED_CONTINUOUS if label_type == LABEL_CONTINUOUS else FEED_GAP
    return b"".join(parts), feed + END


class _Job:
    """Credits and result of one label on an open link."""

    def __init__(self, link: PrinterLink, acknowledged: bool) -> None:
        self.link = link
        self.acknowledged = acknowledged
        self.write_size = MAX_WRITE
        self.credits: float | None = None  # None: the printer sent none yet
        self.window = 0.0
        self.credit_event = asyncio.Event()
        self.result = bytearray()
        self.result_event = asyncio.Event()

    def on_credit(self, _char, data: bytearray) -> None:
        d = bytes(data)
        if len(d) == 3 and d[0] == 0x02:
            mtu = d[1] | (d[2] << 8)
            if mtu > 3:
                self.write_size = min(self.write_size, mtu - 3)
        elif len(d) == 2 and d[0] == 0x01:
            if self.credits is None or self.credits == float("inf"):
                self.credits = float(d[1])
            else:
                self.credits += d[1]
            self.window = max(self.window, float(d[1]))
            self.credit_event.set()

    def on_result(self, _char, data: bytearray) -> None:
        self.result += bytes(data)
        self.result_event.set()

    async def _wait_for_credit(self) -> None:
        if self.credits is not None and self.credits > 0:
            return
        self.credit_event.clear()
        try:
            await asyncio.wait_for(self.credit_event.wait(), CREDIT_TIMEOUT)
        except TimeoutError:
            if self.credits is None:
                # Printer without credits: rely on the interval alone.
                self.credits = float("inf")
            else:
                self.credits = max(self.credits, 1)

    async def send(self, data: bytes, progress=None) -> None:
        loop = asyncio.get_running_loop()
        size = min(self.write_size, self.link.write_size)
        total = len(data)
        for start in range(0, total, size):
            began = loop.time()
            await self._wait_for_credit()
            await self.link.client.write_gatt_char(
                TX_UUID, data[start : start + size], response=self.acknowledged
            )
            assert self.credits is not None
            self.credits -= 1
            if progress is not None:
                progress(min(start + size, total), total)
            await asyncio.sleep(max(0.0, MIN_INTERVAL - (loop.time() - began)))

    async def drain(self) -> None:
        """Wait until the printer has returned every credit (buffer empty)."""
        if not self.window or self.credits == float("inf"):
            return
        loop = asyncio.get_running_loop()
        deadline = loop.time() + DRAIN_TIMEOUT
        while self.credits is not None and self.credits < self.window:
            remaining = deadline - loop.time()
            if remaining <= 0:
                return
            self.credit_event.clear()
            try:
                await asyncio.wait_for(self.credit_event.wait(), remaining)
            except TimeoutError:
                return

    def outcome(self) -> bool | None:
        """True printed, False error, None nothing conclusive yet."""
        r = bytes(self.result)
        if not r:
            return None
        if r[0] in (0xAA, 0x4F):  # AA or "OK"
            return True
        if r[0] == 0xFF and len(r) >= 2:
            return False
        return None if len(r) < 2 else False

    async def wait_for_result(self) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + RESULT_TIMEOUT
        while (ok := self.outcome()) is None:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise MarklifePrinterError(
                    f"no result within {RESULT_TIMEOUT:.0f} s "
                    f"(reply: {bytes(self.result).hex(' ') or 'none'})"
                )
            self.result_event.clear()
            try:
                await asyncio.wait_for(self.result_event.wait(), remaining)
            except TimeoutError:
                pass
        if not ok:
            r = bytes(self.result)
            reason = (
                ERRORS.get(r[1], f"code {r[1]:#04x}") if r[0] == 0xFF else r.hex(" ")
            )
            raise MarklifePrinterError(f"printer reports: {reason}")


def _acknowledged_writes(client) -> bool:
    """Write with response when ff02 offers it (see the module docstring)."""
    try:
        char = client.services.get_characteristic(TX_UUID)
        return char is not None and "write" in char.properties
    except Exception as err:  # noqa: BLE001 - fall back to writes without response
        _LOGGER.debug("ff02 properties not readable: %s", err)
        return False


class MarklifeP15Printer(ThirdPartyPrinterDevice):
    """Marklife P15 (L11 protocol) on service ff00."""

    FAMILY = "marklife"
    MANUFACTURER = "Marklife"
    MODEL = "P15"
    META = {
        "model": PrinterModel.UNKNOWN,
        "id": [],
        "dpi": 203,
        "printDirection": PrintDirection.LEFT,
        "printheadPixels": PRINTHEAD_PIXELS,
        "paperTypes": [LabelType.WITH_GAPS, LabelType.CONTINUOUS],
        "generation": PrintGeneration.V5,
        "densityMin": 1,
        "densityMax": 3,
        "densityDefault": 2,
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
        body, final = label(image, density, label_type)
        acknowledged = _acknowledged_writes(link.client)
        for copy in range(copies):
            job = _Job(link, acknowledged)
            await link.client.start_notify(CREDIT_UUID, job.on_credit)
            await link.client.start_notify(RESULT_UUID, job.on_result)
            try:

                def progress(done: int, total: int, copy=copy) -> None:
                    self._set_progress(copy * total + done, copies * total)

                await job.send(body, progress)
                await job.drain()
                await job.send(final)
                await job.wait_for_result()
            finally:
                for uuid in (CREDIT_UUID, RESULT_UUID):
                    try:
                        await link.client.stop_notify(uuid)
                    except Exception as err:  # noqa: BLE001 - link may be gone
                        _LOGGER.debug("stop_notify %s failed: %s", uuid, err)
