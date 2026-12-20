"""Firmware-derived protocol fixtures and HA mute/identification entities."""

import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    MockModule,
    mock_integration,
)

from custom_components.ultraloq_ble import _async_handle_get_device_information
from custom_components.ultraloq_ble.const import CONF_API_DEVICES, DOMAIN
from custom_components.ultraloq_ble.lock import UtecLock
from custom_components.ultraloq_ble.sensor import SENSORS, UltraloqSensor
from custom_components.ultraloq_ble.utecio import known_devices
from custom_components.ultraloq_ble.utecio.ble.device import (
    UtecBleDeviceError,
    UtecBleDeviceKey,
    UtecBleRequest,
    UtecBleResponse,
)
from custom_components.ultraloq_ble.utecio.ble.lock import UtecBleLock
from custom_components.ultraloq_ble.utecio.enums import (
    BLECommandCode,
    DeviceLockWorkMode,
)
from custom_components.ultraloq_ble.utecio.util import (
    parse_autolock_response,
    parse_model_response,
)
from homeassistant.const import Platform
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")


def make_lock(model="U-Bolt-PRO"):
    lock = UtecBleLock(
        "4026531840", "123456", "AA:BB:CC:DD:EE:01", "Front Door", device_model=model
    )
    lock.lock_status = 2
    return lock


def response(lock, command, payload=b"", status=0):
    request = UtecBleRequest(command, data=b"\x01")
    parsed = UtecBleResponse(request, lock)
    # Payload includes status; the final placeholder is CRC, never parser data.
    length = len(payload) + 3
    parsed.buffer = bytearray(
        b"\x7f"
        + length.to_bytes(2, "little")
        + bytes([command.value ^ 0x80, status])
        + payload
        + b"\0\0"
    )
    return parsed


@pytest.mark.parametrize("model", [*known_devices, "UL3-BT", "U-Bolt-PRO", "Unknown Model"])
async def test_work_mode_framing_and_status_only_ack(model):
    lock = make_lock(model)
    packets = []

    async def send(continue_on_error=False):
        packets.extend(lock._requests)
        return True

    lock.send_requests = AsyncMock(side_effect=send)
    selected_mode = DeviceLockWorkMode.PASSAGE if lock.capabilities.passage else DeviceLockWorkMode.NORMAL
    await lock.async_set_workmode(selected_mode)
    if not lock.protocol.reports_lock_state:
        assert [p.command for p in packets] == [
            BLECommandCode.GET_LOCK_STATUS,
            BLECommandCode.ADMIN_LOGIN,
            BLECommandCode.SET_LOCK_STATUS,
            BLECommandCode.GET_BATTERY,
            BLECommandCode.READ_TIME,
        ]
        assert [p.auth_required for p in packets] == [False, True, False, False, False]
        assert [len(p.package[4:-1]) for p in packets] == [0, 4, 1, 0, 0]
        assert packets[1].password_only
        assert packets[2].package[4:-1] == bytes([DeviceLockWorkMode.PASSAGE.value])
        assert lock.lock_status == 1
    else:
        assert packets[0].command is BLECommandCode.ADMIN_LOGIN
        assert len(packets[0].package[4:-1]) == 8
        write = packets[1]
        assert write.command is (
            BLECommandCode.SET_LOCK_STATUS
            if lock.capabilities.bt264
            else BLECommandCode.SET_WORK_MODE
        )
        assert len(write.package[4:-1]) == (1 if lock.capabilities.bt264 else 9)
        assert write.package[-2] == selected_mode.value
        if lock.capabilities.bt264:
            parsed = response(lock, BLECommandCode.SET_LOCK_STATUS)
            parsed.request = write
            await parsed._read_response()
            assert lock.lock_mode == selected_mode.value
    for command in (BLECommandCode.UNLOCK, BLECommandCode.BOLT_LOCK):
        request = UtecBleRequest(command)
        lock.add_request(request)
        assert len(request.package[4:-1]) == 8


