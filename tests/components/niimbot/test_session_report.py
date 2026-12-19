"""BLE session traces and the diagnostic report built from them."""

import asyncio

from PIL import Image
import pytest
from blesession import SessionTrace, fallback_report, stages

from custom_components.niimbot.niimprint.parser import NiimbotDevice
from custom_components.niimbot.niimprint.printer import (
    PrinterError,
    PrinterErrorCodeEnum,
)
from custom_components.niimbot.session_report import (
    build_session_report,
    likely_cause,
)


def run(coro):
    return asyncio.run(coro)


class _Ble:
    name = "B1"
    address = "aa:bb:cc:dd:ee:ff"


def _record_sessions(device: NiimbotDevice) -> list[str]:
    """Wire ``callback_session`` the way ``__init__`` does, without hass."""
    calls: list[str] = []

    def _publish(operation, trace, outcome):
        calls.append(operation)
        report = fallback_report(operation, trace=trace, exc=outcome)
        if device.last_error_trace is trace:
            device.last_error_report = report
        device.reports.record(report)

    device.callback_session = _publish
    return calls


def _patch_link(
    device: NiimbotDevice, printer, *, fail: BaseException | None = None
) -> None:
    async def _ensure(_ble):
        if fail is not None:
            raise fail
        return printer

    async def _release():
        return None

    device._ensure_printer = _ensure  # type: ignore[method-assign]
    device._release_printer = _release  # type: ignore[method-assign]


def test_a_later_failure_does_not_replace_the_print_report():
    """Print Duration reads reports.of("print"); a refresh failure is last_failure."""
    device = NiimbotDevice("aa:bb:cc:dd:ee:ff")
    printed = device.reports.record({"operation": "print", "success": True})
    assert device.reports.of("print") is printed
    assert device.reports.last_failure is None

    failed = device.reports.record(
        {"operation": "refresh_info", "success": False, "error": "down"}
    )
    assert device.reports.of("print") is printed
    assert device.reports.last_failure is failed
    assert device.reports.failures == 1


def test_a_successful_print_keeps_the_previous_failure():
    device = NiimbotDevice("aa:bb:cc:dd:ee:ff")
    failed = device.reports.record(
        {"operation": "print", "success": False, "error": "cover"}
    )
    assert device.reports.of("print") is failed
    assert device.reports.last_failure is failed

    printed = device.reports.record({"operation": "print", "success": True})
    assert device.reports.of("print") is printed
    assert device.reports.last_failure is failed
    assert device.reports.failures == 1


def test_cover_open_has_its_own_sentence():
    text = likely_cause(stages.TRANSFER, None, "Printer error: CoverOpen", {}, "print")
    assert "cover" in text.lower()


def test_status_poll_connect_failure_is_described_as_normal():
    text = likely_cause(stages.CONNECT, None, "could not connect", {}, "update")
    assert "poll" in text.lower()


def test_report_carries_stages_radio_and_cause(monkeypatch):
    monkeypatch.setattr(
        "custom_components.niimbot.session_report.radio_facts",
        lambda *_args, **_kwargs: {
            "via": "kitchen",
            "via_type": "proxy",
            "rssi": -70,
            "paths": 1,
        },
    )
    trace = SessionTrace()
    with trace.timed(stages.CONNECT):
        pass
    with pytest.raises(PrinterError):
        with trace.timed(stages.TRANSFER):
            raise PrinterError(PrinterErrorCodeEnum.CoverOpen)
    report = build_session_report(
        None,  # type: ignore[arg-type]
        "aa:bb:cc:dd:ee:ff",
        operation="print",
        trace=trace,
        exc=PrinterError(PrinterErrorCodeEnum.CoverOpen),
    )
    assert report["success"] is False
    assert report["operation"] == "print"
    assert report["failed_stage"] == stages.TRANSFER
    assert "connect_s" in report
    assert "transfer_s" in report
    assert report["via"] == "kitchen"
    assert "cover" in report["likely_cause"].lower()


