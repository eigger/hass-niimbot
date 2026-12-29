import abc
import asyncio
import enum
import logging
import struct
import time
import warnings
from asyncio import CancelledError, sleep
from collections.abc import Callable
from typing import Any, TypeVar

from bleak import BleakClient, BleakError
from bleak.backends.characteristic import BleakGATTCharacteristic
from blesession import (
    WRITE_TIMEOUT_S,
    DeviceError,
    GattMismatch,
    Notifications,
    characteristic_or_raise,
    guarded_write,
)
from blesession.link import connected_via
from PIL import Image, ImageOps

from .model import (
    PrinterModel,
    PrintGeneration,
    default_label_type_code,
    density_range,
    get_printer_meta_by_model,
    get_supported_label_type_codes,
)
from .packet import NiimbotPacket

WrapFuncType = TypeVar("WrapFuncType", bound=Callable[..., Any])

_LOGGER = logging.getLogger(__name__)

# PrintBitmapRowIndexed is only safe at or below this black-pixel count.
INDEXED_BLACK_PIXEL_LIMIT = 6
# Mid-transfer checkpoint interval (niimblue ImageEncoder).
CHECK_LINE_INTERVAL = 200
# Unsolicited page-complete notification.
PAGE_INDEX_CMD = 0xE0
PRINTER_CHECK_LINE_RESP = 0xD3
PRINTER_STATUS_DATA_RESP = 0xB5

# Without a larger write size, BLE image data uses no-response writes in short
# chunks, paced between writes (see BLE_COALESCE_MAX for links that allow more).
BLE_WRITE_CHUNK_SIZE = 20
BLE_WRITE_CHUNK_DELAY = 0.004
# Row packets are coalesced into writes of up to the size the link reports (the MTU
# less the 3-byte ATT header), capped here. Local BlueZ adapters use this path too
# once the MTU is acquired after connecting (#190). 237 is what ESPHome proxies
# reported with a B1 and a D110, where the 12 ms pause below was measured; it is not
# yet measured on BlueZ, and larger writes are unmeasured, so they are not used.
BLE_COALESCE_MAX = 237
# Pause after each coalesced write; 4 ms lost rows through ESPHome proxies (#156).
BLE_COALESCED_WRITE_DELAY = 0.012
# Pause after Connect before a D101 is asked anything else.
D101_CONNECT_SETTLE = 0.5


SERVICE_UUID = "e7810a71-73ae-499d-8c15-faa9aef0c3f2"
CHARACTERISTIC_UUID = "bef8d6c9-9c21-4c9e-b632-bd58c1009f9f"
# B21_C2B printers with Realtek BLE expose their Niimbot data channel here.
REALTEK_SERVICE_UUID = "0000e0ff-3c17-d293-8e48-14fe2e4da212"
REALTEK_DATA_UUID = "0000ffe1-0000-1000-8000-00805f9b34fb"
# Attempts to select the data channel while GATT discovery may still be running.
PROFILE_DISCOVERY_ATTEMPTS = 3
PROFILE_DISCOVERY_TIMEOUT_S = 5.0

# niimblue: models where lidClosed state is inverted
INVERTED_LID_MODELS = [
    512,
    514,
    513,
    2304,
    2320,
    1792,
    3584,
    5120,
    2560,
    3840,
    4352,
    272,
    273,
    274,
]

# Settle after print progress reaches 100 when a printer reports neither a page
# count nor feed progress, before END_PRINT (see wait_print_complete).
PRINT_SETTLE_SECONDS = 5.0
# The D110 task can report progress 100 long before the label is printed.
PRINT_SETTLE_REQUIRE_PAGE_SECONDS = 15.0
# Models whose niimblue print task enables the mid-transfer CheckLine.
CHECK_LINE_MODELS = frozenset({PrinterModel.B21, PrinterModel.B21_L2B})


class InfoEnum(enum.IntEnum):
    DENSITY = 1
    PRINTSPEED = 2
    LABELTYPE = 3
    LANGUAGETYPE = 6
    AUTOSHUTDOWNTIME = 7
    DEVICETYPE = 8
    SOFTVERSION = 9
    BATTERY = 10
    DEVICESERIAL = 11
    HARDVERSION = 12
    AREA = 15


class ConnectResult(enum.IntEnum):
    """First byte of the Connect (0xC2) response, as in niimbluelib."""

    Disconnect = 0
    Connected = 1
    ConnectedNew = 2
    ConnectedV3 = 3
    FirmwareErrors = 90


# The Connect request is framed with one extra leading byte before 55 55.
CONNECT_PREFIX = b"\x03"
CONNECT_TIMEOUT = 1.5


class RequestCodeEnum(enum.IntEnum):
    CONNECT = 193  # 0xC1
    GET_INFO = 64  # 0x40
    GET_RFID = 26  # 0x1A
    GET_RFID2 = 28  # 0x1C
    HEARTBEAT = 220  # 0xDC
    SET_LABEL_TYPE = 35  # 0x23
    SET_LABEL_DENSITY = 33  # 0x21
    START_PRINT = 1  # 0x01
    END_PRINT = 243  # 0xF3
    START_PAGE_PRINT = 3  # 0x03
    END_PAGE_PRINT = 227  # 0xE3
    ALLOW_PRINT_CLEAR = 32  # 0x20
    SET_DIMENSION = 19  # 0x13
    SET_QUANTITY = 21  # 0x15
    GET_PRINT_STATUS = 163  # 0xA3
    GET_PRINTER_STATUS_DATA = 165  # 0xA5
    PRINT_BITMAP_ROW_INDEXED = 131  # 0x83
    PRINT_EMPTY_ROW = 132  # 0x84
    PRINT_BITMAP_ROW = 133  # 0x85
    PRINTER_CHECK_LINE = 134  # 0x86
    PRINT_CLEAR = 32  # 0x20
    SET_SOUND = 88  # 0x58
    SET_AUTO_SHUTDOWN_TIME = 39  # 0x27
    LABEL_POSITIONING_CALIBRATION = 142  # 0x8E
    CALIBRATE_HEIGHT = 89  # 0x59
    CANCEL_PRINT = 218  # 0xDA
    PRINTER_RESET = 40  # 0x28
    PRINT_TEST_PAGE = 90  # 0x5A


class SoundEnum(enum.IntEnum):
    BluetoothConnectionSound = 1
    PowerSound = 2


class SoundSettingsType(enum.IntEnum):
    SetSound = 1
    GetSoundState = 2


class PrinterErrorCodeEnum(enum.IntEnum):
    CoverOpen = 0x01
    LackPaper = 0x02
    LowBattery = 0x03
    BatteryException = 0x04
    UserCancel = 0x05
    DataError = 0x06
    Overheat = 0x07
    PaperOutException = 0x08
    PrinterBusy = 0x09
    NoPrinterHead = 0x0A
    TemperatureLow = 0x0B
    PrinterHeadLoose = 0x0C
    NoRibbon = 0x0D
    WrongRibbon = 0x0E
    UsedRibbon = 0x0F
    WrongPaper = 0x10
    SetPaperFail = 0x11
    SetPrintModeFail = 0x12
    SetPrintDensityFail = 0x13
    WriteRfidFail = 0x14
    SetMarginFail = 0x15
    CommunicationException = 0x16
    Disconnect = 0x17
    CanvasParameterError = 0x18
    RotationParameterException = 0x19
    JsonParameterException = 0x1A
    B3sAbnormalPaperOutput = 0x1B
    ECheckPaper = 0x1C
    RfidTagNotWritten = 0x1D
    SetPrintDensityNoSupport = 0x1E
    SetPrintModeNoSupport = 0x1F
    SetPrintLabelMaterialError = 0x20
    SetPrintLabelMaterialNoSupport = 0x21
    NotSupportWrittenRfid = 0x22
    IllegalPage = 0x32
    IllegalRibbonPage = 0x33
    ReceiveDataTimeout = 0x34
    NonDedicatedRibbon = 0x35
    Unknown = 0xFF


class PrinterError(DeviceError):
    """The printer answered with an error frame.

    A ``DeviceError`` (so a ``ConnectionError`` Home Assistant treats as an
    expected failure); ``code`` is the ``PrinterErrorCodeEnum``.
    """

    code: PrinterErrorCodeEnum

    def __init__(self, code: PrinterErrorCodeEnum | int):
        self.raw_code = int(code)
        try:
            known_code = PrinterErrorCodeEnum(code)
        except ValueError:
            known_code = PrinterErrorCodeEnum.Unknown
        detail = (
            f" (0x{self.raw_code:02x})"
            if known_code == PrinterErrorCodeEnum.Unknown
            else ""
        )
        super().__init__(f"Printer error: {known_code.name}{detail}", code=known_code)


