"""Native account and local Bluetooth setup flows for Ultraloq BLE."""

from __future__ import annotations

from collections.abc import Mapping
from functools import partial
from time import monotonic
from typing import Any

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.components import bluetooth
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD, CONF_SCAN_INTERVAL
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResult, SectionConfig, section
import homeassistant.helpers.config_validation as cv
from homeassistant.helpers.selector import (
    SelectSelector,
    SelectSelectorConfig,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .bluetooth import async_advertised_device
from .const import (
    CONF_API_DEVICES,
    CONF_CLOUD_ACCESS,
    CONF_CLOUD_BATTERY,
    CONF_CLOUD_BATTERY_INTERVAL,
    CONF_LOCAL_DEVICE,
    CONF_STAGGER_DELAY,
    DATA_LOCAL_SETUP_LOCKS,
    DEFAULT_CLOUD_BATTERY_INTERVAL,
    DEFAULT_NAME,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_STAGGER_DELAY,
    DOMAIN,
    LOGGER,
)
from .device_config import (
    DEFAULT_OWNER_UID,
    build_local_device,
    configured_addresses,
    local_device_config,
    normalize_address,
)
from .discovery import is_ultraloq
from .utecio import known_devices
from .utecio.api import build_ble_devices
from .utecio.ble.device import (
    UtecBleAuthenticationError,
    UtecBleDeviceError,
    UtecBleNotFoundError,
)
from .util import InvalidCredentials, NoDevicesError, async_validate_api_devices

DATA_SCHEMA = vol.Schema(
    {vol.Required(CONF_EMAIL): cv.string, vol.Required(CONF_PASSWORD): cv.string}
)
DEFAULT_OPTIONS = {
    CONF_SCAN_INTERVAL: DEFAULT_SCAN_INTERVAL,
    CONF_STAGGER_DELAY: DEFAULT_STAGGER_DELAY,
}


class UltraloqConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Use account discovery or credentials already known to the lock."""

    VERSION = 1

    def __init__(self):
        self.entry = None
        self._address = None
        self._name = DEFAULT_NAME
        self._local_defaults = {}

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return UltraloqOptionsFlowHandler(config_entry)

    def _configured_addresses(self):
        return configured_addresses(
            self.hass, self.entry.entry_id if self.entry else None
        )

    async def async_step_bluetooth(
        self, discovery_info: bluetooth.BluetoothServiceInfoBleak
    ) -> FlowResult:
        """Validate discovery and ask the user which setup method to use."""
        if not discovery_info.connectable or not is_ultraloq(discovery_info):
            return self.async_abort(reason="not_supported")
        address = normalize_address(discovery_info.address)
        if address in self._configured_addresses():
            return self.async_abort(reason="already_configured")
        await self.async_set_unique_id(address)
        self._abort_if_unique_id_configured()
        self._address = address
        self._name = discovery_info.name or DEFAULT_NAME
        self.context["title_placeholders"] = {"name": f"{self._name} ({address})"}
        return await self.async_step_user()

    async def async_step_user(self, user_input=None) -> FlowResult:
        """Both discovered and manually started flows offer both setup methods."""
        return self.async_show_menu(step_id="user", menu_options=["cloud", "local"])

    async def async_step_cloud(self, user_input=None) -> FlowResult:
        return await self._async_cloud_form("cloud", user_input)

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> FlowResult:
        self.entry = self._get_reauth_entry()
        if not self.entry.data.get(CONF_CLOUD_ACCESS, True):
            return self.async_abort(reason="local_no_cloud")
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input=None) -> FlowResult:
        return await self._async_cloud_form("reauth_confirm", user_input)

    async def _async_cloud_form(self, step_id, user_input):
        errors = {}
        if user_input is not None:
            email = user_input[CONF_EMAIL].strip()
            password = user_input[CONF_PASSWORD]
            if (
                self.entry
                and email.casefold() != self.entry.data[CONF_EMAIL].casefold()
            ):
                return self.async_abort(reason="wrong_account")
            try:
                devices = await async_validate_api_devices(self.hass, email, password)
            except ConnectionError:
                errors["base"] = "cannot_connect"
            except NoDevicesError:
                errors["base"] = "no_locks"
            except InvalidCredentials:
                errors["base"] = "invalid_auth"
            except Exception:
                LOGGER.exception(
                    "Unexpected error during Ultraloq account configuration"
                )
                errors["base"] = "cannot_connect"
            else:
                if self._address and not any(
                    str(record.get("uuid") or "").upper() == self._address
                    for record in devices
                ):
                    errors["base"] = "device_not_in_account"
                else:
                    excluded = self._configured_addresses()
                    devices = [
                        record
                        for record in devices
                        if str(record.get("uuid") or "").upper() not in excluded
                    ]
                    if not build_ble_devices(devices):
                        return self.async_abort(reason="already_configured")
                    data = {
                        CONF_EMAIL: email,
                        CONF_PASSWORD: password,
                        CONF_API_DEVICES: devices,
                    }
                    if self.entry:
                        reload_required = (
                            self.entry.state
                            is not config_entries.ConfigEntryState.LOADED
                        )
                        self.hass.config_entries.async_update_entry(
                            self.entry, data={**self.entry.data, **data}
                        )
                        if reload_required:
                            await self.hass.config_entries.async_reload(
                                self.entry.entry_id
                            )
                        return self.async_abort(reason="reauth_successful")
                    # Legacy entries use the account email as their unique ID.
                    await self.async_set_unique_id(email)
                    self._abort_if_unique_id_configured()
                    return self.async_create_entry(
                        title=DEFAULT_NAME, data=data, options=DEFAULT_OPTIONS
                    )
        return self.async_show_form(
            step_id=step_id, data_schema=DATA_SCHEMA, errors=errors
        )

    async def async_step_local(self, user_input=None) -> FlowResult:
        """Use HA's shared scanner, including connectable Bluetooth proxies."""
        if self._address:
            return await self.async_step_local_details()
        discovered = {
            normalize_address(info.address): info.name or DEFAULT_NAME
            for info in bluetooth.async_discovered_service_info(
                self.hass, connectable=True
            )
            if is_ultraloq(info)
            and normalize_address(info.address) not in self._configured_addresses()
        }
        if user_input is not None:
            address = user_input["device"]
            if address == "manual":
                return await self.async_step_local_details()
            if address in self._configured_addresses():
                return self.async_abort(reason="already_configured")
            if address in discovered:
                self._address, self._name = address, discovered[address]
                return await self.async_step_local_details()
        choices = [
            {"value": address, "label": f"{name} ({address})"}
            for address, name in sorted(discovered.items())
        ]
        choices.append({"value": "manual", "label": "Enter Bluetooth address manually"})
        return self.async_show_form(
            step_id="local",
            data_schema=vol.Schema(
                {
                    vol.Required("device"): SelectSelector(
                        SelectSelectorConfig(options=choices)
                    )
                }
            ),
        )

    async def async_step_reconfigure(self, user_input=None) -> FlowResult:
        """Allow local PIN/model corrections without a cloud reauthentication."""
        self.entry = self._get_reconfigure_entry()
        if CONF_LOCAL_DEVICE not in self.entry.data:
            return self.async_abort(reason="cloud_reconfigure")
        config = self.entry.data[CONF_LOCAL_DEVICE]
        self._address, self._name = config["address"], config["name"]
        self._local_defaults = {
            "address": config["address"],
            "name": config["name"],
            "model": config["model"],
            "advanced": {
                "user_id": str(config["user_id"]),
                "wake_address": config.get("wake_address") or "",
            },
        }
        return await self.async_step_local_details(user_input)

    async def async_step_local_details(self, user_input=None) -> FlowResult:
        errors = {}
        if user_input is not None:
            self._local_defaults = {
                key: value for key, value in user_input.items() if key != "pin"
            }
            try:
                config = local_device_config(user_input)
            except (ValueError, TypeError):
                errors["base"] = "invalid_local_config"
            else:
                address = config["address"]
                if self.entry and address != self._address:
                    errors["address"] = "address_changed"
                elif address in self._configured_addresses():
                    return self.async_abort(reason="already_configured")
                else:
                    await self.async_set_unique_id(address)
                    if not self.entry:
                        self._abort_if_unique_id_configured()
                    lock = build_local_device(config)

                    async def ble_device(candidate):
                        return bluetooth.async_ble_device_from_address(
                            self.hass, candidate, connectable=True
                        )

                    lock.async_bledevice_callback = ble_device
                    lock.async_advertisement_callback = partial(
                        async_advertised_device, self.hass
                    )
                    try:
                        await lock.async_validate_credentials()
                    except UtecBleAuthenticationError:
                        errors["base"] = "invalid_local_auth"
                    except (UtecBleDeviceError, UtecBleNotFoundError, TimeoutError):
                        errors["base"] = "cannot_connect_local"
                    except Exception:
                        LOGGER.exception(
                            "Unexpected error validating a local Ultraloq lock"
                        )
                        errors["base"] = "cannot_connect_local"
                    else:
                        # Another setup may have completed while the BLE test ran.
                        if address in self._configured_addresses():
                            return self.async_abort(reason="already_configured")
                        # Hand off the live readings in memory, never in stored credentials.
                        self.hass.data.setdefault(DATA_LOCAL_SETUP_LOCKS, {})[address] = (
                            dict(config), lock, monotonic()
                        )
                        data = {CONF_CLOUD_ACCESS: False, CONF_LOCAL_DEVICE: config}
                        if self.entry:
                            reload_required = (
                                self.entry.state
                                is not config_entries.ConfigEntryState.LOADED
                            )
                            changed = self.hass.config_entries.async_update_entry(
                                self.entry,
                                title=config["name"],
                                data={**self.entry.data, **data},
                            )
                            if reload_required or not changed:
                                await self.hass.config_entries.async_reload(
                                    self.entry.entry_id
                                )
                            return self.async_abort(reason="reconfigure_successful")
                        return self.async_create_entry(
                            title=config["name"],
                            data=data,
                            options={CONF_SCAN_INTERVAL: DEFAULT_SCAN_INTERVAL},
                        )
        defaults = self._local_defaults
        advanced = defaults.get("advanced", {})
        models = [
            {
                "value": model,
                "label": "UL3-BT (original)" if model == "SmartLockByBle" else model,
            }
            for model in sorted(known_devices)
        ]
        schema = vol.Schema(
            {
                vol.Required(
                    "name", default=defaults.get("name", self._name)
                ): cv.string,
                vol.Required(
                    "address", default=defaults.get("address", self._address or "")
                ): cv.string,
                vol.Required(
                    "model", default=defaults.get("model", "U-Bolt-Pro")
                ): SelectSelector(SelectSelectorConfig(options=models)),
                vol.Required("pin"): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.PASSWORD)
                ),
                vol.Required("advanced", default=dict): section(
                    vol.Schema(
                        {
                            vol.Optional(
                                "user_id",
                                default=str(advanced.get("user_id", DEFAULT_OWNER_UID)),
                            ): cv.string,
                            vol.Optional(
                                "wake_address", default=advanced.get("wake_address", "")
                            ): cv.string,
                        }
                    ),
                    SectionConfig(collapsed=True),
                ),
            }
        )
        return self.async_show_form(
            step_id="local_details", data_schema=schema, errors=errors
        )