def test_failure_is_counted_and_kept_after_a_later_success():
    async def _test():
        device = NiimbotDevice("aa:bb:cc:dd:ee:ff")
        _record_sessions(device)
        _patch_link(device, None, fail=OSError("down"))
        with pytest.raises(OSError):
            await device.update_device(_Ble())  # type: ignore[arg-type]
        assert device.reports.failures == 1
        assert device.reports.last_failure["operation"] == "update"
        assert device.reports.last_failure_at is not None
        failed = device.reports.last_failure

        printer = _Printer()
        _patch_link(device, printer)
        assert await device.calibrate_height(_Ble()) is True  # type: ignore[arg-type]
        assert device.reports.failures == 1
        assert device.reports.last_failure is failed

    run(_test())


def test_print_failure_records_transfer_and_the_error_sensor_trace():
    async def _test():
        device = NiimbotDevice("aa:bb:cc:dd:ee:ff")
        device.model = "B1"
        device.ble_data.model = "B1"
        device.ble_data.devicetype = "4096"
        printer = _Printer()

        async def _print(*_args, **_kwargs):
            raise PrinterError(PrinterErrorCodeEnum.LackPaper)

        printer.print_image = _print  # type: ignore[method-assign]
        _patch_link(device, printer)
        _record_sessions(device)

        with pytest.raises(PrinterError):
            await device.print_image(
                _Ble(),  # type: ignore[arg-type]
                Image.new("1", (8, 8)),
                3,
                label_type=1,
            )

        assert device.last_error == "LackPaper"
        assert device.reports.failures == 1
        assert device.reports.last_failure["operation"] == "print"
        assert device.last_error_report is device.reports.last_failure
        trace = device.last_print_trace
        assert trace is device.last_error_trace
        assert trace is not None
        assert trace.failed_primary == stages.TRANSFER
        assert "transfer_s" in {f"{name}_s" for name in trace.timings}
        assert "prepare_s" in {f"{name}_s" for name in trace.timings}

    run(_test())


def test_asleep_poll_does_not_replace_the_last_real_failure():
    async def _test():
        device = NiimbotDevice("aa:bb:cc:dd:ee:ff")
        device.model = "B1"
        device.ble_data.model = "B1"
        device.ble_data.devicetype = "4096"
        calls = _record_sessions(device)

        printer = _Printer()

        async def _print(*_args, **_kwargs):
            raise PrinterError(PrinterErrorCodeEnum.CoverOpen)

        printer.print_image = _print  # type: ignore[method-assign]
        _patch_link(device, printer)
        with pytest.raises(PrinterError):
            await device.print_image(
                _Ble(),  # type: ignore[arg-type]
                Image.new("1", (8, 8)),
                3,
                label_type=1,
            )
        failed = device.reports.last_failure
        assert device.reports.failures == 1
        assert calls == ["print"]

        async def _asleep(_ble):
            trace = device._active_trace
            assert trace is not None
            with trace.timed(stages.CONNECT):
                raise OSError("asleep")

        device._ensure_printer = _asleep  # type: ignore[method-assign]
        with pytest.raises(OSError):
            await device.update_device(_Ble())  # type: ignore[arg-type]
        assert device.reports.failures == 1
        assert device.reports.last_failure is failed
        assert calls == ["print"]

    run(_test())


def test_fresh_connect_uses_ble_session():
    """Opening a link is blesession's job, including the service-cache bypass."""

    async def _test():
        device = NiimbotDevice("aa:bb:cc:dd:ee:ff")
        seen: dict = {}

        class _Client:
            is_connected = True

        class _Session:
            async def __aenter__(self):
                seen["entered"] = True
                return _Client()

            async def __aexit__(self, *_exc):
                seen["exited"] = True

        def _ble_session(*_args, **kwargs):
            seen["kwargs"] = kwargs
            return _Session()

        class _Held:
            heartbeat_payload = None

            async def start_notify(self):
                return None

            async def stop_notify(self):
                return None

        device._active_trace = SessionTrace()
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(
                "custom_components.niimbot.niimprint.parser.ble_session", _ble_session
            )
            patch.setattr(
                "custom_components.niimbot.niimprint.parser.PrinterClient",
                lambda *args, **kwargs: _Held(),
            )
            await device._ensure_printer(_Ble())  # type: ignore[arg-type]
            await device._release_printer()

        assert seen["entered"] is True
        assert seen["exited"] is True
        assert seen["kwargs"]["keep"] is False
        assert seen["kwargs"]["use_services_cache"] is False

    run(_test())


