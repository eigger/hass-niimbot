"""Tests for print pacing, 0xE0 completion, CheckLine, status data, ribbon RFID."""

import asyncio
import struct
import time
import warnings
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from bleak import BleakError
from blesession.testing import FakeClient
from habluetooth import BaseHaRemoteScanner, BaseHaScanner
from PIL import Image
import pytest

from custom_components.niimbot.niimprint import printer as printer_module
from custom_components.niimbot.niimprint.model import (
    PrinterModel,
    RfidClass,
    get_printer_meta_by_id,
    supports_ribbon_rfid,
)
from custom_components.niimbot.niimprint.packet import NiimbotPacket
from custom_components.niimbot.niimprint.printer import (
    CHARACTERISTIC_UUID,
    REALTEK_DATA_UUID,
    REALTEK_SERVICE_UUID,
    CHECK_LINE_INTERVAL,
    PAGE_INDEX_CMD,
    PRINTER_CHECK_LINE_RESP,
    PRINTER_STATUS_DATA_RESP,
    BLETransport,
    PrinterClient,
    PrinterJobCancelled,
    PrinterTimeout,
    PrinterCommandUnsupported,
    PrinterCompletionTimeout,
    PrinterError,
    RequestCodeEnum,
)
from tests.components.niimbot.fake_transport import FakeTransport


def run(coro):
    return asyncio.run(coro)


def _rfid_payload(
    uuid: bytes,
    barcode: str,
    serial: str,
    total: int,
    used: int,
    type_: int,
) -> bytes:
    data = bytearray(uuid)
    barcode_b = barcode.encode()
    serial_b = serial.encode()
    data.append(len(barcode_b))
    data.extend(barcode_b)
    data.append(len(serial_b))
    data.extend(serial_b)
    data.extend(total.to_bytes(2, "big"))
    data.extend(used.to_bytes(2, "big"))
    data.append(type_)
    return bytes(data)


def test_protocol_version_buckets():
    assert PrinterClient._parse_protocol_version(250) == 3
    assert PrinterClient._parse_protocol_version(300) == 4
    assert PrinterClient._parse_protocol_version(301) == 4
    assert PrinterClient._parse_protocol_version(302) == 5
    assert PrinterClient._parse_protocol_version(100) == 0


def test_parse_print_area():
    assert PrinterClient._parse_print_area(struct.pack(">HH", 384, 960)) == "384x960"
    assert PrinterClient._parse_print_area(b"\x01") == "01"


def test_get_printer_status_data():
    async def _test():
        # 13+ bytes; colour at [10], version parts at [11]/[12]
        payload = bytes([0] * 10 + [1, 3, 5])  # raw = 3*100+5 = 305 => v5
        transport = FakeTransport([NiimbotPacket(PRINTER_STATUS_DATA_RESP, payload)])
        client = PrinterClient(transport=transport)
        data = await client.get_printer_status_data()
        assert data["support_color"] == 1
        assert data["protocol_version"] == 5
        assert data["raw_version"] == 305

    run(_test())


@pytest.mark.parametrize("length", [4, 8, 10])
async def test_print_status_response_lengths(length):
    payload = struct.pack(">HBB", 2, 80, 40) + bytes(length - 4)
    transport = FakeTransport(
        [NiimbotPacket(RequestCodeEnum.GET_PRINT_STATUS + 16, payload)]
    )
    status = await PrinterClient(transport=transport).get_print_status()
    assert status["page"] == 2
    assert status["progress"] == 80


async def test_truncated_print_status_is_a_clear_error():
    transport = FakeTransport(
        [NiimbotPacket(RequestCodeEnum.GET_PRINT_STATUS + 16, b"\x00\x01")]
    )
    with pytest.raises(ValueError, match="Invalid print status response"):
        await PrinterClient(transport=transport).get_print_status()


def test_get_rfid2_parses_like_rfid():
    async def _test():
        payload = _rfid_payload(
            uuid=bytes.fromhex("1122334455667788"),
            barcode="RIB001",
            serial="RS1",
            total=50,
            used=5,
            type_=1,
        )
        transport = FakeTransport(
            [NiimbotPacket(RequestCodeEnum.GET_RFID2 + 1, payload)]
        )
        client = PrinterClient(transport=transport)
        info = await client.get_rfid2()
        assert info["barcode"] == "RIB001"
        assert info["total_len"] == 50
        assert info["used_len"] == 5

    run(_test())


def test_ribbon_capability_helpers():
    # B1 = label only
    assert get_printer_meta_by_id(4096)["rfid"] == RfidClass.LABEL
    assert not supports_ribbon_rfid(RfidClass.LABEL)
    assert supports_ribbon_rfid(RfidClass.RIBBON)
    assert supports_ribbon_rfid(RfidClass.LABEL_RIBBON)


def test_wait_print_complete_via_page_index():
    async def _test():
        transport = FakeTransport([NiimbotPacket(PAGE_INDEX_CMD, struct.pack(">H", 1))])
        client = PrinterClient(transport=transport)
        status = await client.wait_print_complete(copies=1, timeout=2.0)
        assert status["page"] == 1
        assert status["progress"] == 100
        # No print-status poll should have been needed.
        assert not any(
            p.type == RequestCodeEnum.GET_PRINT_STATUS
            for p in transport.written_packets
        )

    run(_test())


