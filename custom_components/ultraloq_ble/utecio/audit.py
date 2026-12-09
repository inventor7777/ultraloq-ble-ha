"""Bounded 0x4F audit reader from original U-Bolt firmware 02.34.0020."""

import struct

from .const import CRC8Table
from .util import date_from_4bytes, date_to_4bytes

MAX_AUDIT_RECORDS = 1024
VERIFIED_AUDIT_MODELS = frozenset({"U-Bolt", "U-Bolt-Pro"})


def audit_request(limit: int, before=None) -> bytes:
    """Read newest first, using an inclusive packed lock-local time anchor."""
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_AUDIT_RECORDS:
        raise ValueError(f"Audit limit must be between 1 and {MAX_AUDIT_RECORDS}.")
    anchor = date_to_4bytes(before) if before is not None else b"\xff" * 4
    # Filter zero means 0x0f in the firmware; direction zero walks older records.
    return anchor + b"\x00\x00" + struct.pack("<I", limit)


class AuditLogStream:
    """Collect complete CRC-checked CF frames, not just the first notification."""

    def __init__(self, limit: int):
        audit_request(limit)
        self.limit = limit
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
            if frame[3] != 0xCF:
                continue  # Unsolicited state notifications can share this connection.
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
            self.records.append({
                "sequence": sequence,
                "timestamp": timestamp,
                "timestamp_raw": raw_time.hex(),
                "event_code": event,
                "event": {0x26: "manual_lock", 0x27: "manual_unlock"}.get(event, "unknown"),
                "source": source,
                "argument": int.from_bytes(frame[19:23], "little"),
                "raw": frame[5:-1].hex(),
            })
            self.completed = sequence == self.limit