@pytest.mark.parametrize(
    "payload,expected",
    [
        ("3c000001", (60, 0)),
        ("3c000100", (60, 1)),
        ("00000001", (0, 0)),
        ("3c00", (60, -1)),
    ],
)
def test_bt264_autolock_fields(payload, expected):
    assert parse_autolock_response(bytes.fromhex(payload), bt264=True) == expected
    # Preserve non-bt264 models' existing response layout.
    assert parse_autolock_response(bytes.fromhex("3c000001")) == (60, 1)


async def test_identification_and_autolock_responses():
    lock = make_lock()
    await response(
        lock, BLECommandCode.GET_MODEL, b"U-Bolt\0\0" + b"02.28.0020"
    )._read_response()
    assert (lock.reported_model, lock.firmware_version) == ("U-Bolt", "02.28.0020")
    assert lock.model == "U-Bolt-PRO"  # Keep the canonical capability identity.
    await response(
        lock, BLECommandCode.GET_AUTOLOCK, bytes.fromhex("3c000001")
    )._read_response()
    assert (lock.autolock_time, lock.autolock_mode) == (60, 0)
    lock._ha_available = False
    for description in SENSORS:
        if description.key in {"model", "firmware_version"}:
            assert UltraloqSensor(lock, description).available


async def test_lever_reads_model_and_firmware_over_ble():
    """Captured from a Lever: GET_MODEL answers with model and firmware."""
    lock = make_lock("Lever")
    assert lock.capabilities.needreadmodel
    lock.require_command(BLECommandCode.GET_MODEL)
    await response(
        lock,
        BLECommandCode.GET_MODEL,
        bytes.fromhex("4c4556455200000030322e31302e303036303c"),
    )._read_response()
    assert (lock.reported_model, lock.firmware_version) == ("LEVER", "02.10.0060")


@pytest.mark.parametrize("model", [*known_devices, "U-Bolt-PRO", "Unknown Model"])
async def test_autolock_response_layout_by_capability(model):
    lock = make_lock(model)
    await response(
        lock, BLECommandCode.GET_AUTOLOCK, bytes.fromhex("3c000001")
    )._read_response()
    expected = (60, 0) if lock.capabilities.bt264 else (60, 1)
    assert (lock.autolock_time, lock.autolock_mode) == expected


@pytest.mark.parametrize(
    "payload", [b"", b"U-Bolt\0\0", b"U-Bolt\0\0nonsense!!", b"\xff" * 18]
)
def test_invalid_identification(payload):
    with pytest.raises(ValueError):
        parse_model_response(payload)


async def test_mute_sequence_and_confirmation():
    lock = make_lock()
    packets = []

    async def send(continue_on_error=False):
        packets.extend(lock._requests)
        await response(lock, BLECommandCode.GET_MUTE, b"\x01")._read_response()
        return True

    lock.send_requests = AsyncMock(side_effect=send)
    await lock.async_set_mute(True)
    assert [p.command for p in packets] == [
        BLECommandCode.ADMIN_LOGIN,
        BLECommandCode.SET_MUTE,
        BLECommandCode.GET_MUTE,
    ]
    assert packets[1].package[4:-1] == b"\x01"
    assert lock.mute
    with pytest.raises(UtecBleDeviceError, match="confirm"):
        await lock.async_set_mute(False)


async def test_identification_failure_does_not_fail_status_poll():
    lock = make_lock()
    lock.execute_requests = AsyncMock(
        side_effect=[True, UtecBleDeviceError("unsupported"), True]
    )
    assert await lock.async_update_status()
    assert await lock.async_update_status()
    assert lock.execute_requests.await_count == 3


