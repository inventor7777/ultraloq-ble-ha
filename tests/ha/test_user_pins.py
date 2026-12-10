"""Credential listing and verified PIN changes through the encrypted BLE flow."""

import asyncio
import struct
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from Crypto.Cipher import AES
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
import voluptuous as vol

from custom_components.ultraloq_ble import async_setup
from custom_components.ultraloq_ble.const import DOMAIN, UTEC_LOCKDATA
from custom_components.ultraloq_ble.utecio.ble.device import (
    UtecBleDeviceError,
    UtecBleUnsupportedCommandError,
)
from custom_components.ultraloq_ble.utecio.ble.lock import UtecBleLock
from custom_components.ultraloq_ble.utecio.const import CRC8Table
from custom_components.ultraloq_ble.utecio.enums import BLECommandCode as Command
from custom_components.ultraloq_ble.utecio.users import NO_PIN, UserResponse, encode_pin
from homeassistant.helpers import device_registry as dr

KEY = bytes(range(16))


def frame(command, payload):
    body = bytes([command]) + payload
    crc = 0
    for value in body:
        crc = CRC8Table[crc ^ value]
    return b"\x7f" + (len(body) + 1).to_bytes(2, "little") + body + bytes([crc])


def user(uid=123, pin="002468", flags=1, extra=None):
    return {"user_id": uid, "pin_word": encode_pin(pin), "flags": flags,
            "word16": 0x123456, "finger_bits": 3,
            "extra": (7 if extra is None else extra) if flags & 255 == 3 else None}


def user_frame(value, total=1, ordinal=1):
    payload = b"\0" + struct.pack("<6IH", total, ordinal, value["user_id"], value["pin_word"], value["flags"], value["word16"], value["finger_bits"])
    if value["flags"] & 255 == 3:
        payload += struct.pack("<H", value["extra"])
    return frame(0xC9, payload)


def make_lock(model="U-Bolt-PRO"):
    return UtecBleLock("4026531840", "123456", "AA:BB:CC:DD:EE:01", "Front", device_model=model)


def firmware(lock, monkeypatch, values, *, reject=None, corrupt=None, directory_crc_bad=False, stop_early=False, cancel_after_write=False, fail_verify_once=False, after_pin_write=None):
    """Mock only radio/key exchange; model the traced destructive flags branch."""
    db = {u["user_id"]: u.copy() for u in values}
    # Auxiliary records are independent of the user record; record writes must retain them.
    schedules = {uid: [b"date", b"week", b"time", b"use-count"] for uid in db}
    hidden_extra = {uid: u["extra"] for uid, u in db.items()}
    sent = []
    failed_readback = False
    client = MagicMock()
    client.services.get_characteristic.return_value = None
    client.start_notify = AsyncMock()
    client.stop_notify = AsyncMock()
    client.disconnect = AsyncMock()

    async def write(characteristic, encrypted, **kwargs):
        nonlocal failed_readback
        request = lock._active_response.request
        command, data = request.command, request.data
        plain = b"".join(AES.new(KEY, AES.MODE_CBC, bytes(16)).decrypt(encrypted[i:i+16]) for i in range(0, len(encrypted), 16))
        assert plain[:len(request.package)] == request.package
        sent.append((command, data))
        reply = frame(command.value ^ 0x80, b"\0")
        if command == Command.GET_USERS:
            if data:
                target = int.from_bytes(data, "little")
                reply = user_frame(db[target]) if target in db else frame(0xC9, b"\1")
                if fail_verify_once and not failed_readback:
                    failed_readback = True
                    reply = frame(0xC9, b"\1")
            elif not db:
                reply = frame(0xC9, b"\0" + struct.pack("<6IH", 0, 1, 0, 0, 0, 0, 0))
            else:
                rows = list(db.values())
                reply = b"".join(user_frame(u, len(rows), i+1) for i, u in enumerate(rows))
                if stop_early:
                    reply = user_frame(rows[0], len(rows), 1)
                    request.response_timeout = 0.01
            if directory_crc_bad and not data:
                reply = reply[:-1] + bytes([reply[-1] ^ 1])
        elif command == Command.SET_USER_PIN:
            uid, pin, flags, extra = struct.unpack("<IIIH", data)
            assert uid in db
            if reject != command:
                db[uid].update(pin_word=pin, flags=flags)
                if flags & 255 != 2:
                    schedules[uid].clear()  # Actual a628 -> 107d8 firmware side effect.
                if flags & 255 == 3:
                    hidden_extra[uid] = extra
                db[uid]["extra"] = hidden_extra[uid] if flags & 255 == 3 else None
                if after_pin_write is not None:
                    await after_pin_write()
                if cancel_after_write:
                    raise asyncio.CancelledError()
        elif command == Command.SET_USER_ACCESS:
            uid, enable, role = struct.unpack("<IHH", data)
            if reject != command:
                db[uid]["flags"] = (db[uid]["flags"] & ~0x100FF) | role | (0 if enable == 1 else 0x10000)
                db[uid]["extra"] = hidden_extra[uid] if role == 3 else None
                if corrupt:
                    corrupt(db[uid])
        if command == reject:
            reply = frame(command.value ^ 0x80, b"\xf0")
        # CF-like streams may be packed or padded at individual response boundaries.
        reply += bytes((-len(reply)) % 16)
        receiver = client.start_notify.call_args.args[1]
        for i in range(0, len(reply), 16):
            await receiver(None, bytearray(AES.new(KEY, AES.MODE_CBC, bytes(16)).encrypt(reply[i:i+16])))

    client.write_gatt_char = AsyncMock(side_effect=write)
    lock._get_bledevice = AsyncMock(return_value=SimpleNamespace(address=lock.mac_uuid))
    monkeypatch.setattr("custom_components.ultraloq_ble.utecio.ble.device.establish_connection", AsyncMock(return_value=client))
    monkeypatch.setattr("custom_components.ultraloq_ble.utecio.ble.device.UtecBleDeviceKey.get_shared_key", AsyncMock(return_value=KEY))
    return db, schedules, sent