class UltraloqOptionsFlowHandler(config_entries.OptionsFlow):
    """Handle Ultraloq options."""

    def __init__(self, config_entry: config_entries.ConfigEntry) -> None:
        """Initialize options flow."""
        self._config_entry = config_entry

    async def async_step_init(self, user_input=None):
        """Manage options."""
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)

        options = {
            vol.Optional(
                CONF_SCAN_INTERVAL,
                default=self._config_entry.options.get(
                    CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL
                ),
            ): vol.All(vol.Coerce(int), vol.Range(min=1))
        }

        if self._config_entry.data.get(CONF_CLOUD_ACCESS, True):
            options.update(
                {
                    vol.Optional(
                        CONF_STAGGER_DELAY,
                        default=self._config_entry.options.get(
                            CONF_STAGGER_DELAY, DEFAULT_STAGGER_DELAY
                        ),
                    ): vol.All(vol.Coerce(int), vol.Range(min=0)),
                    vol.Optional(
                        CONF_CLOUD_BATTERY,
                        default=self._config_entry.options.get(
                            CONF_CLOUD_BATTERY, False
                        ),
                    ): cv.boolean,
                    vol.Optional(
                        CONF_CLOUD_BATTERY_INTERVAL,
                        default=self._config_entry.options.get(
                            CONF_CLOUD_BATTERY_INTERVAL, DEFAULT_CLOUD_BATTERY_INTERVAL
                        ),
                    ): vol.All(vol.Coerce(int), vol.In([6, 12, 24])),
                }
            )

        return self.async_show_form(
            step_id=(
                "init"
                if self._config_entry.data.get(CONF_CLOUD_ACCESS, True)
                else "local_init"
            ),
            data_schema=vol.Schema(options),
        )

    async def async_step_local_init(self, user_input=None):
        """Manage options for a locally configured lock."""
        return await self.async_step_init(user_input)
