"""The niimbot.print / niimbot.refresh_info services.

Registered once per Home Assistant instance in async_setup(). Handlers resolve
the targeted config entries at call time, so a second printer does not replace
the handler of the first.

A call with no target keeps the previous behaviour when exactly one printer is
loaded. With two or more, the call must target a device, one of its entities,
or an area/label that contains them. Several targets run one after another:
a print holds the radio for the whole page, so overlapping jobs on one adapter
would only congest it.
"""

from __future__ import annotations

import base64
import inspect
import io
from collections.abc import Awaitable, Callable
from functools import partial

import voluptuous as vol

from homeassistant.components.image import Image
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.service import async_extract_config_entry_ids

from .ble import require_ble_device
from .const import DOMAIN
from .niimprint import PrinterError
from .niimprint.model import get_supported_label_type_codes, resolve_density
from .render import DEFAULT_RENDER_WIDTH, render_image
from .types import NiimbotConfigEntry

SERVICE_PRINT = "print"
SERVICE_REFRESH_INFO = "refresh_info"

# Keep the established action mapping intact: renderer/model code validates
# payload and device-specific options after HA resolves action templates.
PRINT_SCHEMA = vol.Schema({}, extra=vol.ALLOW_EXTRA)


def _max_print_width(meta) -> int | None:
    """Return the printhead width when the metadata is exact, else None."""
    if not meta or meta.get("printheadPixelsEstimated"):
        return None
    return meta.get("printheadPixels") or None


def _rotate_degrees(value) -> int | None:
    """Return the requested rotation as an int; the selector may send floats."""
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


async def _extract_config_entry_ids(
    hass: HomeAssistant, service: ServiceCall
) -> set[str]:
    """Extract entry ids with the signature this Home Assistant has.

    2025.1 through 2025.9 require hass as the first argument. 2025.10 reads
    service.hass itself. Passing hass on that version warns on every print,
    and the argument is removed in 2026.10.
    """
    extract: Callable[..., Awaitable[set[str]]] = async_extract_config_entry_ids
    if "hass" in inspect.signature(async_extract_config_entry_ids).parameters:
        return await extract(hass, service)
    return await extract(service)


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register the domain services (once per HA instance)."""
    hass.services.async_register(
        DOMAIN,
        SERVICE_PRINT,
        partial(_async_print, hass),
        schema=PRINT_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_REFRESH_INFO,
        partial(_async_refresh_info, hass),
        supports_response=SupportsResponse.OPTIONAL,
    )


async def async_targeted_entries(
    hass: HomeAssistant, service: ServiceCall
) -> list[NiimbotConfigEntry]:
    """Resolve a service call to the loaded Niimbot entries it refers to.

    No target and a single loaded printer selects that printer, so existing
    automations that call the service with only a payload keep working.
    """
    entry_ids = await _extract_config_entry_ids(hass, service)
    loaded = {
        entry.entry_id: entry
        for entry in hass.config_entries.async_loaded_entries(DOMAIN)
    }
    if entry_ids:
        targets = [
            loaded[entry_id] for entry_id in sorted(entry_ids) if entry_id in loaded
        ]
        if not targets:
            raise HomeAssistantError(
                "No loaded Niimbot printer matches the service target; "
                "target a Niimbot device, one of its entities, or its area/label."
            )
        return targets
    if len(loaded) == 1:
        return list(loaded.values())
    if not loaded:
        raise HomeAssistantError("No Niimbot printer is set up.")
    raise HomeAssistantError(
        "More than one Niimbot printer is set up; "
        "target a device or one of its entities."
    )


async def _run_targets(
    hass: HomeAssistant,
    service: ServiceCall,
    handler: Callable[[NiimbotConfigEntry], Awaitable[ServiceResponse]],
) -> ServiceResponse:
    """Run handler for each target.

    One target returns that handler's value directly, including its exception
    type. Several targets continue after a failure. Without a requested
    response those failures are raised together at the end; with
    ``return_response`` each address maps to its result or ``{"error": ...}``.
    """
    targets = await async_targeted_entries(hass, service)
    if len(targets) == 1:
        return await handler(targets[0])

    outcomes: dict[str, ServiceResponse] = {}
    errors: list[str] = []
    for entry in targets:
        address = entry.runtime_data.address
        try:
            outcomes[address] = await handler(entry)
        except HomeAssistantError as err:
            outcomes[address] = {"error": str(err)}
            errors.append(f"{address}: {err}")
    if errors and not service.return_response:
        raise HomeAssistantError("; ".join(errors))
    if not service.return_response:
        return None
    return outcomes


async def _async_print(hass: HomeAssistant, service: ServiceCall) -> ServiceResponse:
    """Print, or preview, on every targeted printer."""
    return await _run_targets(hass, service, partial(_print_one, hass, service))


def _encode_png(image) -> bytes:
    """Encode the image in the executor, including Pillow's lazy work."""
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def label_render_defaults(device, rotate=None) -> dict:
    """Width/height a render falls back to when the caller gives none.

    Uses the catalogue label of the loaded roll (clamped to the printhead),
    else narrows the default canvas to a printhead narrower than it.
    """
    cloud = device._cloud_label_attrs or {}
    max_width = _max_print_width(device.get_model_meta())
    render_defaults: dict = {}
    if cloud.get("print_width_px") is not None:
        # A catalogue label can be wider than the printhead (50 mm = 400 px vs
        # 384 px); the printer rejects anything wider, so clamp the default.
        width_default = int(cloud["print_width_px"])
        render_defaults["width"] = (
            min(width_default, max_width) if max_width else width_default
        )
    elif (
        max_width
        and max_width < DEFAULT_RENDER_WIDTH
        and _rotate_degrees(rotate) not in (90, 270)
    ):
        render_defaults["width"] = max_width
    if cloud.get("print_height_px") is not None:
        render_defaults["height"] = int(cloud["print_height_px"])
    return render_defaults


