"""Config flow for Niimbot BlE integration."""

import dataclasses
import logging
from typing import Any
import voluptuous as vol

from homeassistant.components.bluetooth import (
    BluetoothServiceInfo,
    async_discovered_service_info,
)
from homeassistant.core import callback
from homeassistant.config_entries import (
    ConfigFlow,
    OptionsFlow,
    ConfigFlowResult,
)
from homeassistant.const import CONF_ADDRESS, CONF_SCAN_INTERVAL
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
)

from .const import (
    CONF_ALLOW_AI_PRINTING,
    CONF_KEEP_CONNECTION,
    CONF_PRINTER_FAMILY,
    CONF_USE_CLOUD_LABEL_INFO,
    DEFAULT_ALLOW_AI_PRINTING,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_KEEP_CONNECTION,
    DEFAULT_USE_CLOUD_LABEL_INFO,
    DOMAIN,
    NIIMBOT_SERVICE_UUID,
)
from .thirdparty import family_from_advertisement


_LOGGER = logging.getLogger(__name__)


OPTIONS_SCHEMA = {
    vol.Required(CONF_SCAN_INTERVAL, default=DEFAULT_SCAN_INTERVAL): NumberSelector(
        NumberSelectorConfig(
            min=10,
            max=9999,
            step=1,
            mode=NumberSelectorMode.BOX,
            unit_of_measurement="seconds",
        )
    ),
    vol.Required(CONF_KEEP_CONNECTION, default=DEFAULT_KEEP_CONNECTION): bool,
    vol.Required(CONF_USE_CLOUD_LABEL_INFO, default=DEFAULT_USE_CLOUD_LABEL_INFO): bool,
}


# Only in the options flow: a new printer never lets an AI agent print.
AI_OPTIONS_SCHEMA = {
    vol.Required(CONF_ALLOW_AI_PRINTING, default=DEFAULT_ALLOW_AI_PRINTING): bool,
}


@dataclasses.dataclass
class Discovery:
    """A discovered bluetooth device."""

    name: str
    discovery_info: BluetoothServiceInfo
    # Third-party driver (thirdparty.DRIVERS); None = Niimbot.
    family: str | None = None

    def entry_data(self, user_input: dict[str, Any]) -> dict[str, Any]:
        """The options the user chose, plus the driver of a third-party printer."""
        if self.family is None:
            return user_input
        return {**user_input, CONF_PRINTER_FAMILY: self.family}


NIIMBOT_NAME_PREFIXES = (
    "A63",
    "B1-",
    "B1_",
    "B1 Pro",
    "B18",
    "B2-",
    "B2_",
    "B2 Pro",
    "B21",
    "B3S",
    "D11",
    "M2_",
    "N1-",
    "T2S",
    "NIIMBOT",
)


def _name_looks_like_niimbot(name: str | None, address: str | None = None) -> bool:
    """Check if the device name begins with a known Niimbot model prefix."""
    if not name or (address and name == address):
        return False
    upper = name.upper()
    return any(upper.startswith(prefix.upper()) for prefix in NIIMBOT_NAME_PREFIXES)


def _discovery_display_name(discovery_info: BluetoothServiceInfo) -> str:
    """Return a user-friendly display name for a discovered Bluetooth device."""
    name = discovery_info.name
    if not name or name == discovery_info.address:
        return f"Niimbot ({discovery_info.address})"
    return name


class NiimbotDeviceUpdateError(Exception):
    """Custom error class for device updates."""


class NiimbotConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Niimbot BLE."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize the config flow."""
        super().__init__()
        self._discovered_device: Discovery | None = None
        self._discovered_devices: dict[str, Discovery] = {}

    async def async_step_bluetooth(
        self, discovery_info: BluetoothServiceInfo
    ) -> ConfigFlowResult:
        """Handle the bluetooth discovery step."""
        _LOGGER.debug("Discovered a Niimbot Bluetooth advertisement")
        await self.async_set_unique_id(discovery_info.address)
        self._abort_if_unique_id_configured()

        name = _discovery_display_name(discovery_info)
        self.context["title_placeholders"] = {"name": name}
        family = family_from_advertisement(
            discovery_info.name, discovery_info.service_uuids
        )
        self._discovered_device = Discovery(name, discovery_info, family)

        return await self.async_step_bluetooth_confirm()

    async def async_step_bluetooth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm discovery and configure options."""
        if user_input is not None:
            assert self._discovered_device is not None
            return self.async_create_entry(
                title=self.context["title_placeholders"]["name"],
                data=self._discovered_device.entry_data(user_input),
            )

        return self.async_show_form(
            step_id="bluetooth_confirm",
            description_placeholders=self.context["title_placeholders"],
            data_schema=vol.Schema(OPTIONS_SCHEMA),
        )

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the user step to pick discovered device."""
        if user_input is not None:
            address = user_input[CONF_ADDRESS]
            await self.async_set_unique_id(address, raise_on_progress=False)
            self._abort_if_unique_id_configured()
            discovery = self._discovered_devices[address]

            self.context["title_placeholders"] = {
                "name": discovery.name,
            }

            self._discovered_device = discovery

            return self.async_create_entry(
                title=discovery.name, data=discovery.entry_data(user_input)
            )

        current_addresses = self._async_current_ids()
        for discovery_info in async_discovered_service_info(self.hass):
            address = discovery_info.address
            if address in current_addresses or address in self._discovered_devices:
                continue

            family = family_from_advertisement(
                discovery_info.name, discovery_info.service_uuids
            )
            matched = (
                family is not None
                or NIIMBOT_SERVICE_UUID in discovery_info.service_uuids
                or _name_looks_like_niimbot(discovery_info.name, address)
            )
            if matched:
                name = _discovery_display_name(discovery_info)
                self._discovered_devices[address] = Discovery(
                    name, discovery_info, family
                )

        if not self._discovered_devices:
            return self.async_abort(reason="no_devices_found")

        titles = {
            title: f"{discovery.name} ({discovery.discovery_info.address})"
            for (title, discovery) in self._discovered_devices.items()
        }
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_ADDRESS): vol.In(titles),
                }
                | OPTIONS_SCHEMA
            ),
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return OptionsFlowHandler()


class OptionsFlowHandler(OptionsFlow):
    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage the options."""
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)

        # options가 비어있으면 data에서 가져옴. The AI opt-in is read from the
        # options only: a stray key in entry.data must not pre-tick it.
        data = {
            key: value
            for key, value in self.config_entry.data.items()
            if key != CONF_ALLOW_AI_PRINTING
        }
        suggested_values = {**data, **self.config_entry.options}

        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(OPTIONS_SCHEMA | AI_OPTIONS_SCHEMA), suggested_values
            ),
        )