class PrinterTimeout(RuntimeError):
    """Raised when the printer does not answer a request in time."""


class PrinterCompletionTimeout(PrinterTimeout):
    """Raised when completion of the requested copies cannot be confirmed."""


class PrinterCommandUnsupported(RuntimeError):
    """Raised when the printer replies with packet type 0x00 (unsupported)."""


class PrinterJobCancelled(RuntimeError):
    """Raised when a print job is cancelled in-flight by user request."""


# Heartbeat response command IDs (not derived as reqcode + 1 for Advanced2).
HEARTBEAT_RESP_ADVANCED1 = 0xDD
HEARTBEAT_RESP_BASIC = 0xDE
HEARTBEAT_RESP_UNKNOWN = 0xDF
HEARTBEAT_RESP_ADVANCED2 = 0xD9
HEARTBEAT_RESP_CODES = {
    HEARTBEAT_RESP_ADVANCED1,
    HEARTBEAT_RESP_BASIC,
    HEARTBEAT_RESP_UNKNOWN,
    HEARTBEAT_RESP_ADVANCED2,
}

# Default read budget for status/info commands. Print acknowledgements may
# override with a longer timeout.
DEFAULT_TRANSCEIVE_TIMEOUT = 5.0


def _packet_to_int(x):
    return int.from_bytes(x.data, "big")


def _packet_to_float(x):
    return float.from_bytes(x.data, "big")


class BaseTransport(metaclass=abc.ABCMeta):
    @abc.abstractmethod
    async def read(self, length: int, timeout: float = 30.0) -> bytes:
        raise NotImplementedError

    @abc.abstractmethod
    async def write(self, data: bytes):
        raise NotImplementedError

    async def start_notify(self, uuid: str):
        raise NotImplementedError

    async def stop_notify(self, uuid: str):
        raise NotImplementedError

    def discard_pending(self) -> None:
        """Drop writes buffered by an earlier, failed print; most buffer none."""

    def begin_print(self) -> None:
        """Reset per-job transport state before a print; most keep none."""
        self.discard_pending()

    def link_facts(self) -> dict[str, float | bool]:
        """Link facts for the session report; most transports have none."""
        return {}


_MTU_TASKS: set[asyncio.Task] = set()


def _consume_mtu_task(task: asyncio.Task) -> None:
    _MTU_TASKS.discard(task)
    if not task.cancelled():
        task.exception()  # retrieved so asyncio never reports it as unretrieved


async def acquire_mtu(client: BleakClient, timeout: float = 10.0) -> None:
    """Make bleak's BlueZ backend learn the negotiated MTU; best effort.

    BlueZ only reveals the MTU through AcquireWrite, which bleak runs in
    ``_acquire_mtu``; until then ``mtu_size`` answers 23. Backends without it
    (ESPHome proxies) already report a real MTU, so this is a no-op there.

    A timeout stops the wait but not the call: cancelling it after BlueZ granted
    AcquireWrite would leave the returned fd unclosed, and BlueZ then refuses
    later writes on the characteristic. The same goes for a cancelled caller.
    ``asyncio.wait`` is used rather than
    ``shield``, which logs a late failure as an unhandled error.
    """
    backend = getattr(client, "_backend", None)
    acquire = getattr(backend, "_acquire_mtu", None)
    if acquire is None:
        return
    task = asyncio.ensure_future(acquire())
    _MTU_TASKS.add(task)
    task.add_done_callback(_consume_mtu_task)
    try:
        done, _ = await asyncio.wait({task}, timeout=timeout)
    except asyncio.CancelledError:
        # Leave the call running: cancelling it could leak the AcquireWrite fd.
        raise
    if not done:
        _LOGGER.debug("MTU acquire still pending after %ss; not waiting", timeout)
    elif not task.cancelled() and (err := task.exception()) is not None:
        _LOGGER.debug("Could not acquire the MTU (%s): %r", type(err).__name__, err)


# A characteristic UUID, or the bleak characteristic itself when the UUID is ambiguous.
_GattTarget = str | BleakGATTCharacteristic


def _link_is_proxy(client: BleakClient) -> bool | None:
    """Whether the connection took a Bluetooth proxy: True, False (a local
    adapter) or None when the route cannot be told. Never raises.

    Follows the route the link actually took (``connected_via``), not the
    advertisement.
    """
    try:
        via = connected_via(client)
        if via is None:
            return None
        if not isinstance(via, str):
            # habluetooth's client wrapper records the scanner it connected through.
            try:
                from habluetooth import BaseHaRemoteScanner
            except ImportError:
                return None
            return isinstance(via, BaseHaRemoteScanner)
        backend = getattr(client, "_backend", None)
        if backend is None:
            return None
        if "esphome" in type(backend).__module__.lower():
            return True
        if getattr(backend, "_device_path", None):
            return False  # BlueZ
        return None
    except Exception:  # noqa: BLE001 - a probe of private attributes must not break a print
        return None