def test_set_image_sends_check_line_every_200_rows():
    async def _test():
        height = CHECK_LINE_INTERVAL
        img = Image.new("L", (16, height), color=255)
        # Queue one CheckLine ACK (0xD3).
        transport = FakeTransport([NiimbotPacket(PRINTER_CHECK_LINE_RESP, b"\x01")])
        client = PrinterClient(transport=transport)
        await client.set_image(img, printhead_pixels=96, check_line=True)
        types = [p.type for p in transport.written_packets]
        assert RequestCodeEnum.PRINTER_CHECK_LINE in types
        check = next(
            p
            for p in transport.written_packets
            if p.type == RequestCodeEnum.PRINTER_CHECK_LINE
        )
        line, flag = struct.unpack(">HB", check.data)
        assert line == CHECK_LINE_INTERVAL - 1
        assert flag == 0x01

    run(_test())


def test_set_image_skips_check_line_by_default():
    async def _test():
        img = Image.new("L", (16, CHECK_LINE_INTERVAL * 2), color=255)
        transport = FakeTransport()
        client = PrinterClient(transport=transport)
        await client.set_image(img, printhead_pixels=96)
        assert RequestCodeEnum.PRINTER_CHECK_LINE not in [
            p.type for p in transport.written_packets
        ]

    run(_test())


def test_check_line_skips_data_error_reply():
    async def _test():
        # 0xDB error frame with DataError (0x06) instead of a 0xD3 ACK.
        transport = FakeTransport([NiimbotPacket(0xDB, b"\x06")])
        client = PrinterClient(transport=transport)
        await client.check_line(CHECK_LINE_INTERVAL - 1)
        assert transport.written_packets[0].type == RequestCodeEnum.PRINTER_CHECK_LINE

    run(_test())


def test_check_line_still_raises_other_printer_errors():
    async def _test():
        transport = FakeTransport([NiimbotPacket(0xDB, b"\x01")])
        client = PrinterClient(transport=transport)
        with pytest.raises(PrinterError):
            await client.check_line(CHECK_LINE_INTERVAL - 1)

    run(_test())


class _PageIndexOnStatusPollTransport(FakeTransport):
    """Never answers 0xA3; announces the page via 0xE0 once it is polled."""

    def __init__(self, page: int | None):
        super().__init__()
        self._page = page

    async def write(self, data: bytes, response=True):
        await super().write(data, response)
        if self._page is not None and data[2] == RequestCodeEnum.GET_PRINT_STATUS:
            self.queue(NiimbotPacket(PAGE_INDEX_CMD, struct.pack(">H", self._page)))


def test_wait_print_complete_accepts_page_index_when_status_poll_unanswered():
    async def _test():
        transport = _PageIndexOnStatusPollTransport(page=1)
        client = PrinterClient(transport=transport)
        status = await client.wait_print_complete(
            copies=1, timeout=2.0, poll_interval=0.01
        )
        assert status["page"] == 1
        assert status["progress"] == 100

    run(_test())


def test_wait_print_complete_times_out_when_status_poll_unanswered():
    async def _test():
        transport = _PageIndexOnStatusPollTransport(page=None)
        client = PrinterClient(transport=transport)
        with pytest.raises(PrinterCompletionTimeout):
            await client.wait_print_complete(copies=1, timeout=0.05, poll_interval=0.01)

    run(_test())


def _print_status(page: int, printed: int, fed: int) -> dict:
    active = [p for p in (printed, fed) if p > 0]
    return {
        "page": page,
        "page_print_progress": printed,
        "page_feed_progress": fed,
        "progress": max(active) if active else 0,
    }


async def test_wait_print_complete_waits_for_feed_after_print_progress(monkeypatch):
    """Print progress can reach 100 before the label is fed (D110).

    END_PRINT sent at that point is rejected and the job stops mid-label, so
    the single-copy fallback has to wait for the feed as well.
    """
    statuses = [
        _print_status(0, 19, 0),
        _print_status(0, 100, 0),
        _print_status(0, 100, 0),
        _print_status(0, 100, 100),
    ]
    client = PrinterClient(transport=FakeTransport())

    async def fake_status(await_for_response=True):
        return statuses.pop(0)

    monkeypatch.setattr(client, "get_print_status", fake_status)
    status = await client.wait_print_complete(copies=1, timeout=5.0, poll_interval=0)
    assert status["page_feed_progress"] == 100
    assert not statuses


async def test_wait_print_complete_settles_without_feed_progress(monkeypatch):
    """Models that report neither feed progress nor a page count still finish."""
    monkeypatch.setattr(printer_module, "PRINT_SETTLE_SECONDS", 0.05)
    polls = 0
    client = PrinterClient(transport=FakeTransport())

    async def fake_status(await_for_response=True):
        nonlocal polls
        polls += 1
        return _print_status(0, 50 if polls == 1 else 100, 0)

    monkeypatch.setattr(client, "get_print_status", fake_status)
    status = await client.wait_print_complete(copies=1, timeout=5.0, poll_interval=0.01)
    assert status["page_print_progress"] == 100
    assert polls > 2