@pytest.mark.parametrize("count", [0, 1, 50])
async def test_listing_complete_redacted_and_explicit_unredacted(monkeypatch, count, caplog):
    lock = make_lock()
    firmware(lock, monkeypatch, [user(uid=i+1) for i in range(count)])
    caplog.set_level("DEBUG", logger="custom_components.ultraloq_ble")
    users = await lock.async_get_users()
    assert len(users) == count
    assert all(u["pin"] == "REDACTED" and "pin_word" not in u for u in users)
    shown = await lock.async_get_users(False)
    assert all(u["pin"] == "002468" for u in shown)
    assert "002468" not in caplog.text and "a4090060" not in caplog.text
    assert not lock.is_busy and not lock._requests


@pytest.mark.parametrize("flags", [1, 2, 3, 0xA5010003, 0x12010002])
@pytest.mark.parametrize("pin", ["009876", None])
async def test_pin_changes_preserve_full_permissions_schedules_and_other_fields(monkeypatch, flags, pin):
    lock = make_lock()
    initial = user(flags=flags)
    db, schedules, sent = firmware(lock, monkeypatch, [initial, user(uid=124, pin="555555")])
    result = await lock.async_set_user_pin(123, pin)
    assert result["verified"] and result["user"]["pin"] == ("REDACTED" if pin else None)
    assert db[123] == {**initial, "pin_word": encode_pin(pin) if pin else NO_PIN}
    assert schedules[123] == [b"date", b"week", b"time", b"use-count"]
    assert [c for c, _ in sent] == [Command.ADMIN_LOGIN, Command.GET_USERS, Command.SET_USER_PIN, Command.SET_USER_ACCESS, Command.GET_USERS]
    assert struct.unpack("<IIIH", sent[2][1])[2] & 255 == 2


@pytest.mark.parametrize("model", ["U-Bolt", "U-Bolt-Pro-WiFi", "U-Bolt-Pro-ZWave", "UL3-BT", "UL3-2ND", "Unknown"])
async def test_unverified_models_never_connect(model):
    lock = make_lock(model)
    lock._get_bledevice = AsyncMock()
    for operation in (lock.async_get_users(), lock.async_set_user_pin(123, "9876")):
        with pytest.raises(UtecBleUnsupportedCommandError):
            await operation
    lock._get_bledevice.assert_not_called()