def _ensure_with_mtu_probe(
    *, reused: bool, acquire_error=None, alternate_profile: bool = False
) -> list[str]:
    """Run ``_ensure_printer`` and return the order of MTU and subscribe calls."""
    calls: list[str] = []

    async def _test():
        device = NiimbotDevice("aa:bb:cc:dd:ee:ff", keep_connection=True)

        async def _acquire():
            calls.append("acquire")
            if acquire_error is not None:
                raise acquire_error

        class _Client:
            is_connected = True
            _backend = type("_Backend", (), {"_acquire_mtu": staticmethod(_acquire)})()

        client = _Client()

        class _Session:
            async def __aenter__(self):
                return client

            async def __aexit__(self, *_exc):
                return None

        class _Held:
            heartbeat_payload = None

            def __init__(self):
                self._transport = type(
                    "_Transport", (), {"_alternate_profile": alternate_profile}
                )()

            async def start_notify(self):
                calls.append("subscribe")

            async def connect_negotiate(self):
                calls.append("connect")

        if reused:
            device.client = client  # type: ignore[assignment]
            device._printer = _Held()  # type: ignore[assignment]
        device._active_trace = SessionTrace()
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(
                "custom_components.niimbot.niimprint.parser.ble_session",
                lambda *_a, **_k: _Session(),
            )
            patch.setattr(
                "custom_components.niimbot.niimprint.parser.PrinterClient",
                lambda *_a, **_k: _Held(),
            )
            await device._ensure_printer(_Ble())  # type: ignore[arg-type]

    run(_test())
    return calls


def test_a_new_link_acquires_the_mtu_before_subscribing():
    assert _ensure_with_mtu_probe(reused=False) == ["acquire", "subscribe"]


def test_a_failing_mtu_acquire_does_not_stop_the_connect():
    calls = _ensure_with_mtu_probe(reused=False, acquire_error=OSError("dbus"))
    assert calls == ["acquire", "subscribe"]


def test_realtek_profile_negotiates_after_subscription():
    assert _ensure_with_mtu_probe(reused=False, alternate_profile=True) == [
        "acquire",
        "subscribe",
        "connect",
    ]


def test_a_cancelled_acquire_leaves_no_stale_printer_for_the_next_call():
    async def _test():
        device = NiimbotDevice("aa:bb:cc:dd:ee:ff", keep_connection=True)
        release = asyncio.Event()

        async def _acquire():
            await release.wait()

        class _Client:
            is_connected = True
            _backend = type("_B", (), {"_acquire_mtu": staticmethod(_acquire)})()

        class _Session:
            async def __aenter__(self):
                return _Client()

            async def __aexit__(self, *_exc):
                return None

        class _Held:
            heartbeat_payload = None

            async def start_notify(self):
                return None

        created = []

        def _make(*_a, **_k):
            created.append(_Held())
            return created[-1]

        device._printer = _Held()  # type: ignore[assignment]  # the old link's
        device._active_trace = SessionTrace()
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(
                "custom_components.niimbot.niimprint.parser.ble_session",
                lambda *_a, **_k: _Session(),
            )
            patch.setattr(
                "custom_components.niimbot.niimprint.parser.PrinterClient", _make
            )
            first = asyncio.ensure_future(device._ensure_printer(_Ble()))  # type: ignore[arg-type]
            await asyncio.sleep(0.01)
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            assert device._printer is None
            release.set()
            await asyncio.sleep(0.01)
            await device._ensure_printer(_Ble())  # type: ignore[arg-type]
        assert len(created) == 1
        assert device._printer is created[0]

    run(_test())


def test_a_reused_link_does_not_acquire_the_mtu_again():
    assert _ensure_with_mtu_probe(reused=True) == []