@pytest.mark.parametrize("outcome", ["timeout", "rejected", "success", "partial"])
async def test_ul3_poll_keeps_unknown_lock_state(hass, outcome):
    lock = make_lock("UL3-BT")
    lock.lock_status = -1
    entity = UtecLock(hass, lock, scan_interval=60, poll_offset=0)
    assert entity.is_locked is None
    assert entity.assumed_state
    assert not entity.available
    requests = []

    async def reply(request, client):
        requests.append(request)
        if outcome == "timeout" or (
            outcome == "partial" and request.command == BLECommandCode.GET_LOCK_STATUS
        ):
            raise TimeoutError("No notification")
        request.response = SimpleNamespace(success=outcome != "rejected")
        if request.response.success:
            lock.last_successful_communication = datetime.datetime.now(datetime.UTC)

    client = MagicMock()
    client.start_notify = AsyncMock()
    client.stop_notify = AsyncMock()
    client.disconnect = AsyncMock()
    with (
        patch.object(lock, "_get_bledevice", AsyncMock(return_value=MagicMock())),
        patch(
            "custom_components.ultraloq_ble.utecio.ble.device.establish_connection",
            AsyncMock(return_value=client),
        ),
        patch.object(UtecBleDeviceKey, "get_shared_key", AsyncMock(return_value=b"0" * 16)),
        patch.object(UtecBleRequest, "_get_response", autospec=True, side_effect=reply),
    ):
        if outcome in {"success", "partial"}:
            assert await lock.async_update_status()
            assert entity.available
        else:
            with pytest.raises(UtecBleDeviceError, match="No commands succeeded"):
                await lock.async_update_status()
            assert not entity.available

    assert lock.lock_status == -1
    assert entity.is_locked is None
    assert [r.command for r in requests] == [
        BLECommandCode.GET_LOCK_STATUS, BLECommandCode.ADMIN_LOGIN,
        BLECommandCode.GET_BATTERY, BLECommandCode.READ_TIME,
    ]


async def test_ul3_diagnostics_use_session_and_preserve_payloads():
    lock = make_lock("UL3-BT")
    packets = []

    async def send(continue_on_error=False):
        assert continue_on_error
        packets.extend(lock._requests)
        for request in packets:
            parsed = response(lock, request.command)
            parsed.request = request
            if request.command == BLECommandCode.GET_BATTERY:
                parsed.buffer = bytearray.fromhex("7f0300c3030300000000000000000000")
            elif request.command == BLECommandCode.READ_TIME:
                parsed.buffer = bytearray.fromhex("7f0600c16408fd6a5f00000000000000")
            await parsed._read_response()
            request.response = parsed
        return True

    lock.send_requests = AsyncMock(side_effect=send)
    result = await lock.async_get_device_information()
    assert [p.command for p in packets] == [
        BLECommandCode.GET_LOCK_STATUS, BLECommandCode.ADMIN_LOGIN,
        BLECommandCode.GET_BATTERY, BLECommandCode.READ_TIME,
    ]
    assert [p.auth_required for p in packets] == [False, True, False, False]
    assert packets[1].password_only
    assert len(packets[1].package[4:-1]) == 4
    assert result["errors"] == {}
    assert result["responses"]["get_battery"] == "03"
    assert result["responses"]["read_time"] == "6408fd6a"
    assert lock.battery == 3
    assert lock.calendar is not None


