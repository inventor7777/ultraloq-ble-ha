"""Audit retrieval through request encryption and HA action handling."""
import asyncio
from datetime import UTC
import struct
from time import monotonic
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from Crypto.Cipher import AES
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
import voluptuous as vol

from custom_components.ultraloq_ble import async_setup
from custom_components.ultraloq_ble.const import DOMAIN, UTEC_LOCKDATA
from custom_components.ultraloq_ble.utecio.audit import audit_request
from custom_components.ultraloq_ble.utecio.ble.device import (
    UtecBleDeviceError,
    UtecBleUnsupportedCommandError,
)
from custom_components.ultraloq_ble.utecio.ble.lock import UtecBleLock
from custom_components.ultraloq_ble.utecio.const import CRC8Table
from custom_components.ultraloq_ble.utecio.enums import BLECommandCode as Command
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr

KEY = bytes(range(16))


def frame(payload):
    body = b"\xcf" + payload
    crc = 0
    for value in body:
        crc = CRC8Table[crc ^ value]
    return b"\x7f" + (len(body) + 1).to_bytes(2, "little") + body + bytes([crc])


def record(limit=2, sequence=1):
    return frame(b"\0" + struct.pack("<II", limit, sequence) + bytes.fromhex("5205116b2607") + bytes(4))


def make_lock(model="U-Bolt-PRO"):
    return UtecBleLock("4026531840", "123456", "AA:BB:CC:DD:EE:01", "Front", device_model=model)


def install_transport(lock, frames, timeout=60):
    async def send(continue_on_error=False):
        assert [r.command for r in lock._requests] == [Command.ADMIN_LOGIN, Command.GET_AUDIT_LOG]
        request = lock._requests[-1]
        assert request.data == audit_request(2)
        assert request.package[4:-1] == request.data
        request.aes_key = KEY
        request.response_timeout = timeout

        async def write(*args, **kwargs):
            for packet in frames:
                padded = packet + bytes((-len(packet)) % 16)
                for i in range(0, len(padded), 16):
                    encrypted = AES.new(KEY, AES.MODE_CBC, bytes(16)).encrypt(padded[i:i + 16])
                    await request.response._receive_write_response(None, bytearray(encrypted))
        await request._get_response(SimpleNamespace(write_gatt_char=AsyncMock(side_effect=write)))
        return True
    lock.send_requests = AsyncMock(side_effect=send)


@pytest.mark.parametrize("model", ["U-Bolt-PRO", "UL3-2ND", "Bolt-SE", "U-Bolt-Pro-WiFi"])
async def test_encrypted_multi_response_read_and_models(model):
    lock = make_lock(model)
    install_transport(lock, [record(), record(sequence=2)])
    result = await lock.async_get_audit_logs(2)
    assert result["count"] == 2 and result["limit_reached"]
    assert not result["history_exhausted"]
    assert result["firmware_verified_model"] is (model == "U-Bolt-PRO")
    assert lock.last_successful_communication.tzinfo is UTC
    assert not lock.is_busy and not lock._requests


@pytest.mark.parametrize("packets,count", [([], 0), ([record()], 1)])
async def test_empty_and_short_history(packets, count):
    lock = make_lock()
    install_transport(lock, packets + [frame(b"\x05" + bytes(18))])
    result = await lock.async_get_audit_logs(2)
    assert result["count"] == count and result["history_exhausted"]
    assert not result["limit_reached"]


@pytest.mark.parametrize("frames", [[frame(b"\x01")], [record(sequence=2)], [record()[:-1] + b"\0"]])
async def test_rejected_or_corrupt_transfer_raises(frames):
    lock = make_lock()
    install_transport(lock, frames)
    with pytest.raises(UtecBleDeviceError):
        await lock.async_get_audit_logs(2)
    assert not lock.is_busy and not lock._requests


async def test_partial_transfer_times_out():
    lock = make_lock()
    install_transport(lock, [record()], timeout=0.01)
    with pytest.raises(UtecBleDeviceError, match="Timed out.*GET_AUDIT_LOG.*Received 1 of 2 audit records"):
        await lock.async_get_audit_logs(2)
    assert not lock.is_busy and not lock._requests


@pytest.mark.parametrize("model", ["UL3-BT", "UL1-BT", "UL300"])
async def test_other_protocols_rejected_before_connecting(model):
    lock = make_lock(model)
    lock.send_requests = AsyncMock()
    with pytest.raises(UtecBleUnsupportedCommandError):
        await lock.async_get_audit_logs()
    lock.send_requests.assert_not_called()