class BLETransport(BaseTransport):
    """The printer link, on blesession's notification queue and guarded write.

    ``Notifications`` ends a wait with ``SessionDropped`` the moment the link
    goes (bytes already received are still delivered first) and recovers a
    subscription a reused link still holds. ``guarded_write`` bounds every
    write and refuses one on a link that is already down.
    """

    def __init__(self, client: BleakClient, write_timeout: float = WRITE_TIMEOUT_S):
        self._client = client
        # D101: rows are never joined into larger writes (see write_ble).
        self.one_row_per_write = False
        self._write_timeout = write_timeout
        # Image writes are acknowledged (ATT write-with-response, no pacing sleeps)
        # on a Bluetooth proxy link whose characteristic accepts them. Decided once
        # per link, when the profile is selected; None until then.
        self._acked_writes: bool | None = None
        self._pending = bytearray()
        self._pending_uuid: _GattTarget | None = None
        self._coalesce: int | None = None
        self._write_uuid: _GattTarget = CHARACTERISTIC_UUID
        self._notify_uuid: _GattTarget = CHARACTERISTIC_UUID
        self._service_uuid = SERVICE_UUID
        self._alternate_profile = False
        self._notifications = Notifications(
            client, self._notify_uuid, settle=0.5, recover=True
        )

    def _select_profile(self) -> bool:
        """Use the B21_C2B Realtek channel only when the standard channel is absent.

        False when the GATT services were not available yet, so the caller can
        refresh them and select again.
        """
        try:
            services = self._client.services
            try:
                standard = services.get_characteristic(CHARACTERISTIC_UUID)
            except BleakError:
                return True  # present under more than one service: standard
            if standard is not None:
                return True
            # Look under the Realtek service: ffe1 is a generic UUID that other
            # services may carry too, which makes a lookup by UUID ambiguous.
            service = services.get_service(REALTEK_SERVICE_UUID)
            characteristic = (
                service.get_characteristic(REALTEK_DATA_UUID) if service else None
            )
            if characteristic is None:
                return True
            properties = set(characteristic.properties)
            if "notify" in properties and (
                {"write", "write-without-response"} & properties
            ):
                # The characteristic object, not its UUID, addresses reads and writes.
                self._write_uuid = characteristic
                self._notify_uuid = characteristic
                self._service_uuid = REALTEK_SERVICE_UUID
                self._alternate_profile = True
                self._notifications = Notifications(
                    self._client, characteristic, settle=0.5, recover=True
                )
                _LOGGER.info(
                    "Selected B21_C2B BLE data channel %s/%s",
                    REALTEK_SERVICE_UUID,
                    REALTEK_DATA_UUID,
                )
            return True
        except (AttributeError, BleakError):
            return False

    async def _select_profile_when_discovered(self) -> None:
        """``_select_profile``, refreshing GATT discovery between a few attempts."""
        for attempt in range(1, PROFILE_DISCOVERY_ATTEMPTS + 1):
            if self._select_profile():
                self._decide_write_mode()
                return
            if attempt == PROFILE_DISCOVERY_ATTEMPTS:
                break
            get_services = getattr(self._client, "get_services", None)
            if callable(get_services):
                try:
                    async with asyncio.timeout(PROFILE_DISCOVERY_TIMEOUT_S):
                        await get_services()
                except Exception as err:  # noqa: BLE001 - best effort
                    _LOGGER.debug("get_services refresh failed (ignored): %s", err)
            await sleep(0.25 * attempt)
        # Still undiscovered: the standard profile and its retry take over.
        self._decide_write_mode()

    def _decide_write_mode(self) -> bool:
        """Choose acknowledged image writes for this link, once its profile is known.

        Unacknowledged writes can overrun an ESPHome proxy's buffer and truncate
        labels, while a local adapter is paced fine. So acknowledged writes are
        used only when the link went through a proxy and the write characteristic
        has the ``write`` property; an unknown route or characteristic keeps the
        paced, unacknowledged behaviour.
        """
        self._acked_writes = bool(
            _link_is_proxy(self._client) and self._write_supports_response()
        )
        return self._acked_writes

    def _write_supports_response(self) -> bool:
        try:
            characteristic = self._write_uuid
            if isinstance(characteristic, str):
                characteristic = self._client.services.get_characteristic(
                    characteristic
                )
            return "write" in set(characteristic.properties)
        except (AttributeError, BleakError, TypeError):
            return False

    def _acks_writes(self) -> bool:
        """The per-link decision; made on first use if no profile selection ran."""
        if self._acked_writes is None:
            return self._decide_write_mode()
        return self._acked_writes

    async def read(self, length: int, timeout: float = 30.0) -> bytes:
        return await self.read_notify(timeout)

    async def write(self, data: bytes, response=True):
        return await self.write_ble(self._write_uuid, data, response)

    async def read_notify(self, timeout: float) -> bytes:
        """Every notification received so far, waiting up to ``timeout`` for the first.

        The printer can emit several notifications in a burst (e.g. unsolicited
        d3 status packets alongside the real reply); they are returned joined
        so the packet buffer can resync on the 0x55 0x55 header.
        """
        return await self._notifications.next_burst(
            timeout, step="printer reply", gap_s=0
        )

    def discard_pending(self) -> None:
        """Drop row data buffered by an earlier, failed print."""
        self._pending = bytearray()

    def begin_print(self) -> None:
        """Drop stale rows and re-read the write size once for the coming job."""
        self.discard_pending()
        self._coalesce = None

    def _reported_write_size(self) -> int | None:
        """The printer characteristic's ``max_write_without_response_size``."""
        try:
            characteristic = self._write_uuid
            if isinstance(characteristic, str):
                characteristic = self._client.services.get_characteristic(
                    characteristic
                )
            size = getattr(characteristic, "max_write_without_response_size", None)
        except (AttributeError, BleakError):
            return None  # services not discovered yet, or not exposed
        return size if isinstance(size, int) else None

    def _known_mtu(self) -> int | None:
        """The link's MTU, or None while it is bleak's default rather than a fact.

        bleak's BlueZ backend warns and answers 23 when no MTU was negotiated. The
        warning is swallowed here so it is not logged on every print.
        """
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            mtu = getattr(self._client, "mtu_size", None)
        # Only bleak's own default-MTU warning counts; an unrelated warning
        # raised meanwhile (even from another thread) says nothing about the link.
        if any("default MTU" in str(w.message) for w in caught):
            return None
        if not isinstance(mtu, int):
            return None
        return mtu

    def _write_payload_limit(self) -> int | None:
        """Largest no-response write the link takes, as the device reports it.

        A known MTU less the 3-byte ATT header wins when it is larger: on BlueZ
        the characteristic's size is captured before the MTU is negotiated and
        stays at 20 (#190). Without a known MTU, the characteristic's size is used.
        """
        size = self._reported_write_size()
        mtu = self._known_mtu()
        if mtu is None:
            return size
        return max(size or 0, mtu - 3)

    def link_facts(self) -> dict[str, float | bool]:
        """MTU, the write size, and the size and gap rows are sent at."""
        facts: dict[str, float | bool] = {}
        # An MTU that is only bleak's default is not a fact about the link, so
        # neither it nor a write size derived from it is reported.
        mtu = self._known_mtu()
        if mtu is not None:
            facts["mtu"] = mtu
        write_size = self._write_payload_limit()
        if write_size is not None:
            facts["write_size"] = write_size
        coalesce = self._coalesce_size()
        facts["chunk_size"] = coalesce or BLE_WRITE_CHUNK_SIZE
        facts["chunk_gap_s"] = (
            0.0
            if self._acks_writes()
            else (BLE_COALESCED_WRITE_DELAY if coalesce else BLE_WRITE_CHUNK_DELAY)
        )
        facts["write_with_response"] = self._acks_writes()
        return facts

    def _coalesce_size(self) -> int:
        """Bytes per coalesced row write; 0 = don't coalesce.

        Read once per job (``begin_print`` clears the cache, so callers must call
        it before each print).
        """
        if self._coalesce is None:
            size = self._write_payload_limit()
            if size is None or size <= BLE_WRITE_CHUNK_SIZE:
                self._coalesce = 0
            else:
                self._coalesce = min(size, BLE_COALESCE_MAX)
        return self._coalesce

    async def _paced_write(self, uuid: _GattTarget, chunk: bytes) -> None:
        await guarded_write(
            self._client,
            uuid,
            chunk,
            step="printer command",
            response=self._acks_writes(),
            timeout=self._write_timeout,
        )
        if not self._acks_writes():
            await sleep(BLE_COALESCED_WRITE_DELAY)

    async def write_ble(self, uuid: _GattTarget, data: bytes, response: bool):
        """Write a command or paced image-data chunks to the BLE characteristic.

        Row packets go without response. When the link reports a write size larger
        than 20 bytes, they are buffered and written that many bytes at a time
        instead of in 20-byte chunks. On a Bluetooth proxy link whose characteristic
        accepts them (``_decide_write_mode``), image writes use ATT write-with-
        response for flow control instead, without pacing sleeps.
        A command that expects a reply flushes the buffer first, so the printer
        always has every row before it.
        """
        size = 0 if response else self._coalesce_size()
        if self.one_row_per_write and size >= len(data):
            # A D101 (fw 3.15) kept only the last of the joined writes.
            await self._paced_write(uuid, data)
            return
        if self._pending and self._pending_uuid != uuid:
            # Buffered rows belong to another characteristic; send them there first.
            pending, self._pending = bytes(self._pending), bytearray()
            await self._paced_write(self._pending_uuid, pending)
        if size:
            self._pending_uuid = uuid
            self._pending += data
            try:
                while len(self._pending) >= size:
                    chunk = bytes(self._pending[:size])
                    del self._pending[:size]
                    await self._paced_write(uuid, chunk)
            except BaseException:
                # The job has failed: its rows must not precede the cleanup.
                self._pending.clear()
                raise
            return
        if self._pending:
            pending, self._pending = bytes(self._pending), bytearray()
            await self._paced_write(uuid, pending)
        chunks = (
            [data]
            if response
            else (
                data[offset : offset + BLE_WRITE_CHUNK_SIZE]
                for offset in range(0, len(data), BLE_WRITE_CHUNK_SIZE)
            )
        )
        write_response = response or self._acks_writes()
        for chunk in chunks:
            await guarded_write(
                self._client,
                uuid,
                chunk,
                step="printer command",
                response=write_response,
                timeout=self._write_timeout,
            )
            if not write_response:
                await sleep(BLE_WRITE_CHUNK_DELAY)

    async def start_notify(self, uuid: str):
        """Start notifications from the BLE characteristic.

        A printer that does not expose the service, characteristic or notify
        property fails as a final ``GattMismatch`` instead of a bare bleak
        error from the subscribe. A lookup that merely failed (services not
        discovered yet) is left to ``Notifications``, which refreshes the
        services and retries the subscribe.
        """
        # The characteristic's own service, so a model that keeps it under
        # another service than SERVICE_UUID is not refused; bleak resolves the
        # UUID across services when it subscribes and writes.
        await self._select_profile_when_discovered()
        notify_target = self._notify_uuid
        if isinstance(notify_target, str):
            char_uuid = notify_target
            service_uuid = self._service_uuid
            try:
                found = self._client.services.get_characteristic(notify_target)
                if found is not None:
                    service_uuid = found.service_uuid
            except BleakError:
                pass  # not discovered yet (or ambiguous): the check below decides
        else:
            char_uuid = REALTEK_DATA_UUID
            service_uuid = notify_target.service_uuid
        try:
            characteristic_or_raise(
                self._client,
                service_uuid,
                char_uuid,
                properties=("notify",),
                label="printer",
            )
        except GattMismatch as err:
            if not err.retryable:
                raise
        await self._notifications.__aenter__()

    async def stop_notify(self, uuid: str):
        """Stop notifications; best effort and bounded, never raises."""
        await self._notifications.__aexit__(None, None, None)


