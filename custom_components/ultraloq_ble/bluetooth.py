"""Fresh connectable observations from Home Assistant's shared Bluetooth scanners."""

import asyncio

from bleak.backends.device import BLEDevice

from homeassistant.components import bluetooth
from homeassistant.components.bluetooth import BluetoothServiceInfoBleak
from homeassistant.core import HomeAssistant, callback


async def async_advertised_device(
    hass: HomeAssistant, address: str, since: float, timeout: float
) -> BLEDevice | None:
    """Resolve a fresh connectable sighting, optionally waiting for another packet."""

    def matches(info: BluetoothServiceInfoBleak) -> bool:
        return (
            info.connectable
            and info.address.upper() == address.upper()
            and info.device.address.upper() == address.upper()
            and info.time >= since
        )

    def cached_device() -> BLEDevice | None:
        if (
            info := bluetooth.async_last_service_info(hass, address, connectable=True)
        ) and matches(info):
            return info.device
        # The preferred (strongest) scanner's cached sighting may be older than
        # a sighting from another connectable adapter or proxy.
        for path in bluetooth.async_scanner_devices_by_address(
            hass, address, connectable=True
        ):
            seen = path.scanner.discovered_device_timestamps.get(address)
            if (
                seen is not None
                and seen >= since
                and path.ble_device.address.upper() == address.upper()
            ):
                return path.ble_device
        return None

    if device := cached_device():
        return device
    if timeout <= 0:
        return None

    received = hass.loop.create_future()

    @callback
    def advertisement(info: BluetoothServiceInfoBleak) -> None:
        if not received.done() and matches(info):
            received.set_result(info.device)

    unsubscribe = bluetooth.async_register_advertisement_callback(
        hass, advertisement, address
    )
    try:
        if device := cached_device():
            return device
        async with asyncio.timeout(timeout):
            return await received
    except TimeoutError:
        return None
    finally:
        unsubscribe()