async def test_lever_time_only_autolock_has_no_mode_sensor(hass):
    """A Lever answers GET_AUTOLOCK with the delay only, so no mode sensor."""
    lock = make_lock("Lever")
    await response(
        lock, BLECommandCode.GET_AUTOLOCK, bytes.fromhex("0500")
    )._read_response()
    assert (lock.autolock_time, lock.autolock_mode) == (5, -1)
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"email": "fixture", "password": "fixture", CONF_API_DEVICES: []},
    )
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    stale = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        f"ul_{lock.mac_uuid}_autolock_mode",
        config_entry=entry,
        suggested_object_id="front_door_autolock_mode",
    )
    mock_integration(
        hass, MockModule("bluetooth", async_setup=AsyncMock(return_value=True))
    )
    with (
        patch("custom_components.ultraloq_ble.PLATFORMS", [Platform.SENSOR]),
        patch("custom_components.ultraloq_ble._build_ble_devices", return_value=[lock]),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert registry.async_get(stale.entity_id) is None
        assert hass.states.get("sensor.front_door_autolock_mode") is None
        assert hass.states.get("sensor.front_door_autolock_time").state == "5"


async def test_ha_entities_and_mute_failure(hass):
    lock = make_lock()
    lock.reported_model = "U-Bolt"
    lock.firmware_version = "02.28.0020"
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"email": "fixture", "password": "fixture", CONF_API_DEVICES: []},
    )
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    retired = registry.async_get_or_create(
        "binary_sensor",
        DOMAIN,
        f"ul_{lock.mac_uuid}_autolock",
        config_entry=entry,
        suggested_object_id="front_door_autolock",
    )
    mock_integration(
        hass, MockModule("bluetooth", async_setup=AsyncMock(return_value=True))
    )
    with (
        patch(
            "custom_components.ultraloq_ble.PLATFORMS",
            [Platform.SENSOR, Platform.SWITCH, Platform.BINARY_SENSOR],
        ),
        patch("custom_components.ultraloq_ble._build_ble_devices", return_value=[lock]),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert registry.async_get(retired.entity_id) is None
        assert hass.states.get(retired.entity_id) is None
        assert hass.states.get("sensor.front_door_autolock_time") is not None
        assert hass.states.get("sensor.front_door_autolock_mode") is not None
        assert hass.states.get("sensor.front_door_model").state == "U-Bolt"
        assert (
            hass.states.get("sensor.front_door_firmware_version").state == "02.28.0020"
        )
        assert (
            hass.states.get("switch.front_door_mute").attributes["icon"]
            == "mdi:volume-mute"
        )

        async def set_mute(value):
            lock.mute = value

        lock.async_set_mute = AsyncMock(side_effect=set_mute)
        for service, expected in [("turn_on", "on"), ("turn_off", "off")]:
            await hass.services.async_call(
                "switch",
                service,
                {"entity_id": "switch.front_door_mute"},
                blocking=True,
            )
            assert hass.states.get("switch.front_door_mute").state == expected
        lock.async_set_mute.side_effect = UtecBleDeviceError("rejected")
        with pytest.raises(HomeAssistantError, match="Failed to set mute"):
            await hass.services.async_call(
                "switch",
                "turn_on",
                {"entity_id": "switch.front_door_mute"},
                blocking=True,
            )
        assert hass.states.get("switch.front_door_mute").state == "off"
        assert await hass.config_entries.async_unload(entry.entry_id)
        assert lock._ha_state_callbacks == []


@pytest.mark.parametrize("failure", [UtecBleDeviceError("temporary failure"), TimeoutError(), False])
async def test_identification_failure_retries_after_cooldown(failure):
    lock = make_lock()
    identification_reads = 0

    async def send(continue_on_error=False):
        nonlocal identification_reads
        if lock._requests[0].command == BLECommandCode.GET_MODEL:
            identification_reads += 1
            if identification_reads == 1:
                if isinstance(failure, Exception):
                    raise failure
                return failure
            parsed = response(lock, BLECommandCode.GET_MODEL, b"U-Bolt\0\0" + b"02.34.0020")
            await parsed._read_response()
        return True

    lock.send_requests = AsyncMock(side_effect=send)
    with patch("custom_components.ultraloq_ble.utecio.ble.lock.monotonic", return_value=100) as clock:
        assert await lock.async_update_status()
        assert not lock._model_info_queried
        assert identification_reads == 1
        clock.return_value = 399
        assert await lock.async_update_status()
        assert identification_reads == 1
        clock.return_value = 400
        assert await lock.async_update_status()
        assert identification_reads == 2
        assert lock._model_info_queried
        assert lock.firmware_version == "02.34.0020"
        clock.return_value = 1000
        assert await lock.async_update_status()
        assert identification_reads == 2


async def test_diagnostic_action_notifies_entities_after_read(hass):
    lock = make_lock()
    observed = []
    lock._ha_state_callbacks = [
        lambda: observed.append((lock.lock_status, lock.last_successful_communication))
    ]
    read_time = datetime.datetime(2026, 12, 11, tzinfo=datetime.UTC)

    async def read():
        lock.lock_status = 1
        lock.last_successful_communication = read_time
        return {"responses": {"lock_status": "01"}, "errors": {}}

    lock.async_get_device_information = AsyncMock(side_effect=read)
    with patch("custom_components.ultraloq_ble._find_lock", return_value=lock):
        result = await _async_handle_get_device_information(
            hass, SimpleNamespace(data={"device_id": "review-lock"})
        )
    assert result["state"]["lock_status"] == "unlocked"
    assert observed == [(1, read_time)]
