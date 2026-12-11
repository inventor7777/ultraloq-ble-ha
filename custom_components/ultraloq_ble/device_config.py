"""Lock configuration shared by account imports and local setup."""

import re

from homeassistant.helpers import device_registry as dr

from .const import CONF_API_DEVICES, CONF_LOCAL_DEVICE, DOMAIN
from .utecio import canonical_model, known_devices
from .utecio.ble.lock import UtecBleLock

DEFAULT_OWNER_UID = 0xF0000000


def normalize_address(value: str) -> str:
    """Accept a Bluetooth MAC address and store one consistent representation."""
    address = dr.format_mac(value.strip()).upper()
    if not re.fullmatch(r"(?:[0-9A-F]{2}:){5}[0-9A-F]{2}", address):
        raise ValueError("Invalid Bluetooth address")
    return address


def local_device_config(values):
    """Validate manual fields without treating a PIN as a number."""
    model = canonical_model(values["model"])
    if model not in known_devices:
        raise ValueError("Unsupported model")
    pin = values["pin"]
    if not isinstance(pin, str) or not re.fullmatch(r"[0-9]{4,8}", pin):
        raise ValueError("PIN must contain 4–8 ASCII digits")
    advanced = values.get("advanced", {})
    uid = str(advanced.get("user_id", DEFAULT_OWNER_UID))
    if not uid.isascii() or not uid.isdecimal() or not 0 < int(uid) < 0xFFFFFFFF:
        raise ValueError("Invalid user ID")
    wake = advanced.get("wake_address", "").strip()
    address = normalize_address(values["address"])
    wake = normalize_address(wake) if wake else None
    if wake == address:
        raise ValueError("Wake address must differ from the lock address")
    return {
        "address": address,
        "name": values["name"].strip() or model,
        "model": model,
        "pin": pin,
        "user_id": int(uid),
        "wake_address": wake,
    }


def build_local_device(config):
    """Local entries never depend on the cloud JSON shape or a cloud session."""
    return UtecBleLock(
        uid=str(config["user_id"]),
        password=config["pin"],
        mac_uuid=config["address"],
        device_name=config["name"],
        device_model=config["model"],
        wurx_uuid=config.get("wake_address"),
    )


def entry_addresses(data):
    """Include account-owned devices even when their entry is not loaded."""
    if local := data.get(CONF_LOCAL_DEVICE):
        return {normalize_address(local["address"])}
    addresses = set()
    for record in data.get(CONF_API_DEVICES, []):
        if not isinstance(record.get("user"), dict) or "password" not in record["user"]:
            continue
        # An account can also contain products whose UUID is not a Bluetooth MAC.
        try:
            addresses.add(normalize_address(record.get("uuid") or ""))
        except ValueError:
            continue
    return addresses


def configured_addresses(hass, exclude_entry_id=None):
    return {
        address
        for entry in hass.config_entries.async_entries(DOMAIN)
        if entry.entry_id != exclude_entry_id
        for address in entry_addresses(entry.data)
    }
