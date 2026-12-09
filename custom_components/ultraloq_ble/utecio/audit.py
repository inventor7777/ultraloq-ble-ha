"""Bounded 0x4F audit reader from original U-Bolt firmware 02.34.0020."""

import struct

from .const import CRC8Table
from .util import date_from_4bytes, date_to_4bytes

MAX_AUDIT_RECORDS = 1024
AUDIT_PAGE_SIZE = 10
VERIFIED_AUDIT_MODELS = frozenset({"U-Bolt", "U-Bolt-Pro"})

# Request authorization is logged before motor operation; it is not bolt feedback.
AUDIT_EVENT_NAMES = {
    0x21: "unlock_authorized",
    0x22: "unlock_denied",
    0x23: "lock_authorized",
    0x24: "lock_denied",
    0x25: "unlock_blocked",
    0x26: "locked",
    0x27: "unlocked",
}
# These source meanings are specific to the physical-state event paths in 02.34.
AUDIT_STATE_EVENT_NAMES = {
    (0x10, 0x0E): "lockout_enabled",
    (0x26, 6): "auto_lock",
    (0x26, 7): "manual_lock",
    (0x27, 7): "manual_unlock",
}
# Wire values from the initialized source table, not unflagged source indices.
AUDIT_AUTH_METHODS = {0x80: "pin", 0x81: "fingerprint", 0x83: "bluetooth"}


def audit_request(limit: int, before=None) -> bytes:
    """Read newest first, using an inclusive packed lock-local time anchor."""
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_AUDIT_RECORDS:
        raise ValueError(f"Audit limit must be between 1 and {MAX_AUDIT_RECORDS}.")
    anchor = date_to_4bytes(before) if before is not None else b"\xff" * 4
    # Include every nonzero event; the firmware default omits stored 0x10 events.
    return anchor + b"\xff\x00" + struct.pack("<I", limit)


class AuditLogStream:
    """Collect complete CRC-checked CF frames, not just the first notification."""

    def __init__(self, limit: int, response_command: int = 0xCF):
        audit_request(limit)
        self.limit = limit
        self.response_command = response_command
        self.cursor = None
        self.records = []
        self.buffer = bytearray()
        self.completed = False
        self.history_exhausted = False

    def feed(self, plaintext: bytes) -> None:
        """Consume decrypted notification chunks, including AES zero padding."""
        if self.completed:
            return
        self.buffer.extend(plaintext)
        while self.buffer and not self.completed:
            # Each firmware packet is padded to an AES block boundary.
            if self.buffer[0] == 0:
                del self.buffer[0]
                continue
            if self.buffer[0] != 0x7F:
                raise ValueError("Invalid audit response framing.")
            if len(self.buffer) < 3:
                return
            size = int.from_bytes(self.buffer[1:3], "little") + 3
            if not 6 <= size <= 256:
                raise ValueError("Invalid audit response length.")
            if len(self.buffer) < size:
                return
            frame = bytes(self.buffer[:size])
            del self.buffer[:size]
            crc = 0
            for value in frame[3:-1]:
                crc = CRC8Table[crc ^ value]
            if crc != frame[-1]:
                raise ValueError("Audit response checksum failed.")
            if frame[3] != self.response_command:
                continue  # Unsolicited state notifications can share this connection.
            if self.response_command == 0xCC:
                if len(frame) != 9:
                    raise ValueError("Unsupported audit cursor response; expected a 9-byte CC frame.")
                self.cursor = int.from_bytes(frame[4:8], "little")
                self.completed = True
                return
            status = frame[4]
            if status == 5 and len(frame) == 24 and frame[5:-1] == bytes(18):
                self.history_exhausted = self.completed = True
                return
            if status != 0:
                raise ValueError(f"Audit command rejected by lock (status 0x{status:02x}).")
            if len(frame) != 24:
                raise ValueError("Unsupported audit record layout; expected a 24-byte CF frame.")
            requested_count, sequence = struct.unpack_from("<II", frame, 5)
            if requested_count != self.limit or sequence != len(self.records) + 1:
                raise ValueError("Audit record sequence/count mismatch; transfer is incomplete or incompatible.")
            raw_time = frame[13:17]
            try:
                timestamp = date_from_4bytes(raw_time).isoformat()
            except ValueError:
                timestamp = None
            event, source = frame[17:19]
            argument = int.from_bytes(frame[19:23], "little")
            authentication_method = None
            user_id = None
            if 0x21 <= event <= 0x24:
                authentication_method = AUDIT_AUTH_METHODS.get(source, "unknown")
                user_id = argument if argument != 0xFFFFFFFF else None
            elif event == 0x25:
                # The lockout branch sends the source index directly, without its table flag.
                authentication_method = AUDIT_AUTH_METHODS.get(source | 0x80, "unknown")
            self.records.append({
                "sequence": sequence,
                "timestamp": timestamp,
                "timestamp_raw": raw_time.hex(),
                "event_code": event,
                "event": AUDIT_STATE_EVENT_NAMES.get(
                    (event, source), AUDIT_EVENT_NAMES.get(event, "unknown")
                ),
                "source": source,
                "argument": argument,
                "authentication_method": authentication_method,
                "user_id": user_id,
                "user_name": None,
                "raw": frame[5:-1].hex(),
            })
            self.completed = sequence == self.limit
