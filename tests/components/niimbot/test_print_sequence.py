"""Tests for print sequence dispatch and generation mappings."""

import asyncio
import struct
from unittest.mock import AsyncMock, MagicMock

from PIL import Image
import pytest

from custom_components.niimbot.niimprint.model import (
    PrinterModel,
    PrintGeneration,
    modelsLibrary,
)
from custom_components.niimbot.niimprint.packet import NiimbotPacket
from custom_components.niimbot.niimprint.printer import (
    BLETransport,
    PAGE_INDEX_CMD,
    PRINTER_STATUS_DATA_RESP,
    ConnectResult,
    PrinterClient,
    RequestCodeEnum,
)
from tests.components.niimbot.fake_transport import FakeTransport


def run(coro):
    return asyncio.run(coro)


def test_models_library_generation_assignments():
    old_d11_models = {PrinterModel.D11, PrinterModel.D11S}
    d110_models = {PrinterModel.D101, PrinterModel.D110, PrinterModel.B21S_C2B}
    v5_models = {
        PrinterModel.D11_H,
        PrinterModel.D11_PRO,
        PrinterModel.B21_PRO,
        PrinterModel.D110_M,
        PrinterModel.B2_PRO,
    }

    for meta in modelsLibrary:
        model = meta["model"]
        gen = meta["generation"]
        if model in old_d11_models:
            assert gen == PrintGeneration.OLD_D11, (
                f"{model} expected OLD_D11, got {gen}"
            )
        elif model in d110_models:
            assert gen == PrintGeneration.D110, f"{model} expected D110, got {gen}"
        elif model in v5_models:
            assert gen == PrintGeneration.V5, f"{model} expected V5, got {gen}"
        else:
            assert gen == PrintGeneration.V4, f"{model} expected V4, got {gen}"


def _build_standard_responses():
    return [
        NiimbotPacket(49, b"\x01"),  # SET_LABEL_DENSITY (0x21 + 16 = 49)
        NiimbotPacket(51, b"\x01"),  # SET_LABEL_TYPE (0x23 + 16 = 51)
        NiimbotPacket(2, b"\x01"),  # START_PRINT (0x01 + 1 = 2)
        NiimbotPacket(48, b"\x01"),  # ALLOW_PRINT_CLEAR (0x20 + 16 = 48)
        NiimbotPacket(4, b"\x01"),  # START_PAGE_PRINT (0x03 + 1 = 4)
        NiimbotPacket(20, b"\x01"),  # SET_DIMENSION (0x13 + 1 = 20)
        NiimbotPacket(22, b"\x01"),  # SET_QUANTITY (0x15 + 1 = 22)
        NiimbotPacket(132, b"\x01"),  # PRINT_BITMAP_ROW_INDEXED (0x83 + 1 = 132)
        NiimbotPacket(228, b"\x01"),  # END_PAGE_PRINT (0xE3 + 1 = 228)
        NiimbotPacket(PAGE_INDEX_CMD, struct.pack(">H", 1)),  # Page index 1 complete
        NiimbotPacket(244, b"\x01"),  # END_PRINT (0xF3 + 1 = 244)
    ]


def test_print_sequence_old_d11():
    async def _test():
        responses = [NiimbotPacket(0xC2, b"\x01"), *_build_standard_responses()]
        transport = FakeTransport(responses)
        client = PrinterClient(transport=transport)
        img = Image.new("1", (96, 10))

        await client.print_image(
            PrinterModel.D11,
            img,
            density=3,
        )

        sent_types = [p.type for p in transport.written_packets]
        # OLD_D11 sequence includes ALLOW_PRINT_CLEAR (0x20)
        assert RequestCodeEnum.ALLOW_PRINT_CLEAR in sent_types
        # OLD_D11 sequence includes SET_QUANTITY (0x15)
        assert RequestCodeEnum.SET_QUANTITY in sent_types

    run(_test())


