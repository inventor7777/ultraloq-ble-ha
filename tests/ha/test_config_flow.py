"""Native setup, discovery, and offline local-entry lifecycle."""

from datetime import UTC, datetime
from time import monotonic
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    MockModule,
    mock_integration,
)
import voluptuous as vol

from custom_components.ultraloq_ble import (
    _async_handle_refresh_locks,
    async_setup_entry,
)
from custom_components.ultraloq_ble.const import (
    CONF_API_DEVICES,
    CONF_CLOUD_ACCESS,
    CONF_LOCAL_DEVICE,
    DATA_LOCAL_SETUP_LOCKS,
    DOMAIN,
    UTEC_LOCKDATA,
)
from custom_components.ultraloq_ble.device_config import local_device_config
from custom_components.ultraloq_ble.utecio.api import InvalidCredentials
from custom_components.ultraloq_ble.utecio.ble.device import (
    UtecBleAuthenticationError,
    UtecBleDeviceError,
)
from custom_components.ultraloq_ble.utecio.ble.lock import UtecBleLock
from homeassistant import config_entries
from homeassistant.data_entry_flow import FlowResultType, InvalidData

ADDRESS = "AA:BB:CC:DD:EE:01"
OTHER = "AA:BB:CC:DD:EE:02"
FIELDS = {
    "name": "Front door",
    "address": ADDRESS,
    "model": "U-Bolt-Pro",
    "pin": "0012",
}


def info(address=ADDRESS, name="U-Bolt", **kwargs):
    return SimpleNamespace(
        address=address,
        name=name,
        connectable=True,
        service_uuids=[],
        manufacturer_data={},
        **kwargs,
    )


def record(address=ADDRESS):
    return {
        "uuid": address,
        "name": "Door",
        "model": "U-Bolt-PRO",
        "user": {"uid": 4026531840, "password": 0x4000000C},
        "params": {"extend_ble": "", "version": "02.34.0020"},
    }


@pytest.fixture(autouse=True)
def flow_environment(hass, enable_custom_integrations):
    mock_integration(
        hass, MockModule("bluetooth", async_setup=AsyncMock(return_value=True))
    )
    with (
        patch(
            "homeassistant.config_entries.ConfigEntries.async_setup",
            new_callable=AsyncMock,
            return_value=True,
        ),
        patch(
            "custom_components.ultraloq_ble.config_flow.bluetooth.async_discovered_service_info",
            return_value=[],
        ),
        patch(
            "custom_components.ultraloq_ble.config_flow.bluetooth.async_ble_device_from_address",
            return_value=None,
        ),
        patch(
            "custom_components.ultraloq_ble.config_flow.async_validate_api_devices",
            new_callable=AsyncMock,
            return_value=[record()],
        ) as cloud,
        patch.object(
            UtecBleLock, "async_validate_credentials", autospec=True
        ) as validate,
    ):
        yield cloud, validate


async def start(hass, source=config_entries.SOURCE_USER, data=None):
    return await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": source}, data=data
    )


async def choose(hass, result, choice):
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": choice}
    )


async def local_form(hass):
    result = await choose(hass, await start(hass), "local")
    assert result["step_id"] == "local"
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {"device": "manual"}
    )


async def test_native_menu_and_legacy_cloud_import(hass, flow_environment):
    cloud, validate = flow_environment
    result = await start(hass)
    assert result["type"] is FlowResultType.MENU
    assert result["menu_options"] == ["cloud", "local"]
    result = await choose(hass, result, "cloud")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"email": "owner@example.com", "password": "account-secret"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_API_DEVICES] == [record()]
    assert result["result"].unique_id == "owner@example.com"
    cloud.assert_awaited_once_with(hass, "owner@example.com", "account-secret")
    validate.assert_not_awaited()


async def test_local_manual_setup_preserves_leading_zeros_and_no_cloud(
    hass, flow_environment
):
    cloud, validate = flow_environment
    form = await local_form(hass)
    # Exercise the real frontend schema, including the collapsed advanced section.
    data = form["data_schema"]({**FIELDS, "address": "aa-bb-cc-dd-ee-01"})
    result = await hass.config_entries.flow.async_configure(form["flow_id"], data)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == ADDRESS
    stored = result["data"]
    assert "stagger_delay" not in result["options"]
    assert not stored[CONF_CLOUD_ACCESS]
    assert (
        "email" not in stored
        and "password" not in stored
        and CONF_API_DEVICES not in stored
    )
    assert stored[CONF_LOCAL_DEVICE] == {
        **FIELDS,
        "address": ADDRESS,
        "user_id": 4026531840,
        "wake_address": None,
    }
    validate.assert_awaited_once()
    lock = validate.call_args.args[0]
    assert lock.password == "0012" and lock.uid == "4026531840"
    cloud.assert_not_awaited()


