"""Model-ID routing for B21-C2B printer variants."""

import asyncio
from contextlib import asynccontextmanager

from PIL import Image
from blesession import SessionTrace

from custom_components.niimbot.niimprint.parser import InfoEnum, NiimbotDevice


class _BLEDevice:
    name = "B21-C2B"
    address = "AA:BB:CC:DD:EE:01"


def test_device_passes_model_id_to_print_protocol():
    async def _test():
        for model_id in (771, 775):
            device = NiimbotDevice(_BLEDevice.address)
            device.model = "B21_C2B"
            device.ble_data.model = "B21_C2B"
            device.ble_data.devicetype = str(model_id)
            received: list[int | None] = []

            class _Printer:
                on_progress = None

                async def print_image(self, *_args, **kwargs):
                    received.append(kwargs["model_id"])
                    return {"status": "ok"}

            @asynccontextmanager
            async def _operation(*_args, **_kwargs):
                device._active_trace = SessionTrace()
                yield _Printer()

            async def _refresh_after_print(_printer):
                return None

            device._operation = _operation  # type: ignore[method-assign]
            device._refresh_after_print = _refresh_after_print  # type: ignore[method-assign]
            result = await device.print_image(
                _BLEDevice(), Image.new("1", (96, 10)), density=3
            )

            assert result["status"] == "ok"
            assert received == [model_id]

    asyncio.run(_test())


def test_device_reads_model_id_when_model_is_known_but_devicetype_is_empty():
    async def _test():
        device = NiimbotDevice(_BLEDevice.address)
        device.model = "B21_C2B"
        device.ble_data.model = "B21_C2B"
        received: list[int | None] = []
        queried: list[object] = []

        class _Printer:
            on_progress = None

            async def get_info(self, key):
                queried.append(key)
                return 771

            async def print_image(self, *_args, **kwargs):
                received.append(kwargs["model_id"])
                return {"status": "ok"}

        @asynccontextmanager
        async def _operation(*_args, **_kwargs):
            device._active_trace = SessionTrace()
            yield _Printer()

        async def _refresh_after_print(_printer):
            return None

        device._operation = _operation  # type: ignore[method-assign]
        device._refresh_after_print = _refresh_after_print  # type: ignore[method-assign]
        result = await device.print_image(
            _BLEDevice(), Image.new("1", (96, 10)), density=3
        )

        assert result["status"] == "ok"
        assert queried == [InfoEnum.DEVICETYPE]
        assert received == [771]
        assert device.model == "B21_C2B"

    asyncio.run(_test())
