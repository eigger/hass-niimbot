"""Marklife P15 (L11) driver: job bytes, credits and result."""

from __future__ import annotations

import asyncio

from PIL import Image
import pytest

from custom_components.niimbot.thirdparty import marklife
from custom_components.niimbot.thirdparty.base import PrinterLink


def _image(width: int = 96, height: int = 20) -> Image.Image:
    img = Image.new("1", (width, height), 1)
    for x in range(8):
        img.putpixel((x, 0), 0)
    return img


def test_raster_centres_and_inverts() -> None:
    width_bytes, rows, data = marklife.raster(_image(width=80))
    assert (width_bytes, rows) == (12, 20)
    assert data[1] == 0xFF  # 80 px centred: starts at x=8, byte 1
    assert data[0] == 0 and len(data) == 12 * 20
    with pytest.raises(ValueError, match="96px"):
        marklife.raster(_image(width=100))


def test_label_layout() -> None:
    body, final = marklife.label(_image(), 2, None)
    assert body.startswith(b"\x1f\x70\x02\x02" + bytes(15) + marklife.START)
    assert body[23:31] == b"\x1d\x76\x30\x00\x0c\x00\x14\x00"
    assert final == marklife.FEED_GAP + marklife.END
    _body, final = marklife.label(_image(), 2, 3)
    assert final == marklife.FEED_CONTINUOUS + marklife.END
    with pytest.raises(ValueError):
        marklife.label(_image(), 5, None)


class _Char:
    properties = ["write", "write-without-response"]


class _Services:
    def get_characteristic(self, _uuid):
        return _Char()


class _Client:
    mtu_size = 100
    services = _Services()

    def __init__(self, result: bytes = b"OK") -> None:
        self.result = result
        self.writes: list[tuple[bytes, bool]] = []
        self.notify: dict[str, object] = {}

    async def start_notify(self, uuid, callback) -> None:
        self.notify[uuid] = callback
        if uuid == marklife.CREDIT_UUID:
            asyncio.get_running_loop().call_soon(callback, None, bytearray(b"\x01\x04"))

    async def stop_notify(self, uuid) -> None:
        self.notify.pop(uuid, None)

    async def write_gatt_char(self, uuid, data, response=False) -> None:
        assert uuid == marklife.TX_UUID
        data = bytes(data)
        self.writes.append((data, response))
        loop = asyncio.get_running_loop()
        # every write is processed at once: give its credit back
        loop.call_soon(self.notify[marklife.CREDIT_UUID], None, bytearray(b"\x01\x01"))
        if data.endswith(marklife.END):
            loop.call_soon(
                self.notify[marklife.RESULT_UUID], None, bytearray(self.result)
            )


@pytest.fixture(autouse=True)
def _fast(monkeypatch) -> None:
    monkeypatch.setattr(marklife, "MIN_INTERVAL", 0)


async def _print(client: _Client, **kwargs) -> marklife.MarklifeP15Printer:
    device = marklife.MarklifeP15Printer("AA:BB:CC:DD:EE:01")

    async def _connect(_ble_device):
        return PrinterLink(client)

    device._ensure_printer = _connect  # type: ignore[method-assign]
    await device.print_image(object(), _image(), **kwargs)
    return device


async def test_print_sends_final_piece_separately() -> None:
    client = _Client()
    device = await _print(client, density=2, copies=1)
    body, final = marklife.label(_image(), 2, None)
    data = [w[0] for w in client.writes]
    assert data[-1] == final
    assert b"".join(data[:-1]) == body
    assert max(len(d) for d in data) <= 95
    assert all(w[1] for w in client.writes)  # acknowledged writes
    assert device.print_progress == 100.0


async def test_print_copies_each_get_a_result() -> None:
    client = _Client()
    await _print(client, density=2, copies=2)
    finals = [w for w in client.writes if w[0].endswith(marklife.END)]
    assert len(finals) == 2


async def test_printer_error_is_reported() -> None:
    client = _Client(result=b"\xff\x02")
    with pytest.raises(marklife.MarklifePrinterError, match="lid open"):
        await _print(client, density=2)