def check_print_width(image_width: int, max_width: int | None) -> None:
    """Refuse an image wider than the printhead (before any BLE work)."""
    if max_width and image_width > max_width:
        raise ServiceValidationError(
            f"Image width {image_width}px exceeds the {max_width}px printhead of "
            "this printer; reduce the width or rotate the image"
        )


async def publish_image(hass: HomeAssistant, data, image) -> str:
    """Show the image on the printer's image entity; return it as a data URL."""
    raw = await hass.async_add_executor_job(_encode_png, image)
    data.image_coordinator.async_set_updated_data(
        (Image(content_type="image/png", content=raw), data.coordinator.data)
    )
    encoded = base64.b64encode(raw).decode("ascii")
    return f"data:image/png;base64,{encoded}"


def resolve_label_type(device, requested=None) -> int | None:
    """The label type to print with, validated locally before any BLE work.

    ``requested`` wins, else the catalogue paper type of the loaded roll.
    Model metadata is populated by the coordinator and is available without
    BLE. If the model is not yet known the check is skipped; the fallback
    inside NiimbotDevice.print_image covers that.
    """
    cloud = device._cloud_label_attrs or {}
    model_meta = device.get_model_meta()
    if requested is not None:
        requested_label_type = int(requested)
    elif cloud.get("paper_type") is not None:
        requested_label_type = int(cloud["paper_type"])
    else:
        requested_label_type = None
    if requested_label_type is not None and model_meta is not None:
        supported_types = get_supported_label_type_codes(model_meta)
        if requested_label_type not in supported_types:
            raise ServiceValidationError(
                f"Label type {requested_label_type} is not supported for this printer "
                f"(supported label types: {supported_types})"
            )
    return requested_label_type