def test_print_sequence_d110():
    async def _test():
        responses = [
            NiimbotPacket(49, b"\x01"),  # SET_LABEL_DENSITY
            NiimbotPacket(51, b"\x01"),  # SET_LABEL_TYPE
            NiimbotPacket(2, b"\x01"),  # START_PRINT (1 byte b"\x01")
            NiimbotPacket(48, b"\x01"),  # ALLOW_PRINT_CLEAR
            NiimbotPacket(4, b"\x01"),  # START_PAGE_PRINT
            NiimbotPacket(20, b"\x01"),  # SET_DIMENSION
            NiimbotPacket(22, b"\x01"),  # SET_QUANTITY
            NiimbotPacket(132, b"\x01"),  # PRINT_BITMAP_ROW_INDEXED
            NiimbotPacket(228, b"\x01"),  # END_PAGE_PRINT
            NiimbotPacket(PAGE_INDEX_CMD, struct.pack(">H", 1)),
            NiimbotPacket(244, b"\x01"),  # END_PRINT
        ]
        transport = FakeTransport(responses)
        client = PrinterClient(transport=transport)
        img = Image.new("1", (96, 10))

        await client.print_image(
            PrinterModel.D110,
            img,
            density=3,
        )

        sent_types = [p.type for p in transport.written_packets]
        assert RequestCodeEnum.START_PRINT in sent_types
        # D110 sends 1-byte START_PRINT, then print clear before the page starts.
        assert sent_types.index(RequestCodeEnum.ALLOW_PRINT_CLEAR) < sent_types.index(
            RequestCodeEnum.START_PAGE_PRINT
        )
        assert RequestCodeEnum.SET_QUANTITY in sent_types
        start_print_pkt = next(
            p
            for p in transport.written_packets
            if p.type == RequestCodeEnum.START_PRINT
        )
        assert len(start_print_pkt.data) == 1

    run(_test())


def test_print_sequence_v4():
    async def _test():
        responses = [
            NiimbotPacket(49, b"\x01"),  # SET_LABEL_DENSITY
            NiimbotPacket(51, b"\x01"),  # SET_LABEL_TYPE
            NiimbotPacket(2, b"\x01"),  # START_PRINT (v4)
            NiimbotPacket(4, b"\x01"),  # START_PAGE_PRINT
            NiimbotPacket(20, b"\x01"),  # SET_DIMENSION
            NiimbotPacket(132, b"\x01"),  # PRINT_BITMAP_ROW_INDEXED
            NiimbotPacket(228, b"\x01"),  # END_PAGE_PRINT
            NiimbotPacket(PAGE_INDEX_CMD, struct.pack(">H", 1)),
            NiimbotPacket(244, b"\x01"),  # END_PRINT
        ]
        transport = FakeTransport(responses)
        client = PrinterClient(transport=transport)
        img = Image.new("1", (384, 10))

        await client.print_image(
            PrinterModel.B1,
            img,
            density=3,
        )

        sent_types = [p.type for p in transport.written_packets]
        # V4 sends START_PRINT (0x01)
        assert RequestCodeEnum.START_PRINT in sent_types
        # V4 does NOT send ALLOW_PRINT_CLEAR (0x20)
        assert RequestCodeEnum.ALLOW_PRINT_CLEAR not in sent_types

    run(_test())


