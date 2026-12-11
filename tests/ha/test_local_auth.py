"""Local setup validates actual encrypted login/read packets, never a write."""

import asyncio
import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from Crypto.Cipher import AES
import pytest

from custom_components.ultraloq_ble.utecio.ble.device import (
    UtecBleAuthenticationError,
    UtecBleDeviceError,
)
from custom_components.ultraloq_ble.utecio.ble.lock import UtecBleLock
from custom_components.ultraloq_ble.utecio.const import CRC8Table
from custom_components.ultraloq_ble.utecio.enums import BLECommandCode as Command
from custom_components.ultraloq_ble.utecio.util import date_to_4bytes

KEY = bytes(range(16))


def response(command, payload):
    body = bytes([command.value ^ 0x80]) + payload
    crc = 0
    for value in body:
        crc = CRC8Table[crc ^ value]
    return b"\x7f" + (len(body) + 1).to_bytes(2, "little") + body + bytes([crc])


@pytest.mark.parametrize(
    "model", ["U-Bolt-PRO", "UL3-BT", "Lever", "U-Bolt-ZWave", "UL1-BT"]
)
@pytest.mark.parametrize(
    "fault",
    [None, "login_rejected", "read_rejected", "login_crc", "read_crc", "invalid_state", "model_timeout", "settings_timeout", "optional_budget", "slow_optional", "required_timeout"],
)
async def test_local_authentication_is_read_only_and_checks_replies(
    monkeypatch, model, fault
):
    lock = UtecBleLock(
        "4026531840", "0012", "AA:BB:CC:DD:EE:01", "Door", device_model=model
    )
    client = MagicMock()
    client.services.get_characteristic.return_value = None
    client.start_notify = AsyncMock()
    client.stop_notify = AsyncMock()
    client.disconnect = AsyncMock()
    sent = []

    async def write(characteristic, encrypted, **kwargs):
        request = lock._active_response.request
        plain = b"".join(
            AES.new(KEY, AES.MODE_CBC, bytes(16)).decrypt(encrypted[i : i + 16])
            for i in range(0, len(encrypted), 16)
        )
        assert plain[: len(request.package)] == request.package
        sent.append(request.command)
        if request.command == Command.ADMIN_LOGIN and fault in {"optional_budget", "slow_optional", "required_timeout"}:
            await asyncio.sleep(0.2 if fault == "required_timeout" else 0.08)
        if request.optional and fault == "optional_budget":
            return  # Let the overall optional budget expire while awaiting a reply.
        if request.optional and fault == "slow_optional" and len(sent) == 3:
            await asyncio.sleep(0.04)
        if request.command == Command.ADMIN_LOGIN:
            credential = (0x4000000C).to_bytes(4, "little")
            expected = (
                credential
                if lock.protocol.name == "ul3"
                else (0xF0000000).to_bytes(4, "little") + credential
            )
            assert request.package[4:-1] == expected
            reply = response(
                request.command, b"\xf0" if fault == "login_rejected" else b"\0"
            )
            if fault == "login_crc":
                reply = reply[:-1] + bytes([reply[-1] ^ 1])
        elif request.command == Command.GET_BATTERY:
            reply = response(
                request.command,
                bytes([255 if fault in {"invalid_state", "read_rejected"} else 3]),
            )
        elif request.command == Command.LOCK_STATUS:
            reply = response(
                request.command,
                bytes(
                    [
                        1 if fault == "read_rejected" else 0,
                        255 if fault == "invalid_state" else 2,
                        0,
                        3,
                        0,
                    ]
                ),
            )
        else:
            if (fault == "model_timeout" and request.command == Command.GET_MODEL) or (
                fault == "settings_timeout" and request.command == Command.GET_AUTOLOCK
            ):
                raise TimeoutError("Optional setup read timed out")
            payloads = {
                Command.GET_LOCK_STATUS: b"\x01\x01",
                Command.GET_AUTOLOCK: b"\x3c\0\x01\0",
                Command.GET_MUTE: b"\x01",
                Command.GET_SN: b"12345678",
                Command.GET_MODEL: b"U-Bolt\0\0" + b"02.34.0020",
                Command.READ_TIME: date_to_4bytes(datetime.datetime(2026, 12, 11)),
                Command.DOORSENSOR: b"\x01",
            }
            payload = payloads[request.command]
            if request.command.name not in lock.protocol.payload_only_commands:
                payload = b"\0" + payload
            reply = response(request.command, payload)
        if fault == "read_crc" and request.command == lock.protocol.validation_read_command:
            reply = reply[:-1] + bytes([reply[-1] ^ 1])
        reply += bytes((-len(reply)) % 16)
        receiver = client.start_notify.call_args.args[1]
        for i in range(0, len(reply), 16):
            await receiver(
                None,
                bytearray(
                    AES.new(KEY, AES.MODE_CBC, bytes(16)).encrypt(reply[i : i + 16])
                ),
            )

    client.write_gatt_char = AsyncMock(side_effect=write)
    lock.async_bledevice_callback = AsyncMock(
        return_value=SimpleNamespace(address=lock.mac_uuid)
    )
    connect = AsyncMock(return_value=client)
    monkeypatch.setattr(
        "custom_components.ultraloq_ble.utecio.ble.device.establish_connection", connect
    )
    monkeypatch.setattr(
        "custom_components.ultraloq_ble.utecio.ble.device.UtecBleDeviceKey.get_shared_key",
        AsyncMock(return_value=KEY),
    )
    if fault in {"optional_budget", "slow_optional", "required_timeout"}:
        # Exclude UL3's intentional 200ms connection delay from accelerated deadlines.
        monkeypatch.setattr(lock.protocol, "prepare_connection", AsyncMock(return_value=False))
        monkeypatch.setattr("custom_components.ultraloq_ble.utecio.ble.lock.SETUP_VALIDATION_TIMEOUT_SECONDS", 0.1)
        monkeypatch.setattr("custom_components.ultraloq_ble.utecio.ble.lock.SETUP_OPTIONAL_BUDGET_SECONDS", 0.02 if fault == "optional_budget" else 0.1)
    if fault not in (None, "model_timeout", "settings_timeout", "optional_budget", "slow_optional"):
        expected = (
            TimeoutError if fault == "required_timeout" else
            UtecBleAuthenticationError if fault == "login_rejected" else UtecBleDeviceError
        )
        with pytest.raises(expected):
            await lock.async_validate_credentials()
    else:
        await lock.async_validate_credentials()
    assert sent[0] == Command.ADMIN_LOGIN
    assert set(sent) <= {
        Command.ADMIN_LOGIN, Command.LOCK_STATUS, Command.GET_BATTERY,
        Command.GET_LOCK_STATUS, Command.GET_AUTOLOCK, Command.GET_MUTE,
        Command.GET_SN, Command.GET_MODEL, Command.READ_TIME, Command.DOORSENSOR,
    }
    assert len(sent) == len(set(sent))
    if fault in (None, "model_timeout", "settings_timeout", "optional_budget", "slow_optional"):
        assert sent[:2] == [Command.ADMIN_LOGIN, lock.protocol.validation_read_command]
        assert lock.last_successful_communication is not None
        if lock.capabilities.needreadmodel:
            if fault != "optional_budget":
                assert Command.GET_MODEL in sent
            if fault in {"model_timeout", "optional_budget"}:
                assert not lock._model_info_queried
                assert lock._model_info_retry_at > 0
            else:
                assert lock.firmware_version == "02.34.0020"
                assert lock._model_info_queried
        if lock.capabilities.autolock:
            assert lock.autolock_time == (-1 if fault in {"settings_timeout", "optional_budget"} else 60)
    assert not lock.is_busy and not lock._requests
    connect.assert_awaited_once()
    client.disconnect.assert_awaited_once()
