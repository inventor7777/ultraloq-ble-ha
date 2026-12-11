"""Constants for Ultraloq BLE."""

import asyncio
import logging

from aiohttp.client_exceptions import ClientConnectionError

from homeassistant.const import Platform

LOGGER = logging.getLogger(__package__)

DEFAULT_SCAN_INTERVAL = 300
DEFAULT_STAGGER_DELAY = 10
DOMAIN = "ultraloq_ble"
PLATFORMS = [
    Platform.LOCK,
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.SELECT,
    Platform.SWITCH,
]

DEFAULT_NAME = "Ultraloq BLE"
TIMEOUT = 20
CONF_API_DEVICES = "api_devices"
CONF_LOCAL_DEVICE = "local_device"
DATA_LOCAL_SETUP_LOCKS = f"{DOMAIN}_local_setup_locks"
LOCAL_SETUP_MAX_AGE_SECONDS = 60
# Existing account entries default to cloud access for backward compatibility.
CONF_CLOUD_ACCESS = "cloud_access"
CONF_CLOUD_BATTERY = "cloud_battery"
CONF_CLOUD_BATTERY_INTERVAL = "cloud_battery_interval"
DEFAULT_CLOUD_BATTERY_INTERVAL = 12
CONF_STAGGER_DELAY = "stagger_delay"
SERVICE_REFRESH_LOCKS = "refresh_locks"
SERVICE_GET_AUDIT_LOGS = "get_audit_logs"
SERVICE_GET_DEVICE_INFORMATION = "get_device_information"
SERVICE_SET_DEVICE_TIME = "set_device_time"
SERVICE_SET_DEVICE_AUTOLOCK = "set_device_autolock"

UL_ERRORS = (asyncio.TimeoutError, ClientConnectionError)

CONF_ZONE_METHOD = "zone_method"
DEFAULT_ZONE_METHOD = "Utec"
ZONE_METHODS = ["Utec", "Home Assistant"]

UPDATE_LISTENER = "update_listener"
UTEC_LOCKDATA = "utec_data"