@pytest.mark.parametrize("choice", ["cloud", "local"])
async def test_discovery_offers_both_paths_and_preserves_address(
    hass, flow_environment, choice
):
    result = await start(hass, config_entries.SOURCE_BLUETOOTH, info())
    assert result["type"] is FlowResultType.MENU
    assert result["menu_options"] == ["cloud", "local"]
    result = await choose(hass, result, choice)
    if choice == "local":
        assert result["step_id"] == "local_details"
        fields = result["data_schema"]({"pin": "0012"})
        assert fields["address"] == ADDRESS
        assert fields["name"] == "U-Bolt"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], fields
        )
    else:
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"email": "owner@example.com", "password": "secret"}
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_local_picker_uses_shared_scanner_and_excludes_configured_devices(hass):
    MockConfigEntry(
        domain=DOMAIN, data={CONF_API_DEVICES: [record(OTHER)]}
    ).add_to_hass(hass)
    with patch(
        "custom_components.ultraloq_ble.config_flow.bluetooth.async_discovered_service_info",
        return_value=[
            info(),
            info(OTHER),
            info(name="Headphones", address="AA:BB:CC:DD:EE:03"),
        ],
    ) as discovered:
        result = await choose(hass, await start(hass), "local")
        discovered.assert_called_once_with(hass, connectable=True)
        selector = next(iter(result["data_schema"].schema.values()))
        assert [option["value"] for option in selector.config["options"]] == [
            ADDRESS,
            "manual",
        ]
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"device": ADDRESS}
        )
        assert result["step_id"] == "local_details"
        assert result["data_schema"]({"pin": "0012"})["address"] == ADDRESS


@pytest.mark.parametrize(
    "source", [config_entries.SOURCE_BLUETOOTH, config_entries.SOURCE_USER]
)
@pytest.mark.parametrize("local", [False, True])
async def test_duplicates_across_cloud_local_and_unloaded_entries(
    hass, flow_environment, source, local
):
    data = (
        {CONF_LOCAL_DEVICE: local_device_config(FIELDS), CONF_CLOUD_ACCESS: False}
        if local
        else {CONF_API_DEVICES: [record(ADDRESS.lower())]}
    )
    MockConfigEntry(domain=DOMAIN, data=data).add_to_hass(hass)
    if source == config_entries.SOURCE_BLUETOOTH:
        result = await start(hass, source, info())
    else:
        form = await local_form(hass)
        result = await hass.config_entries.flow.async_configure(form["flow_id"], FIELDS)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    flow_environment[1].assert_not_awaited()


async def test_duplicate_discovery_in_progress_is_suppressed(hass):
    first = await start(hass, config_entries.SOURCE_BLUETOOTH, info())
    assert first["type"] is FlowResultType.MENU
    second = await start(hass, config_entries.SOURCE_BLUETOOTH, info())
    assert second["type"] is FlowResultType.ABORT
    assert second["reason"] == "already_in_progress"


async def test_discovery_rejects_unrelated_manufacturer_and_nonconnectable(hass):
    unrelated = info(name="Other device")
    unrelated.manufacturer_data = {13: b"\x7fgarbage"}
    result = await start(hass, config_entries.SOURCE_BLUETOOTH, unrelated)
    assert result["reason"] == "not_supported"
    device = info()
    device.connectable = False
    result = await start(hass, config_entries.SOURCE_BLUETOOTH, device)
    assert result["reason"] == "not_supported"


async def test_discovery_cloud_requires_selected_lock_on_account(
    hass, flow_environment
):
    flow_environment[0].return_value = [record(OTHER)]
    result = await choose(
        hass, await start(hass, config_entries.SOURCE_BLUETOOTH, info()), "cloud"
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"email": "owner@example.com", "password": "secret"}
    )
    assert result["errors"] == {"base": "device_not_in_account"}


async def test_cloud_import_skips_local_locks(hass, flow_environment):
    MockConfigEntry(
        domain=DOMAIN,
        data={CONF_LOCAL_DEVICE: local_device_config(FIELDS), CONF_CLOUD_ACCESS: False},
    ).add_to_hass(hass)
    flow_environment[0].return_value = [record(), record(OTHER)]
    result = await choose(hass, await start(hass), "cloud")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"email": "owner@example.com", "password": "secret"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_API_DEVICES] == [record(OTHER)]


