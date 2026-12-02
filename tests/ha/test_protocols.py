"""Protocol selection and unsupported-command checks across model families."""

import datetime
from copy import copy
from dataclasses import asdict, replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ultraloq_ble import button
from custom_components.ultraloq_ble.const import DOMAIN, UTEC_LOCKDATA
from custom_components.ultraloq_ble.utecio import MODEL_ALIASES, canonical_model, known_devices
from custom_components.ultraloq_ble.utecio.ble.device import (
    UtecBleDeviceKey, UtecBleRequest, UtecBleUnsupportedCommandError,
)
from custom_components.ultraloq_ble.utecio.ble.lock import UtecBleLock
from custom_components.ultraloq_ble.utecio.enums import BLECommandCode as Command
from custom_components.ultraloq_ble.utecio.enums import DeviceLockWorkMode
from custom_components.ultraloq_ble.utecio.protocol import (
    BT264, LEGACY, MODEL_PROTOCOLS, UL3,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er


def make_lock(model):
    return UtecBleLock(
        "4026531840", "123456", "AA:BB:CC:DD:EE:01", "Fixture", device_model=model
    )


@pytest.mark.parametrize("model", [*known_devices, *MODEL_ALIASES])
def test_every_known_model_has_explicit_protocol(model):
    lock = make_lock(model)
    assert canonical_model(model) in MODEL_PROTOCOLS
    assert lock.protocol is MODEL_PROTOCOLS[canonical_model(model)]
    assert "admin_login" not in asdict(lock.capabilities)


@pytest.mark.parametrize("model,expected", [
    ("UL1-BT", LEGACY), ("UL300", LEGACY), ("U-Bolt-PRO", BT264),
    ("UL3-2ND", BT264), ("UL3-BT", UL3), ("Unknown Model", BT264),
])
async def test_feature_flags_cannot_change_wire_protocol(model, expected):
    lock = make_lock(model)
    lock.capabilities = copy(lock.capabilities)
    lock.capabilities.bt264 = not lock.capabilities.bt264
    assert lock.protocol is expected
    packets = []

    async def send(continue_on_error=False):
        packets.extend(lock._requests)
        return True

    lock.send_requests = AsyncMock(side_effect=send)
    await lock.async_set_workmode(DeviceLockWorkMode.NORMAL)
    write = next(p for p in packets if p.command == expected.workmode_command)
    assert write.auth_required == expected.workmode_auth
    assert len(write.package[4:-1]) == (9 if expected is LEGACY else 1)


@pytest.mark.parametrize("command", [
    Command.LOCK_STATUS, Command.SET_WORK_MODE, Command.REBOOT, Command.WRITE_TIME,
    Command.GET_MUTE, Command.SET_MUTE, Command.GET_AUTOLOCK, Command.SET_AUTOLOCK,
    Command.GET_MODEL, Command.GET_SN, Command.DOORSENSOR,
])
async def test_unsupported_ul3_commands_fail_before_connecting(command):
    lock = make_lock("UL3-BT")
    lock._get_bledevice = AsyncMock()

    def queue():
        # A failed queue build must not leak its earlier requests into the next action.
        lock.add_request(UtecBleRequest(Command.ADMIN_LOGIN))
        lock.add_request(UtecBleRequest(command, auth_required=False))

    with pytest.raises(UtecBleUnsupportedCommandError, match=command.name):
        await lock.execute_requests(queue)
    lock._get_bledevice.assert_not_called()
    assert not lock.is_busy
    assert not lock._requests


@pytest.mark.parametrize("model", ["UL3-BT", "Unknown Model"])
@pytest.mark.parametrize("operation", ["restart", "clock"])
async def test_unverified_writes_rejected_before_command_execution(model, operation):
    lock = make_lock(model)
    lock.execute_requests = AsyncMock()
    with pytest.raises(UtecBleUnsupportedCommandError):
        if operation == "restart":
            await lock.async_reboot()
        else:
            await lock.async_set_device_time(datetime.datetime(2026, 8, 18))
    lock.execute_requests.assert_not_called()


@pytest.mark.parametrize("command,feature", [
    (Command.GET_MUTE, "mutemode"), (Command.SET_AUTOLOCK, "autolock"),
    (Command.GET_SN, "havesn"), (Command.GET_MODEL, "needreadmodel"),
    (Command.REBOOT, "restart"), (Command.WRITE_TIME, "set_time"),
])
def test_model_feature_checks_apply_within_protocol(command, feature):
    lock = make_lock("U-Bolt-PRO")
    lock.capabilities = replace(lock.capabilities, **{feature: False})
    assert not lock.supports_command(command)
    with pytest.raises(UtecBleUnsupportedCommandError):
        lock.add_request(UtecBleRequest(command, auth_required=False))


async def test_unsupported_workmode_rejected_before_execution():
    lock = make_lock("U-Bolt-PRO")
    lock.execute_requests = AsyncMock()
    for mode in (DeviceLockWorkMode.PASSAGE, DeviceLockWorkMode.NOTSET):
        with pytest.raises(ValueError):
            await lock.async_set_workmode(mode)
    lock.execute_requests.assert_not_called()


async def test_restart_entity_matches_command_support(hass):
    locks = [make_lock(model) for model in ("U-Bolt-PRO", "UL3-BT", "Unknown Model")]
    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    previous_restarts = []
    for index, lock in enumerate(locks):
        lock.mac_uuid = f"AA:BB:CC:DD:EE:0{index}"
        previous_restarts.append(registry.async_get_or_create(
            "button", DOMAIN, f"ul_{lock.mac_uuid}_restart", config_entry=entry
        ))
    hass.data[DOMAIN] = {entry.entry_id: {UTEC_LOCKDATA: locks}}
    add = MagicMock()
    await button.async_setup_entry(hass, entry, add)
    entities = add.call_args.args[0]
    assert len([e for e in entities if isinstance(e, button.UltraloqRescanButton)]) == 3
    restarts = [e for e in entities if isinstance(e, button.UltraloqRestartButton)]
    assert len(restarts) == 1
    assert restarts[0].lock is locks[0]
    assert registry.async_get(previous_restarts[0].entity_id) is not None
    assert all(registry.async_get(e.entity_id) is None for e in previous_restarts[1:])
    unsupported = button.UltraloqRestartButton(locks[1])
    assert not unsupported.available
    with pytest.raises(HomeAssistantError, match="does not support REBOOT"):
        await unsupported.async_press()


def test_static_key_order_is_a_protocol_property():
    secret = bytes.fromhex("0102030405060708")
    assert LEGACY.static_key(secret) == BT264.static_key(secret) == b"Anviz.ut" + secret
    assert UL3.static_key(secret) == secret + b"Anviz.ut"


@pytest.mark.parametrize("secret", [b"", b"short"])
def test_ul3_static_key_rejects_short_secret(secret):
    with pytest.raises(ValueError, match="eight-byte"):
        UL3.static_key(secret)


def test_ul3_feature_flags_cannot_enable_unsupported_wire_commands():
    lock = make_lock("UL3-BT")
    lock.capabilities = replace(lock.capabilities, restart=True, set_time=True)
    assert not lock.supports_command(Command.REBOOT)
    assert not lock.supports_command(Command.WRITE_TIME)


@pytest.mark.parametrize("model", ["UL1-BT", "U-Bolt-PRO", "UL3-BT"])
async def test_protocol_controls_notification_and_key_order(model):
    lock = make_lock(model)
    order = []
    client = MagicMock()
    client.exchange_mtu = AsyncMock()
    client.start_notify = AsyncMock(side_effect=lambda *args: order.append("notify"))
    client.stop_notify = AsyncMock()
    client.disconnect = AsyncMock()

    async def key(*args, **kwargs):
        order.append("key")
        return b"0" * 16

    async def reply(request, client):
        request.response = SimpleNamespace(success=True)

    with (
        patch.object(lock, "_get_bledevice", AsyncMock(return_value=MagicMock())),
        patch(
            "custom_components.ultraloq_ble.utecio.ble.device.establish_connection",
            AsyncMock(return_value=client),
        ),
        patch.object(UtecBleDeviceKey, "get_shared_key", side_effect=key),
        patch.object(UtecBleRequest, "_get_response", autospec=True, side_effect=reply),
    ):
        assert await lock.async_unlock(update=False)
    assert order == (["notify", "key"] if model == "UL3-BT" else ["key", "notify"])
    if model == "UL3-BT":
        client.exchange_mtu.assert_awaited_once_with(259)
    else:
        client.exchange_mtu.assert_not_called()
    client.stop_notify.assert_awaited_once()
    client.disconnect.assert_awaited_once()