def test_reused_connection_reuses_the_link():
    async def _test():
        device = NiimbotDevice("aa:bb:cc:dd:ee:ff", keep_connection=True)

        class _Client:
            is_connected = True

        class _Held:
            heartbeat_payload = None

        device.client = _Client()
        device._printer = _Held()  # type: ignore[assignment]
        device._active_trace = SessionTrace()
        await device._ensure_printer(_Ble())  # type: ignore[arg-type]
        await device._release_printer()
        assert device._active_trace.facts["reused"] is True
        assert stages.CONNECT not in device._active_trace.timings
        assert device.client is not None

    run(_test())


def test_refresh_info_failure_is_attributed_to_info():
    async def _test():
        device = NiimbotDevice("aa:bb:cc:dd:ee:ff")

        async def _load(_printer, force=False):
            raise RuntimeError("status")

        device._load_printer_info = _load  # type: ignore[method-assign]
        _patch_link(device, _Printer())
        _record_sessions(device)
        with pytest.raises(RuntimeError):
            await device.refresh_info(_Ble())  # type: ignore[arg-type]
        report = device.reports.last_failure
        assert report is not None
        assert report["failed_detail"] == "info"
        assert report["operation"] == "refresh_info"
        assert device.reports.failures == 1

    run(_test())


def test_refresh_info_connect_failure_is_a_real_failure():
    """Unlike the background poll, a user-triggered refresh that cannot
    connect must land on Last Failure."""

    async def _test():
        device = NiimbotDevice("aa:bb:cc:dd:ee:ff")
        calls = _record_sessions(device)

        async def _asleep(_ble):
            trace = device._active_trace
            assert trace is not None
            with trace.timed(stages.CONNECT):
                raise OSError("asleep")

        device._ensure_printer = _asleep  # type: ignore[method-assign]

        async def _release():
            return None

        device._release_printer = _release  # type: ignore[method-assign]
        with pytest.raises(OSError):
            await device.refresh_info(_Ble())  # type: ignore[arg-type]
        assert device.reports.failures == 1
        assert device.reports.last_failure["operation"] == "refresh_info"
        assert calls == ["refresh_info"]

    run(_test())


def _expose(client, service_uuid, char_uuid, **kwargs):
    """``add_characteristic`` plus what bleak's real ``services`` also offers:
    ``get_characteristic`` across services and ``service_uuid`` on the result."""
    char = client.add_characteristic(service_uuid, char_uuid, **kwargs)
    char.service_uuid = service_uuid

    def get_characteristic(uuid):
        for service in client.services.by_uuid.values():
            found = service.get_characteristic(uuid)
            if found is not None:
                return found
        return None

    client.services.get_characteristic = get_characteristic
    return char


class _Printer:
    async def calibrate_height(self) -> bool:
        return True


def test_a_dropped_link_ends_the_command_without_the_step_timeout():
    """A printer that powers off mid-command must not sit out the read timeout."""

    async def _test():
        from blesession import SessionDropped, ble_session
        from blesession import session as session_mod
        from blesession.testing import FakeClient, FakeDevice, fake_connect

        from custom_components.niimbot.niimprint.printer import (
            BLETransport,
            PrinterClient,
            CHARACTERISTIC_UUID,
            RequestCodeEnum,
            SERVICE_UUID,
        )

        client = FakeClient()
        _expose(client, SERVICE_UUID, CHARACTERISTIC_UUID)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(session_mod, "establish_connection", fake_connect(client))
            async with ble_session(FakeDevice()):
                transport = BLETransport(client)
                printer = PrinterClient(transport=transport)
                await printer.start_notify()
                # A reply that already arrived is the answer, even if the
                # link went away before it was read.
                client.reply(b"\x55\x55")
                client.drop()
                assert await transport.read(8, timeout=30) == b"\x55\x55"

                started = asyncio.get_running_loop().time()
                with pytest.raises(SessionDropped, match="link dropped"):
                    await printer._transceive(
                        RequestCodeEnum.HEARTBEAT, b"\x01", timeout=30
                    )
                assert asyncio.get_running_loop().time() - started < 1

    run(_test())