async def test_ha_action_returns_records_and_validates_inputs(hass):
    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)
    lock = make_lock("Bolt-SE")
    device = dr.async_get(hass).async_get_or_create(config_entry_id=entry.entry_id, identifiers={(DOMAIN, lock.mac_uuid)})
    hass.data[DOMAIN] = {entry.entry_id: {UTEC_LOCKDATA: [lock]}}
    lock.async_get_audit_logs = AsyncMock(return_value={"records": [], "count": 0})
    assert await async_setup(hass, {})
    response = await hass.services.async_call(DOMAIN, "get_audit_logs", {"device_id": device.id}, blocking=True, return_response=True)
    assert response["device"]["name"] == "Front" and response["records"] == []
    lock.async_get_audit_logs.assert_awaited_once_with(15, None)
    for data in ({"limit": 0}, {"limit": 1025}, {"before": "invalid"}):
        with pytest.raises((HomeAssistantError, vol.Invalid)):
            await hass.services.async_call(DOMAIN, "get_audit_logs", {"device_id": device.id, **data}, blocking=True, return_response=True)
    assert lock.async_get_audit_logs.await_count == 1
    lock.async_get_audit_logs.side_effect = UtecBleDeviceError("unsupported layout")
    with pytest.raises(HomeAssistantError, match="Failed to retrieve logs.*unsupported layout"):
        await hass.services.async_call(DOMAIN, "get_audit_logs", {"device_id": device.id}, blocking=True, return_response=True)


@pytest.mark.parametrize("packet,detail", [
    (frame(b"\x01"), "status 0x01"),
    (record()[:-1] + b"\0", "checksum failed"),
])
async def test_ha_action_preserves_errors_through_real_session(hass, monkeypatch, packet, detail):
    """Only Bluetooth and key negotiation are mocked; run the full action path."""
    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)
    lock = make_lock()
    device = dr.async_get(hass).async_get_or_create(config_entry_id=entry.entry_id, identifiers={(DOMAIN, lock.mac_uuid)})
    hass.data[DOMAIN] = {entry.entry_id: {UTEC_LOCKDATA: [lock]}}
    client = MagicMock()
    client.services.get_characteristic.return_value = None
    client.start_notify = AsyncMock()
    client.stop_notify = AsyncMock()
    client.disconnect = AsyncMock()

    async def write(*args, **kwargs):
        reply = bytes.fromhex("7f0300a000ee") if lock._active_response.request.command == Command.ADMIN_LOGIN else packet
        padded = reply + bytes((-len(reply)) % 16)
        callback = client.start_notify.call_args.args[1]
        for i in range(0, len(padded), 16):
            encrypted = AES.new(KEY, AES.MODE_CBC, bytes(16)).encrypt(padded[i:i + 16])
            await callback(None, bytearray(encrypted))

    client.write_gatt_char = AsyncMock(side_effect=write)
    lock._get_bledevice = AsyncMock(return_value=SimpleNamespace(address=lock.mac_uuid))
    monkeypatch.setattr("custom_components.ultraloq_ble.utecio.ble.device.establish_connection", AsyncMock(return_value=client))
    monkeypatch.setattr("custom_components.ultraloq_ble.utecio.ble.device.UtecBleDeviceKey.get_shared_key", AsyncMock(return_value=KEY))
    assert await async_setup(hass, {})
    with pytest.raises(HomeAssistantError, match=f"Failed to retrieve logs.*{detail}"):
        await hass.services.async_call(DOMAIN, "get_audit_logs", {"device_id": device.id, "limit": 2}, blocking=True, return_response=True)
    assert client.write_gatt_char.await_count == 2
    client.stop_notify.assert_awaited_once()
    client.disconnect.assert_awaited_once()
    assert not lock.is_busy and not lock._requests


@pytest.mark.parametrize("finish", [True, False])
async def test_audit_timeout_tracks_valid_record_progress(finish):
    lock = make_lock()
    timeout = 0.2
    delivery_gap = 0.15
    receiver = None
    packets = [record(limit=3, sequence=i) for i in range(1, 4)]

    async def send(continue_on_error=False):
        nonlocal receiver
        request = lock._requests[-1]
        request.aes_key = KEY
        request.response_timeout = timeout

        async def deliver():
            for packet in packets[:3 if finish else 2]:
                await asyncio.sleep(delivery_gap)
                padded = packet + bytes((-len(packet)) % 16)
                for i in range(0, len(padded), 16):
                    encrypted = AES.new(KEY, AES.MODE_CBC, bytes(16)).encrypt(padded[i:i + 16])
                    await request.response._receive_write_response(None, bytearray(encrypted))
            if not finish:
                # Unrelated notifications must not keep an incomplete audit alive.
                for _ in range(5):
                    await asyncio.sleep(delivery_gap / 2)
                    padding = AES.new(KEY, AES.MODE_CBC, bytes(16)).encrypt(bytes(16))
                    await request.response._receive_write_response(None, bytearray(padding))

        async def write(*args, **kwargs):
            nonlocal receiver
            receiver = asyncio.create_task(deliver())

        await request._get_response(SimpleNamespace(write_gatt_char=AsyncMock(side_effect=write)))
        return True

    lock.send_requests = AsyncMock(side_effect=send)
    started = monotonic()
    try:
        if finish:
            result = await lock.async_get_audit_logs(3)
            assert result["count"] == 3
        else:
            with pytest.raises(UtecBleDeviceError, match="Received 2 of 3 audit records"):
                await lock.async_get_audit_logs(3)
            assert monotonic() - started < delivery_gap * 2 + timeout * 1.75
        assert monotonic() - started > timeout
        assert not lock.is_busy and not lock._requests
    finally:
        if receiver is not None:
            receiver.cancel()
            await asyncio.gather(receiver, return_exceptions=True)