def resolve_print_density(device, requested=None) -> int:
    """Validate the density locally (the selector allows 1-20, most models stop
    at 5); an omitted value falls back to the model's own default."""
    try:
        return resolve_density(
            device.get_model_meta(), int(requested) if requested is not None else None
        )
    except ValueError as err:
        raise ServiceValidationError(str(err)) from err


async def send_print(
    hass: HomeAssistant,
    entry: NiimbotConfigEntry,
    image,
    *,
    density: int,
    label_type: int | None,
    copies: int,
    before_send: Callable[[], None] | None = None,
) -> dict:
    """Print the image over BLE. Raises HomeAssistantError on failure.

    ``before_send`` lets a caller refuse a job that waited in line: it runs first
    and again once the device lock is held, right before the printer is contacted.
    What it raises is passed through unchanged (it is not turned into "Failed to
    print"). The `niimbot.print` action passes none.
    """
    kwargs: dict[str, object] = {}
    if before_send is not None:
        # First of all: an unloaded entry has no runtime data to look at.
        before_send()
        kwargs["before_connect"] = before_send
    data = entry.runtime_data
    device = data.device
    ble_device = require_ble_device(hass, data.address)

    try:
        if before_send is None:
            # Clear leftover 100% in the UI before the BLE job starts. (A job that
            # may still be refused leaves this to print_image, under the lock.)
            device.begin_print_progress()
            data.coordinator.async_set_updated_data(device.ble_data)
        result = await device.print_image(
            ble_device,
            image,
            density=density,
            label_type=label_type,
            copies=copies,
            **kwargs,
        )
        # Push post-print RFID / heartbeat updates into entities immediately.
        data.coordinator.async_set_updated_data(device.ble_data)
        return result
    except (PrinterError, RuntimeError, ValueError, ConnectionError) as err:
        raise HomeAssistantError("Failed to print: %s" % err) from err


async def _print_one(
    hass: HomeAssistant, service: ServiceCall, entry: NiimbotConfigEntry
) -> ServiceResponse:
    """Render and print one entry. Raises HomeAssistantError on failure."""
    data = entry.runtime_data
    device = data.device
    max_width = _max_print_width(device.get_model_meta())
    render_defaults = label_render_defaults(device, service.data.get("rotate"))

    try:
        image = await hass.async_add_executor_job(
            render_image, entry.entry_id, service, hass, render_defaults
        )
    except Exception as err:
        raise ServiceValidationError("Failed to create image: %s" % err) from err

    image_data = await publish_image(hass, data, image)

    if service.data.get("preview"):
        return {"image": image_data}

    check_print_width(image.width, max_width)
    label_type = resolve_label_type(device, service.data.get("label_type"))
    density = resolve_print_density(device, service.data.get("density"))
    result = await send_print(
        hass,
        entry,
        image,
        density=density,
        label_type=label_type,
        copies=int(service.data["copies"]) if "copies" in service.data else 1,
    )
    result["image"] = image_data
    return result


async def _async_refresh_info(
    hass: HomeAssistant, service: ServiceCall
) -> ServiceResponse:
    """Re-read printer info on every targeted printer."""
    return await _run_targets(hass, service, partial(_refresh_one, hass))


async def _refresh_one(
    hass: HomeAssistant, entry: NiimbotConfigEntry
) -> ServiceResponse:
    """Re-read one printer. Raises HomeAssistantError on failure."""
    data = entry.runtime_data
    device = data.device
    ble_device = require_ble_device(hass, data.address)
    try:
        refreshed = await device.refresh_info(ble_device)
        data.coordinator.async_set_updated_data(refreshed)
        return {
            "density": refreshed.density,
            "printspeed": refreshed.printspeed,
            "labeltype": refreshed.labeltype,
            "autoshutdowntime": refreshed.autoshutdowntime,
            "battery_bucket": device._info_battery_bucket,
        }
    except Exception as err:
        raise HomeAssistantError("Failed to refresh printer info: %s" % err) from err