def test_link_failures_keep_the_library_sentence_and_key(monkeypatch):
    from blesession import SessionDropped, WriteTimeout

    from custom_components.niimbot.session_report import build_session_report

    monkeypatch.setattr(
        "custom_components.niimbot.session_report.radio_facts",
        lambda *_args, **_kwargs: {},
    )
    trace = SessionTrace()
    with trace.timed(stages.TRANSFER):
        pass
    cases = [
        (WriteTimeout(10, step="printer command"), "write_timeout"),
        (
            SessionDropped("The link dropped while waiting for a printer reply"),
            "link_lost",
        ),
    ]
    for exc, key in cases:
        report = build_session_report(
            None, "aa:bb:cc:dd:ee:ff", operation="print", trace=trace, exc=exc
        )
        assert report["likely_cause_key"] == key
        # The library's sentence wins over a printer error token in the text.
        assert "printer error" not in report["likely_cause"].lower()


def test_a_link_drop_while_waiting_for_a_reply_ends_the_command_at_once():
    async def _test():
        from blesession import SessionDropped, ble_session
        from blesession import session as session_mod
        from blesession.testing import FakeClient, FakeDevice, fake_connect

        from custom_components.niimbot.niimprint.printer import (
            BLETransport,
            PrinterClient,
            CHARACTERISTIC_UUID,
            RequestCodeEnum,
            SERVICE_UUID,
        )

        client = FakeClient()
        _expose(client, SERVICE_UUID, CHARACTERISTIC_UUID)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(session_mod, "establish_connection", fake_connect(client))
            async with ble_session(FakeDevice()):
                printer = PrinterClient(transport=BLETransport(client))
                await printer.start_notify()
                asyncio.get_running_loop().call_later(0.05, client.drop)
                started = asyncio.get_running_loop().time()
                with pytest.raises(SessionDropped):
                    await printer._transceive(
                        RequestCodeEnum.HEARTBEAT, b"\x01", timeout=30
                    )
                assert asyncio.get_running_loop().time() - started < 1

    run(_test())


def test_a_hung_write_is_bounded():
    async def _test():
        from blesession import WriteTimeout, ble_session
        from blesession import session as session_mod
        from blesession.testing import FakeClient, FakeDevice, fake_connect

        from custom_components.niimbot.niimprint.printer import BLETransport

        client = FakeClient()
        client.write_delay_s = 3600
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(session_mod, "establish_connection", fake_connect(client))
            async with ble_session(FakeDevice()):
                transport = BLETransport(client, write_timeout=0.05)
                with pytest.raises(WriteTimeout):
                    await asyncio.wait_for(transport.write(b"x", True), 5)

    run(_test())


def test_a_hung_disconnect_is_bounded(monkeypatch):
    from blesession.testing import FakeClient

    monkeypatch.setattr(
        "custom_components.niimbot.niimprint.parser.DISCONNECT_TIMEOUT_S", 0.05
    )
    device = NiimbotDevice("aa:bb:cc:dd:ee:ff")
    client = FakeClient()
    client.disconnect_delay_s = 3600
    device.client = client
    asyncio.run(asyncio.wait_for(device.disconnect(), 5))
    assert device.client is client


def test_an_unclassified_failure_still_carries_a_likely_cause(monkeypatch):
    from custom_components.niimbot.session_report import build_session_report

    monkeypatch.setattr(
        "custom_components.niimbot.session_report.radio_facts",
        lambda *_args, **_kwargs: {},
    )
    report = build_session_report(
        None,
        "aa:bb:cc:dd:ee:ff",
        operation="print",
        trace=SessionTrace(),
        exc=RuntimeError("boom"),
    )
    assert report["likely_cause"]


def test_a_printer_without_the_characteristic_fails_as_a_gatt_mismatch():
    async def _test():
        from blesession import GattMismatch
        from blesession.testing import FakeClient

        from custom_components.niimbot.niimprint.printer import (
            CHARACTERISTIC_UUID,
            SERVICE_UUID,
            BLETransport,
        )

        client = FakeClient()
        _expose(
            client,
            "0000ffe0-0000-1000-8000-00805f9b34fb",
            "00002a00-0000-1000-8000-00805f9b34fb",
        )
        with pytest.raises(GattMismatch, match="service"):
            await BLETransport(client).start_notify(CHARACTERISTIC_UUID)
        _expose(client, SERVICE_UUID, CHARACTERISTIC_UUID, properties=("write",))
        with pytest.raises(GattMismatch, match="notify"):
            await BLETransport(client).start_notify(CHARACTERISTIC_UUID)

    run(_test())