@pytest.mark.parametrize("version", ["02.26.0020", "02.34.0020", "02.99.0020", ""])
async def test_pin_writes_use_protocol_validation_not_firmware_version(monkeypatch, version):
    lock = make_lock()
    lock.firmware_version = version
    db, _, sent = firmware(lock, monkeypatch, [user()])
    result = await lock.async_set_user_pin(123, "9876")
    assert result["verified"]
    assert db[123]["pin_word"] == encode_pin("9876")
    assert Command.GET_MODEL not in [command for command, _ in sent]
    assert sent[-1] == (Command.GET_USERS, (123).to_bytes(4, "little"))


async def test_corrupt_directory_response_never_writes(monkeypatch):
    lock = make_lock()
    db, _, sent = firmware(lock, monkeypatch, [user()], directory_crc_bad=True)
    with pytest.raises(UtecBleDeviceError, match="checksum"):
        await lock.async_set_user_pin(123, "9876")
    assert db[123] == user()
    assert not any(c in {Command.SET_USER_PIN, Command.SET_USER_ACCESS} for c, _ in sent)


@pytest.mark.parametrize("pin", ["555555", "5555", "00555555"])
async def test_duplicate_and_anti_peep_overlaps_rejected(monkeypatch, pin):
    lock = make_lock()
    _, _, sent = firmware(lock, monkeypatch, [user(), user(uid=124, pin="555555")])
    with pytest.raises(ValueError, match="overlaps"):
        await lock.async_set_user_pin(123, pin)
    assert not any(c in {Command.SET_USER_PIN, Command.SET_USER_ACCESS} for c, _ in sent)


@pytest.mark.parametrize("bad_pin", ["123", "123456789", "12ab", "１２３４", 1234])
async def test_invalid_pin_rejected_before_connecting(bad_pin):
    lock = make_lock()
    lock._get_bledevice = AsyncMock()
    with pytest.raises(ValueError):
        await lock.async_set_user_pin(123, bad_pin)
    lock._get_bledevice.assert_not_called()


@pytest.mark.parametrize("uid", [0, 0xF0000000, 0xFFFFFFFD, 0xFFFFFFFF, True])
async def test_protected_uids_rejected_before_connecting(uid):
    lock = make_lock()
    lock._get_bledevice = AsyncMock()
    with pytest.raises(ValueError):
        await lock.async_set_user_pin(uid, "9876")
    lock._get_bledevice.assert_not_called()


@pytest.mark.parametrize("command", [Command.SET_USER_PIN, Command.SET_USER_ACCESS])
async def test_rejected_writes_do_not_report_success_and_restore_is_attempted(monkeypatch, command):
    lock = make_lock()
    _, schedules, sent = firmware(lock, monkeypatch, [user()], reject=command)
    with pytest.raises(UtecBleDeviceError, match="readback"):
        await lock.async_set_user_pin(123, "9876")
    assert Command.SET_USER_ACCESS in [c for c, _ in sent]
    assert schedules[123] == [b"date", b"week", b"time", b"use-count"]
    assert not lock.is_busy and not lock._requests


@pytest.mark.parametrize("field,value", [("pin_word", encode_pin("8765")), ("flags", 0x10001), ("finger_bits", 0), ("word16", 0), ("extra", 9)])
async def test_readback_detects_mismatch(monkeypatch, field, value):
    lock = make_lock()
    firmware(lock, monkeypatch, [user(flags=3)], corrupt=lambda u: u.update({field: value}))
    with pytest.raises(UtecBleDeviceError, match="readback"):
        await lock.async_set_user_pin(123, "9876")


async def test_incomplete_directory_never_returns_partial_users_or_writes(monkeypatch):
    lock = make_lock()
    _, _, sent = firmware(lock, monkeypatch, [user(), user(uid=124)], stop_early=True)
    for operation in (lock.async_get_users(), lock.async_set_user_pin(123, "9876")):
        with pytest.raises(UtecBleDeviceError, match="Received 1 of 2 users"):
            await operation
    assert not any(c in {Command.SET_USER_PIN, Command.SET_USER_ACCESS} for c, _ in sent)


