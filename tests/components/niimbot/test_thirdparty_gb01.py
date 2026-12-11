"""GB01 (X6h cat printer) driver: frames, rows and the BLE job."""

from __future__ import annotations

import asyncio

from PIL import Image
import pytest

from custom_components.niimbot.thirdparty import gb01
from custom_components.niimbot.thirdparty.base import PrinterLink


def _image(width: int = 8, height: int = 2) -> Image.Image:
    img = Image.new("1", (width, height), 1)
    img.putpixel((0, 0), 0)
    return img


def test_command_frame_and_crc() -> None:
    frame = gb01.command(gb01.CMD_STATUS, [0x00])
    assert frame == bytes([0x51, 0x78, 0xA3, 0x00, 0x01, 0x00, 0x00, 0x00, 0xFF])
    assert gb01.crc8(b"\x01") == 0x07
    assert gb01.parse_reply(frame) == (0xA3, b"\x00")
    assert gb01.parse_reply(frame[:-1]) is None


def test_rows_are_centred_lsb_left_black_one() -> None:
    rows = gb01.rows(_image())
    assert len(rows) == 2 and all(len(r) == 48 for r in rows)
    # 8 px image centred at x=188: byte 23, bit 4 (LSB = left) is the black dot
    assert rows[0][23] == 0x10
    assert sum(rows[0]) == 0x10
    assert not any(rows[1])


def test_rows_refuse_wide_image() -> None:
    with pytest.raises(ValueError, match="384px"):
        gb01.rows(_image(width=400))


def test_commands_copies_and_density() -> None:
    one = gb01.commands(_image(), density=2, copies=1)
    two = gb01.commands(_image(), density=2, copies=2)
    rows_one = [c for c in one if c[2] == gb01.CMD_ROW]
    rows_two = [c for c in two if c[2] == gb01.CMD_ROW]
    assert len(rows_one) == 2 and len(rows_two) == 4
    energy = next(c for c in one if c[2] == gb01.CMD_ENERGY)
    assert energy[6:8] == (0x8000).to_bytes(2, "little")
    assert one[-1] == gb01.command(gb01.CMD_FEED, (96).to_bytes(2, "little"))
    with pytest.raises(ValueError):
        gb01.commands(_image(), density=4)


def test_pack_never_splits_a_command() -> None:
    cmds = [b"a" * 10, b"b" * 10, b"c" * 10]
    assert gb01.pack(cmds, 25) == [b"a" * 10 + b"b" * 10, b"c" * 10]


class _Client:
    mtu_size = 185

    def __init__(self, status: int = 0, pause_after: int | None = None) -> None:
        self.status = status
        self.pause_after = pause_after
        self.writes: list[bytes] = []
        self.callback = None

    async def start_notify(self, uuid, callback) -> None:
        assert uuid == gb01.NOTIFY_UUID
        self.callback = callback

    async def stop_notify(self, uuid) -> None:
        self.callback = None

    async def write_gatt_char(self, uuid, data, response=False) -> None:
        assert uuid == gb01.WRITE_UUID and not response
        data = bytes(data)
        self.writes.append(data)
        loop = asyncio.get_running_loop()
        if data == gb01.STATUS:
            reply = gb01.command(gb01.CMD_STATUS, [self.status])
            loop.call_soon(self.callback, None, bytearray(reply))
        elif self.pause_after is not None and len(self.writes) == self.pause_after:
            pause = gb01.command(gb01.CMD_FLOW, [0x10])
            resume = gb01.command(gb01.CMD_FLOW, [0x00])
            loop.call_soon(self.callback, None, bytearray(pause))
            loop.call_later(0.01, self.callback, None, bytearray(resume))


@pytest.fixture(autouse=True)
def _fast(monkeypatch) -> None:
    monkeypatch.setattr(gb01, "WRITE_PAUSE", 0)


async def _print(client: _Client, **kwargs) -> gb01.Gb01Printer:
    device = gb01.Gb01Printer("AA:BB:CC:DD:EE:01")

    async def _connect(_ble_device):
        return PrinterLink(client)

    device._ensure_printer = _connect  # type: ignore[method-assign]
    await device.print_image(object(), _image(height=40), **kwargs)
    return device


async def test_print_checks_status_and_sends_whole_job() -> None:
    client = _Client(pause_after=3)
    device = await _print(client, density=2, copies=1)
    assert client.writes[0] == gb01.STATUS
    assert client.writes[-1] == gb01.STATUS
    assert b"".join(client.writes[1:-1]) == b"".join(
        gb01.commands(_image(height=40), 2, 1)
    )
    assert max(len(w) for w in client.writes) <= 182
    assert device.print_progress == 100.0


async def test_print_refuses_when_printer_not_ready() -> None:
    client = _Client(status=1)
    with pytest.raises(gb01.Gb01PrinterError, match="not ready"):
        await _print(client, density=2)
    assert client.writes == [gb01.STATUS]
