"""Verified PIN changes without the firmware's schedule-deleting update path."""

import asyncio
import struct

from .. import logger
from ..enums import BLECommandCode as Command
from ..users import NO_PIN, decode_pin, encode_pin, public_user, validate_user_id
from .device import UtecBleDeviceError, UtecBleRequest


def request_users(user_id=None):
    return UtecBleRequest(
        Command.GET_USERS,
        data=b"" if user_id is None else user_id.to_bytes(4, "little"),
        auth_required=False, response_timeout=15,
    )


async def get_users(lock, redact=True):
    lock.require_command(Command.GET_USERS)
    read = request_users()

    def queue():
        lock.protocol.queue_login(lock)
        lock.add_request(read)

    await lock.execute_requests(queue)
    return [public_user(user, redact) for user in read.response.users.records]


def access_payload(user):
    flags = user["flags"]
    return struct.pack("<IHH", user["user_id"], int(not flags & 0x10000), flags & 0xFF)


async def recover_permissions(lock, original):
    """Make one recovery attempt after a failed/interrupted two-command update."""
    restore = UtecBleRequest(Command.SET_USER_ACCESS, data=access_payload(original))
    verify = request_users(original["user_id"])

    def queue():
        lock.protocol.queue_login(lock)
        lock.add_request(restore)
        lock.add_request(verify)

    try:
        await lock.execute_requests(queue)
        actual = verify.response.users.records[0]
        if any(actual[key] != original[key] for key in ("flags", "extra")):
            raise UtecBleDeviceError("Permission recovery readback did not match.")
    except Exception as err:
        return f"Could not verify original permissions; check this user in the official app. Recovery error: {err}"
    return "Original permissions were restored and verified."


async def set_user_pin(lock, user_id, pin, redact=True):
    """Read, update, restore permissions and verify in one serialized session."""
    lock.require_command(Command.SET_USER_PIN)
    validate_user_id(user_id)
    if user_id == int(lock.uid):
        raise ValueError("The current login user's PIN cannot be changed by this action.")
    pin_word = NO_PIN if pin is None else encode_pin(pin)
    directory = request_users()
    verify = request_users(user_id)
    state = {}

    def write_payload():
        users = directory.response.users.records
        original = next((u for u in users if u["user_id"] == user_id), None)
        if original is None:
            raise ValueError("User ID was not found; this action does not create users.")
        if pin is not None:
            for user in users:
                other_pin = decode_pin(user["pin_word"])
                if user["user_id"] != user_id and other_pin and (pin in other_pin or other_pin in pin):
                    raise ValueError("PIN overlaps another user's PIN and would be ambiguous with anti-peep entry.")
        state["original"] = original.copy()
        # a628 only retains auxiliary schedules when the written low type byte is 2.
        flags = (original["flags"] & ~0xFF) | 2
        state["attempted"] = True
        return struct.pack("<IIIH", user_id, pin_word, flags, 0)

    def restore_payload():
        if not state.get("attempted"):
            raise ValueError("PIN write was not attempted; no permissions to restore.")
        return access_payload(state["original"])

    write = UtecBleRequest(Command.SET_USER_PIN, data=write_payload, optional=True, response_timeout=10)
    restore = UtecBleRequest(Command.SET_USER_ACCESS, data=restore_payload, optional=True, response_timeout=10)

    def queue():
        lock.protocol.queue_login(lock)
        for request in (directory, write, restore, verify):
            lock.add_request(request)

    try:
        await lock.execute_requests(queue)
    except (Exception, asyncio.CancelledError) as err:
        if not state.get("attempted") and write.error is not None:
            raise write.error from err
        if state.get("attempted"):
            recovery = await recover_permissions(lock, state["original"])
            if isinstance(err, asyncio.CancelledError):
                logger.warning("PIN action cancelled for %s; PIN may have changed. %s", lock.name, recovery)
                raise
            raise UtecBleDeviceError(
                f"PIN write was interrupted; PIN may have changed. {recovery} Original error: {err}"
            ) from err
        raise
    if not state.get("attempted"):
        raise write.error or UtecBleDeviceError("PIN write was not attempted.")
    actual = verify.response.users.records[0]
    expected = {**state["original"], "pin_word": pin_word}
    if actual != expected:
        recovery = ""
        if actual["flags"] != expected["flags"]:
            recovery = await recover_permissions(lock, state["original"])
        details = "; ".join(
            f"{request.command.name}: {request.error}"
            for request in (write, restore) if request.error is not None
        )
        raise UtecBleDeviceError(
            "PIN/user settings readback did not match. PIN or permissions may have changed; "
            "check the user's settings in the official app before retrying. " + recovery + " " + details
        )
    return {"user": public_user(actual, redact), "verified": True}