@pytest.mark.parametrize("mutation", ["crc", "sequence", "count", "uid", "layout"])
def test_directory_parser_rejects_corrupt_or_duplicate_records(mutation):
    first = user_frame(user(), total=2)
    second = user_frame(user(uid=124), total=2, ordinal=2)
    if mutation == "crc":
        second = second[:-1] + bytes([second[-1] ^ 1])
    elif mutation == "sequence":
        second = user_frame(user(uid=124), total=2, ordinal=3)
    elif mutation == "count":
        second = user_frame(user(uid=124), total=3, ordinal=2)
    elif mutation == "uid":
        second = user_frame(user(), total=2, ordinal=2)
    else:
        second = frame(0xC9, b"\0" + bytes(28))
    parser = UserResponse(0x49)
    with pytest.raises(ValueError):
        parser.feed(first + second)


async def test_ha_services_redaction_checkbox_and_remove_pin(hass, monkeypatch):
    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)
    lock = make_lock()
    db, _, _ = firmware(lock, monkeypatch, [user()])
    hass.data[DOMAIN] = {entry.entry_id: {UTEC_LOCKDATA: [lock]}}
    device = dr.async_get(hass).async_get_or_create(config_entry_id=entry.entry_id, identifiers={(DOMAIN, lock.mac_uuid)})
    assert await async_setup(hass, {})
    for redact, expected in [(True, "REDACTED"), (False, "002468")]:
        result = await hass.services.async_call(DOMAIN, "get_users", {"device_id": device.id, "redact": redact}, blocking=True, return_response=True)
        assert result["users"][0]["pin"] == expected
    result = await hass.services.async_call(DOMAIN, "set_user_pin", {"device_id": device.id, "user_id": 123, "pin": "009876", "redact": False}, blocking=True, return_response=True)
    assert result["verified"] and result["user"]["pin"] == "009876"
    result = await hass.services.async_call(DOMAIN, "remove_user_pin", {"device_id": device.id, "user_id": 123}, blocking=True, return_response=True)
    assert result["verified"] and result["user"]["pin"] is None and db[123]["pin_word"] == NO_PIN
    assert db[123]["finger_bits"] == 3


async def test_write_packets_stay_redacted_even_when_response_pin_is_visible(monkeypatch, caplog):
    lock = make_lock()
    firmware(lock, monkeypatch, [user()])
    caplog.set_level("DEBUG", logger="custom_components.ultraloq_ble")
    result = await lock.async_set_user_pin(123, "009876", False)
    assert result["user"]["pin"] == "009876"
    messages = [r.getMessage() for r in caplog.records if "Sending SET_USER_PIN plain=" in r.getMessage()]
    assert messages and all(set(m.split("plain=", 1)[1].split()[0]) == {"*"} for m in messages)
    assert "009876" not in caplog.text


async def test_missing_user_never_gets_created(monkeypatch):
    lock = make_lock()
    db, _, sent = firmware(lock, monkeypatch, [user(uid=124)])
    with pytest.raises(ValueError, match="does not create"):
        await lock.async_set_user_pin(123, "9876")
    assert 123 not in db and not any(c in {Command.SET_USER_PIN, Command.SET_USER_ACCESS} for c, _ in sent)


async def test_current_login_user_cannot_be_modified():
    lock = make_lock()
    lock.uid = "123"
    lock._get_bledevice = AsyncMock()
    with pytest.raises(ValueError, match="current login"):
        await lock.async_set_user_pin(123, "9876")
    lock._get_bledevice.assert_not_called()