@pytest.mark.parametrize(
    "exception,error",
    [
        (UtecBleAuthenticationError("rejected"), "invalid_local_auth"),
        (UtecBleDeviceError("timeout"), "cannot_connect_local"),
        (TimeoutError(), "cannot_connect_local"),
    ],
)
async def test_local_validation_errors_create_no_entry_and_do_not_echo_pin(
    hass, flow_environment, exception, error
):
    flow_environment[1].side_effect = exception
    form = await local_form(hass)
    result = await hass.config_entries.flow.async_configure(form["flow_id"], FIELDS)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": error}
    assert not hass.config_entries.async_entries(DOMAIN)
    pin_field = next(key for key in result["data_schema"].schema if key.schema == "pin")
    assert pin_field.default is vol.UNDEFINED
    flow_environment[0].assert_not_awaited()


@pytest.mark.parametrize(
    "field,value",
    [
        ("pin", "123"),
        ("pin", "１２３４"),
        ("address", "not-a-mac"),
        ("model", "Unknown"),
        ("advanced", {"user_id": "-1"}),
        ("advanced", {"wake_address": ADDRESS}),
    ],
)
async def test_invalid_local_fields_never_connect(hass, flow_environment, field, value):
    form = await local_form(hass)
    if field == "model":
        with pytest.raises(InvalidData):
            await hass.config_entries.flow.async_configure(
                form["flow_id"], {**FIELDS, field: value}
            )
        flow_environment[1].assert_not_awaited()
        return
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"], {**FIELDS, field: value}
    )
    assert result["errors"] == {"base": "invalid_local_config"}
    flow_environment[1].assert_not_awaited()


async def test_advanced_identity_and_wake_address(hass, flow_environment):
    form = await local_form(hass)
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"],
        {
            **FIELDS,
            "model": "SmartLockByBle",
            "advanced": {"user_id": "123", "wake_address": OTHER.lower()},
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    lock = flow_environment[1].call_args.args[0]
    assert lock.uid == "123" and lock.wurx_uuid == OTHER and lock.protocol.name == "ul3"
    from custom_components.ultraloq_ble.bluetooth import async_advertised_device

    assert lock.async_advertisement_callback.func is async_advertised_device
    assert lock.async_advertisement_callback.args == (hass,)


async def test_duplicate_finishing_during_validation_is_rejected(
    hass, flow_environment
):
    async def another_setup(lock):
        MockConfigEntry(domain=DOMAIN, data={CONF_API_DEVICES: [record()]}).add_to_hass(
            hass
        )

    flow_environment[1].side_effect = another_setup
    form = await local_form(hass)
    result = await hass.config_entries.flow.async_configure(form["flow_id"], FIELDS)
    assert result["reason"] == "already_configured"


async def test_local_entry_loads_and_refresh_skips_cloud(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_CLOUD_ACCESS: False, CONF_LOCAL_DEVICE: local_device_config(FIELDS)},
    )
    entry.add_to_hass(hass)
    with (
        patch(
            "custom_components.ultraloq_ble.async_fetch_api_devices",
            new_callable=AsyncMock,
        ) as fetch,
        patch.object(
            hass.config_entries, "async_forward_entry_setups", new_callable=AsyncMock
        ),
    ):
        assert await async_setup_entry(hass, entry)
        assert hass.data[DOMAIN][entry.entry_id][UTEC_LOCKDATA][0].password == "0012"
        await _async_handle_refresh_locks(hass, SimpleNamespace())
        fetch.assert_not_awaited()


async def test_local_reconfigure_updates_pin_without_cloud(hass, flow_environment):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=ADDRESS,
        data={CONF_CLOUD_ACCESS: False, CONF_LOCAL_DEVICE: local_device_config(FIELDS)},
    )
    entry.add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={
            "source": config_entries.SOURCE_RECONFIGURE,
            "entry_id": entry.entry_id,
        },
    )
    assert result["step_id"] == "local_details"
    with patch.object(hass.config_entries, "async_reload", new_callable=AsyncMock):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {**FIELDS, "pin": "0099"}
        )
        await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_LOCAL_DEVICE]["pin"] == "0099"
    flow_environment[0].assert_not_awaited()


