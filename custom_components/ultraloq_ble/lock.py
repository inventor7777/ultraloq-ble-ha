"""Lock platform for Ultraloq integration."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any

from bleak.backends.device import BLEDevice
from bluetooth_data_tools import monotonic_time_coarse

from homeassistant.components import bluetooth
from homeassistant.components.lock import LockEntity, LockEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_SCAN_INTERVAL
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_call_later

from .bluetooth import async_advertised_device
from .const import (
    CONF_STAGGER_DELAY,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_STAGGER_DELAY,
    DOMAIN,
    LOGGER,
    UTEC_LOCKDATA,
)
from .entity import UltraloqEntity
from .utecio.advertisement import MANUFACTURER_ID, parse_advertisement
from .utecio.ble.device import UtecBleDeviceError, UtecBleNotFoundError
from .utecio.ble.lock import UtecBleLock
from .utecio.enums import DeviceLockStatus, DeviceLockWorkMode


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set Up Ultraloq Lock Entities."""

    data: list[UtecBleLock] = hass.data[DOMAIN][entry.entry_id][UTEC_LOCKDATA]
    scan_interval = entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
    stagger_delay = entry.options.get(CONF_STAGGER_DELAY, DEFAULT_STAGGER_DELAY)
    entities = []

    for index, lock in enumerate(data):
        add = UtecLock(
            hass, lock, scan_interval=scan_interval, poll_offset=index * stagger_delay
        )
        entities.append(add)
    async_add_entities(new_entities=entities)