def _fake_clock(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(
        printer_module,
        "time",
        SimpleNamespace(time=time.time, monotonic=lambda: now[0]),
    )

    async def fake_sleep(seconds):
        now[0] += 1.0

    monkeypatch.setattr(printer_module, "sleep", fake_sleep)
    return now


async def test_wait_print_complete_settle_restarts_when_progress_drops(monkeypatch):
    """A progress dip below 100 must restart the settle window."""
    now = _fake_clock(monkeypatch)
    statuses = [(0, 50, 0), (0, 100, 0), (0, 100, 0), (0, 60, 0)]
    done_at = None
    client = PrinterClient(transport=FakeTransport())

    async def fake_status(await_for_response=True):
        nonlocal done_at
        if statuses:
            return _print_status(*statuses.pop(0))
        # Progress stays at 100 from here on; the settle must run from now.
        if done_at is None:
            done_at = now[0]
        return _print_status(0, 100, 0)

    monkeypatch.setattr(client, "get_print_status", fake_status)
    await client.wait_print_complete(copies=1, timeout=60.0, poll_interval=1)
    assert now[0] - done_at >= printer_module.PRINT_SETTLE_SECONDS


async def test_wait_print_complete_ends_on_page_bump_before_settle(monkeypatch):
    """D110 shape: page=1 arrives with feed still 0, well before the settle."""
    now = _fake_clock(monkeypatch)
    statuses = [(0, 20, 0), (0, 100, 0), (1, 100, 0)]
    client = PrinterClient(transport=FakeTransport())

    async def fake_status(await_for_response=True):
        return _print_status(*statuses.pop(0))

    monkeypatch.setattr(client, "get_print_status", fake_status)
    status = await client.wait_print_complete(copies=1, timeout=60.0, poll_interval=1)
    assert status["page"] == 1
    assert now[0] < printer_module.PRINT_SETTLE_SECONDS


async def test_wait_print_complete_require_page_ignores_feed_and_short_settle(
    monkeypatch,
):
    """D110 task: progress 100 arrives long before the label prints; wait for page."""
    now = _fake_clock(monkeypatch)
    statuses = [(0, 20, 0), (0, 100, 0)] + [(0, 100, 100)] * 6 + [(1, 100, 100)]
    client = PrinterClient(transport=FakeTransport())

    async def fake_status(await_for_response=True):
        return _print_status(*statuses.pop(0))

    monkeypatch.setattr(client, "get_print_status", fake_status)
    status = await client.wait_print_complete(
        copies=1, timeout=60.0, poll_interval=1, require_page=True
    )
    assert status["page"] == 1
    assert not statuses
    assert now[0] > printer_module.PRINT_SETTLE_SECONDS


async def test_wait_print_complete_require_page_settles_if_page_never_bumps(
    monkeypatch,
):
    now = _fake_clock(monkeypatch)
    client = PrinterClient(transport=FakeTransport())
    polls = 0

    async def fake_status(await_for_response=True):
        nonlocal polls
        polls += 1
        return _print_status(0, 50 if polls == 1 else 100, 0)

    monkeypatch.setattr(client, "get_print_status", fake_status)
    await client.wait_print_complete(
        copies=1, timeout=120.0, poll_interval=1, require_page=True
    )
    assert now[0] >= printer_module.PRINT_SETTLE_REQUIRE_PAGE_SECONDS


async def test_wait_print_complete_require_page_default_timeout_fits_settle(
    monkeypatch,
):
    """A late progress 100 must still reach the settle before the timeout."""
    now = _fake_clock(monkeypatch)
    client = PrinterClient(transport=FakeTransport())

    async def fake_status(await_for_response=True):
        # Progress dips below 100 until ~20s in, then stays at 100.
        return _print_status(0, 50 if now[0] < 20 else 100, 0)

    monkeypatch.setattr(client, "get_print_status", fake_status)
    await client.wait_print_complete(copies=1, poll_interval=1, require_page=True)
    assert now[0] >= 20 + printer_module.PRINT_SETTLE_REQUIRE_PAGE_SECONDS


async def test_wait_print_complete_require_page_ends_on_page_notification():
    client = PrinterClient(transport=FakeTransport())
    client._last_page_index = 1
    status = await client.wait_print_complete(copies=1, require_page=True)
    assert status["page"] == 1


@pytest.mark.parametrize(
    ("model", "expected", "target"),
    [
        (PrinterModel.B21, True, "print_image_v4"),
        (PrinterModel.B21_L2B, True, "print_image_v4"),
        (PrinterModel.B21S, False, "print_image_v4"),
        (PrinterModel.B1, False, "print_image_v4"),
    ],
)
async def test_print_image_enables_check_line_only_for_b21_models(
    monkeypatch, model, expected, target
):
    client = PrinterClient(transport=FakeTransport())
    seen = {}

    async def fake(**kwargs):
        seen.update(kwargs)

    monkeypatch.setattr(client, target, fake)
    await client.print_image(model, Image.new("1", (16, 8)), density=3)
    assert seen["check_line"] is expected


@pytest.mark.parametrize("error", [PrinterCommandUnsupported, PrinterTimeout])
async def test_print_image_d110_continues_when_print_clear_is_refused(
    monkeypatch, error
):
    client = PrinterClient(transport=FakeTransport())
    calls = []

    def recorder(name):
        async def ok(*args, **kwargs):
            calls.append(name)
            return True

        return ok

    for name in (
        "set_label_density",
        "set_label_type",
        "start_print",
        "start_page_print",
        "set_page_size_v2",
        "set_quantity",
        "set_image",
        "end_page_print",
        "wait_print_complete",
        "end_print",
    ):
        monkeypatch.setattr(client, name, recorder(name))

    async def refused(timeout=None):
        raise error("0x20")

    monkeypatch.setattr(client, "allow_print_clear", refused)
    await client.print_image_d110(Image.new("1", (16, 8)), density=3)
    assert calls[-1] == "end_print"


def _ble_transport(mtu: int | None):
    client = FakeClient()
    client.mtu_size = mtu
    return client, BLETransport(client)


def _b1_rows(count: int) -> list[bytes]:
    """Bitmap row packets as a 384 px head sends them: 61 bytes each."""
    return [
        NiimbotPacket(
            RequestCodeEnum.PRINT_BITMAP_ROW,
            struct.pack(">H3BB", y, 8, 8, 8, 1) + bytes([y]) * 48,
        ).to_bytes()
        for y in range(count)
    ]


async def test_row_packets_coalesce_into_mtu_sized_writes():
    client, transport = _ble_transport(mtu=240)
    rows = _b1_rows(10)
    for row in rows:
        await transport.write(row, response=False)
    end_page = NiimbotPacket(RequestCodeEnum.END_PAGE_PRINT, b"\x01").to_bytes()
    await transport.write(end_page, response=True)

    *row_writes, last = client.writes
    assert last == (CHARACTERISTIC_UUID, end_page, True)
    assert [len(data) for _, data, _ in row_writes] == [237, 237, 136]
    assert all(response is False for _, _, response in row_writes)
    assert b"".join(data for _, data, _ in row_writes) == b"".join(rows)


@pytest.mark.parametrize(
    ("mtu", "pause"),
    [
        (240, printer_module.BLE_COALESCED_WRITE_DELAY),
        (23, printer_module.BLE_WRITE_CHUNK_DELAY),
    ],
)
async def test_coalesced_and_20_byte_writes_each_use_their_own_pause(
    monkeypatch, mtu, pause
):
    pauses = []

    async def fake_sleep(seconds):
        pauses.append(seconds)

    monkeypatch.setattr(printer_module, "sleep", fake_sleep)
    client, transport = _ble_transport(mtu)
    for row in _b1_rows(10):
        await transport.write(row, response=False)
    await transport.write(
        NiimbotPacket(RequestCodeEnum.END_PAGE_PRINT, b"\x01").to_bytes(), response=True
    )
    assert pauses and set(pauses) == {pause}


@pytest.mark.parametrize("mtu", [23, None])
async def test_row_packets_keep_20_byte_chunks_without_a_larger_mtu(mtu):
    client, transport = _ble_transport(mtu)
    (row,) = _b1_rows(1)
    await transport.write(row, response=False)
    assert [data for _, data, _ in client.writes] == [
        row[offset : offset + 20] for offset in range(0, len(row), 20)
    ]


async def test_a_command_that_expects_a_reply_flushes_buffered_rows_first():
    client, transport = _ble_transport(mtu=240)
    rows = _b1_rows(2)
    for row in rows:
        await transport.write(row, response=False)
    end_page = NiimbotPacket(RequestCodeEnum.END_PAGE_PRINT, b"\x01").to_bytes()
    await transport.write(end_page, response=True)
    assert client.writes == [
        (CHARACTERISTIC_UUID, rows[0] + rows[1], False),
        (CHARACTERISTIC_UUID, end_page, True),
    ]


async def test_a_new_print_discards_rows_left_by_a_failed_one(monkeypatch):
    client, transport = _ble_transport(mtu=240)
    printer = PrinterClient(transport=transport)
    image = Image.new("1", (16, 8))

    async def failed_transfer(**kwargs):
        await transport.write(_b1_rows(1)[0], response=False)
        raise RuntimeError("encoding failed")

    monkeypatch.setattr(printer, "print_image_v4", failed_transfer)
    with pytest.raises(RuntimeError):
        await printer.print_image(PrinterModel.B1, image, density=3)

    start = NiimbotPacket(RequestCodeEnum.START_PRINT, b"\x01").to_bytes()

    async def next_print(**kwargs):
        await transport.write(start, response=True)

    monkeypatch.setattr(printer, "print_image_v4", next_print)
    client.writes.clear()
    await printer.print_image(PrinterModel.B1, image, density=3)
    assert client.writes == [(CHARACTERISTIC_UUID, start, True)]


async def test_a_failed_row_write_drops_the_buffer_before_the_cleanup():
    client, transport = _ble_transport(mtu=240)
    rows = _b1_rows(4)
    client.fail_write = BleakError("write timed out")
    for row in rows[:3]:
        await transport.write(row, response=False)
    with pytest.raises(BleakError):
        await transport.write(rows[3], response=False)

    client.fail_write = None
    end_print = NiimbotPacket(RequestCodeEnum.END_PRINT, b"\x01").to_bytes()
    await transport.write(end_print, response=True)
    assert client.writes == [(CHARACTERISTIC_UUID, end_print, True)]


async def test_a_cancel_drops_buffered_rows_before_the_cancel_command(monkeypatch):
    client, transport = _ble_transport(mtu=240)
    printer = PrinterClient(transport=transport)
    await transport.write(_b1_rows(1)[0], response=False)
    cancel = NiimbotPacket(RequestCodeEnum.CANCEL_PRINT, b"\x01").to_bytes()

    async def cancel_print():
        await transport.write(cancel, response=True)
        return True

    monkeypatch.setattr(printer, "cancel_print", cancel_print)
    printer.cancel_requested = True
    with pytest.raises(PrinterJobCancelled):
        await printer._check_print_cancelled()
    assert client.writes == [(CHARACTERISTIC_UUID, cancel, True)]


async def test_a_failed_print_drops_buffered_rows_before_its_cleanup(monkeypatch):
    client, transport = _ble_transport(mtu=240)
    printer = PrinterClient(transport=transport)
    end_print = NiimbotPacket(RequestCodeEnum.END_PRINT, b"\x01").to_bytes()

    async def failed_transfer(**kwargs):
        printer._print_task_active = True
        await transport.write(_b1_rows(1)[0], response=False)
        raise RuntimeError("encoding failed")

    async def cleanup():
        await transport.write(end_print, response=True)
        return True

    monkeypatch.setattr(printer, "print_image_v4", failed_transfer)
    monkeypatch.setattr(printer, "end_print", cleanup)
    with pytest.raises(RuntimeError):
        await printer.print_image(PrinterModel.B1, Image.new("1", (16, 8)), density=3)
    assert client.writes == [(CHARACTERISTIC_UUID, end_print, True)]


async def test_the_mtu_is_read_once_per_print():
    reads = []

    class CountingClient(FakeClient):
        @property
        def mtu_size(self):
            reads.append(1)
            return 240

        @mtu_size.setter
        def mtu_size(self, value):
            # This test controls the reported value through the getter.
            pass

    transport = BLETransport(CountingClient())
    transport.begin_print()
    for row in _b1_rows(10):
        await transport.write(row, response=False)
    assert len(reads) == 1

    transport.begin_print()
    await transport.write(_b1_rows(1)[0], response=False)
    assert len(reads) == 2


async def test_a_row_longer_than_the_write_size_is_split_in_order():
    client, transport = _ble_transport(mtu=240)
    row = NiimbotPacket(RequestCodeEnum.PRINT_BITMAP_ROW, bytes(range(250))).to_bytes()
    assert len(row) > 237
    await transport.write(row, response=False)
    end_page = NiimbotPacket(RequestCodeEnum.END_PAGE_PRINT, b"\x01").to_bytes()
    await transport.write(end_page, response=True)

    *row_writes, last = client.writes
    assert last == (CHARACTERISTIC_UUID, end_page, True)
    assert all(len(data) <= 237 for _, data, _ in row_writes)
    assert b"".join(data for _, data, _ in row_writes) == row


async def test_buffered_rows_go_to_their_own_characteristic_first():
    client, transport = _ble_transport(mtu=240)
    (row,) = _b1_rows(1)
    await transport.write(row, response=False)
    other = "0000ffff-0000-1000-8000-00805f9b34fb"
    await transport.write_ble(other, b"\x01", response=True)
    assert client.writes == [
        (CHARACTERISTIC_UUID, row, False),
        (other, b"\x01", True),
    ]


async def test_check_line_flushes_every_buffered_row_before_it():
    client, transport = _ble_transport(mtu=240)
    printer = PrinterClient(transport=transport)
    await printer.set_image(
        Image.new("L", (96, CHECK_LINE_INTERVAL), color=0),
        printhead_pixels=96,
        check_line=True,
    )
    check = next(i for i, (_, data, resp) in enumerate(client.writes) if resp is True)
    rows = b"".join(data for _, data, resp in client.writes[:check] if resp is False)
    assert rows, "rows must be written before the check line"
    assert RequestCodeEnum.PRINTER_CHECK_LINE in [
        NiimbotPacket.from_bytes(data).type
        for _, data, resp in client.writes[check:]
        if resp
    ]


def _transport_reporting(size, mtu=None):
    """A link whose printer characteristic reports `size` bytes per write."""
    client = FakeClient()
    client.mtu_size = mtu
    client.services.get_characteristic = lambda uuid: SimpleNamespace(
        max_write_without_response_size=size
    )
    return client, BLETransport(client)


def _realtek_client(*, duplicate_ffe1=False):
    """A link exposing only the Realtek channel (and optionally a second ffe1)."""
    client = FakeClient()

    def get_characteristic(uuid):
        if duplicate_ffe1 and uuid == REALTEK_DATA_UUID:
            raise BleakError("characteristic UUID is ambiguous")
        return None

    client.services.get_characteristic = get_characteristic
    characteristic = client.add_characteristic(
        REALTEK_SERVICE_UUID, REALTEK_DATA_UUID, properties=("notify", "write")
    )
    characteristic.service_uuid = REALTEK_SERVICE_UUID
    if duplicate_ffe1:
        client.add_characteristic(
            "0000ffe0-0000-1000-8000-00805f9b34fb",
            REALTEK_DATA_UUID,
            properties=("notify", "write"),
        )
    return client, characteristic


async def test_b21_c2b_selects_realtek_ffe1_when_standard_gatt_is_absent():
    client, characteristic = _realtek_client()
    transport = BLETransport(client)

    transport._select_profile()
    await transport.write(b"command", response=True)

    assert transport._alternate_profile is True
    assert transport._service_uuid == REALTEK_SERVICE_UUID
    assert transport._write_uuid is characteristic
    assert transport._notify_uuid is characteristic
    assert client.writes[-1] == (characteristic, b"command", True)


async def test_realtek_profile_is_selected_despite_a_duplicate_ffe1():
    client, characteristic = _realtek_client(duplicate_ffe1=True)
    transport = BLETransport(client)

    await transport.start_notify(CHARACTERISTIC_UUID)
    await transport.write(b"command", response=True)

    assert transport._alternate_profile is True
    assert characteristic in client.subscribed
    assert client.writes[-1] == (characteristic, b"command", True)


async def test_profile_is_reselected_once_services_are_discovered(monkeypatch):
    monkeypatch.setattr("custom_components.niimbot.niimprint.printer.sleep", _no_sleep)
    client, characteristic = _realtek_client()
    real_services = client.services
    refreshed = []

    class _LateDiscovery(type(client)):
        discovered = False

        @property
        def services(self):
            if not self.discovered:
                raise BleakError("Service Discovery has not been performed yet")
            return real_services

        @services.setter
        def services(self, _value):
            pass

        async def get_services(self):
            refreshed.append(True)
            self.discovered = True

    client.__class__ = _LateDiscovery
    transport = BLETransport(client)

    await transport.start_notify(CHARACTERISTIC_UUID)

    assert refreshed == [True]
    assert transport._alternate_profile is True
    assert characteristic in client.subscribed


async def _no_sleep(_delay):
    return None


async def test_standard_gatt_profile_takes_precedence_over_realtek_fallback():
    client = FakeClient()
    standard = SimpleNamespace(
        service_uuid="00000000-0000-0000-0000-000000000001",
        properties={"notify", "write"},
    )
    realtek = SimpleNamespace(
        service_uuid=REALTEK_SERVICE_UUID,
        properties={"notify", "write"},
    )
    characteristics = {
        CHARACTERISTIC_UUID: standard,
        REALTEK_DATA_UUID: realtek,
    }
    client.services.get_characteristic = lambda uuid: characteristics.get(uuid)
    transport = BLETransport(client)

    transport._select_profile()

    assert transport._alternate_profile is False
    assert transport._write_uuid == CHARACTERISTIC_UUID
    assert transport._notify_uuid == CHARACTERISTIC_UUID


async def _written_sizes(client, transport, rows=10):
    for row in _b1_rows(rows):
        await transport.write(row, response=False)
    await transport.write(
        NiimbotPacket(RequestCodeEnum.END_PAGE_PRINT, b"\x01").to_bytes(), response=True
    )
    return [len(data) for _, data, response in client.writes if response is False]


async def test_writes_follow_a_characteristic_size_larger_than_the_mtu_allows():
    client, transport = _transport_reporting(size=140, mtu=100)
    sizes = await _written_sizes(client, transport)
    assert sizes[:-1] == [140] * (len(sizes) - 1)
    assert sum(sizes) == 10 * len(_b1_rows(1)[0])


async def test_a_reported_size_above_the_cap_is_capped():
    client, transport = _transport_reporting(size=1000)
    sizes = await _written_sizes(client, transport, rows=20)
    assert max(sizes) == printer_module.BLE_COALESCE_MAX


async def test_a_reported_20_byte_size_keeps_the_20_byte_path():
    client, transport = _transport_reporting(size=20)
    (row,) = _b1_rows(1)
    await transport.write(row, response=False)
    assert [data for _, data, _ in client.writes] == [
        row[offset : offset + 20] for offset in range(0, len(row), 20)
    ]


async def test_the_mtu_is_used_when_the_characteristic_is_not_discovered():
    client, transport = _ble_transport(mtu=240)

    def undiscovered(uuid):
        raise BleakError("services not discovered")

    client.services.get_characteristic = undiscovered
    sizes = await _written_sizes(client, transport)
    assert sizes[0] == 237


async def test_the_mtu_is_used_when_the_characteristic_is_missing():
    client, transport = _ble_transport(mtu=240)
    client.services.get_characteristic = lambda uuid: None
    sizes = await _written_sizes(client, transport)
    assert sizes[0] == 237


async def test_a_client_that_reports_nothing_keeps_the_20_byte_path():
    transport = BLETransport(MagicMock())
    (row,) = _b1_rows(1)
    transport._client.write_gatt_char = AsyncMock()
    await transport.write(row, response=False)
    assert all(
        len(call.args[1]) <= 20
        for call in transport._client.write_gatt_char.call_args_list
    )


async def test_link_facts_report_mtu_and_write_sizes():
    client, transport = _transport_reporting(size=140, mtu=100)
    assert transport.link_facts() == {
        "mtu": 100,
        "write_size": 140,
        "chunk_size": 140,
        "chunk_gap_s": printer_module.BLE_COALESCED_WRITE_DELAY,
        "write_with_response": False,
    }


async def test_link_facts_show_the_20_byte_path_and_skip_unknowns():
    client, transport = _transport_reporting(size=20)
    gap = printer_module.BLE_WRITE_CHUNK_DELAY
    assert transport.link_facts() == {
        "write_size": 20,
        "chunk_size": 20,
        "chunk_gap_s": gap,
        "write_with_response": False,
    }
    assert BLETransport(MagicMock()).link_facts() == {
        "chunk_size": 20,
        "chunk_gap_s": gap,
        "write_with_response": False,
    }


async def test_link_facts_cap_the_chunk_size():
    client, transport = _transport_reporting(size=1000, mtu=517)
    facts = transport.link_facts()
    assert facts["write_size"] == 1000
    assert facts["chunk_size"] == printer_module.BLE_COALESCE_MAX


class _BlueZLikeClient(FakeClient):
    """mtu_size warns and answers 23 until the backend has acquired the MTU."""

    acquired = False

    @property
    def mtu_size(self):
        if not self.acquired:
            warnings.warn("Using default MTU value", stacklevel=2)
            return 23
        return 247

    @mtu_size.setter
    def mtu_size(self, value):
        # This test controls the reported value through the getter.
        pass


def _bluez_transport(*, acquired: bool):
    client = _BlueZLikeClient()
    client.acquired = acquired
    # BlueZ captured the characteristic's size before the MTU was negotiated.
    client.services.get_characteristic = lambda uuid: SimpleNamespace(
        max_write_without_response_size=20
    )
    return client, BLETransport(client)


async def test_an_acquired_mtu_beats_the_stale_characteristic_size():
    client, transport = _bluez_transport(acquired=True)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert transport._coalesce_size() == 237
    sizes = await _written_sizes(client, transport)
    assert sizes[0] == 237
    assert set(sizes[:-1]) == {237}
    assert transport.link_facts() == {
        "mtu": 247,
        "write_size": 244,
        "chunk_size": 237,
        "chunk_gap_s": printer_module.BLE_COALESCED_WRITE_DELAY,
        "write_with_response": False,
    }


async def test_an_unacquired_mtu_keeps_the_20_byte_path_without_a_warning():
    client, transport = _bluez_transport(acquired=False)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert transport._coalesce_size() == 0
        facts = transport.link_facts()
    assert facts == {
        "write_size": 20,
        "chunk_size": 20,
        "chunk_gap_s": printer_module.BLE_WRITE_CHUNK_DELAY,
        "write_with_response": False,
    }


async def test_a_proxy_reporting_237_and_a_real_mtu_is_unchanged():
    client, transport = _transport_reporting(size=237, mtu=240)
    assert transport._coalesce_size() == 237
    assert transport.link_facts() == {
        "mtu": 240,
        "write_size": 237,
        "chunk_size": 237,
        "chunk_gap_s": printer_module.BLE_COALESCED_WRITE_DELAY,
        "write_with_response": False,
    }


def _client_with_backend(acquire):
    client = FakeClient()
    client._backend = SimpleNamespace(_acquire_mtu=acquire)
    return client


async def test_acquire_mtu_calls_the_backend_once():
    acquire = AsyncMock()
    await printer_module.acquire_mtu(_client_with_backend(acquire))
    acquire.assert_awaited_once_with()


async def test_acquire_mtu_is_a_noop_without_a_backend_hook():
    client = FakeClient()
    client._backend = SimpleNamespace()
    await printer_module.acquire_mtu(client)
    await printer_module.acquire_mtu(MagicMock(spec=[]))


@pytest.mark.parametrize(
    "error", [BleakError("x"), AssertionError(), OSError("x"), RuntimeError("x")]
)
async def test_acquire_mtu_swallows_backend_errors(error):
    await printer_module.acquire_mtu(_client_with_backend(AsyncMock(side_effect=error)))


async def test_acquire_mtu_gives_up_waiting_but_lets_the_call_finish():
    finished = asyncio.Event()

    async def slow_then_fail():
        await asyncio.sleep(0.05)
        finished.set()
        raise OSError("late")

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        await printer_module.acquire_mtu(
            _client_with_backend(slow_then_fail), timeout=0.01
        )
        assert not finished.is_set()
        await asyncio.wait_for(finished.wait(), 1)
        while printer_module._MTU_TASKS:
            await asyncio.sleep(0.01)


async def test_an_unrelated_warning_does_not_hide_a_known_mtu():
    class NoisyClient(FakeClient):
        @property
        def mtu_size(self):
            warnings.warn("something else", DeprecationWarning, stacklevel=2)
            return 247

        @mtu_size.setter
        def mtu_size(self, value):
            # This test controls the reported value through the getter.
            pass

    client = NoisyClient()
    client.services.get_characteristic = lambda uuid: SimpleNamespace(
        max_write_without_response_size=20
    )
    transport = BLETransport(client)
    assert transport._coalesce_size() == 237
    assert transport.link_facts()["mtu"] == 247


async def test_a_cancelled_caller_leaves_the_acquire_running():
    release = asyncio.Event()
    inner: list[asyncio.Task] = []

    async def acquire():
        inner.append(asyncio.current_task())
        await release.wait()

    outer = asyncio.ensure_future(
        printer_module.acquire_mtu(_client_with_backend(acquire))
    )
    await asyncio.sleep(0.01)
    outer.cancel()
    with pytest.raises(asyncio.CancelledError):
        await outer
    (task,) = inner
    assert not task.cancelled()
    assert task in printer_module._MTU_TASKS
    release.set()
    await asyncio.wait_for(task, 1)
    await asyncio.sleep(0)
    assert task not in printer_module._MTU_TASKS


async def test_an_acquire_that_is_itself_cancelled_returns_quietly():
    acquire = AsyncMock(side_effect=asyncio.CancelledError)
    await printer_module.acquire_mtu(_client_with_backend(acquire))


async def test_link_facts_leave_out_an_mtu_bleak_only_defaulted():
    class DefaultingClient(FakeClient):
        @property
        def mtu_size(self):
            warnings.warn("Using default MTU value", stacklevel=2)
            return 23

        @mtu_size.setter
        def mtu_size(self, value):
            # This test controls the reported value through the getter.
            pass

    client = DefaultingClient()
    client.services.get_characteristic = lambda uuid: SimpleNamespace(
        max_write_without_response_size=244
    )
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        facts = BLETransport(client).link_facts()
    assert "mtu" not in facts
    assert facts["write_size"] == 244


async def test_link_facts_leave_out_a_write_size_derived_from_a_defaulted_mtu():
    class DefaultingClient(FakeClient):
        @property
        def mtu_size(self):
            warnings.warn("Using default MTU value", stacklevel=2)
            return 23

        @mtu_size.setter
        def mtu_size(self, value):
            # This test controls the reported value through the getter.
            pass

    transport = BLETransport(DefaultingClient())
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        facts = transport.link_facts()
    assert "mtu" not in facts
    assert "write_size" not in facts
    assert facts["chunk_size"] == printer_module.BLE_WRITE_CHUNK_SIZE


def _routed_client(route, props=("write", "write-without-response", "notify"), mtu=240):
    """A client that connected via ``route`` with a standard printer characteristic."""
    client = FakeClient()
    client.mtu_size = mtu
    client.services.get_characteristic = lambda uuid: next(
        (
            service.characteristics[str(uuid).lower()]
            for service in client.services.by_uuid.values()
            if str(uuid).lower() in service.characteristics
        ),
        None,
    )
    client.add_characteristic(
        printer_module.SERVICE_UUID,
        CHARACTERISTIC_UUID,
        properties=props,
        max_write_without_response_size=244 if mtu and mtu > 23 else 20,
    )
    if route == "proxy":
        client._backend = _esphome_backend()
    elif route == "scanner-remote":
        client._connected_scanner = _remote_scanner()
    elif route == "scanner-local":
        client._connected_scanner = MagicMock(spec=BaseHaScanner)
    elif route == "bluez":
        client._backend = SimpleNamespace(_device_path="/org/bluez/hci0/dev_X")
    return client


def _esphome_backend():
    class ESPHomeBLEClient:
        _source = "proxy-1"

    ESPHomeBLEClient.__module__ = "bleak_esphome.backend.client"
    return ESPHomeBLEClient()


def _remote_scanner():
    scanner = MagicMock(spec=BaseHaRemoteScanner)
    return scanner


async def _write_rows(client, monkeypatch, count=10):
    pauses = []

    async def fake_sleep(seconds):
        pauses.append(seconds)

    monkeypatch.setattr(printer_module, "sleep", fake_sleep)
    transport = BLETransport(client)
    await transport._select_profile_when_discovered()
    for row in _b1_rows(count):
        await transport.write(row, response=False)
    end_page = NiimbotPacket(RequestCodeEnum.END_PAGE_PRINT, b"\x01").to_bytes()
    await transport.write(end_page, response=True)
    return transport, pauses


@pytest.mark.parametrize("route", ["proxy", "scanner-remote"])
async def test_proxy_with_write_property_acks_coalesced_writes(monkeypatch, route):
    client = _routed_client(route)
    transport, pauses = await _write_rows(client, monkeypatch)

    *row_writes, last = client.writes
    assert [len(data) for _, data, _ in row_writes] == [237, 237, 136]
    assert all(response is True for _, _, response in row_writes)
    assert last[2] is True
    assert pauses == []
    facts = transport.link_facts()
    assert facts["write_with_response"] is True
    assert facts["chunk_gap_s"] == 0.0


@pytest.mark.parametrize("mtu", [23, None])
async def test_proxy_with_write_property_acks_20_byte_writes(monkeypatch, mtu):
    client = _routed_client("proxy", mtu=mtu)
    transport, pauses = await _write_rows(client, monkeypatch, count=1)

    (row,) = _b1_rows(1)
    row_writes = client.writes[:-1]
    assert [data for _, data, _ in row_writes] == [
        row[offset : offset + 20] for offset in range(0, len(row), 20)
    ]
    assert all(response is True for _, _, response in row_writes)
    assert pauses == []
    assert transport.link_facts()["write_with_response"] is True


@pytest.mark.parametrize(
    "route, props",
    [
        ("proxy", ("write-without-response", "notify")),
        ("scanner-local", ("write", "write-without-response", "notify")),
        ("bluez", ("write", "write-without-response", "notify")),
        (None, ("write", "write-without-response", "notify")),
    ],
)
@pytest.mark.parametrize("mtu", [240, 23])
async def test_other_links_keep_paced_unacknowledged_writes(
    monkeypatch, route, props, mtu
):
    client = _routed_client(route, props=props, mtu=mtu)
    transport, pauses = await _write_rows(client, monkeypatch, count=3)

    *row_writes, last = client.writes
    assert all(response is False for _, _, response in row_writes)
    assert last[2] is True
    assert pauses
    facts = transport.link_facts()
    assert facts["write_with_response"] is False
    assert facts["chunk_gap_s"] > 0


async def test_b21_c2b_realtek_without_write_property_is_not_acked(monkeypatch):
    client = FakeClient()
    client.mtu_size = 240
    characteristic = client.add_characteristic(
        REALTEK_SERVICE_UUID,
        REALTEK_DATA_UUID,
        properties=("write-without-response", "notify"),
    )
    client.services.get_characteristic = lambda uuid: None
    client._backend = _esphome_backend()
    transport, pauses = await _write_rows(client, monkeypatch, count=3)

    assert transport._write_uuid is characteristic
    assert all(response is False for _, _, response in client.writes[:-1])
    assert pauses
    assert transport.link_facts()["write_with_response"] is False


async def test_b21_c2b_realtek_with_write_property_through_proxy_is_acked(
    monkeypatch,
):
    client = FakeClient()
    client.mtu_size = 240
    client.add_characteristic(
        REALTEK_SERVICE_UUID, REALTEK_DATA_UUID, properties=("write", "notify")
    )
    client.services.get_characteristic = lambda uuid: None
    client._backend = _esphome_backend()
    transport, pauses = await _write_rows(client, monkeypatch, count=3)

    assert all(response is True for _, _, response in client.writes)
    assert pauses == []


async def test_the_write_mode_is_fixed_for_the_link(monkeypatch):
    client = _routed_client("proxy")
    transport, _ = await _write_rows(client, monkeypatch, count=1)
    client._backend = SimpleNamespace(_device_path="/org/bluez/hci0/dev_X")
    assert transport.link_facts()["write_with_response"] is True


def test_link_classifier_tells_proxy_adapter_and_unknown_apart():
    assert printer_module._link_is_proxy(_routed_client("scanner-remote")) is True
    assert printer_module._link_is_proxy(_routed_client("scanner-local")) is False
    assert printer_module._link_is_proxy(_routed_client("proxy")) is True
    assert printer_module._link_is_proxy(_routed_client("bluez")) is False
    assert printer_module._link_is_proxy(_routed_client(None)) is None
    unrecognised = _routed_client(None)
    unrecognised._backend = SimpleNamespace(_source="x")
    assert printer_module._link_is_proxy(unrecognised) is None
    assert printer_module._link_is_proxy(object()) is None