async def test_cloud_error_and_legacy_reauth(hass, flow_environment):
    cloud, _ = flow_environment
    cloud.side_effect = InvalidCredentials("rejected")
    result = await choose(hass, await start(hass), "cloud")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"email": "owner@example.com", "password": "bad"}
    )
    assert result["errors"] == {"base": "invalid_auth"}
    hass.config_entries.flow.async_abort(result["flow_id"])
    cloud.side_effect = None
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="owner@example.com",
        data={
            "email": "owner@example.com",
            "password": "old",
            CONF_API_DEVICES: [record()],
        },
    )
    entry.add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_REAUTH, "entry_id": entry.entry_id},
        data=entry.data,
    )
    assert result["step_id"] == "reauth_confirm"
    with patch.object(hass.config_entries, "async_reload", new_callable=AsyncMock):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"email": "owner@example.com", "password": "new"}
        )
    assert result["reason"] == "reauth_successful"
    assert entry.data["password"] == "new"


async def test_local_options_and_sensors_never_enable_cloud(hass):
    from unittest.mock import MagicMock

    from custom_components.ultraloq_ble import sensor
    from custom_components.ultraloq_ble.config_flow import UltraloqOptionsFlowHandler

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_CLOUD_ACCESS: False, CONF_LOCAL_DEVICE: local_device_config(FIELDS)},
        options={"cloud_battery": True},
    )
    entry.add_to_hass(hass)
    options = UltraloqOptionsFlowHandler(entry)
    options.hass = hass
    result = await options.async_step_init()
    assert result["step_id"] == "local_init"
    fields = {key.schema for key in result["data_schema"].schema}
    assert "cloud_battery" not in fields
    assert "stagger_delay" not in fields
    assert "scan_interval" in fields
    saved = await options.async_step_local_init({"scan_interval": 67})
    assert saved["data"] == {"scan_interval": 67}
    with (
        patch.object(
            hass.config_entries, "async_forward_entry_setups", new_callable=AsyncMock
        ),
        patch(
            "custom_components.ultraloq_ble.sensor.CloudBatteryCoordinator"
        ) as coordinator,
    ):
        assert await async_setup_entry(hass, entry)
        await sensor.async_setup_entry(hass, entry, MagicMock())
        coordinator.assert_not_called()


async def test_refresh_keeps_local_entry_and_imports_only_other_cloud_locks(hass):
    from custom_components.ultraloq_ble import _async_refresh_entry_devices

    local = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_CLOUD_ACCESS: False, CONF_LOCAL_DEVICE: local_device_config(FIELDS)},
    )
    local.add_to_hass(hass)
    cloud = MockConfigEntry(
        domain=DOMAIN,
        data={"email": "owner@example.com", "password": "secret", CONF_API_DEVICES: []},
    )
    cloud.add_to_hass(hass)
    with patch(
        "custom_components.ultraloq_ble.async_fetch_api_devices",
        new_callable=AsyncMock,
        return_value=[record(), record(OTHER)],
    ) as fetch:
        result = await _async_refresh_entry_devices(hass, cloud)
        assert result == [record(OTHER)]
        assert cloud.data[CONF_API_DEVICES] == [record(OTHER)]
        await _async_refresh_entry_devices(hass, local)
        fetch.assert_awaited_once()
    assert local.data[CONF_LOCAL_DEVICE] == local_device_config(FIELDS)


async def test_local_reconfigure_cannot_change_lock_address(hass, flow_environment):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=ADDRESS,
        data={CONF_CLOUD_ACCESS: False, CONF_LOCAL_DEVICE: local_device_config(FIELDS)},
    )
    entry.add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={
            "source": config_entries.SOURCE_RECONFIGURE,
            "entry_id": entry.entry_id,
        },
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**FIELDS, "address": OTHER}
    )
    assert result["errors"] == {"address": "address_changed"}
    flow_environment[1].assert_not_awaited()
    assert entry.data[CONF_LOCAL_DEVICE]["address"] == ADDRESS


async def test_local_reauth_does_not_offer_cloud_login(hass, flow_environment):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=ADDRESS,
        data={CONF_CLOUD_ACCESS: False, CONF_LOCAL_DEVICE: local_device_config(FIELDS)},
    )
    entry.add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_REAUTH, "entry_id": entry.entry_id},
        data=entry.data,
    )
    assert result["reason"] == "local_no_cloud"
    flow_environment[0].assert_not_awaited()