def test_print_sequence_b21_c2b_uses_b21_v1_and_retries_end_ack():
    async def _test():
        responses = [
            NiimbotPacket(49, b"\x01"),  # SET_LABEL_DENSITY
            NiimbotPacket(51, b"\x01"),  # SET_LABEL_TYPE
            NiimbotPacket(2, b"\x01"),  # one-byte START_PRINT (B21_V1)
            NiimbotPacket(4, b"\x01"),  # START_PAGE_PRINT
            NiimbotPacket(20, b"\x01"),  # SET_DIMENSION
            NiimbotPacket(132, b"\x01"),  # PRINT_BITMAP_ROW_INDEXED
            NiimbotPacket(228, b"\x01"),  # END_PAGE_PRINT
            NiimbotPacket(244, b"\x00"),  # END_PRINT still in progress
            NiimbotPacket(244, b"\x01"),  # END_PRINT complete
        ]
        transport = FakeTransport(responses)
        client = PrinterClient(transport=transport)
        image = Image.new("1", (96, 10))

        await client.print_image(PrinterModel.B21_C2B, image, density=3, model_id=771)

        packets = transport.written_packets
        start = next(p for p in packets if p.type == RequestCodeEnum.START_PRINT)
        dimensions = next(p for p in packets if p.type == RequestCodeEnum.SET_DIMENSION)
        assert start.data == b"\x01"
        assert struct.unpack(">HH", dimensions.data) == (image.height, image.width)
        assert [p.type for p in packets].count(RequestCodeEnum.END_PRINT) == 2
        assert RequestCodeEnum.GET_PRINT_STATUS not in [p.type for p in packets]

    run(_test())


def test_print_sequence_b21_c2b_rejects_multiple_copies():
    async def _test():
        transport = FakeTransport()
        client = PrinterClient(transport=transport)
        with pytest.raises(ValueError, match="supports one copy"):
            await client.print_image(
                PrinterModel.B21_C2B,
                Image.new("1", (96, 10)),
                density=3,
                copies=2,
                model_id=771,
            )
        assert transport.written == []

    run(_test())


def test_b21_c2b_id_775_keeps_the_generic_v4_sequence():
    async def _test():
        responses = [
            NiimbotPacket(49, b"\x01"),  # SET_LABEL_DENSITY
            NiimbotPacket(51, b"\x01"),  # SET_LABEL_TYPE
            NiimbotPacket(2, b"\x01"),  # seven-byte START_PRINT (V4)
            NiimbotPacket(4, b"\x01"),  # START_PAGE_PRINT
            NiimbotPacket(20, b"\x01"),  # SET_DIMENSION
            NiimbotPacket(132, b"\x01"),  # PRINT_BITMAP_ROW_INDEXED
            NiimbotPacket(228, b"\x01"),  # END_PAGE_PRINT
            NiimbotPacket(PAGE_INDEX_CMD, struct.pack(">H", 1)),
            NiimbotPacket(244, b"\x01"),  # END_PRINT
        ]
        transport = FakeTransport(responses)
        client = PrinterClient(transport=transport)
        await client.print_image(
            PrinterModel.B21_C2B,
            Image.new("1", (96, 10)),
            density=3,
            model_id=775,
        )

        packets = transport.written_packets
        start = next(p for p in packets if p.type == RequestCodeEnum.START_PRINT)
        assert len(start.data) == 7
        assert RequestCodeEnum.SET_QUANTITY not in [p.type for p in packets]

    run(_test())


def test_print_sequence_v5():
    async def _test():
        responses = [
            NiimbotPacket(49, b"\x01"),  # SET_LABEL_DENSITY
            NiimbotPacket(51, b"\x01"),  # SET_LABEL_TYPE
            NiimbotPacket(2, b"\x01"),  # START_PRINT_9B
            NiimbotPacket(20, b"\x01"),  # SET_PAGE_SIZE_9B
            NiimbotPacket(134, b"\x01"),  # PRINT_BITMAP_ROW_INDEXED
            NiimbotPacket(228, b"\x01"),  # END_PAGE_PRINT
            NiimbotPacket(PAGE_INDEX_CMD, struct.pack(">H", 1)),
            NiimbotPacket(244, b"\x01"),  # END_PRINT
        ]
        transport = FakeTransport(responses)
        client = PrinterClient(transport=transport)
        img = Image.new("1", (178, 10))

        await client.print_image(
            PrinterModel.D11_H,
            img,
            density=3,
        )

        # V5 start_print sends struct.pack(">HBBBBBBB", ...) -> 9 bytes payload
        start_print_pkt = next(
            p
            for p in transport.written_packets
            if p.type == RequestCodeEnum.START_PRINT
        )
        assert len(start_print_pkt.data) == 9

    run(_test())


