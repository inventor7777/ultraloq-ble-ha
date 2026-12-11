"""Local setup validates actual encrypted login/read packets, never a write."""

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
    [None, "login_rejected", "read_rejected", "login_crc", "read_crc", "invalid_state"],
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
        else:
            assert request.command == Command.LOCK_STATUS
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
        if fault == "read_crc" and request.command != Command.ADMIN_LOGIN:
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
    monkeypatch.setattr(
        "custom_components.ultraloq_ble.utecio.ble.device.establish_connection",
        AsyncMock(return_value=client),
    )
    monkeypatch.setattr(
        "custom_components.ultraloq_ble.utecio.ble.device.UtecBleDeviceKey.get_shared_key",
        AsyncMock(return_value=KEY),
    )
    if fault:
        expected = (
            UtecBleAuthenticationError
            if fault == "login_rejected"
            else UtecBleDeviceError
        )
        with pytest.raises(expected):
            await lock.async_validate_credentials()
    else:
        await lock.async_validate_credentials()
    assert sent[0] == Command.ADMIN_LOGIN
    assert set(sent) <= {Command.ADMIN_LOGIN, Command.LOCK_STATUS, Command.GET_BATTERY}
    if fault != "login_rejected":
        assert len(sent) == 2
    assert not lock.is_busy and not lock._requests
    client.disconnect.assert_awaited_once()
