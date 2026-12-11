"""Printers of other brands: family detection, setup and entity set."""

from __future__ import annotations

from unittest.mock import patch

from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.const import CONF_ADDRESS, CONF_SCAN_INTERVAL
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
import pytest

from custom_components.niimbot.const import (
    CONF_KEEP_CONNECTION,
    CONF_PRINTER_FAMILY,
    CONF_USE_CLOUD_LABEL_INFO,
    DEFAULT_KEEP_CONNECTION,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_USE_CLOUD_LABEL_INFO,
    DOMAIN,
    NIIMBOT_SERVICE_UUID,
)
from custom_components.niimbot.niimprint import NiimbotDevice
from custom_components.niimbot.thirdparty import (
    DRIVERS,
    driver_for,
    family_from_advertisement,
)

from .conftest import ADDRESS, device_of, setup_entry
from .test_config_flow import _make_discovery_info


@pytest.mark.parametrize(
    ("name", "uuids", "family"),
    [
        ("MPT-II", [], "escpos"),
        ("mpt-ii", [], "escpos"),
        ("X6h-0000", [], "gb01"),
        ("GB02", [], "gb01"),
        ("P15_ZE000_BLE", [NIIMBOT_SERVICE_UUID], "marklife"),
        ("B1-1234", [NIIMBOT_SERVICE_UUID], None),
        (None, [], None),
    ],
)
def test_family_from_advertisement(name, uuids, family) -> None:
    assert family_from_advertisement(name, uuids) == family


def test_driver_for_keeps_niimbot_default() -> None:
    assert driver_for(None) is None
    assert driver_for("niimbot") is None
    assert driver_for("unknown-family") is None
    for family, driver in DRIVERS.items():
        assert driver_for(family) is driver
        assert issubclass(driver, NiimbotDevice)


@pytest.mark.parametrize("family", sorted(DRIVERS))
async def test_setup_creates_only_job_entities(
    hass: HomeAssistant, enable_bluetooth, family: str
) -> None:
    """No Niimbot settings, battery, RFID or reset for a third-party printer,
    and the coordinator never connects (no advertisement needed either)."""
    driver = DRIVERS[family]
    with patch.object(driver, "_ensure_printer") as connect:
        entry = await setup_entry(hass, data={CONF_PRINTER_FAMILY: family})
    connect.assert_not_called()
    assert entry.state is ConfigEntryState.LOADED
    assert isinstance(entry.runtime_data.device, driver)

    registry = er.async_get(hass)
    platforms = {
        e.domain for e in er.async_entries_for_config_entry(registry, entry.entry_id)
    }
    assert "select" not in platforms
    assert "switch" not in platforms
    keys = {
        e.unique_id.rsplit("_", 1)[-1]
        for e in er.async_entries_for_config_entry(registry, entry.entry_id)
    }
    assert "battery" not in keys
    assert "density" not in keys
    assert not any(
        e.domain == "button"
        for e in er.async_entries_for_config_entry(registry, entry.entry_id)
        if "reset" in e.unique_id
    )

    device = device_of(hass, ADDRESS, entry_id=entry.entry_id)
    assert device.manufacturer == driver.MANUFACTURER
    assert device.model == driver.MODEL


async def test_flow_stores_family_of_discovered_third_party_printer(
    hass: HomeAssistant, enable_bluetooth
) -> None:
    info = _make_discovery_info("AA:BB:CC:DD:EE:01", name="MPT-II")
    with patch(
        "custom_components.niimbot.config_flow.async_discovered_service_info",
        return_value=[info],
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_ADDRESS: info.address,
                CONF_SCAN_INTERVAL: DEFAULT_SCAN_INTERVAL,
                CONF_KEEP_CONNECTION: DEFAULT_KEEP_CONNECTION,
                CONF_USE_CLOUD_LABEL_INFO: DEFAULT_USE_CLOUD_LABEL_INFO,
            },
        )
        await hass.async_block_till_done()
    assert result["type"] == "create_entry"
    assert result["result"].data[CONF_PRINTER_FAMILY] == "escpos"
    assert result["result"].state is ConfigEntryState.LOADED


async def test_flow_keeps_niimbot_entries_without_family(
    hass: HomeAssistant, enable_bluetooth
) -> None:
    info = _make_discovery_info("AA:BB:CC:DD:EE:01", name="B1-1234")
    with patch(
        "custom_components.niimbot.config_flow.async_discovered_service_info",
        return_value=[info],
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_ADDRESS: info.address,
                CONF_SCAN_INTERVAL: DEFAULT_SCAN_INTERVAL,
                CONF_KEEP_CONNECTION: DEFAULT_KEEP_CONNECTION,
                CONF_USE_CLOUD_LABEL_INFO: DEFAULT_USE_CLOUD_LABEL_INFO,
            },
        )
        await hass.async_block_till_done()
    assert CONF_PRINTER_FAMILY not in result["result"].data