def test_unknown_model_fallback_v5_via_protocol_version():
    async def _test():
        # Respond to PrinterStatusData (0xA5) with protocol version >= 302 -> 5
        status_payload = bytearray(13)
        status_payload[10] = 0  # support_color
        status_payload[11] = 3  # raw_version high byte (3*100)
        status_payload[12] = 2  # raw_version low byte (+2 = 302)

        responses = [
            NiimbotPacket(PRINTER_STATUS_DATA_RESP, bytes(status_payload)),
            NiimbotPacket(49, b"\x01"),  # SET_LABEL_DENSITY
            NiimbotPacket(51, b"\x01"),  # SET_LABEL_TYPE
            NiimbotPacket(2, b"\x01"),  # START_PRINT_9B
            NiimbotPacket(20, b"\x01"),  # SET_PAGE_SIZE_9B
            NiimbotPacket(134, b"\x01"),  # PRINT_BITMAP_ROW_INDEXED
            NiimbotPacket(228, b"\x01"),  # END_PAGE_PRINT
            NiimbotPacket(PAGE_INDEX_CMD, struct.pack(">H", 1)),
            NiimbotPacket(244, b"\x01"),  # END_PRINT
        ]
        transport = FakeTransport(responses)
        client = PrinterClient(transport=transport)
        img = Image.new("1", (200, 10))

        await client.print_image(
            PrinterModel.UNKNOWN,
            img,
            density=3,
        )

        start_print_pkt = next(
            p
            for p in transport.written_packets
            if p.type == RequestCodeEnum.START_PRINT
        )
        assert len(start_print_pkt.data) == 9

    run(_test())


def test_unknown_model_fallback_default_v4():
    async def _test():
        # PrinterStatusData fails (NAK packet 0) -> falls back to V4 sequence
        responses = [
            NiimbotPacket(0, b"\x00"),  # PrinterStatusData NAK
            NiimbotPacket(49, b"\x01"),  # SET_LABEL_DENSITY
            NiimbotPacket(51, b"\x01"),  # SET_LABEL_TYPE
            NiimbotPacket(2, b"\x01"),  # START_PRINT (v4)
            NiimbotPacket(4, b"\x01"),  # START_PAGE_PRINT
            NiimbotPacket(20, b"\x01"),  # SET_DIMENSION
            NiimbotPacket(134, b"\x01"),  # PRINT_BITMAP_ROW_INDEXED
            NiimbotPacket(228, b"\x01"),  # END_PAGE_PRINT
            NiimbotPacket(PAGE_INDEX_CMD, struct.pack(">H", 1)),
            NiimbotPacket(244, b"\x01"),  # END_PRINT
        ]
        transport = FakeTransport(responses)
        client = PrinterClient(transport=transport)
        img = Image.new("1", (200, 10))

        await client.print_image(
            PrinterModel.UNKNOWN,
            img,
            density=3,
        )

        sent_types = [p.type for p in transport.written_packets]
        assert RequestCodeEnum.START_PRINT in sent_types
        # V4 start_print sends struct.pack(">HBBBBB", ...) -> 7 bytes data
        start_print_pkt = next(
            p
            for p in transport.written_packets
            if p.type == RequestCodeEnum.START_PRINT
        )
        assert len(start_print_pkt.data) == 7

    run(_test())


CONNECT_ACK = 0xC2


def _page_size(transport):
    packet = next(
        p for p in transport.written_packets if p.type == RequestCodeEnum.SET_DIMENSION
    )
    return struct.unpack(">HH", packet.data)


def _connect_writes(transport):
    return [w for w in transport.written if w[:1] == b"\x03"]


def _print(model, connect_packets):
    transport = FakeTransport([*connect_packets, *_build_standard_responses()])
    client = PrinterClient(transport=transport)
    run(client.print_image(model, Image.new("1", (96, 10)), density=3))
    return transport


