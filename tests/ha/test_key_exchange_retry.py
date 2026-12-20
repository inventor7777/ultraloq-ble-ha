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