def test_services_not_discovered_yet_are_left_to_the_subscribe_recovery():
    async def _test():
        from bleak import BleakError
        from blesession.testing import FakeClient

        from custom_components.niimbot.niimprint.printer import (
            CHARACTERISTIC_UUID,
            BLETransport,
        )

        class _Undiscovered(FakeClient):
            @property
            def services(self):
                raise BleakError("Service Discovery has not been performed yet")

            @services.setter
            def services(self, _value):
                pass

        client = _Undiscovered()
        await BLETransport(client).start_notify(CHARACTERISTIC_UUID)
        assert CHARACTERISTIC_UUID in client.subscribed

    run(_test())


def test_a_printer_error_is_a_device_error_and_reports_its_code_name():
    from blesession import DeviceError

    err = PrinterError(PrinterErrorCodeEnum.CoverOpen)
    assert isinstance(err, DeviceError)
    assert isinstance(err, ConnectionError)
    assert str(err) == "Printer error: CoverOpen"
    assert err.code is PrinterErrorCodeEnum.CoverOpen

    device = NiimbotDevice("aa:bb:cc:dd:ee:ff")
    device._apply_error(err)
    assert device.last_error == "CoverOpen"


def test_a_characteristic_under_another_service_is_still_accepted():
    async def _test():
        from blesession.testing import FakeClient

        from custom_components.niimbot.niimprint.printer import (
            CHARACTERISTIC_UUID,
            BLETransport,
        )

        client = FakeClient()
        _expose(client, "0000ffe0-0000-1000-8000-00805f9b34fb", CHARACTERISTIC_UUID)
        await BLETransport(client).start_notify(CHARACTERISTIC_UUID)
        assert CHARACTERISTIC_UUID in client.subscribed

    run(_test())


class _LinkedPrinter(_Printer):
    async def print_image(self, *_args, **_kwargs):
        return {"status": "ok"}

    def link_facts(self) -> dict[str, float]:
        return {"mtu": 247, "write_size": 244, "chunk_size": 237, "chunk_gap_s": 0.012}


async def _print(device: NiimbotDevice) -> None:
    device.model = "B1"
    device.ble_data.model = "B1"
    device.ble_data.devicetype = "4096"
    await device.print_image(_Ble(), Image.new("1", (8, 8)), 3, label_type=1)  # type: ignore[arg-type]


def test_a_session_records_the_negotiated_link_facts():
    async def _test():
        device = NiimbotDevice("aa:bb:cc:dd:ee:ff")
        _record_sessions(device)
        _patch_link(device, _LinkedPrinter())
        await _print(device)
        report = device.last_print_trace.as_dict()
        assert report["mtu"] == 247
        assert report["write_size"] == 244
        assert report["chunk_size"] == 237
        assert report["chunk_gap_s"] == 0.012

    run(_test())


def test_a_link_facts_failure_does_not_fail_the_session():
    async def _test():
        device = NiimbotDevice("aa:bb:cc:dd:ee:ff")
        _record_sessions(device)
        printer = _LinkedPrinter()

        def broken():
            raise RuntimeError("link gone")

        printer.link_facts = broken  # type: ignore[method-assign]
        _patch_link(device, printer)
        await _print(device)
        assert device.reports.of("print")["success"] is True
        assert "chunk_size" not in device.last_print_trace.as_dict()

    run(_test())


def test_a_failed_print_still_carries_the_link_facts():
    async def _test():
        device = NiimbotDevice("aa:bb:cc:dd:ee:ff")
        _record_sessions(device)
        printer = _LinkedPrinter()

        async def _print_fails(*_args, **_kwargs):
            raise PrinterError(PrinterErrorCodeEnum.LackPaper)

        printer.print_image = _print_fails  # type: ignore[method-assign]
        _patch_link(device, printer)
        with pytest.raises(PrinterError):
            await _print(device)
        for trace in (device.last_print_trace, device.last_error_trace):
            assert trace.as_dict()["chunk_size"] == 237

    run(_test())