def test_connect_packet_has_extra_leading_byte():
    transport = FakeTransport([NiimbotPacket(CONNECT_ACK, b"\x02")])
    client = PrinterClient(transport=transport)
    assert run(client.connect_negotiate()) == ConnectResult.ConnectedNew
    # 0x03 prefix, then 55 55 | C1 | len 1 | 01 | checksum C1 | AA AA
    assert transport.written == [bytes.fromhex("03 5555 C1 01 01 C1 AAAA")]


def test_d11_connected_new_uses_d110_sequence():
    transport = _print(PrinterModel.D11, [NiimbotPacket(CONNECT_ACK, b"\x02")])
    assert len(_connect_writes(transport)) == 1
    assert _page_size(transport) == (10, 96)


def test_d11_connected_uses_old_d11_sequence():
    transport = _print(PrinterModel.D11, [NiimbotPacket(CONNECT_ACK, b"\x01")])
    assert len(_connect_writes(transport)) == 1
    assert _page_size(transport) == (10, 0)


def test_d11_connected_v3_keeps_old_d11_sequence():
    transport = _print(PrinterModel.D11, [NiimbotPacket(CONNECT_ACK, b"\x03")])
    assert _page_size(transport) == (10, 0)


def test_d11_without_connect_answer_still_prints_old_d11():
    class SilentConnect(FakeTransport):
        async def read(self, length, timeout=30.0):
            if self.written and self.written[-1][:1] == b"\x03":
                raise TimeoutError("no answer to connect")
            return await super().read(length, timeout)

    transport = SilentConnect(_build_standard_responses())
    client = PrinterClient(transport=transport)
    run(client.print_image(PrinterModel.D11, Image.new("1", (96, 10)), density=3))
    assert len(_connect_writes(transport)) == 1
    assert _page_size(transport) == (10, 0)


def test_connect_unsupported_returns_none():
    transport = FakeTransport([NiimbotPacket(0, b"\x01")])
    client = PrinterClient(transport=transport)
    assert run(client.connect_negotiate()) is None


def test_d11s_and_other_models_never_send_connect():
    for model in (PrinterModel.D11S, PrinterModel.D110, PrinterModel.HI_NB_D11):
        transport = FakeTransport(_build_standard_responses())
        client = PrinterClient(transport=transport)
        run(client.print_image(model, Image.new("1", (96, 10)), density=3))
        assert not _connect_writes(transport), model


def test_parse_connect_result():
    parse = PrinterClient._parse_connect_result
    assert parse(b"") is None
    assert parse(b"\x00") == ConnectResult.Disconnect
    assert parse(b"\x01") == ConnectResult.Connected
    assert parse(b"\x02\x00") == ConnectResult.ConnectedNew
    assert parse(b"\x03") == ConnectResult.ConnectedV3
    assert parse(b"Z") == ConnectResult.FirmwareErrors
    assert parse(b"\x7f") is None


def test_connect_answered_with_error_packet_falls_back_to_old_d11():
    transport = _print(PrinterModel.D11, [NiimbotPacket(0xDB, b"\x01")])
    assert _page_size(transport) == (10, 0)
    probe = PrinterClient(transport=FakeTransport([NiimbotPacket(0xDB, b"\x01")]))
    assert run(probe.connect_negotiate()) is None


