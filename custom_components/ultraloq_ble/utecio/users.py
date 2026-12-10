"""Credential directory and PIN writes for original U-Bolt Pro firmware."""

import struct

from .const import CRC8Table

USER_COMMANDS = frozenset({0x33, 0x3F, 0x49})
NO_PIN = 0xFFFFFFFF


def validate_user_id(user_id):
    if type(user_id) is not int or not 0 < user_id < 0xF0000000:
        raise ValueError("Select a non-owner user ID between 1 and 4026531839.")
    return user_id


def encode_pin(pin):
    if not isinstance(pin, str) or not pin.isascii() or not pin.isdecimal() or not 4 <= len(pin) <= 8:
        raise ValueError("PIN must contain 4–8 ASCII digits; quote it to preserve leading zeros.")
    return (len(pin) << 28) | int(pin)


def decode_pin(word):
    if word == NO_PIN:
        return None
    length, value = word >> 28, word & 0x0FFFFFFF
    if not 1 <= length <= 9 or value >= 10 ** length:
        raise ValueError("Lock returned an unsupported PIN encoding.")
    return str(value).zfill(length)


def public_user(user, redact=True):
    pin = decode_pin(user["pin_word"])
    return {
        "user_id": user["user_id"], "user_name": None,
        "has_pin": pin is not None,
        "pin": "REDACTED" if redact and pin is not None else pin,
        "enabled": not bool(user["flags"] & 0x10000),
        "type": user["flags"] & 0xFF, "flags": user["flags"],
        "fingerprint_count": user["finger_bits"].bit_count(),
    }


class UserResponse:
    """CRC-checked directory stream or one management acknowledgment."""

    def __init__(self, command, target=None):
        self.command = command ^ 0x80
        self.target = target
        self.buffer = bytearray()
        self.records = []
        self.total = None
        self.completed = False

    def feed(self, plaintext):
        if self.completed:
            return
        self.buffer.extend(plaintext)
        while self.buffer and not self.completed:
            if self.buffer[0] == 0:
                del self.buffer[0]
                continue
            if self.buffer[0] != 0x7F:
                raise ValueError("Invalid user response framing.")
            if len(self.buffer) < 3:
                return
            size = int.from_bytes(self.buffer[1:3], "little") + 3
            if not 6 <= size <= 256:
                raise ValueError("Invalid user response length.")
            if len(self.buffer) < size:
                return
            frame = self.buffer[:size]
            del self.buffer[:size]
            crc = 0
            for value in frame[3:-1]:
                crc = CRC8Table[crc ^ value]
            if crc != frame[-1]:
                raise ValueError("User response checksum failed.")
            if frame[3] != self.command:
                continue
            if frame[4]:
                raise ValueError(f"User command rejected by lock (status 0x{frame[4]:02x}).")
            if self.command == 0xC9:
                self._read_user(frame[4:-1])
            elif size != 6:
                raise ValueError("Unsupported user acknowledgment layout.")
            else:
                self.completed = True

    def _read_user(self, payload):
        if len(payload) not in (27, 29):
            raise ValueError("Unsupported user directory layout.")
        total, ordinal, uid, pin, flags, word16, fingers = struct.unpack_from("<6IH", payload, 1)
        if (total > 50 or self.total not in (None, total)
                or ordinal != len(self.records) + 1):
            raise ValueError("User directory count/sequence changed or records are missing.")
        if total == 0:
            if len(payload) != 27 or self.target is not None or any((uid, pin, flags, word16, fingers)):
                raise ValueError("Invalid empty user directory reply.")
            self.completed = True
            return
        if (uid in (0, 0xFFFFFFFF) or any(r["user_id"] == uid for r in self.records)
                or (self.target is not None and (total != 1 or uid != self.target))
                or len(payload) != (29 if flags & 0xFF == 3 else 27)):
            raise ValueError("User directory identity or layout mismatch.")
        decode_pin(pin)
        self.total = total
        self.records.append({
            "user_id": uid, "pin_word": pin, "flags": flags,
            "word16": word16, "finger_bits": fingers,
            "extra": int.from_bytes(payload[27:29], "little") if len(payload) == 29 else None,
        })
        self.completed = len(self.records) == total
