"""GB01-family thermal mini printers over BLE (tested: X6h, firmware 3.0.49).

These "cat printers" use service ``ae30``: commands go to ``ae01`` (write
without response), replies arrive as notifications on ``ae02``. Every command
and reply has the same frame::

    51 78 CMD 00 LEN_LO LEN_HI <data> CRC8(data) FF     (CRC-8, polynomial 0x07)

A job sets quality, heat energy (density) and speed, then sends one ``A2``
command per pixel row (384 dots, LSB = left dot, 1 = black) and feeds the
paper out with ``A1``. The printer asks for a pause with ``AE 10`` when its
buffer fills and for more data with ``AE 00``. ``A3`` returns the status;
byte 0 is 0 when the printer is ready (paper in, lid closed, not too hot).

The paper is a continuous roll; the label height is free. Commands are packed
into MTU-sized writes without splitting one across two writes.
"""

from __future__ import annotations

import asyncio
import logging

from PIL import Image

from ..niimprint.model import LabelType, PrintDirection, PrintGeneration, PrinterModel
from .base import PrinterLink, ThirdPartyPrinterDevice

_LOGGER = logging.getLogger(__name__)

SERVICE_UUID = "0000ae30-0000-1000-8000-00805f9b34fb"
WRITE_UUID = "0000ae01-0000-1000-8000-00805f9b34fb"
NOTIFY_UUID = "0000ae02-0000-1000-8000-00805f9b34fb"

PRINTHEAD_PIXELS = 384  # 48 mm at 203 dpi
DOTS_PER_MM = 8
TEAR_FEED_MM = 12  # head to tear bar
COPY_GAP_MM = 3  # blank paper between two copies

CMD_FEED = 0xA1
CMD_ROW = 0xA2
CMD_STATUS = 0xA3
CMD_QUALITY = 0xA4
CMD_LATTICE = 0xA6
CMD_APPLY = 0xA9
CMD_FLOW = 0xAE
CMD_SPEED = 0xBD
CMD_APPLY_ENERGY = 0xBE
CMD_ENERGY = 0xAF

# Density 1-3. 0xFFFF is silently dropped by the X6h (status ready, nothing
# printed); 0xC000 prints, but hardly darker than 0x8000.
ENERGY = {1: 0x4000, 2: 0x8000, 3: 0xC000}
SPEED_IMAGE = 32
SPEED_FEED = 8
LATTICE_START = bytes(
    [0xAA, 0x55, 0x17, 0x38, 0x44, 0x5F, 0x5F, 0x5F, 0x44, 0x38, 0x2C]
)
LATTICE_END = bytes([0xAA, 0x55, 0x17, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x17])

WRITE_PAUSE = 0.02  # s between two writes
STATUS_TIMEOUT = 10.0  # s for the status reply before the job
FINISH_TIMEOUT = 60.0  # s for the status reply after the job (printing time)
RESUME_TIMEOUT = 10.0  # s paused by the printer before the job is aborted


def _crc_table() -> bytes:
    table = []
    for i in range(256):
        c = i
        for _ in range(8):
            c = ((c << 1) ^ 0x07) & 0xFF if c & 0x80 else (c << 1) & 0xFF
        table.append(c)
    return bytes(table)


_CRC = _crc_table()


def crc8(data: bytes) -> int:
    c = 0
    for b in data:
        c = _CRC[c ^ b]
    return c


def command(cmd: int, data: bytes | list[int]) -> bytes:
    data = bytes(data)
    return (
        bytes([0x51, 0x78, cmd, 0x00])
        + len(data).to_bytes(2, "little")
        + data
        + bytes([crc8(data), 0xFF])
    )


def parse_reply(frame: bytes) -> tuple[int, bytes] | None:
    """A notification as ``(cmd, data)``; None when it is not a valid frame."""
    if len(frame) < 8 or frame[:2] != b"\x51\x78" or frame[-1] != 0xFF:
        return None
    n = int.from_bytes(frame[4:6], "little")
    data = frame[6 : 6 + n]
    if len(data) != n or len(frame) != 8 + n:
        return None
    return frame[2], data


STATUS = command(CMD_STATUS, [0x00])

# Pillow packs "1" images MSB-left with 1 = white; the printer wants
# LSB-left with 1 = black: invert and mirror the bits of each byte.
_ROW_TABLE = bytes(int(f"{255 - b:08b}"[::-1], 2) for b in range(256))