def test_b21_c2b_end_print_retry_honours_cancellation():
    async def _test():
        responses = [
            NiimbotPacket(49, b"\x01"),  # SET_LABEL_DENSITY
            NiimbotPacket(51, b"\x01"),  # SET_LABEL_TYPE
            NiimbotPacket(2, b"\x01"),  # START_PRINT
            NiimbotPacket(4, b"\x01"),  # START_PAGE_PRINT
            NiimbotPacket(20, b"\x01"),  # SET_DIMENSION
            NiimbotPacket(132, b"\x01"),  # PRINT_BITMAP_ROW_INDEXED
            NiimbotPacket(228, b"\x01"),  # END_PAGE_PRINT
            NiimbotPacket(244, b"\x00"),  # END_PRINT still in progress
            NiimbotPacket(208, b"\x01"),  # CANCEL_PRINT acknowledgement
        ]
        transport = FakeTransport(responses)
        client = PrinterClient(transport=transport)
        original = client.end_print

        async def end_print_then_cancel():
            result = await original()
            client.cancel_requested = True
            return result

        client.end_print = end_print_then_cancel  # type: ignore[method-assign]

        result = await client.print_image(
            PrinterModel.B21_C2B, Image.new("1", (96, 10)), density=3, model_id=771
        )

        assert result == {"status": "cancelled"}
        assert client.cancel_requested is False
        types = [p.type for p in transport.written_packets]
        assert types.count(RequestCodeEnum.END_PRINT) == 1
        assert RequestCodeEnum.CANCEL_PRINT in types

    run(_test())


def test_d101_opens_the_session_before_the_d110_sequence():
    transport = _print(
        PrinterModel.D101,
        [
            NiimbotPacket(CONNECT_ACK, b"\x02"),
            NiimbotPacket(0xDD, bytes.fromhex("1f690b470c3a32320104")),
            NiimbotPacket(0x1B, b"\x00"),
        ],
    )
    sent = [p.type for p in transport.written_packets]
    assert sent[:4] == [
        RequestCodeEnum.CONNECT,
        RequestCodeEnum.HEARTBEAT,
        RequestCodeEnum.GET_RFID,
        RequestCodeEnum.SET_LABEL_DENSITY,
    ]
    assert _page_size(transport) == (10, 96)


@pytest.mark.parametrize(
    ("connect_reply", "start_print_length", "page_size_length"),
    [
        (NiimbotPacket(CONNECT_ACK, b"\x03"), 7, 6),
        (NiimbotPacket(CONNECT_ACK, b"\x02"), 1, 4),
        (NiimbotPacket(CONNECT_ACK, b"\x01"), 1, 4),
        (NiimbotPacket(0xDB, b"\x01"), 1, 4),
    ],
    ids=["v3", "new", "connected", "refused"],
)
def test_d101_connect_result_selects_the_sequence(
    connect_reply, start_print_length, page_size_length
):
    transport = _print(
        PrinterModel.D101,
        [
            connect_reply,
            NiimbotPacket(0xDD, bytes.fromhex("1f690b470c3a32320104")),
            NiimbotPacket(0x1B, b"\x00"),
        ],
    )
    sent = {p.type: p.data for p in transport.written_packets}
    assert len(sent[RequestCodeEnum.START_PRINT]) == start_print_length
    assert len(sent[RequestCodeEnum.SET_DIMENSION]) == page_size_length
    # Rows stay one per write on both sequences.
    assert transport.one_row_per_write is True


@pytest.mark.parametrize(("one_row", "writes"), [(True, 3), (False, 1)])
def test_one_row_per_write_keeps_rows_apart(one_row, writes):
    client = MagicMock()
    client.is_connected = True
    client.write_gatt_char = AsyncMock()
    transport = BLETransport(client)
    transport.one_row_per_write = one_row
    transport._coalesce = 133

    async def _send():
        for _ in range(3):
            await transport.write(b"x" * 27, response=False)
        await transport.write(b"end", response=True)

    run(_send())
    rows = client.write_gatt_char.await_args_list[:-1]
    assert len(rows) == writes
    assert b"".join(call.args[1] for call in rows) == b"x" * 81


def test_only_the_d101_sends_one_row_per_write():
    opening = [
        NiimbotPacket(CONNECT_ACK, b"\x02"),
        NiimbotPacket(0xDD, bytes.fromhex("1f690b470c3a32320104")),
        NiimbotPacket(0x1B, b"\x00"),
    ]
    assert _print(PrinterModel.D101, opening).one_row_per_write is True
    assert getattr(_print(PrinterModel.D110, []), "one_row_per_write", False) is False