@pytest.mark.parametrize("identity", ["manufacturer", "service", "UL3-BT", "Lever"])
async def test_other_supported_advertisement_forms_start_discovery(hass, identity):
    device = info(name="")
    if identity == "manufacturer":
        device.manufacturer_data = {13: bytes.fromhex("7f0800e102030000002fc0")}
    elif identity == "service":
        device.service_uuids = ["00007200-0000-1000-8000-00805f9b34fb"]
    else:
        device.name = identity
    result = await start(hass, config_entries.SOURCE_BLUETOOTH, device)
    assert result["type"] is FlowResultType.MENU


async def test_native_local_form_serializes_for_home_assistant_frontend(hass):
    import json

    import probatio

    from homeassistant.helpers import config_validation as cv

    form = await local_form(hass)
    fields = probatio.to_field_list(
        form["data_schema"], custom_serializer=cv.custom_serializer
    )
    encoded = json.dumps(fields)
    assert '"password"' in encoded
    assert '"user_id"' in encoded and '"wake_address"' in encoded
    assert '"expanded": false' in encoded


def test_manifest_discovery_uses_home_assistant_matchers():
    import json
    from pathlib import Path

    from homeassistant.components.bluetooth.match import BluetoothMatcherIndex

    manifest = json.loads(
        (
            Path(__file__).parents[2] / "custom_components/ultraloq_ble/manifest.json"
        ).read_text()
    )
    assert "bluetooth" in manifest["dependencies"]
    matchers = BluetoothMatcherIndex()
    for matcher in manifest["bluetooth"]:
        assert matcher.get("connectable", True)
        matchers.add({"domain": DOMAIN, **matcher})
    matchers.build()
    for name in ["U-Bolt", "UL3-BT", "SmartLockByBle", "Lever", "Latch-5-NFC"]:
        assert matchers.match(info(name=name))
    anonymous = info(name="")
    anonymous.manufacturer_data = {13: bytes.fromhex("7f0800e102030000002fc0")}
    assert matchers.match(anonymous)
    anonymous.manufacturer_data = {13: b"other TI device"}
    assert not matchers.match(anonymous)


async def test_cloud_import_rejects_only_duplicate_lock_plus_smart_plug(
    hass, flow_environment
):
    local_data = {
        CONF_CLOUD_ACCESS: False,
        CONF_LOCAL_DEVICE: local_device_config(FIELDS),
    }
    local = MockConfigEntry(domain=DOMAIN, data=local_data)
    local.add_to_hass(hass)
    flow_environment[0].return_value = [
        record(),
        {"uuid": OTHER, "name": "Lamp", "model": "UP01"},
    ]
    result = await choose(hass, await start(hass), "cloud")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"email": "owner@example.com", "password": "secret"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert hass.config_entries.async_entries(DOMAIN) == [local]
    assert local.data == local_data
    flow_environment[1].assert_not_awaited()


async def test_account_validation_rejects_non_lock_records(hass):
    from custom_components.ultraloq_ble.util import (
        NoDevicesError,
        async_validate_api_devices,
    )

    with (
        patch(
            "custom_components.ultraloq_ble.util.async_fetch_api_devices",
            new_callable=AsyncMock,
            return_value=[{"uuid": OTHER, "name": "Lamp", "model": "UP01"}],
        ),
        pytest.raises(NoDevicesError),
    ):
        await async_validate_api_devices(hass, "owner@example.com", "secret")


async def test_account_options_keep_within_entry_poll_spacing(hass):
    from custom_components.ultraloq_ble.config_flow import UltraloqOptionsFlowHandler

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_API_DEVICES: [record(), record(OTHER)]},
        options={"stagger_delay": 17},
    )
    entry.add_to_hass(hass)
    options = UltraloqOptionsFlowHandler(entry)
    options.hass = hass
    form = await options.async_step_init()
    assert form["step_id"] == "init"
    fields = {key.schema for key in form["data_schema"].schema}
    assert "stagger_delay" in fields and "scan_interval" in fields
    assert form["data_schema"]({})["stagger_delay"] == 17