class PrinterClient:
    def __init__(
        self,
        client: BleakClient | None = None,
        *,
        transport: BaseTransport | None = None,
        heartbeat_payload: bytes | None = None,
    ):
        if transport is not None:
            self._transport = transport
        elif client is not None:
            self._transport = BLETransport(client)
        else:
            raise ValueError("client or transport is required")
        self._packetbuf = bytearray()
        # Cached heartbeat request payload that previously succeeded (b"\x01" or b"\x04").
        self._heartbeat_payload: bytes | None = heartbeat_payload
        self.on_progress: Callable[[dict], None] | None = None
        # Latest unsolicited 0xE0 page index (0 = none seen this job).
        self._last_page_index: int = 0
        self.cancel_requested: bool = False
        self._print_task_active = False

    @property
    def heartbeat_payload(self) -> bytes | None:
        return self._heartbeat_payload

    @property
    def needs_connect_handshake(self) -> bool:
        """True on the B21_C2B Realtek channel, which needs Connect before reads."""
        return bool(getattr(self._transport, "_alternate_profile", False))

    def link_facts(self) -> dict[str, float | bool]:
        """What the link negotiated, for the session report."""
        return self._transport.link_facts()

    async def start_notify(self):
        await self._transport.start_notify(CHARACTERISTIC_UUID)

    async def stop_notify(self):
        await self._transport.stop_notify(CHARACTERISTIC_UUID)

    async def print_image(
        self,
        model: PrinterModel,
        image: Image.Image,
        density: int,
        label_type: int | None = None,
        copies: int = 1,
        model_id: int | None = None,
    ):
        self._last_page_index = 0
        self.cancel_requested = False
        self._transport.begin_print()
        _LOGGER.debug("Printing on printer model %s", model)
        start = time.time()
        try:
            if not isinstance(copies, int) or not 1 <= copies <= 65535:
                raise ValueError(f"copies must be an integer in 1-65535, got {copies}")
            meta = get_printer_meta_by_model(model)
            supported_types = get_supported_label_type_codes(meta)
            if label_type is None:
                label_type = default_label_type_code(meta)
            elif label_type not in supported_types:
                raise ValueError(
                    f"Label type {label_type} is not supported for printer model {model.name} "
                    f"(supported label types: {supported_types})"
                )
            printhead_pixels = meta["printheadPixels"] if meta else None
            if printhead_pixels and image.width > printhead_pixels:
                if meta.get("printheadPixelsEstimated"):
                    _LOGGER.warning(
                        "Image width %spx exceeds the estimated %spx printhead of %s",
                        image.width,
                        printhead_pixels,
                        model.name,
                    )
                else:
                    raise ValueError(
                        f"Image width {image.width}px exceeds the {printhead_pixels}px "
                        f"printhead of {model.name}; reduce the width or rotate the image"
                    )
            density_min, density_max, _ = density_range(meta)
            kwargs = dict(
                image=image,
                density=density,
                printhead_pixels=printhead_pixels,
                label_type=label_type,
                density_min=density_min,
                density_max=density_max,
                copies=copies,
                check_line=model in CHECK_LINE_MODELS,
            )
            generation = meta.get("generation") if meta else None

            # B21_C2B uses the legacy B21_V1 task despite V4 model metadata.
            if model == PrinterModel.B21_C2B and model_id == 771:
                return await self.print_image_b21_v1(**kwargs)

            if generation is None:
                status_data = await self.get_printer_status_data()
                proto_ver = status_data.get("protocol_version") if status_data else None

                if proto_ver is not None and proto_ver >= 5:
                    generation = PrintGeneration.V5
                else:
                    generation = PrintGeneration.V4

                _LOGGER.warning(
                    "Unknown printer model %r (protocol_version=%s); defaulting to %s sequence",
                    model,
                    proto_ver,
                    generation.value,
                )

            if model == PrinterModel.D101:
                # Newer D101 firmware feeds a blank label on the D110 sequence (#210).
                result = await self._open_d101_session()
                if result == ConnectResult.ConnectedV3:
                    generation = PrintGeneration.V4
                _LOGGER.debug(
                    "D101 Connect result %s; using %s sequence",
                    result.name if result is not None else None,
                    generation.value,
                )
            if generation == PrintGeneration.OLD_D11 and model == PrinterModel.D11:
                # Model id 512 covers two firmware families that BLE names cannot
                # tell apart; niimbluelib uses the Connect result to choose.
                result = await self.connect_negotiate()
                if result == ConnectResult.ConnectedNew:
                    _LOGGER.debug(
                        "D11 Connect result ConnectedNew; using D110 sequence"
                    )
                    return await self.print_image_d110(**kwargs)
                _LOGGER.debug(
                    "D11 Connect result %s; using OLD_D11 sequence",
                    result.name if result is not None else None,
                )
            if generation == PrintGeneration.OLD_D11:
                return await self.print_image_old_d11(**kwargs)
            elif generation == PrintGeneration.D110:
                return await self.print_image_d110(**kwargs)
            elif generation == PrintGeneration.V5:
                return await self.print_image_v5(**kwargs)
            else:
                return await self.print_image_v4(**kwargs)
        except PrinterJobCancelled as err:
            _LOGGER.info("Print job cancelled: %s", type(err).__name__)
            return {"status": "cancelled"}
        except (Exception, CancelledError):
            # A failed transfer can leave a task open on a retained BLE link.
            # Preserve the original error if the best-effort cleanup fails.
            # Rows still buffered must not reach the printer ahead of the cleanup.
            self._transport.discard_pending()
            if self._print_task_active:
                try:
                    if not await self.end_print():
                        _LOGGER.warning("Printer rejected cleanup after print failure")
                except Exception:
                    _LOGGER.warning("Could not end failed print", exc_info=True)
            raise
        finally:
            _LOGGER.debug("Print of page took %.2f s", time.time() - start)

    @staticmethod
    def _require_print_ack(accepted: bool, action: str) -> None:
        if not accepted:
            raise RuntimeError(f"Printer rejected {action}")

    async def _check_print_cancelled(self) -> None:
        if self.cancel_requested:
            # Rows still buffered must not reach the printer ahead of the cancel.
            self._transport.discard_pending()
            await self.cancel_print()
            self.cancel_requested = False
            raise PrinterJobCancelled("Print job cancelled by request")

    async def print_image_old_d11(
        self,
        image: Image.Image,
        density,
        printhead_pixels: int | None = None,
        label_type: int = 1,
        density_min: int = 1,
        density_max: int = 5,
        copies: int = 1,
        check_line: bool = False,
    ):
        """Print task for older D11 printers (OldD11PrintTask from niimblue)."""
        _LOGGER.debug("print_image_old_d11")
        self._require_print_ack(
            await self.set_label_density(density, density_min, density_max),
            "label density",
        )
        self._require_print_ack(await self.set_label_type(label_type), "label type")
        self._require_print_ack(await self.start_print(), "print start")
        self._require_print_ack(await self.allow_print_clear(), "print clear")
        self._require_print_ack(await self.start_page_print(), "page start")
        # D11_V1 only sends height.
        self._require_print_ack(
            await self.set_page_size_v2(image.height, 0), "page size"
        )
        self._require_print_ack(await self.set_quantity(copies), "copy count")
        await self.set_image(
            image,
            printhead_pixels=printhead_pixels,
            check_line=check_line,
        )
        self._require_print_ack(await self.end_page_print(), "page end")
        await self.wait_print_complete(copies=copies)
        self._require_print_ack(await self.end_print(), "print end")

    async def print_image_b21_v1(
        self,
        image: Image.Image,
        density: int,
        printhead_pixels: int | None = None,
        label_type: int = 1,
        density_min: int = 1,
        density_max: int = 5,
        copies: int = 1,
        check_line: bool = False,
    ):
        """The B21_C2B task: B21_V1, not the generic B1/V4 sequence."""
        if copies != 1:
            raise ValueError("B21_C2B B21_V1 currently supports one copy per print job")
        _LOGGER.debug("print_image_b21_v1")
        self._require_print_ack(
            await self.set_label_density(density, density_min, density_max),
            "label density",
        )
        self._require_print_ack(await self.set_label_type(label_type), "label type")
        self._require_print_ack(await self.start_print(), "print start")
        self._require_print_ack(await self.start_page_print(), "page start")
        self._require_print_ack(
            await self.set_page_size_v2(image.height, image.width), "page size"
        )
        await self.set_image(
            image,
            printhead_pixels=printhead_pixels,
            check_line=check_line,
        )
        self._require_print_ack(await self.end_page_print(), "page end")
        # This model signals completion with repeated END_PRINT acknowledgements,
        # rather than the generic print-status poll.
        start_time = time.monotonic()
        while not await self.end_print():
            await self._check_print_cancelled()
            if time.monotonic() - start_time > 30:
                raise RuntimeError("B21_V1 print did not finish within 30 seconds")
            await sleep(0.5)

    async def print_image_v4(
        self,
        image: Image.Image,
        density,
        printhead_pixels: int | None = None,
        label_type: int = 1,
        density_min: int = 1,
        density_max: int = 5,
        copies: int = 1,
        check_line: bool = False,
    ):
        _LOGGER.debug("print_image_v4")
        self._require_print_ack(
            await self.set_label_density(density, density_min, density_max),
            "label density",
        )
        self._require_print_ack(await self.set_label_type(label_type), "label type")
        self._require_print_ack(
            await self.start_print_v4(total_pages=copies), "print start"
        )
        self._require_print_ack(await self.start_page_print(), "page start")
        self._require_print_ack(
            await self.set_page_size_v3(image.height, image.width, copies_count=copies),
            "page size and copy count",
        )
        await self.set_image(
            image,
            printhead_pixels=printhead_pixels,
            check_line=check_line,
        )
        self._require_print_ack(await self.end_page_print(), "page end")
        await self.wait_print_complete(copies=copies)
        self._require_print_ack(await self.end_print(), "print end")

    async def print_image_d110(
        self,
        image: Image.Image,
        density,
        printhead_pixels: int | None = None,
        label_type: int = 1,
        density_min: int = 1,
        density_max: int = 5,
        copies: int = 1,
        check_line: bool = False,
    ):
        _LOGGER.debug("print_image_d110")
        self._require_print_ack(
            await self.set_label_density(density, density_min, density_max),
            "label density",
        )
        self._require_print_ack(await self.set_label_type(label_type), "label type")
        self._require_print_ack(await self.start_print(), "print start")
        # niimblue D110PrintTask clears before each page; a refusal is not fatal.
        try:
            cleared = await self.allow_print_clear(timeout=1.0)
        except (PrinterCommandUnsupported, PrinterTimeout):
            cleared = False
        if not cleared:
            _LOGGER.warning("Printer did not acknowledge print clear; continuing")
        self._require_print_ack(await self.start_page_print(), "page start")
        self._require_print_ack(
            await self.set_page_size_v2(image.height, image.width), "page size"
        )
        self._require_print_ack(await self.set_quantity(copies), "copy count")
        await self.set_image(
            image,
            printhead_pixels=printhead_pixels,
            check_line=check_line,
        )
        self._require_print_ack(await self.end_page_print(), "page end")
        await self.wait_print_complete(copies=copies, require_page=True)
        self._require_print_ack(await self.end_print(), "print end")

    async def print_image_v5(
        self,
        image: Image.Image,
        density,
        printhead_pixels: int | None = None,
        label_type: int = 1,
        density_min: int = 1,
        density_max: int = 5,
        copies: int = 1,
        check_line: bool = False,
    ):
        _LOGGER.debug("print_image_v5")
        if not await self.set_label_density(density, density_min, density_max):
            raise RuntimeError(f"Could not set label density to {density}")
        if not await self.set_label_type(label_type):
            raise RuntimeError(f"Could not set label type to {label_type}")
        if not await self.start_print_9b(total_pages=copies):
            raise RuntimeError("Could not start print")
        # https://github.com/MultiMote/niimbluelib/commit/20f3e42b1e457cad5ff3dfe3c9b86e602abc6f44#diff-c9930b13a15bc967ad905fd73c84d631918a2f5b701b9f95ff3fd50c9af37c43
        await self.heartbeat(await_for_response=False)
        self._require_print_ack(
            await self.set_page_size_9b(image.height, image.width, copies_count=copies),
            "page size and copy count",
        )
        await self.set_image(
            image,
            printhead_pixels=printhead_pixels,
            check_line=check_line,
        )
        if not await self.end_page_print():
            raise RuntimeError("Page did not finish successfully")
        await sleep(1)
        await self.wait_print_complete(copies=copies, poll_interval=0.1)
        if not await self.end_print():
            raise RuntimeError("Print did not finish successfully")
        await self.heartbeat(await_for_response=False)

    def _countbitsofbytes(self, data):
        if not data:
            return 0
        # int.bit_count() handles arbitrary-length row buffers correctly.
        return int.from_bytes(data, "big").bit_count()

    def _row_counter_bytes(self, row_bytes: bytes, printhead_pixels: int) -> bytes:
        """Build the three counter bytes for a bitmap / indexed row header."""
        chunk_size = printhead_pixels // 8 // 3
        if chunk_size > 0 and len(row_bytes) <= chunk_size * 3:
            counts = (
                self._countbitsofbytes(row_bytes[0:chunk_size]),
                self._countbitsofbytes(row_bytes[chunk_size : chunk_size * 2]),
                self._countbitsofbytes(row_bytes[chunk_size * 2 : chunk_size * 3]),
            )
            if max(counts) <= 255:
                return bytes(counts)
        # Wide heads can have more than 255 black pixels in one split. The
        # total-count representation stores a 16-bit count instead.
        total = self._countbitsofbytes(row_bytes)
        return bytes((0x00, total & 0xFF, (total >> 8) & 0xFF))

    @staticmethod
    def _black_pixel_indices(row_bytes: bytes, width: int) -> list[int]:
        indices: list[int] = []
        for x in range(width):
            byte = row_bytes[x // 8]
            bit = 7 - (x % 8)
            if byte & (1 << bit):
                indices.append(x)
        return indices

    async def set_image(
        self,
        image: Image.Image,
        printhead_pixels: int | None = None,
        check_line: bool = False,
    ):
        _LOGGER.debug("Set image")
        img = ImageOps.invert(image.convert("L")).convert("1")
        # Fall back to legacy 96px counters when printhead size is unknown.
        head_pixels = printhead_pixels or 96

        empty_row = 0
        empty_row_count = 0
        pending_y: int | None = None
        pending_bytes: bytes | None = None
        pending_repeats = 0

        async def flush_empty() -> None:
            nonlocal empty_row, empty_row_count
            while empty_row_count > 0:
                empty_rows_to_print = min(255, empty_row_count)
                await self.set_empty_row(
                    empty_row,
                    empty_rows_to_print,
                )
                empty_row += empty_rows_to_print
                empty_row_count -= empty_rows_to_print

        async def flush_pending_bitmap() -> None:
            nonlocal pending_y, pending_bytes, pending_repeats
            if pending_bytes is None or pending_y is None:
                return
            counters = self._row_counter_bytes(pending_bytes, head_pixels)
            indices = self._black_pixel_indices(pending_bytes, img.width)
            if len(indices) <= INDEXED_BLACK_PIXEL_LIMIT:
                header = struct.pack(">H3BB", pending_y, *counters, pending_repeats)
                payload = b"".join(struct.pack(">H", i) for i in indices)
                await self.set_bitmap_row_indexed(
                    header,
                    payload,
                )
            else:
                header = struct.pack(">H3BB", pending_y, *counters, pending_repeats)
                await self.set_bitmap_row(
                    header,
                    pending_bytes,
                )
            pending_y = None
            pending_bytes = None
            pending_repeats = 0

        async def maybe_check_line(y: int) -> None:
            # niimblue inserts a checkpoint after rows 199, 399, …
            if not check_line or y % CHECK_LINE_INTERVAL != CHECK_LINE_INTERVAL - 1:
                return
            await flush_pending_bitmap()
            await flush_empty()
            await self.check_line(y)

        for y in range(img.height):
            await self._check_print_cancelled()
            # Pillow pads the unused low bits of the final byte. Converting a
            # row to an integer instead would pad on the left and shift pixels.
            line_data_ints = img.crop((0, y, img.width, y + 1)).tobytes()
            if all(byte == 0 for byte in line_data_ints):
                await flush_pending_bitmap()
                if empty_row_count == 0:
                    empty_row = y
                empty_row_count += 1
            else:
                await flush_empty()
                if (
                    pending_bytes is not None
                    and line_data_ints == pending_bytes
                    and pending_repeats < 255
                ):
                    pending_repeats += 1
                else:
                    await flush_pending_bitmap()
                    pending_y = y
                    pending_bytes = line_data_ints
                    pending_repeats = 1
            await maybe_check_line(y)

        await flush_pending_bitmap()
        await flush_empty()

    async def check_line(self, line: int) -> None:
        """Mid-transfer checkpoint; printer replies with 0xD3."""
        try:
            await self._transceive(
                RequestCodeEnum.PRINTER_CHECK_LINE,
                struct.pack(">HB", line, 0x01),
                resp_codes={PRINTER_CHECK_LINE_RESP},
                # Keep this short: unsupported firmwares must not stall the page.
                timeout=1.0,
            )
        except (PrinterTimeout, PrinterCommandUnsupported) as err:
            # Not all firmwares answer; keep transferring rather than abort.
            _LOGGER.debug("PrinterCheckLine(%s) skipped: %s", line, type(err).__name__)
        except PrinterError as err:
            # Some D11 firmwares answer an unknown checkpoint with an error
            # frame instead of staying silent; only DataError is tolerated.
            # Rows are sent without reading replies, so a DataError about the
            # bitmap itself may also be consumed here; keep it visible in logs.
            if err.code != PrinterErrorCodeEnum.DataError:
                raise
            _LOGGER.warning(
                "PrinterCheckLine(%s) rejected with DataError; skipped", line
            )

    async def set_empty_row(
        self,
        row,
        count,
    ):
        packet = NiimbotPacket(
            RequestCodeEnum.PRINT_EMPTY_ROW, struct.pack(">HB", row, count)
        )
        self._log_buffer("send", packet.to_bytes())
        await self._send(packet, response=False)

    async def set_bitmap_row(
        self,
        header,
        data,
    ):
        packet = NiimbotPacket(RequestCodeEnum.PRINT_BITMAP_ROW, header + data)
        self._log_buffer("send", packet.to_bytes())
        await self._send(packet, response=False)

    async def set_bitmap_row_indexed(
        self,
        header,
        data,
    ):
        packet = NiimbotPacket(RequestCodeEnum.PRINT_BITMAP_ROW_INDEXED, header + data)
        self._log_buffer("send", packet.to_bytes())
        await self._send(packet, response=False)

    async def _recv(self, timeout: float = 30.0):
        packets = []
        try:
            self._packetbuf.extend(await self._transport.read(1024, timeout=timeout))
        except TimeoutError:
            return packets
        while len(self._packetbuf) > 4:
            # Resync to the next 0x55 0x55 header, discarding any stale bytes
            # left over from unsolicited mid-stream packets.
            if self._packetbuf[0] != 0x55 or self._packetbuf[1] != 0x55:
                skip = self._packetbuf.find(b"\x55\x55")
                if skip == -1:
                    self._packetbuf.clear()
                    break
                _LOGGER.debug("Resyncing packet buffer, skipping %d bytes", skip)
                del self._packetbuf[:skip]
                continue
            pkt_len = self._packetbuf[3] + 7
            if len(self._packetbuf) >= pkt_len:
                packet = NiimbotPacket.from_bytes(self._packetbuf[:pkt_len])
                self._log_buffer("recv", packet.to_bytes())
                packets.append(packet)
                del self._packetbuf[:pkt_len]
            else:
                break
        return packets

    async def _send(self, packet, response=True, prefix: bytes = b""):
        await self._transport.write(prefix + packet.to_bytes(), response=response)

    def _log_buffer(self, prefix: str, buff: bytes):
        # Payloads can contain serial numbers, RFID identifiers and label pixels.
        command = f"0x{buff[2]:02x}" if len(buff) > 2 else "unknown"
        _LOGGER.debug("%s: command=%s length=%s", prefix, command, len(buff))

    async def _transceive(
        self,
        reqcode,
        data,
        respoffset=1,
        await_for_response=True,
        resp_codes: set[int] | None = None,
        timeout: float = DEFAULT_TRANSCEIVE_TIMEOUT,
        prefix: bytes = b"",
    ):
        if resp_codes is None:
            resp_codes = {respoffset + reqcode}
        packet = NiimbotPacket(reqcode, data)
        self._log_buffer("send", packet.to_bytes())
        await self._send(packet, prefix=prefix)
        if not await_for_response:
            return None
        deadline = time.monotonic() + timeout
        resp = None
        for _ in range(6):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            for packet in await self._recv(timeout=remaining):
                if packet.type == PAGE_INDEX_CMD:
                    self._note_page_index(packet)
                    continue
                if packet.type == 219:
                    # We will assume a single byte error.
                    raise PrinterError(packet.data[0])
                elif packet.type == 0:
                    # Printer NAK / unsupported command or info key
                    # (e.g. B1 rejects PRINTSPEED key 2 with 55 55 00 01 01 …).
                    raise PrinterCommandUnsupported(
                        f"Unsupported request 0x{int(reqcode):02x} "
                        f"(payload_length={len(data)})"
                    )
                elif packet.type in resp_codes:
                    resp = packet
            if resp:
                return resp
        raise PrinterTimeout(
            f"No response for request 0x{int(reqcode):02x} "
            f"(expected {[hex(c) for c in resp_codes]})"
        )

    def _note_page_index(self, packet: NiimbotPacket) -> int | None:
        """Record an unsolicited 0xE0 page-complete notification."""
        if len(packet.data) < 2:
            return None
        page = struct.unpack(">H", packet.data[:2])[0]
        self._last_page_index = page
        _LOGGER.debug("Page index notification: page=%s", page)
        if self.on_progress is not None:
            self.on_progress(
                {
                    "page": page,
                    "page_print_progress": 100,
                    "page_feed_progress": 100,
                    "progress": 100,
                }
            )
        return page

    async def get_info(self, key):
        try:
            packet = await self._transceive(
                RequestCodeEnum.GET_INFO, bytes((key,)), key
            )
        except (PrinterTimeout, PrinterCommandUnsupported) as err:
            _LOGGER.debug("get_info(%s) unavailable: %s", key, type(err).__name__)
            return None
        match key:
            case InfoEnum.DEVICESERIAL:
                # niimblue: varies by length
                if len(packet.data) < 4:
                    return "-1"
                elif len(packet.data) >= 8:
                    return bytes.fromhex(packet.data.hex()).decode(
                        "ascii", errors="replace"
                    )
                else:
                    return packet.data[:4].hex().upper()
            case InfoEnum.SOFTVERSION:
                return packet.data[0] + (packet.data[1] / 100)
            case InfoEnum.HARDVERSION:
                return packet.data[0] + (packet.data[1] / 100)
            case InfoEnum.DEVICETYPE:
                # niimblue: 1-byte => data[0] << 8, 2-byte => bytesToI16
                if len(packet.data) == 1:
                    return packet.data[0] << 8
                else:
                    return int.from_bytes(packet.data[:2], "big")
            case InfoEnum.AREA:
                return self._parse_print_area(packet.data)
            case _:
                return _packet_to_int(packet)

    @staticmethod
    def _parse_print_area(data: bytes) -> str | None:
        """Best-effort printable area string; layout is not fully documented."""
        if not data:
            return None
        if len(data) >= 4:
            a, b = struct.unpack(">HH", data[:4])
            if a > 0 and b > 0:
                return f"{a}x{b}"
        return data.hex()

    @staticmethod
    def _parse_protocol_version(n: int) -> int:
        if 204 <= n < 300:
            return 3
        if n in (300, 301):
            return 4
        if n >= 302:
            return 5
        return 0

    async def _open_d101_session(self) -> ConnectResult | None:
        """Connect, pause, then read heartbeat and roll tag before a job.

        Returns the Connect result, which selects the print sequence.

        Without this a D101 (fw 3.15) answers PageStart with DataError. Best
        effort: a refusal shows up in the print itself.
        """
        self._transport.one_row_per_write = True
        result = await self.connect_negotiate()
        await sleep(D101_CONNECT_SETTLE)
        for read in (self.heartbeat, self.get_rfid):
            try:
                await read()
            except (PrinterTimeout, PrinterCommandUnsupported, PrinterError) as err:
                _LOGGER.debug("D101 session read skipped: %s", type(err).__name__)
        return result

    async def connect_negotiate(self) -> ConnectResult | None:
        """Best-effort Connect (0xC1) handshake; None when unanswered or unknown."""
        try:
            packet = await self._transceive(
                RequestCodeEnum.CONNECT,
                b"\x01",
                timeout=CONNECT_TIMEOUT,
                prefix=CONNECT_PREFIX,
            )
        except (PrinterTimeout, PrinterCommandUnsupported, PrinterError) as err:
            _LOGGER.debug("Connect negotiation unavailable: %s", type(err).__name__)
            return None
        return self._parse_connect_result(packet.data)

    @staticmethod
    def _parse_connect_result(data: bytes) -> ConnectResult | None:
        if not data:
            return None
        try:
            return ConnectResult(data[0])
        except ValueError:
            return None

    async def get_printer_status_data(self) -> dict | None:
        """Colour support flag and protocol version from PrinterStatusData (0xA5)."""
        try:
            packet = await self._transceive(
                RequestCodeEnum.GET_PRINTER_STATUS_DATA,
                b"\x01",
                resp_codes={PRINTER_STATUS_DATA_RESP},
            )
        except (PrinterTimeout, PrinterCommandUnsupported) as err:
            _LOGGER.debug("PrinterStatusData unavailable: %s", type(err).__name__)
            return None
        data = packet.data
        if len(data) <= 12:
            return {"support_color": 0, "protocol_version": 0, "raw_version": None}
        support_color = data[10]
        raw = data[11] * 100 + data[12]
        return {
            "support_color": support_color,
            "protocol_version": self._parse_protocol_version(raw),
            "raw_version": raw,
        }

    def _parse_rfid_payload(self, data: bytes) -> dict | None:
        # A 1-byte payload means no tag. Do not test data[0] == 0 — that is the
        # first byte of the UUID and can legitimately be zero.
        if len(data) <= 1:
            return None
        uuid = data[0:8].hex()
        idx = 8

        barcode_len = data[idx]
        idx += 1
        barcode = data[idx : idx + barcode_len].decode()

        idx += barcode_len
        serial_len = data[idx]
        idx += 1
        serial = data[idx : idx + serial_len].decode()

        idx += serial_len
        total_len, used_len, type_ = struct.unpack(">HHB", data[idx : idx + 5])
        idx += 5
        capacity = (
            struct.unpack(">H", data[idx : idx + 2])[0]
            if len(data) >= idx + 2
            else None
        )
        return {
            "uuid": uuid,
            "barcode": barcode,
            "serial": serial,
            "used_len": used_len,
            "total_len": total_len,
            "type": type_,
            "capacity": capacity,
        }

    async def get_rfid(self):
        packet = await self._transceive(RequestCodeEnum.GET_RFID, b"\x01")
        return self._parse_rfid_payload(packet.data)

    async def get_rfid2(self):
        """Read ribbon NFC tag (RfidInfo2). Same payload layout as get_rfid."""
        packet = await self._transceive(RequestCodeEnum.GET_RFID2, b"\x01")
        return self._parse_rfid_payload(packet.data)

    def _parse_heartbeat_advanced1(self, data: bytes, model_id=None) -> dict:
        closingstate = None
        powerlevel = None
        paperstate = None
        rfidreadstate = None
        match len(data):
            case 20:
                paperstate = data[18]
                rfidreadstate = data[19]
            case 13:
                closingstate = data[9]
                powerlevel = data[10]
                paperstate = data[11]
                rfidreadstate = data[12]
            case 19:
                closingstate = data[15]
                powerlevel = data[16]
                paperstate = data[17]
                rfidreadstate = data[18]
            case 10:
                closingstate = data[8]
                powerlevel = data[9]
            case 9:
                closingstate = data[8]
            case _:
                _LOGGER.debug(
                    "Unrecognized Advanced1 heartbeat length %s",
                    len(data),
                )

        if closingstate is not None and model_id is not None:
            if model_id in INVERTED_LID_MODELS:
                closingstate = 0 if closingstate != 0 else 1

        return {
            "closingstate": closingstate,
            "powerlevel": powerlevel,
            "paperstate": paperstate,
            "rfidreadstate": rfidreadstate,
            "variant": "advanced1",
        }

    def _parse_heartbeat_advanced2(self, data: bytes) -> dict:
        """Parse Advanced2 (0xD9) fixed-offset heartbeat. Inverted-lid list does not apply."""
        if len(data) < 9:
            _LOGGER.debug("Advanced2 heartbeat too short (%s)", len(data))
            return {
                "closingstate": None,
                "powerlevel": None,
                "paperstate": None,
                "rfidreadstate": None,
                "variant": "advanced2",
            }

        result = {
            "closingstate": data[4],
            "powerlevel": data[2],
            "paperstate": data[5],
            "rfidreadstate": data[6],
            "ribbon_rfidreadstate": data[7],
            "ribbonstate": data[8],
            "temperature": data[3],
            "variant": "advanced2",
        }
        if len(data) >= 11:
            result["wifi_rssi"] = int.from_bytes(data[9:11], "big", signed=True)
        if len(data) >= 13:
            result["lighting_error"] = data[12]
        if len(data) >= 14:
            result["voltage_state"] = data[13]
        return result

    def _parse_heartbeat(self, packet: NiimbotPacket, model_id=None) -> dict:
        if packet.type == HEARTBEAT_RESP_ADVANCED2:
            return self._parse_heartbeat_advanced2(packet.data)
        return self._parse_heartbeat_advanced1(packet.data, model_id=model_id)

    async def heartbeat(self, await_for_response=True, model_id=None):
        _LOGGER.debug("Heartbeat")
        if not await_for_response:
            payload = self._heartbeat_payload or b"\x01"
            await self._transceive(
                RequestCodeEnum.HEARTBEAT,
                payload,
                await_for_response=False,
            )
            return None

        # Prefer the payload that worked last time; otherwise try Advanced1 then Advanced2.
        candidates: list[bytes] = []
        if self._heartbeat_payload is not None:
            candidates.append(self._heartbeat_payload)
        for payload in (b"\x01", b"\x04"):
            if payload not in candidates:
                candidates.append(payload)

        last_error: Exception | None = None
        for payload in candidates:
            try:
                packet = await self._transceive(
                    RequestCodeEnum.HEARTBEAT,
                    payload,
                    resp_codes=HEARTBEAT_RESP_CODES,
                    timeout=DEFAULT_TRANSCEIVE_TIMEOUT,
                )
            except PrinterTimeout as err:
                _LOGGER.debug(
                    "Heartbeat payload %s timed out: %s",
                    payload.hex(),
                    type(err).__name__,
                )
                last_error = err
                continue
            self._heartbeat_payload = payload
            return self._parse_heartbeat(packet, model_id=model_id)

        assert last_error is not None
        raise last_error

    async def set_label_type(self, n):
        _LOGGER.debug("Set label type %s", n)
        if not 1 <= n <= 11:
            raise ValueError(f"Label type {n} out of range 1-11")
        packet = await self._transceive(RequestCodeEnum.SET_LABEL_TYPE, bytes((n,)), 16)
        return bool(packet.data[0])

    async def set_label_density(self, n, density_min: int = 1, density_max: int = 5):
        if not density_min <= n <= density_max:
            raise ValueError(
                f"Label density {n} out of range {density_min}-{density_max}"
            )
        _LOGGER.debug("Set label density %s", n)
        packet = await self._transceive(
            RequestCodeEnum.SET_LABEL_DENSITY, bytes((n,)), 16
        )
        return bool(packet.data[0])

    async def start_print(self):
        self._print_task_active = True
        packet = await self._transceive(RequestCodeEnum.START_PRINT, b"\x01")
        self._print_task_active = bool(packet.data[0])
        return self._print_task_active

    async def start_print_v4(self, total_pages=1, page_color=0):
        self._print_task_active = True
        packet = await self._transceive(
            RequestCodeEnum.START_PRINT,
            struct.pack(">HBBBBB", total_pages, 0x00, 0x00, 0x00, 0x00, page_color),
        )
        self._print_task_active = bool(packet.data[0])
        return self._print_task_active

    async def start_print_9b(self, total_pages=1, page_color=0, quality=0, someflag=0):
        _LOGGER.debug("Start print 9 bytes")
        self._print_task_active = True
        packet = await self._transceive(
            RequestCodeEnum.START_PRINT,
            struct.pack(
                ">HBBBBBBB",
                total_pages,
                0x00,
                0x00,
                0x00,
                0x00,
                page_color,
                quality,
                someflag,
            ),
        )
        self._print_task_active = bool(packet.data[0])
        return self._print_task_active

    async def end_print(self):
        _LOGGER.debug("End print")
        # Mark the attempt before sending so a failed EndPrint is not retried
        # by the outer error handler on a disconnected or rejecting device.
        self._print_task_active = False
        packet = await self._transceive(RequestCodeEnum.END_PRINT, b"\x01")
        return bool(packet.data[0])

    async def start_page_print(self):
        packet = await self._transceive(RequestCodeEnum.START_PAGE_PRINT, b"\x01")
        return bool(packet.data[0])

    async def end_page_print(self):
        _LOGGER.debug("End page print")
        packet = await self._transceive(RequestCodeEnum.END_PAGE_PRINT, b"\x01")
        return bool(packet.data[0])

    async def allow_print_clear(self, timeout: float | None = None):
        kwargs = {} if timeout is None else {"timeout": timeout}
        packet = await self._transceive(
            RequestCodeEnum.ALLOW_PRINT_CLEAR, b"\x01", 16, **kwargs
        )
        return bool(packet.data[0])

    async def set_dimension(self, w, h):
        packet = await self._transceive(
            RequestCodeEnum.SET_DIMENSION, struct.pack(">HH", w, h)
        )
        return bool(packet.data[0])

    async def set_page_size_v2(self, rows, cols):
        packet = await self._transceive(
            RequestCodeEnum.SET_DIMENSION, struct.pack(">HH", rows, cols)
        )
        return bool(packet.data[0])

    async def set_page_size_v3(self, rows, cols, copies_count=1):
        packet = await self._transceive(
            RequestCodeEnum.SET_DIMENSION, struct.pack(">HHH", rows, cols, copies_count)
        )
        return bool(packet.data[0])

    async def set_page_size_9b(
        self,
        rows,
        cols,
        copies_count=1,
        some_size=0,
        is_divide=0,
    ):
        _LOGGER.debug("Set page size 9 bytes")
        packet = await self._transceive(
            RequestCodeEnum.SET_DIMENSION,
            struct.pack(
                ">HHHHB",
                rows,
                cols,
                copies_count,
                some_size,
                is_divide,
            ),
        )
        return bool(packet.data[0])

    async def set_quantity(self, n):
        packet = await self._transceive(
            RequestCodeEnum.SET_QUANTITY, struct.pack(">H", n)
        )
        return bool(packet.data[0])

    async def set_sound(self, key, on: bool):
        packet = await self._transceive(
            RequestCodeEnum.SET_SOUND,
            struct.pack(">BBB", SoundSettingsType.SetSound, key, 0x01 if on else 0x00),
            16,
        )
        return bool(packet.data[0])

    async def get_sound(self, key) -> bool | None:
        """Read a sound setting. Returns None when unsupported or timed out."""
        try:
            packet = await self._transceive(
                RequestCodeEnum.SET_SOUND,
                struct.pack(">BBB", SoundSettingsType.GetSoundState, key, 0x01),
                16,
            )
        except (PrinterTimeout, PrinterCommandUnsupported) as err:
            _LOGGER.debug("get_sound(%s) unavailable: %s", key, type(err).__name__)
            return None
        if len(packet.data) < 3:
            return None
        return bool(packet.data[2])

    async def set_auto_shutdown_time(self, index: int) -> bool:
        if not 1 <= index <= 4:
            raise ValueError(f"Auto shutdown index {index} out of range 1-4")
        try:
            packet = await self._transceive(
                RequestCodeEnum.SET_AUTO_SHUTDOWN_TIME,
                bytes((index,)),
                16,
            )
        except (PrinterTimeout, PrinterCommandUnsupported) as err:
            _LOGGER.debug(
                "set_auto_shutdown_time(%s) failed: %s", index, type(err).__name__
            )
            return False
        return bool(packet.data[0]) if packet.data else False

    async def get_print_status(self, await_for_response=True):
        _LOGGER.debug("Get print status")
        packet = await self._transceive(
            RequestCodeEnum.GET_PRINT_STATUS,
            b"\x01",
            16,
            await_for_response=await_for_response,
        )
        if not await_for_response:
            return
        if len(packet.data) < 4:
            raise ValueError(
                f"Invalid print status response: {len(packet.data)} bytes (expected at least 4)"
            )
        # The extended A3 response carries an error in addition to progress.
        if len(packet.data) == 10 and packet.data[6]:
            raise PrinterError(packet.data[6])
        page, progress1, progress2 = struct.unpack(">HBB", packet.data[:4])
        _LOGGER.debug(
            "Print status: page=%s progress1=%s progress2=%s",
            page,
            progress1,
            progress2,
        )
        # Some models (e.g. B1 Pro) report progress2=0 even when done;
        # use the maximum of both non-zero values, falling back to whichever is non-zero.
        active = [p for p in (progress1, progress2) if p > 0]
        progress = max(active) if active else 0
        status = {
            "page": page,
            "page_print_progress": progress1,
            "page_feed_progress": progress2,
            "progress": progress,
        }
        if self.on_progress is not None:
            self.on_progress(status)
        return status

    @staticmethod
    def _completed_status(page: int) -> dict:
        return {
            "page": page,
            "page_print_progress": 100,
            "page_feed_progress": 100,
            "progress": 100,
        }

    async def wait_print_complete(
        self,
        copies: int = 1,
        *,
        timeout: float | None = None,
        poll_interval: float = 0.5,
        require_page: bool = False,
    ) -> dict:
        """Wait until all copies finish via 0xE0, with 0xA3 poll as fallback.

        Many models retain the previous job's progress=100 / page count right
        after ``end_page_print``. Require an in-progress value or a page-counter
        increase observed during this wait before trusting a polled completion.
        A short label can finish between polls without a sub-100 value.

        Multi-copy jobs require ``page >= copies``; progress alone must not
        end the wait after the first label. Timeout scales with ``copies``.
        ``require_page`` (D110 task) ignores the feed-progress shortcut and only
        falls back to the settle after PRINT_SETTLE_REQUIRE_PAGE_SECONDS, since
        the D110 task reports progress 100 before the label is actually printed.
        Raise PrinterCompletionTimeout if completion cannot be confirmed.
        """
        if timeout is None:
            timeout = max(30.0, 15.0 * max(1, copies))
            if require_page:
                # Leave room for the settle fallback after a late progress 100.
                timeout += PRINT_SETTLE_REQUIRE_PAGE_SECONDS
        start_time = time.monotonic()
        started = False
        print_done_at: float | None = None
        previous_page: int | None = None
        status: dict = {}
        while True:
            await self._check_print_cancelled()
            # Drain any unsolicited 0xE0 that arrived between polls.
            for packet in await self._recv(timeout=0.05):
                if packet.type == PAGE_INDEX_CMD:
                    page = self._note_page_index(packet)
                    if page is not None and page >= copies:
                        return self._completed_status(page)
                elif packet.type == 219:
                    raise PrinterError(packet.data[0])

            await self._check_print_cancelled()
            if self._last_page_index >= copies:
                return self._completed_status(self._last_page_index)

            try:
                status = await self.get_print_status()
            except PrinterTimeout as err:
                # Some D11 firmwares never answer the 0xA3 poll and only report
                # completion through the unsolicited 0xE0 page notification,
                # which _transceive records while it waits for the 0xB3 reply.
                _LOGGER.debug("Print status poll unanswered: %s", err)
                await self._check_print_cancelled()
                if self._last_page_index >= copies:
                    return self._completed_status(self._last_page_index)
                if time.monotonic() - start_time > timeout:
                    raise PrinterCompletionTimeout(
                        f"Print completion not confirmed within {timeout:.0f}s "
                        f"(copies={copies}, status poll unanswered, "
                        f"page_index={self._last_page_index})"
                    ) from err
                await sleep(poll_interval)
                continue
            await self._check_print_cancelled()
            _LOGGER.debug("Status: %s", status)
            page = status.get("page", 0)
            progress = status.get("progress", 0)
            if progress < 100 or (previous_page is not None and page > previous_page):
                started = True
            previous_page = page
            if started and page >= copies:
                break
            # Printers that never bump the page counter (single-copy only).
            # Print progress can reach 100 while the label is still being printed
            # and fed (D110: page=0 progress1=100 progress2=0); END_PRINT then is
            # rejected and the job stops mid-label. Wait for the feed to finish, or
            # for a short settle on models that never report feed progress. D110
            # reports no feed progress, so it ends via a page bump (page >= copies
            # above) or the settle (longer with require_page, for the D110 task).
            if progress < 100:
                print_done_at = None
            if started and copies <= 1 and progress >= 100:
                if not require_page and status.get("page_feed_progress", 0) >= 100:
                    break
                settle = (
                    PRINT_SETTLE_REQUIRE_PAGE_SECONDS
                    if require_page
                    else PRINT_SETTLE_SECONDS
                )
                if print_done_at is None:
                    print_done_at = time.monotonic()
                elif time.monotonic() - print_done_at >= settle:
                    break
            if time.monotonic() - start_time > timeout:
                raise PrinterCompletionTimeout(
                    f"Print completion not confirmed within {timeout:.0f}s "
                    f"(copies={copies}, last status: {status}, "
                    f"page_index={self._last_page_index})"
                )
            await sleep(poll_interval)
        return status

    async def calibrate_label_position(self) -> bool:
        """Send LabelPositioningCalibration (0x8E). Returns True if printer responds 0x8F with data[0] == 1."""
        packet = await self._transceive(
            RequestCodeEnum.LABEL_POSITIONING_CALIBRATION,
            b"\x01",
            respoffset=1,
        )
        return len(packet.data) > 0 and packet.data[0] == 1

    async def calibrate_height(self) -> bool:
        """Send CalibrateHeight (0x59). Returns True if printer responds 0x69 with data[0] == 1."""
        packet = await self._transceive(
            RequestCodeEnum.CALIBRATE_HEIGHT,
            b"\x01",
            respoffset=16,
        )
        return len(packet.data) > 0 and packet.data[0] == 1

    async def cancel_print(self) -> bool:
        """Send CancelPrint (0xDA). Returns True if printer responds 0xD0."""
        await self._transceive(
            RequestCodeEnum.CANCEL_PRINT,
            b"\x01",
            resp_codes={208},
        )
        self._print_task_active = False
        return True

    async def printer_reset(self) -> bool:
        """Send PrinterReset (0x28). Returns True if printer responds 0x38 with data[0] == 1."""
        packet = await self._transceive(
            RequestCodeEnum.PRINTER_RESET,
            b"\x01",
            respoffset=16,
        )
        return len(packet.data) > 0 and packet.data[0] == 1

    async def print_test_page(self) -> bool:
        """Send PrintTestPage (0x5A). Returns True if printer responds 0x6A with data[0] == 1."""
        packet = await self._transceive(
            RequestCodeEnum.PRINT_TEST_PAGE,
            b"\x01",
            respoffset=16,
        )
        return len(packet.data) > 0 and packet.data[0] == 1
