"""Passive state updates and event refreshes through the HA Bluetooth callback."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.ultraloq_ble.lock import UtecLock
from custom_components.ultraloq_ble.utecio import known_devices
from custom_components.ultraloq_ble.utecio.ble.lock import UtecBleLock
from custom_components.ultraloq_ble.utecio.protocol import protocol_for_model

LOCKED = bytes.fromhex("7f0800e102030000002fc0")
UNLOCKED = bytes.fromhex("7f0800e101030000002f99")
LOCK_EVENT = bytes.fromhex("7f0c00e05205116b26070000000031")
UNLOCK_EVENT = bytes.fromhex("7f0c00e06606116b27070000000034")


def entity_for(hass, model="U-Bolt-PRO"):
    lock = UtecBleLock(
        "4026531840", "123456", "AA:BB:CC:DD:EE:01", "Fixture", device_model=model
    )
    entity = UtecLock(hass, lock, 60, 0)
    entity.async_write_ha_state = MagicMock()
    entity._schedule_request_update = MagicMock()
    entity.schedule_update_lock_state = MagicMock()
    return entity


def receive(entity, data, *, address=None, company=0x000D):
    info = SimpleNamespace(
        address=address or entity.lock.mac_uuid, manufacturer_data={company: data}
    )
    entity._available_callback(info, None)


@pytest.mark.parametrize("model", list(known_devices) + ["UL3-BT", "U-Bolt-PRO"])
async def test_state_updates_only_for_bt264_models(hass, model):
    entity = entity_for(hass, model)
    listener = MagicMock()
    entity.lock._ha_state_callbacks.append(listener)
    entity._attr_is_locking = True
    cancel = entity._transition_timeout_cancel = MagicMock()
    receive(entity, UNLOCKED)
    if protocol_for_model(model).bt264_layout:
        assert entity.lock.lock_status == 1
        assert entity.is_locked is False
        assert entity.available
        assert not entity.is_locking
        cancel.assert_called_once()
        receive(entity, LOCKED)
        assert entity.lock.lock_status == 2
        assert entity.is_locked is True
        assert listener.call_count == 2
    else:
        assert entity.lock.lock_status == -1
    if protocol_for_model(model).bt264_layout:
        assert entity.lock.last_successful_communication is not None
        assert entity.lock.last_successful_communication.tzinfo is UTC
    else:
        assert entity.lock.last_successful_communication is None
    entity._schedule_request_update.assert_not_called()


async def test_invalid_or_other_device_advertisements_do_not_change_state(hass):
    entity = entity_for(hass)
    for data, kwargs in (
        (UNLOCKED, {"address": "AA:BB:CC:DD:EE:02"}),
        (UNLOCKED, {"company": 0xFFFF}),
        (UNLOCKED[:-1] + b"\0", {}),
        (b"", {}),
    ):
        receive(entity, data, **kwargs)
        assert entity.lock.lock_status == -1
        assert entity.lock.last_successful_communication is None
    entity._schedule_request_update.assert_not_called()


async def test_retained_event_requests_confirmation_once_without_reverting_state(hass):
    entity = entity_for(hass)
    receive(entity, LOCKED)
    for _ in range(3):
        receive(entity, UNLOCK_EVENT)
    assert entity.is_locked is True
    assert entity.lock.lock_status == 2
    entity._schedule_request_update.assert_called_once_with(None)
    receive(entity, LOCK_EVENT)
    assert entity._schedule_request_update.call_count == 2
    receive(entity, UNLOCKED)
    assert entity.is_locked is False
    receive(entity, LOCK_EVENT)
    assert entity.is_locked is False
    assert entity._schedule_request_update.call_count == 2


@pytest.mark.parametrize("model", ["U-Bolt-PRO", "UL3-BT"])
@pytest.mark.parametrize("wake_address", [None, "AA:BB:CC:DD:EE:02"])
async def test_callback_addresses_and_nonconnectable_scanners(hass, model, wake_address):
    entity = entity_for(hass, model)
    entity.lock.wurx_uuid = wake_address
    entity.async_on_remove = MagicMock()
    with (
        patch("custom_components.ultraloq_ble.lock.bluetooth.async_register_callback") as register,
        patch("custom_components.ultraloq_ble.lock.bluetooth.async_track_unavailable") as track,
        patch("custom_components.ultraloq_ble.lock.bluetooth.async_address_present", return_value=True),
        patch("custom_components.ultraloq_ble.lock.UltraloqEntity.async_added_to_hass", new_callable=AsyncMock),
    ):
        await entity.async_added_to_hass()
    matchers = [call.args[2] for call in register.call_args_list]
    assert {m["address"] for m in matchers} == {
        entity.lock.mac_uuid, wake_address or entity.lock.mac_uuid
    }
    assert all(m["connectable"] is (model == "UL3-BT") for m in matchers)
    assert track.call_args.kwargs["connectable"] is (model == "UL3-BT")
    assert entity.async_on_remove.call_count == len(matchers) + 1


@pytest.mark.parametrize("data", [LOCKED, UNLOCKED, LOCK_EVENT, UNLOCK_EVENT])
async def test_valid_advertisements_refresh_communication_even_when_repeated(hass, data):
    entity = entity_for(hass)
    listener = MagicMock()
    entity.lock._ha_state_callbacks.append(listener)
    for _ in range(2):
        previous = datetime.now(UTC) - timedelta(minutes=5)
        entity.lock.last_successful_communication = previous
        receive(entity, data)
        assert previous < entity.lock.last_successful_communication <= datetime.now(UTC)
        assert entity.lock.last_successful_communication.tzinfo is UTC
    assert listener.call_count == 2
