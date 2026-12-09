"""Cloud names enrich local audit history without making it cloud-dependent."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ultraloq_ble.audit_user_names import async_add_audit_user_names
from custom_components.ultraloq_ble.const import (
    CONF_CLOUD_ACCESS,
    DOMAIN,
    UTEC_LOCKDATA,
)
from custom_components.ultraloq_ble.utecio.api import InvalidResponse, UtecClient


@pytest.fixture
def directory(hass, monkeypatch):
    entry = MockConfigEntry(domain=DOMAIN, data={"email": "fixture", "password": "fixture"})
    entry.add_to_hass(hass)
    locks = [SimpleNamespace(name=f"Door {i}", mac_uuid=f"AA:BB:CC:DD:EE:0{i}") for i in (1, 2)]
    hass.data[DOMAIN] = {entry.entry_id: {UTEC_LOCKDATA: locks}}
    lookup = AsyncMock(return_value={8662227: "Alice", 0: "Admin"})
    monkeypatch.setattr(UtecClient, "get_user_names", lookup)
    now = [100.0]
    monkeypatch.setattr("custom_components.ultraloq_ble.audit_user_names.monotonic", lambda: now[0])
    return entry, locks, lookup, now


async def test_names_cached_per_lock_and_refreshed(hass, directory):
    _, locks, lookup, now = directory
    records = [{"user_id": uid} for uid in (8662227, 0, 42, None)]
    await async_add_audit_user_names(hass, locks[0], records)
    assert [r["user_name"] for r in records] == ["Alice", "Admin", None, None]
    lookup.assert_awaited_once_with(locks[0].mac_uuid)
    await async_add_audit_user_names(hass, locks[0], [{"user_id": 42}])
    assert lookup.await_count == 1
    lookup.return_value = {8662227: "Bob"}
    second = [{"user_id": 8662227}]
    await async_add_audit_user_names(hass, locks[1], second)
    assert second[0]["user_name"] == "Bob"
    now[0] += 3601
    refreshed = [{"user_id": 8662227}, {"user_id": 0}]
    await async_add_audit_user_names(hass, locks[0], refreshed)
    assert [r["user_name"] for r in refreshed] == ["Bob", None]
    assert lookup.await_count == 3


@pytest.mark.parametrize("error", [InvalidResponse("unsupported"), TimeoutError()])
async def test_failure_preserves_records_and_cached_names_and_backs_off(hass, directory, error):
    _, locks, lookup, now = directory
    await async_add_audit_user_names(hass, locks[0], [{"user_id": 8662227}])
    now[0] += 3601
    lookup.side_effect = error
    records = [{"user_id": 8662227, "raw": "unchanged"}, {"user_id": 42}]
    await async_add_audit_user_names(hass, locks[0], records)
    assert records == [{"user_id": 8662227, "raw": "unchanged", "user_name": "Alice"}, {"user_id": 42, "user_name": None}]
    await async_add_audit_user_names(hass, locks[0], [{"user_id": 42}])
    assert lookup.await_count == 2
    now[0] += 61
    await async_add_audit_user_names(hass, locks[0], [{"user_id": 42}])
    assert lookup.await_count == 3


async def test_first_failure_returns_unnamed_logs_and_coalesces_concurrent_reads(hass, directory):
    _, locks, lookup, _ = directory
    lookup.side_effect = InvalidResponse("unsupported")
    reads = [[{"user_id": 8662227}] for _ in range(2)]
    await asyncio.gather(*(async_add_audit_user_names(hass, locks[0], r) for r in reads))
    assert reads == [[{"user_id": 8662227, "user_name": None}]] * 2
    assert lookup.await_count == 1


async def test_no_lookup_for_physical_events_existing_names_or_local_only(hass, directory):
    entry, locks, lookup, _ = directory
    for records in ([{"user_id": None}], [{"user_id": 4, "user_name": "From device"}]):
        await async_add_audit_user_names(hass, locks[0], records)
    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_CLOUD_ACCESS: False})
    records = [{"user_id": 8662227}]
    await async_add_audit_user_names(hass, locks[0], records)
    assert records[0]["user_name"] is None
    lookup.assert_not_awaited()


async def test_directory_api_projects_only_names_and_exact_uids():
    client = UtecClient("fixture", "fixture")
    client.token = "test-token"
    client.connect = AsyncMock()
    client._post = AsyncMock(return_value={"code": 200, "data": [
        {"uid": "8662227", "name": " Alice ", "passwords": ["must not be cached"]},
        {"uid": 0, "name": "Admin"}, {"uid": 0xF0000000, "name": "Owner"},
        {"uid": True, "name": "Invalid"}, {"uid": 1.5, "name": "Invalid"},
        {"uid": "-1", "name": "Invalid"}, {"uid": 0xFFFFFFFF, "name": "Unknown"},
        {"uid": 5, "name": " "},
    ]})
    assert await client.get_user_names("LOCK-A") == {8662227: "Alice", 0: "Admin", 0xF0000000: "Owner"}
    client.connect.assert_awaited_once()
    url, _, body = client._post.call_args.args
    assert url == "https://cloud.u-tec.com/app/device/lock/user"
    assert json.loads(body["data"]) == {"uuid": "LOCK-A"}
    assert body["token"] == "test-token"


@pytest.mark.parametrize("response", [
    {"code": 403, "data": []}, {"code": 200, "data": {}},
    {"code": 200, "data": [{"uid": 1, "name": "Alice"}, {"uid": 1, "name": "Bob"}]},
])
async def test_directory_rejects_errors_and_ambiguous_names(response):
    client = UtecClient("fixture", "fixture")
    client.connect = AsyncMock()
    client._post = AsyncMock(return_value=response)
    with pytest.raises(InvalidResponse):
        await client.get_user_names("LOCK-A")


async def test_ha_action_returns_cached_names_without_changing_records(hass, directory):
    from custom_components.ultraloq_ble import async_setup
    from homeassistant.helpers import device_registry as dr

    entry, locks, lookup, _ = directory
    lock = locks[0]
    lock.async_get_audit_logs = AsyncMock(side_effect=lambda *args: {
        "records": [{"sequence": 1, "user_id": 8662227, "raw": "wire-bytes"}],
        "count": 1, "limit": 15, "history_exhausted": True, "limit_reached": False,
    })
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, lock.mac_uuid)}
    )
    assert await async_setup(hass, {})
    for _ in range(2):
        result = await hass.services.async_call(
            DOMAIN, "get_audit_logs", {"device_id": device.id},
            blocking=True, return_response=True,
        )
        assert result["records"] == [{"sequence": 1, "user_id": 8662227, "raw": "wire-bytes", "user_name": "Alice"}]
    assert lookup.await_count == 1