def rows(image: Image.Image) -> list[bytes]:
    """One 48-byte row per pixel row, the image centred on the 384 dots."""
    mono = image.convert("1")
    if mono.width > PRINTHEAD_PIXELS:
        raise ValueError(
            f"Image width {mono.width}px exceeds the {PRINTHEAD_PIXELS}px printhead"
        )
    full = Image.new("1", (PRINTHEAD_PIXELS, mono.height), 1)
    full.paste(mono, ((PRINTHEAD_PIXELS - mono.width) // 2, 0))
    raw = full.tobytes()
    per_row = PRINTHEAD_PIXELS // 8
    return [
        raw[i * per_row : (i + 1) * per_row].translate(_ROW_TABLE)
        for i in range(mono.height)
    ]


def _feed(mm: int) -> bytes:
    return command(CMD_FEED, (mm * DOTS_PER_MM).to_bytes(2, "little"))


def commands(image: Image.Image, density: int = 2, copies: int = 1) -> list[bytes]:
    """The job as single commands, ready to be packed into writes."""
    if density not in ENERGY:
        raise ValueError(f"Density {density} is not supported (1-3)")
    image_rows = [command(CMD_ROW, r) for r in rows(image)]
    out = [
        command(CMD_QUALITY, [0x33]),
        command(CMD_ENERGY, ENERGY[density].to_bytes(2, "little")),
        command(CMD_APPLY_ENERGY, [0x01]),
        command(CMD_SPEED, [SPEED_IMAGE]),
        command(CMD_APPLY, [0x00]),
        command(CMD_LATTICE, LATTICE_START),
    ]
    for copy in range(copies):
        if copy:
            out.append(_feed(COPY_GAP_MM))
        out.extend(image_rows)
    out += [
        command(CMD_LATTICE, LATTICE_END),
        command(CMD_SPEED, [SPEED_FEED]),
        _feed(TEAR_FEED_MM),
    ]
    return out


def pack(cmds: list[bytes], size: int) -> list[bytes]:
    """Join commands into writes of at most ``size`` bytes, none split."""
    out: list[bytes] = []
    current = b""
    for c in cmds:
        if current and len(current) + len(c) > size:
            out.append(current)
            current = b""
        current += c
    if current:
        out.append(current)
    return out


class Gb01PrinterError(Exception):
    """The printer is not ready or stopped answering during a job."""


class _Job:
    """Status and flow control of one job on an open link."""

    def __init__(self, link: PrinterLink) -> None:
        self.link = link
        self.status: bytes | None = None
        self.status_event = asyncio.Event()
        self.resume = asyncio.Event()
        self.resume.set()

    def on_notify(self, _char, data: bytearray) -> None:
        reply = parse_reply(bytes(data))
        if reply is None:
            return
        cmd, payload = reply
        if cmd == CMD_STATUS:
            self.status = payload
            self.status_event.set()
        elif cmd == CMD_FLOW:
            if payload and payload[0] & 0x10:
                self.resume.clear()
            else:
                self.resume.set()

    async def read_status(self, timeout: float) -> bytes:
        self.status = None
        self.status_event = asyncio.Event()
        await self.link.client.write_gatt_char(WRITE_UUID, STATUS, response=False)
        try:
            await asyncio.wait_for(self.status_event.wait(), timeout)
        except TimeoutError as err:
            raise Gb01PrinterError(f"no status reply within {timeout:.0f} s") from err
        return self.status or b""


class Gb01Printer(ThirdPartyPrinterDevice):
    """X6h and other GB01-family printers on service ae30."""

    FAMILY = "gb01"
    MANUFACTURER = "GB01 (cat printer)"
    MODEL = "X6h"
    META = {
        "model": PrinterModel.UNKNOWN,
        "id": [],
        "dpi": 203,
        "printDirection": PrintDirection.TOP,
        "printheadPixels": PRINTHEAD_PIXELS,
        "paperTypes": [LabelType.CONTINUOUS],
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
        writes = pack(commands(image, density, copies), link.write_size)
        job = _Job(link)
        await link.client.start_notify(NOTIFY_UUID, job.on_notify)
        try:
            status = await job.read_status(STATUS_TIMEOUT)
            if not status or status[0] != 0:
                raise Gb01PrinterError(
                    f"printer not ready (status {status.hex(' ') or '-'}): "
                    "paper, lid, battery or temperature"
                )
            for index, data in enumerate(writes, 1):
                if not job.resume.is_set():
                    try:
                        await asyncio.wait_for(job.resume.wait(), RESUME_TIMEOUT)
                    except TimeoutError as err:
                        raise Gb01PrinterError(
                            f"printer paused for more than {RESUME_TIMEOUT:.0f} s"
                        ) from err
                await link.client.write_gatt_char(WRITE_UUID, data, response=False)
                self._set_progress(index, len(writes))
                await asyncio.sleep(WRITE_PAUSE)
            # The status reply comes once the printer has worked off its buffer.
            await job.read_status(FINISH_TIMEOUT)
        finally:
            try:
                await link.client.stop_notify(NOTIFY_UUID)
            except Exception as err:  # noqa: BLE001 - link may already be gone
                _LOGGER.debug("stop_notify failed: %s", err)
        _LOGGER.debug("GB01 job sent: %d writes", len(writes))
