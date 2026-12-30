"""Wake before connecting to stale addresses; wait for real connectable packets."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call

from bleak.exc import BleakError
import pytest

from custom_components.ultraloq_ble import bluetooth as discovery
from custom_components.ultraloq_ble.utecio.ble import device as transport
from custom_components.ultraloq_ble.utecio.ble.lock import UtecBleLock

MAC = "AA:BB:CC:DD:EE:01"
WAKE = "AA:BB:CC:DD:EE:02"


def make_lock(monkeypatch, recent=None, awakened=None):
    lock = UtecBleLock(
        "4026531840",
        "0012",
        MAC,
        "Door",
        wurx_uuid=WAKE,
        device_model="U-Bolt-PRO-WiFi",
    )
    lock.error_callback = MagicMock()
    lock.async_advertisement_callback = AsyncMock(side_effect=[recent, awakened])
    lock.async_wakeup_device = AsyncMock()
    lock._get_bledevice = AsyncMock(return_value=SimpleNamespace(address=MAC))
    lock._await_reconnect_guard = AsyncMock()
    connect = AsyncMock()
    monkeypatch.setattr(transport, "establish_connection", connect)
    monkeypatch.setattr(transport, "monotonic_time_coarse", lambda: 1000)
    return lock, connect


async def test_stale_lock_wakes_before_connecting(monkeypatch):
    fresh = SimpleNamespace(address=MAC)
    lock, connect = make_lock(monkeypatch, awakened=fresh)

    async def connecting(**kwargs):
        lock.async_wakeup_device.assert_awaited_once()
        assert lock.async_advertisement_callback.await_count == 2
        assert kwargs["device"] is fresh

    connect.side_effect = connecting
    await lock._async_connect_device()
    lock._get_bledevice.assert_not_awaited()
    assert lock.async_advertisement_callback.await_args_list == [
        call(MAC, 995, 0),
        call(MAC, 1000, 10),
    ]
    assert connect.call_args.kwargs["max_attempts"] == 2


async def test_recent_lock_connects_without_wake(monkeypatch):
    recent = SimpleNamespace(address=MAC)
    lock, connect = make_lock(monkeypatch, recent=recent)
    await lock._async_connect_device()
    lock.async_wakeup_device.assert_not_awaited()
    assert connect.call_args.kwargs["device"] is recent
    assert connect.call_args.kwargs["max_attempts"] == 1


async def test_direct_failure_wakes_then_waits(monkeypatch):
    lock, connect = make_lock(
        monkeypatch,
        recent=SimpleNamespace(address=MAC),
        awakened=SimpleNamespace(address=MAC),
    )
    connect.side_effect = [BleakError("asleep"), MagicMock()]
    await lock._async_connect_device()
    assert connect.await_count == 2
    lock.async_wakeup_device.assert_awaited_once()
    assert lock.async_advertisement_callback.await_args_list[-1] == call(MAC, 1000, 10)


@pytest.mark.parametrize(
    "error", [BleakError("receiver missing"), TimeoutError("receiver timeout")]
)
async def test_unreachable_wake_receiver_falls_back_to_direct(monkeypatch, error):
    lock, connect = make_lock(monkeypatch)
    lock.async_wakeup_device.side_effect = error
    await lock._async_connect_device()
    lock._get_bledevice.assert_awaited_once_with(MAC)
    connect.assert_awaited_once()
    lock.error_callback.assert_not_called()


async def test_no_fresh_packet_does_not_connect_stale_cache(monkeypatch):
    lock, connect = make_lock(monkeypatch)
    with pytest.raises(transport.UtecBleNotFoundError, match="Could not connect"):
        await lock._async_connect_device()
    connect.assert_not_awaited()
    lock._get_bledevice.assert_not_awaited()
    lock.error_callback.assert_called_once()


async def test_both_connection_failures_preserve_errors(monkeypatch):
    lock, connect = make_lock(monkeypatch)
    lock.async_wakeup_device.side_effect = BleakError("receiver missing")
    connect.side_effect = BleakError("direct failed")
    with pytest.raises(transport.UtecBleNotFoundError) as error:
        await lock._async_connect_device()
    assert "receiver missing" in str(error.value)
    assert "direct failed" in str(error.value)
    lock.error_callback.assert_called_once()


async def test_lock_without_receiver_keeps_direct_connection(monkeypatch):
    lock, connect = make_lock(monkeypatch)
    lock.wurx_uuid = None
    await lock._async_connect_device()
    lock.async_advertisement_callback.assert_not_awaited()
    lock.async_wakeup_device.assert_not_awaited()
    assert connect.call_args.kwargs["max_attempts"] == 2


def info(*, time=1000, connectable=True, address=MAC):
    return SimpleNamespace(
        time=time,
        connectable=connectable,
        address=address,
        device=SimpleNamespace(address=address),
    )


def scanner(monkeypatch, cached=None, paths=()):
    monkeypatch.setattr(
        discovery.bluetooth, "async_last_service_info", MagicMock(return_value=cached)
    )
    monkeypatch.setattr(
        discovery.bluetooth,
        "async_scanner_devices_by_address",
        MagicMock(return_value=paths),
    )
    unsubscribe = MagicMock()
    register = MagicMock(return_value=unsubscribe)
    monkeypatch.setattr(
        discovery.bluetooth, "async_register_advertisement_callback", register
    )
    return register, unsubscribe


@pytest.mark.parametrize("age,accepted", [(0, True), (5, True), (5.001, False)])
async def test_freshness_boundary(monkeypatch, age, accepted):
    cached = info(time=1000 - age)
    register, _ = scanner(monkeypatch, cached)
    result = await discovery.async_advertised_device(SimpleNamespace(), MAC, 995, 0)
    assert result is (cached.device if accepted else None)
    register.assert_not_called()


async def test_weaker_connectable_scanner_can_have_fresh_packet(monkeypatch):
    device = SimpleNamespace(address=MAC)
    path = SimpleNamespace(
        ble_device=device,
        scanner=SimpleNamespace(discovered_device_timestamps={MAC: 1000}),
    )
    scanner(monkeypatch, info(time=900), [path])
    assert (
        await discovery.async_advertised_device(SimpleNamespace(), MAC, 995, 0)
        is device
    )


async def test_waits_for_matching_fresh_connectable_packet(monkeypatch):
    register, unsubscribe = scanner(monkeypatch, info(time=900))
    hass = SimpleNamespace(loop=asyncio.get_running_loop())
    task = asyncio.create_task(discovery.async_advertised_device(hass, MAC, 1000, 1))
    await asyncio.sleep(0)
    receive = register.call_args.args[1]
    for invalid in [info(time=999), info(connectable=False), info(address=WAKE)]:
        receive(invalid)
        assert not task.done()
    # Use the every-packet API: unchanged payloads must also finish the wait.
    fresh = info()
    receive(fresh)
    receive(fresh)
    assert await task is fresh.device
    unsubscribe.assert_called_once()


async def test_packet_arriving_during_registration_is_not_lost(monkeypatch):
    register, unsubscribe = scanner(monkeypatch)
    fresh = info()
    discovery.bluetooth.async_last_service_info.side_effect = [None, fresh]
    hass = SimpleNamespace(loop=asyncio.get_running_loop())
    assert await discovery.async_advertised_device(hass, MAC, 1000, 1) is fresh.device
    register.assert_called_once()
    unsubscribe.assert_called_once()


@pytest.mark.parametrize("cancel", [False, True])
async def test_wait_cleanup_on_timeout_or_cancellation(monkeypatch, cancel):
    _, unsubscribe = scanner(monkeypatch)
    hass = SimpleNamespace(loop=asyncio.get_running_loop())
    task = asyncio.create_task(discovery.async_advertised_device(hass, MAC, 1000, 0.01))
    await asyncio.sleep(0)
    if cancel:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        assert await task is None
    unsubscribe.assert_called_once()


async def test_lock_entity_installs_shared_scanner_callback():
    from custom_components.ultraloq_ble.lock import UtecLock

    hass = SimpleNamespace()
    lock = UtecBleLock("4026531840", "0012", MAC, "Door", device_model="U-Bolt-PRO")
    UtecLock(hass, lock, 60, 0)
    assert lock.async_advertisement_callback.func is discovery.async_advertised_device
    assert lock.async_advertisement_callback.args == (hass,)
