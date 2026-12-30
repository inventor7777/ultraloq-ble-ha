"""A stalled key exchange is retried; nothing has been sent to the lock yet."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.ultraloq_ble.utecio.ble import device as ble_device
from custom_components.ultraloq_ble.utecio.ble.device import (
    KEY_EXCHANGE_ATTEMPTS,
    UtecBleDeviceError,
    UtecBleKeyExchangeError,
    UtecBleRequest,
)
from custom_components.ultraloq_ble.utecio.ble.lock import UtecBleLock
from custom_components.ultraloq_ble.utecio.enums import BLECommandCode as Command


def make_lock(monkeypatch, key_exchange):
    lock = UtecBleLock(
        "4026531840", "0012", "AA:BB:CC:DD:EE:01", "Door", device_model="Lever"
    )
    lock.error_callback = MagicMock()
    client = MagicMock()
    client.start_notify = AsyncMock()
    client.stop_notify = AsyncMock()
    client.disconnect = AsyncMock()
    lock.async_bledevice_callback = AsyncMock(
        return_value=SimpleNamespace(address=lock.mac_uuid)
    )
    connect = AsyncMock(return_value=client)
    monkeypatch.setattr(ble_device, "establish_connection", connect)
    monkeypatch.setattr(
        ble_device.UtecBleDeviceKey, "get_shared_key", AsyncMock(side_effect=key_exchange)
    )
    monkeypatch.setattr(lock.protocol, "prepare_connection", AsyncMock(return_value=False))
    monkeypatch.setattr(lock.protocol, "reconnect_guard_seconds", 0, raising=False)
    sent = []

    async def get_response(self, client):
        sent.append(self.command)
        self.response = SimpleNamespace(success=True, completed=True)

    monkeypatch.setattr(UtecBleRequest, "_get_response", get_response)
    return lock, connect, sent


def queue(lock):
    return lambda: lock.add_request(UtecBleRequest(Command.LOCK_STATUS))


async def test_key_exchange_failure_is_retried(monkeypatch):
    lock, connect, sent = make_lock(
        monkeypatch, [TimeoutError("stalled"), bytes(range(16))]
    )
    assert await lock.execute_requests(queue(lock)) is True
    assert connect.await_count == 2
    assert sent == [Command.LOCK_STATUS]  # Sent once, only after a good key.
    lock.error_callback.assert_not_called()


async def test_key_exchange_gives_up_after_bounded_attempts(monkeypatch):
    lock, connect, sent = make_lock(monkeypatch, TimeoutError("stalled"))
    with pytest.raises(UtecBleKeyExchangeError, match="Could not retrieve shared key"):
        await lock.execute_requests(queue(lock))
    assert connect.await_count == KEY_EXCHANGE_ATTEMPTS
    assert sent == []
    lock.error_callback.assert_called_once()
    assert issubclass(UtecBleKeyExchangeError, UtecBleDeviceError)
    assert not lock._command_lock.locked()


@pytest.mark.parametrize("partial", [False, True])
async def test_diagnostics_keep_only_recovered_attempt(monkeypatch, partial):
    lock, connect, sent = make_lock(
        monkeypatch, [TimeoutError("stalled"), bytes(range(16))]
    )

    async def reply(request, client):
        sent.append(request.command)
        if partial and request.command == Command.GET_AUTOLOCK:
            raise UtecBleDeviceError("Optional read failed")
        request.response = SimpleNamespace(success=True, completed=True, data=b"\0")

    monkeypatch.setattr(UtecBleRequest, "_get_response", reply)
    result = await lock.async_get_device_information()
    assert connect.await_count == 2
    assert len(sent) == len(set(sent))
    assert result["responses"]["lock_status"] == "00"
    assert result["errors"] == (
        {"get_autolock": "Optional read failed"} if partial else {}
    )
    lock.error_callback.assert_not_called()


@pytest.mark.parametrize("helper", ["ecc", "md5", "md5_invalid_length"])
@pytest.mark.parametrize("recovers", [False, True])
async def test_helper_errors_reported_only_after_retries(monkeypatch, helper, recovers):
    attempts = 0

    async def exchange(client, device):
        nonlocal attempts
        attempts += 1
        if not recovers or attempts == 1:
            if helper == "ecc":
                client.start_notify.side_effect = TimeoutError("stalled")
                try:
                    return await ble_device.UtecBleDeviceKey.get_ecc_key(client, device)
                finally:
                    client.start_notify.side_effect = None
            client.read_gatt_char = (
                AsyncMock(return_value=b"short")
                if helper == "md5_invalid_length"
                else AsyncMock(side_effect=TimeoutError("stalled"))
            )
            return await ble_device.UtecBleDeviceKey.get_md5_key(client, device)
        return bytes(range(16))

    lock, connect, sent = make_lock(monkeypatch, exchange)
    if recovers:
        assert await lock.execute_requests(queue(lock))
        assert connect.await_count == 2
        assert sent == [Command.LOCK_STATUS]
        lock.error_callback.assert_not_called()
    else:
        with pytest.raises(UtecBleKeyExchangeError, match="Could not retrieve shared key"):
            await lock.execute_requests(queue(lock))
        assert connect.await_count == KEY_EXCHANGE_ATTEMPTS
        assert sent == []
        lock.error_callback.assert_called_once()
        assert isinstance(lock.error_callback.call_args.args[0], UtecBleKeyExchangeError)
    assert not lock.is_busy and not lock._requests


async def test_command_failure_after_handshake_is_not_retried(monkeypatch):
    lock, connect, sent = make_lock(monkeypatch, [bytes(range(16))])

    async def fail(request, client):
        sent.append(request.command)
        raise UtecBleDeviceError("Command timed out")

    monkeypatch.setattr(UtecBleRequest, "_get_response", fail)
    with pytest.raises(UtecBleDeviceError, match="Command timed out"):
        await lock.execute_requests(lambda: lock.add_request(UtecBleRequest(Command.UNLOCK)))
    assert connect.await_count == 1
    assert sent == [Command.UNLOCK]
    assert not lock.is_busy and not lock._requests


async def test_wake_wait_does_not_replay_failed_unlock_command(monkeypatch):
    lock, connect, sent = make_lock(monkeypatch, [bytes(range(16))])
    lock.wurx_uuid = "AA:BB:CC:DD:EE:02"
    lock.async_wakeup_device = AsyncMock()
    lock.async_advertisement_callback = AsyncMock(
        side_effect=[None, SimpleNamespace(address=lock.mac_uuid)]
    )

    async def failed_response(request, client):
        sent.append(request.command)
        raise UtecBleDeviceError("Response lost after command sent")

    monkeypatch.setattr(UtecBleRequest, "_get_response", failed_response)
    with pytest.raises(UtecBleDeviceError, match="Response lost"):
        await lock.execute_requests(
            lambda: lock.add_request(UtecBleRequest(Command.UNLOCK))
        )
    assert sent == [Command.UNLOCK]
    connect.assert_awaited_once()
    lock.async_wakeup_device.assert_awaited_once()
    assert lock._requests == []
    assert not lock._command_lock.locked()
    connect.return_value.disconnect.assert_awaited_once()
