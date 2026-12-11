"""Shared device class for non-Niimbot BLE label printers.

A third-party printer reuses everything around the protocol: the device lock,
``blesession`` connect/disconnect, the session trace and report, last error,
print duration and progress. Only the job itself differs, so a driver
implements ``_print_job`` and describes its printhead in ``META``.

These printers have no status protocol worth polling, so the coordinator never
connects to them: an update only reports what the advertisement already told
Home Assistant. A connection is made for a print and released afterwards.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any, ClassVar

from bleak.backends.device import BLEDevice
from blesession import ble_session, stages
from PIL import Image

from ..niimprint.parser import BLEData, NiimbotDevice
from ..niimprint.printer import acquire_mtu

_LOGGER = logging.getLogger(__name__)


class PrinterLink:
    """The open GATT link a driver prints over, plus its facts for the report."""

    def __init__(self, client) -> None:
        self.client = client

    def link_facts(self) -> dict[str, float]:
        """MTU and write size for the session report."""
        mtu = getattr(self.client, "mtu_size", None)
        if not mtu:
            return {}
        return {"mtu": mtu, "write_size": self.write_size}

    @property
    def write_size(self) -> int:
        """Largest payload one GATT write may carry on this link."""
        mtu = getattr(self.client, "mtu_size", 23) or 23
        return max(20, mtu - 3)


class ThirdPartyPrinterDevice(NiimbotDevice):
    """A BLE printer of another brand, driven through the Niimbot device API.

    Subclasses set ``FAMILY``, ``MANUFACTURER``, ``MODEL`` and ``META`` and
    implement ``_print_job``. ``META`` follows ``PrinterModelMeta`` closely
    enough for the shared helpers: ``printheadPixels`` (exact) caps the image
    width, ``paperTypes`` the label types and ``density*`` the density range.
    """

    FAMILY: ClassVar[str]
    MANUFACTURER: ClassVar[str]
    MODEL: ClassVar[str]
    META: ClassVar[dict[str, Any]]

    def __init__(self, address, keep_connection=False, **_kwargs) -> None:
        # Connection sound is a Niimbot setting; None keeps it out of the data.
        super().__init__(address, keep_connection=False, connection_sound_seed=None)
        # A third-party job always ends with a disconnect: none of these
        # printers is polled, so a kept link would only hold a proxy slot.
        self.keep_connection = False
        self.model = self.MODEL
        self.ble_data = BLEData(
            address=address,
            name=self.MODEL,
            identifier=address.replace(":", "")[-6:],
            model=self.MODEL,
            manufacturer=self.MANUFACTURER,
            sensors={"last_error": None, "print_progress": 0.0},
        )
        self._link: PrinterLink | None = None

    # -- capabilities -------------------------------------------------------

    def get_model_meta(self):
        return self.META

    def supports_printer_settings(self) -> bool:
        """No density/speed/label-type report, auto-shutdown or connection sound."""
        return False

    def supports_label_rfid(self) -> bool:
        return False

    def supports_ribbon_rfid(self) -> bool:
        return False

    def supports_calibration(self) -> bool:
        return False

    def supports_label_position_calibration(self) -> bool:
        return False

    def supports_height_calibration(self) -> bool:
        return False

    def supports_print_test_page(self) -> bool:
        return False

    # -- connection ---------------------------------------------------------

    async def _ensure_printer(self, ble_device: BLEDevice) -> PrinterLink:  # type: ignore[override]
        """Open a ``blesession`` like the Niimbot path, without its client."""
        if ble_device.name:
            self._ble_name = ble_device.name
        session = ble_session(
            ble_device,
            trace=self._active_trace,
            name=ble_device.address,
            client=None,
            keep=False,
            use_services_cache=False,
        )
        client = await session.__aenter__()
        self._open_session = session
        self.client = client
        await acquire_mtu(client)
        self._link = PrinterLink(client)
        self._notify_connection()
        return self._link

    async def _release_printer(self) -> None:
        self._link = None
        await super()._release_printer()

    # -- polling ------------------------------------------------------------

    async def update_device(self, ble_device: BLEDevice) -> BLEData:
        """Report the advertisement only; never connect for a poll."""
        if ble_device.name:
            self._ble_name = ble_device.name
        return self.ble_data

    async def refresh_info(self, ble_device: BLEDevice) -> BLEData:
        return await self.update_device(ble_device)

    # -- printing -----------------------------------------------------------

    async def print_image(
        self,
        ble_device: BLEDevice,
        image: Image.Image,
        density: int,
        label_type: int | None = None,
        copies: int = 1,
        before_connect: Callable[[], None] | None = None,
    ) -> dict:
        """Print ``copies`` of one image; same contract as NiimbotDevice."""
        async with self.lock:
            if before_connect is not None:
                before_connect()
            self._is_printing = True
            self._print_start_time = time.time()
            self._print_end_time = None
            self.begin_print_progress()
            self._notify_printing()
            try:
                async with self._operation(ble_device, "print") as link:
                    trace = self._active_trace
                    assert trace is not None
                    trace.note(copies=copies, density=density)
                    try:
                        with trace.timed(stages.TRANSFER):
                            await self._print_job(
                                link,
                                image,
                                density=density,
                                label_type=label_type,
                                copies=copies,
                            )
                    except Exception as err:
                        self._record_error(err)
                        raise
                    self.print_progress = 100.0
                    self.ble_data.sensors["print_progress"] = 100.0
            finally:
                self._print_end_time = time.time()
                self._is_printing = False
                self._notify_printing()
                self._notify_progress()
        return {"status": "ok", "duration": self.print_duration, "copies": copies}

    def _set_progress(self, done: int, total: int) -> None:
        """Report job progress (0-99 while sending; 100 is set on success)."""
        if total <= 0:
            return
        self.print_progress = min(99.0, round(100.0 * done / total, 1))
        self.ble_data.sensors["print_progress"] = self.print_progress
        self._notify_progress()

    async def _print_job(
        self,
        link: PrinterLink,
        image: Image.Image,
        *,
        density: int,
        label_type: int | None,
        copies: int,
    ) -> None:
        raise NotImplementedError
