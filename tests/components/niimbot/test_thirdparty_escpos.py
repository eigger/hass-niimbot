"""ESC/POS (MPT-II) driver: byte stream and the BLE job."""

from __future__ import annotations

from PIL import Image
import pytest

from custom_components.niimbot.thirdparty import escpos
from custom_components.niimbot.thirdparty.base import PrinterLink


def _image(width: int = 384, height: int = 100) -> Image.Image:
    img = Image.new("1", (width, height), 1)
    for x in range(8):
        img.putpixel((x, 0), 0)  # first byte of the first row black
    return img


def test_raster_strips_and_polarity() -> None:
    data = escpos.raster(_image(height=130))
    # 130 rows: strips of 64, 64 and 2, each with an 8-byte header
    assert data.count(b"\x1dv0\x00") == 3
    assert data[:8] == b"\x1dv0\x00" + bytes([48, 0, 64, 0])
    assert data[8] == 0xFF  # black pixels are 1 bits
    assert data[9] == 0x00
    assert len(data) == 3 * 8 + 48 * 130


def test_raster_pads_width_to_bytes() -> None:
    data = escpos.raster(_image(width=20, height=1))
    assert data[4] == 3  # 20 px -> 3 bytes


def test_job_feeds_to_next_label_after_each_copy() -> None:
    data = escpos.job(_image(), copies=2, label_type=1)
    assert data.startswith(b"\x00\x00\x1b@")
    assert data.count(escpos.FEED_TO_NEXT_LABEL) == 2
    assert data.endswith(escpos.FEED_TO_NEXT_LABEL + b"\x1bJ\x40")


def test_job_continuous_paper_has_no_label_feed() -> None:
    data = escpos.job(_image(), copies=2, label_type=3)
    assert escpos.FEED_TO_NEXT_LABEL not in data
    assert data.endswith(b"\x1bJ\x40")


def test_job_refuses_image_wider_than_printhead() -> None:
    with pytest.raises(ValueError, match="384px"):
        escpos.job(_image(width=400))


class _Client:
    mtu_size = 247

    def __init__(self) -> None:
        self.writes: list[tuple[str, bytes, bool]] = []

    async def write_gatt_char(self, uuid, data, response=False) -> None:
        self.writes.append((uuid, bytes(data), response))


async def test_print_writes_job_in_mtu_sized_chunks(monkeypatch) -> None:
    monkeypatch.setattr(escpos, "SETTLE_SECONDS", 0)
    client = _Client()
    device = escpos.EscPosLabelPrinter("AA:BB:CC:DD:EE:01")

    async def _connect(_ble_device):
        return PrinterLink(client)

    monkeypatch.setattr(device, "_ensure_printer", _connect)
    result = await device.print_image(object(), _image(), density=1, copies=1)

    assert result["status"] == "ok"
    assert b"".join(w[1] for w in client.writes) == escpos.job(_image(), 1, None)
    assert {w[0] for w in client.writes} == {escpos.WRITE_UUID}
    assert all(w[2] for w in client.writes)  # write with response
    assert max(len(w[1]) for w in client.writes) == 244  # MTU 247 - 3
    assert device.print_progress == 100.0
    assert not device.is_printing


async def test_print_error_is_recorded(monkeypatch) -> None:
    class _Broken(_Client):
        async def write_gatt_char(self, uuid, data, response=False) -> None:
            raise ConnectionError("link lost")

    device = escpos.EscPosLabelPrinter("AA:BB:CC:DD:EE:01")

    async def _connect(_ble_device):
        return PrinterLink(_Broken())

    monkeypatch.setattr(device, "_ensure_printer", _connect)
    with pytest.raises(ConnectionError):
        await device.print_image(object(), _image(), density=1)
    assert device.last_error == "ConnectionError"
    assert device.print_progress < 100


async def test_print_opens_and_closes_a_ble_session(monkeypatch) -> None:
    """The real connect path: one blesession per job, never kept."""
    from unittest.mock import MagicMock

    from custom_components.niimbot.thirdparty import base

    monkeypatch.setattr(escpos, "SETTLE_SECONDS", 0)
    client = _Client()
    calls: list[dict] = []
    exited: list[bool] = []

    class _Session:
        async def __aenter__(self):
            return client

        async def __aexit__(self, *_exc):
            exited.append(True)

    def _ble_session(*_args, **kwargs):
        calls.append(kwargs)
        return _Session()

    async def _acquire_mtu(_client):
        return None

    monkeypatch.setattr(base, "ble_session", _ble_session)
    monkeypatch.setattr(base, "acquire_mtu", _acquire_mtu)
    ble_device = MagicMock()
    ble_device.name = "MPT-II"
    ble_device.address = "AA:BB:CC:DD:EE:01"

    device = escpos.EscPosLabelPrinter("AA:BB:CC:DD:EE:01", keep_connection=True)
    await device.print_image(ble_device, _image(), density=1)

    assert len(calls) == 1 and calls[0]["keep"] is False
    assert exited == [True]
    assert device.client is None
    assert client.writes
    assert device.last_print_trace is not None