class UtecLock(UltraloqEntity, LockEntity):
    """Representation of Ultraloq Device."""

    _transition_timeout_seconds = 60

    def __init__(
        self,
        hass: HomeAssistant,
        lock: UtecBleLock,
        scan_interval: int,
        poll_offset: int,
    ) -> None:
        """Initialize the Lock."""
        super().__init__(lock)
        self._attr_assumed_state = not lock.protocol.reports_lock_state
        self._attr_is_locked = None if self._attr_assumed_state else True
        self._attr_is_jammed = False
        self.lock.async_bledevice_callback = self.async_bledevice_callback
        self.lock.async_advertisement_callback = partial(
            async_advertised_device, hass
        )
        self.lock._ha_available = True
        self.scaninterval = scan_interval
        self.poll_offset = poll_offset
        self._attr_is_locking = False
        self._attr_is_unlocking = False
        self._transition_timeout_cancel = None
        self.update_track_cancel = None
        self._attributes = {}
        self._update_in_progress = False
        self._update_requested = False
        self._ul3_unlock_feedback_token = 0
        self._last_advertisement_event: bytes | None = None
        self._attr_supported_features = LockEntityFeature(0)
        self._sync_state_from_lock()

    def _candidate_addresses(self) -> list[str]:
        """Return candidate BLE addresses to try for this lock."""

        candidates: list[str] = []
        for address in (self.lock.mac_uuid, self.lock.wurx_uuid):
            if address and address not in candidates:
                candidates.append(address)
        return candidates

    @property
    def extra_state_attributes(self):
        """Return BLE diagnostic attributes."""
        return self._attributes

    @property
    def unique_id(self) -> str:
        """Sets unique ID for this entity."""

        return "ul_" + dr.format_mac(self.lock.mac_uuid)

    def _sync_state_from_lock(self) -> None:
        """Update the entity state from the latest lock data."""

        if self.lock.lock_status == DeviceLockStatus.UNLOCKED.value:
            self._attr_is_jammed = False
            self._attr_is_locked = False
            self._clear_transition_state()
        elif self.lock.lock_status == DeviceLockStatus.LOCKED.value:
            self._attr_is_jammed = False
            self._attr_is_locked = True
            self._clear_transition_state()
        elif self.lock.lock_status == DeviceLockStatus.JAMMED.value:
            self._attr_is_jammed = True
            self._clear_transition_state()

    @callback
    def _clear_transition_state(self) -> None:
        """Clear transitional lock state flags."""

        self._attr_is_locking = False
        self._attr_is_unlocking = False
        if self._transition_timeout_cancel:
            self._transition_timeout_cancel()
            self._transition_timeout_cancel = None

    @callback
    def _schedule_transition_timeout(self) -> None:
        """Clear transitional state if no final lock state arrives in time."""

        if self._transition_timeout_cancel:
            self._transition_timeout_cancel()
        self._transition_timeout_cancel = async_call_later(
            self.hass,
            timedelta(seconds=self._transition_timeout_seconds),
            self._handle_transition_timeout,
        )

    @callback
    def _handle_transition_timeout(self, _now) -> None:
        """Clear stale transitional state after a timeout."""

        self._transition_timeout_cancel = None
        if self._attr_is_locking or self._attr_is_unlocking:
            LOGGER.warning(
                "Clearing stale transition state for %s after %s seconds",
                self.lock.name,
                self._transition_timeout_seconds,
            )
            self._clear_transition_state()
            self.async_write_ha_state()

    async def async_added_to_hass(self):
        """Run when entity about to be added to hass."""
        address = self.lock.wurx_uuid if self.lock.wurx_uuid else self.lock.mac_uuid
        # State advertisements also arrive through scanners that cannot connect.
        connectable = not self.lock.protocol.bt264_layout
        self.async_on_remove(
            bluetooth.async_track_unavailable(
                self.hass, self._unavailable_callback, address, connectable=connectable
            )
        )
        self.async_on_remove(
            bluetooth.async_register_callback(
                self.hass,
                self._available_callback,
                {"address": address, "connectable": connectable},
                bluetooth.BluetoothScanningMode.ACTIVE,
            )
        )
        if address != self.lock.mac_uuid:
            self.async_on_remove(
                bluetooth.async_track_unavailable(
                    self.hass, self._unavailable_callback, self.lock.mac_uuid,
                    connectable=connectable,
                )
            )
            self.async_on_remove(
                bluetooth.async_register_callback(
                    self.hass,
                    self._available_callback,
                    {"address": self.lock.mac_uuid, "connectable": connectable},
                    bluetooth.BluetoothScanningMode.ACTIVE,
                )
            )
        self.lock._ha_available = any(
            bluetooth.async_address_present(self.hass, candidate, connectable=connectable)
            for candidate in self._candidate_addresses()
        )
        self.schedule_update_lock_state(
            self.scaninterval
            if self.lock.last_successful_communication is not None
            else 2 + self.poll_offset
        )
        return await super().async_added_to_hass()

    async def async_will_remove_from_hass(self):
        """Run when entity will be removed from hass."""
        self._clear_transition_state()
        if self.update_track_cancel:
            self.update_track_cancel()
        return await super().async_will_remove_from_hass()

    async def async_bledevice_callback(self, device: str) -> BLEDevice | Any:
        """Return BLEDevice from HA bleak instance if available."""
        candidates = [device]
        for candidate in self._candidate_addresses():
            if candidate not in candidates:
                candidates.append(candidate)

        for candidate in candidates:
            if ble_device := bluetooth.async_ble_device_from_address(
                self.hass, candidate, connectable=True
            ):
                return ble_device

            if service_info := bluetooth.async_last_service_info(
                self.hass, candidate, connectable=True
            ):
                return service_info.device

            if ble_device := bluetooth.async_ble_device_from_address(
                self.hass, candidate, connectable=False
            ):
                self._attributes["ble_connectable"] = False
                self._attributes["ble_seen_address"] = candidate
                LOGGER.warning(
                    "Found only non-connectable BLE advertisement for %s at %s",
                    self.lock.name,
                    candidate,
                )
                continue

            if service_info := bluetooth.async_last_service_info(
                self.hass, candidate, connectable=False
            ):
                LOGGER.warning(
                    "Found only non-connectable BLE service info for %s at %s",
                    self.lock.name,
                    candidate,
                )
                self._attributes["ble_connectable"] = False
                self._attributes["ble_seen_address"] = candidate
                self._attributes["ble_source"] = service_info.source
                continue

        normalized_requested = device.replace(":", "").lower()
        for service_info in bluetooth.async_discovered_service_info(
            self.hass, connectable=False
        ):
            if service_info.name == self.lock.name:
                self._attributes["ble_connectable"] = service_info.connectable
                self._attributes["ble_seen_address"] = service_info.address
                self._attributes["ble_source"] = service_info.source
                if service_info.connectable:
                    LOGGER.warning(
                        "Resolved Ultraloq %s by name using discovered address %s instead of %s",
                        self.lock.name,
                        service_info.address,
                        device,
                    )
                    return service_info.device
                continue

            normalized_seen = service_info.address.replace(":", "").lower()
            if normalized_seen == normalized_requested:
                self._attributes["ble_connectable"] = service_info.connectable
                self._attributes["ble_seen_address"] = service_info.address
                self._attributes["ble_source"] = service_info.source
                if service_info.connectable:
                    return service_info.device
                continue

        LOGGER.warning(
            "Home Assistant cannot currently resolve BLE device for %s. Tried addresses: %s",
            self.lock.name,
            ", ".join(candidates),
        )
        return None

    @callback
    def _unavailable_callback(self, info: bluetooth.BluetoothServiceInfoBleak) -> None:
        if any(
            bluetooth.async_address_present(
                self.hass, address, connectable=not self.lock.protocol.bt264_layout
            )
            for address in self._candidate_addresses()
        ):
            return
        if self.update_track_cancel:
            self.update_track_cancel()
            self.update_track_cancel = None
        LOGGER.debug("%s unavailable.", self.lock.name)
        self.lock._ha_available = False
        self._notify_lock_state_listeners()
        self.async_write_ha_state()
        self.schedule_update_lock_state(self.scaninterval)

    @callback
    def _available_callback(
        self,
        info: bluetooth.BluetoothServiceInfoBleak,
        change: bluetooth.BluetoothChange,
    ) -> None:
        was_available = self.lock._ha_available
        self.lock._ha_available = True
        if (
            info.address.upper() == self.lock.mac_uuid.upper()
            and self.lock.protocol.bt264_layout
        ):
            data = info.manufacturer_data.get(MANUFACTURER_ID, b"")
            if decoded := parse_advertisement(data):
                observed = datetime.now(UTC) - timedelta(
                    seconds=max(0, monotonic_time_coarse() - info.time)
                )
                previous = self.lock.last_successful_communication
                if previous is not None and observed < previous:
                    return
                self.lock.last_successful_communication = observed
                state, is_event = decoded
                if is_event:
                    if data != self._last_advertisement_event:
                        self._last_advertisement_event = bytes(data)
                        # Events may be retained; confirm instead of applying old state.
                        self._schedule_request_update(None)
                else:
                    self.lock.lock_status = state
                    self._sync_state_from_lock()
        self._notify_lock_state_listeners()
        self.async_write_ha_state()
        if not was_available:
            self.schedule_update_lock_state(2 + self.poll_offset)

    @callback
    def _handle_lock_state_update(self) -> None:
        """Handle shared lock state update callback."""
        self._sync_state_from_lock()
        self.async_write_ha_state()

    @callback
    def _notify_lock_state_listeners(self) -> None:
        """Notify all entities bound to this lock to refresh state."""

        for callback_func in list(self.lock._ha_state_callbacks):
            callback_func()

    def schedule_update_lock_state(self, offset: int):
        """Schedule an update from the lock."""
        if self.update_track_cancel:
            self.update_track_cancel()
            self.update_track_cancel = None
        self.update_track_cancel = async_call_later(
            self.hass, timedelta(seconds=offset), self._schedule_request_update
        )

    @callback
    def _schedule_request_update(self, _now) -> None:
        """Schedule a refresh task safely from any callback context."""
        if self._update_requested or self._update_in_progress:
            return
        self._update_requested = True
        self.hass.add_job(self.request_update)

    @callback
    def request_update(self):
        """Request an update of the lock state."""
        if self.update_track_cancel:
            self.update_track_cancel()
            self.update_track_cancel = None

        if not self.enabled or not self.hass:
            self._update_requested = False
            return

        if not self._update_staged and not self._update_in_progress:
            self.schedule_update_ha_state(force_refresh=True)

    async def async_update(self, **kwargs):
        """Update the lock."""
        LOGGER.debug(
            "Updating %s with scan interval: %s", self.lock.name, self.scaninterval
        )
        self._update_requested = False
        self._update_in_progress = True
        try:
            if not await self.lock.async_update_status(skip_if_busy=True):
                LOGGER.debug(
                    "Skipping state sync for %s because refresh was already in progress",
                    self.lock.name,
                )
                return
            self._sync_state_from_lock()
            LOGGER.info("(%s) Updated.", self.lock.name)
        except (UtecBleDeviceError, UtecBleNotFoundError) as e:
            LOGGER.error(e)
        finally:
            self._update_in_progress = False
            self._notify_lock_state_listeners()
            self.schedule_update_lock_state(self.scaninterval)

    async def async_lock(self, **kwargs):
        """Lock the lock."""
        self._ul3_unlock_feedback_token += 1
        try:
            self._attr_is_locking = True
            self._attr_is_unlocking = False
            self._schedule_transition_timeout()
            self.async_write_ha_state()
            await self.lock.async_lock()
            self._sync_state_from_lock()
            self._notify_lock_state_listeners()
            self.async_write_ha_state()
        except (UtecBleDeviceError, UtecBleNotFoundError) as e:
            self._clear_transition_state()
            self.async_write_ha_state()
            raise HomeAssistantError(f"Failed to lock {self.lock.name}: {e}") from e

    async def async_unlock(self, **kwargs):
        """Unlock the lock."""
        self._ul3_unlock_feedback_token += 1
        feedback_token = self._ul3_unlock_feedback_token
        try:
            self._attr_is_unlocking = True
            self._attr_is_locking = False
            self._schedule_transition_timeout()
            self.async_write_ha_state()
            await self.lock.async_unlock()
            if (
                self.lock.protocol.momentary_unlock
                and feedback_token != self._ul3_unlock_feedback_token
            ):
                return
            # UL3 unlock is momentary (Passage is for sustained unlock). Keep the
            # entity unlocked long enough that the UI action is obvious.
            if (
                self.lock.protocol.momentary_unlock
                and self.lock.lock_mode != DeviceLockWorkMode.PASSAGE.value
            ):
                self._attr_is_locked = False
                self._attr_is_unlocking = False
                self.async_write_ha_state()
                await asyncio.sleep(8)
                if feedback_token != self._ul3_unlock_feedback_token:
                    return
                # Passage may have been selected while feedback was displayed.
                if self.lock.lock_mode != DeviceLockWorkMode.PASSAGE.value:
                    self.lock.lock_status = DeviceLockStatus.LOCKED.value
            self._sync_state_from_lock()
            self._notify_lock_state_listeners()
            self.async_write_ha_state()
        except (UtecBleDeviceError, UtecBleNotFoundError) as e:
            self._clear_transition_state()
            self.async_write_ha_state()
            raise HomeAssistantError(f"Failed to unlock {self.lock.name}: {e}") from e

    async def async_open(self, **kwargs: Any) -> None:
        """Open the door latch."""
        return await self.async_unlock(**kwargs)