async def test_local_setup_hands_initial_readings_to_loaded_entry(hass, flow_environment):
    from custom_components.ultraloq_ble.lock import UtecLock
    from custom_components.ultraloq_ble.sensor import SENSORS, UltraloqSensor

    observed = datetime.now(UTC)

    async def read_initial(lock):
        lock.lock_status = 1
        lock.battery = 3
        lock.autolock_time = 60
        lock.mute = True
        lock.firmware_version = "02.34.0020"
        lock.last_successful_communication = observed
        lock._model_info_queried = True

    cloud, validate = flow_environment
    validate.side_effect = read_initial
    form = await local_form(hass)
    result = await hass.config_entries.flow.async_configure(form["flow_id"], FIELDS)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    entry = result["result"]
    validated = validate.call_args.args[0]
    with patch.object(hass.config_entries, "async_forward_entry_setups", new_callable=AsyncMock):
        assert await async_setup_entry(hass, entry)
    loaded = hass.data[DOMAIN][entry.entry_id][UTEC_LOCKDATA][0]
    assert loaded is validated
    assert DATA_LOCAL_SETUP_LOCKS not in hass.data
    assert "firmware_version" not in entry.data[CONF_LOCAL_DEVICE]
    entity = UtecLock(hass, loaded, 300, 0)
    assert entity.is_locked is False
    sensors = {description.key: UltraloqSensor(loaded, description) for description in SENSORS}
    assert sensors["firmware_version"].native_value == "02.34.0020"
    assert sensors["autolock_time"].native_value == 60
    assert sensors["last_successful_communication"].native_value == observed
    cloud.assert_not_awaited()


async def test_local_initial_readings_not_reused_for_changed_credentials(hass):
    config = local_device_config(FIELDS)
    old = UtecBleLock("4026531840", "9999", ADDRESS, "Old", device_model="U-Bolt-Pro")
    hass.data[DATA_LOCAL_SETUP_LOCKS] = {ADDRESS: ({**config, "pin": "9999"}, old, monotonic())}
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_CLOUD_ACCESS: False, CONF_LOCAL_DEVICE: config})
    entry.add_to_hass(hass)
    with patch.object(hass.config_entries, "async_forward_entry_setups", new_callable=AsyncMock):
        assert await async_setup_entry(hass, entry)
    loaded = hass.data[DOMAIN][entry.entry_id][UTEC_LOCKDATA][0]
    assert loaded is not old and loaded.password == "0012"
    assert loaded.last_successful_communication is None
    assert DATA_LOCAL_SETUP_LOCKS not in hass.data


async def test_unchanged_local_reconfigure_reloads_and_consumes_readings(hass, flow_environment):
    config = local_device_config(FIELDS)
    entry = MockConfigEntry(domain=DOMAIN, title=config["name"], unique_id=ADDRESS,
                            data={CONF_CLOUD_ACCESS: False, CONF_LOCAL_DEVICE: config})
    entry.add_to_hass(hass)
    entry.mock_state(hass, config_entries.ConfigEntryState.LOADED)
    updated = AsyncMock()
    entry.add_update_listener(updated)

    async def read(lock):
        lock.lock_status = 1
        lock.last_successful_communication = datetime.now(UTC)

    flow_environment[1].side_effect = read
    flow = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )

    async def reload(entry_id):
        assert entry_id == entry.entry_id
        return await async_setup_entry(hass, entry)

    with (
        patch.object(hass.config_entries, "async_reload", side_effect=reload) as reload_mock,
        patch.object(hass.config_entries, "async_forward_entry_setups", new_callable=AsyncMock),
    ):
        result = await hass.config_entries.flow.async_configure(flow["flow_id"], FIELDS)
        await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    reload_mock.assert_awaited_once_with(entry.entry_id)
    updated.assert_not_awaited()
    assert DATA_LOCAL_SETUP_LOCKS not in hass.data
    assert hass.data[DOMAIN][entry.entry_id][UTEC_LOCKDATA][0] is flow_environment[1].call_args.args[0]


async def test_expired_initial_readings_are_discarded_on_reload(hass):
    config = local_device_config(FIELDS)
    old = UtecBleLock("4026531840", "0012", ADDRESS, FIELDS["name"], device_model=FIELDS["model"])
    old.last_successful_communication = datetime.now(UTC)
    old.lock_status = 1
    hass.data[DATA_LOCAL_SETUP_LOCKS] = {ADDRESS: (config, old, monotonic() - 86400)}
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_CLOUD_ACCESS: False, CONF_LOCAL_DEVICE: config})
    entry.add_to_hass(hass)
    with patch.object(hass.config_entries, "async_forward_entry_setups", new_callable=AsyncMock):
        assert await async_setup_entry(hass, entry)
    loaded = hass.data[DOMAIN][entry.entry_id][UTEC_LOCKDATA][0]
    assert loaded is not old
    assert loaded.last_successful_communication is None
    assert DATA_LOCAL_SETUP_LOCKS not in hass.data