async def test_action_rejects_fractional_boolean_user_ids_and_numeric_pins(hass, monkeypatch):
    from homeassistant.exceptions import HomeAssistantError

    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)
    lock = make_lock()
    lock.async_set_user_pin = AsyncMock()
    hass.data[DOMAIN] = {entry.entry_id: {UTEC_LOCKDATA: [lock]}}
    device = dr.async_get(hass).async_get_or_create(config_entry_id=entry.entry_id, identifiers={(DOMAIN, lock.mac_uuid)})
    assert await async_setup(hass, {})
    for fields in ({"user_id": 123.5, "pin": "9876"}, {"user_id": True, "pin": "9876"}, {"user_id": 123, "pin": 9876}):
        with pytest.raises((HomeAssistantError, vol.Invalid)):
            await hass.services.async_call(DOMAIN, "set_user_pin", {"device_id": device.id, **fields}, blocking=True, return_response=True)
    lock.async_set_user_pin.assert_not_awaited()


async def test_cancellation_after_pin_write_attempts_and_verifies_permission_recovery(monkeypatch, caplog):
    lock = make_lock()
    db, schedules, sent = firmware(lock, monkeypatch, [user(flags=0x10003)], cancel_after_write=True)
    with pytest.raises(asyncio.CancelledError):
        await lock.async_set_user_pin(123, "9876")
    assert db[123]["flags"] == 0x10003 and db[123]["extra"] == 7
    assert db[123]["pin_word"] == encode_pin("9876")
    assert schedules[123] == [b"date", b"week", b"time", b"use-count"]
    assert [c for c, _ in sent][-3:] == [Command.ADMIN_LOGIN, Command.SET_USER_ACCESS, Command.GET_USERS]
    assert "restored and verified" in caplog.text and "9876" not in caplog.text
    assert not lock.is_busy and not lock._requests


async def test_failed_readback_reconnects_to_restore_permissions_but_still_reports_failure(monkeypatch):
    lock = make_lock()
    db, _, sent = firmware(lock, monkeypatch, [user(flags=3)], fail_verify_once=True)
    with pytest.raises(UtecBleDeviceError, match="Original permissions were restored and verified.*Original error"):
        await lock.async_set_user_pin(123, "9876")
    assert db[123]["flags"] == 3 and db[123]["extra"] == 7
    assert [c for c, _ in sent][-3:] == [Command.ADMIN_LOGIN, Command.SET_USER_ACCESS, Command.GET_USERS]


async def test_add_pin_to_existing_fingerprint_only_user(monkeypatch):
    lock = make_lock()
    initial = user(flags=2)
    initial["pin_word"] = NO_PIN
    db, schedules, _ = firmware(lock, monkeypatch, [initial])
    before = await lock.async_get_users(False)
    assert not before[0]["has_pin"] and before[0]["pin"] is None
    result = await lock.async_set_user_pin(123, "009876", False)
    assert result["verified"] and result["user"]["pin"] == "009876"
    assert db[123]["finger_bits"] == 3 and len(schedules[123]) == 4


async def test_concurrent_interrupted_pin_writes_preserve_original_permissions(monkeypatch, caplog):
    lock = make_lock()
    initial = user(flags=0x10003)
    first_written = asyncio.Event()
    second_started = asyncio.Event()

    async def after_write():
        first_written.set()
        await second_started.wait()
        # Let the queued action reach its lock acquisition before interruption.
        await asyncio.sleep(0)

    db, schedules, sent = firmware(
        lock, monkeypatch, [initial], cancel_after_write=True, after_pin_write=after_write,
    )

    async def second_change():
        await first_written.wait()
        second_started.set()
        await lock.async_set_user_pin(123, "8765")

    results = await asyncio.gather(
        lock.async_set_user_pin(123, "9876"), second_change(), return_exceptions=True,
    )
    assert all(isinstance(result, asyncio.CancelledError) for result in results)
    assert db[123] == {**initial, "pin_word": encode_pin("8765")}
    assert schedules[123] == [b"date", b"week", b"time", b"use-count"]
    session = [Command.ADMIN_LOGIN, Command.GET_USERS, Command.SET_USER_PIN,
               Command.ADMIN_LOGIN, Command.SET_USER_ACCESS, Command.GET_USERS]
    assert [command for command, _ in sent] == session * 2
    assert caplog.text.count("Original permissions were restored and verified.") == 2
    assert not lock.is_busy and not lock._requests
    # Recovery and cancellation must release the operation lock for later calls.
    assert (await lock.async_get_users())[0]["type"] == 3
