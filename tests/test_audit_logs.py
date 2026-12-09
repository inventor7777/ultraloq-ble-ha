"""Firmware-derived audit schema, framing, bounds and completion."""
from datetime import datetime
import importlib
from pathlib import Path
import struct
import sys
from types import ModuleType

package = ModuleType("audit_test")
package.__path__ = [str(Path(__file__).parents[1] / "custom_components/ultraloq_ble/utecio")]
sys.modules[package.__name__] = package
audit = importlib.import_module("audit_test.audit")


def frame(payload, command=0xCF):
    body = bytes([command]) + payload
    crc = 0
    for value in body:
        crc = audit.CRC8Table[crc ^ value]
    return b"\x7f" + (len(body) + 1).to_bytes(2, "little") + body + bytes([crc])


def record(limit=2, sequence=1, event=0x26, source=7, argument=0, timestamp=bytes.fromhex("5205116b")):
    return frame(b"\0" + struct.pack("<II", limit, sequence) + timestamp + bytes([event, source]) + struct.pack("<I", argument))


def must_fail(data):
    try:
        audit.AuditLogStream(2).feed(data)
    except ValueError:
        return
    raise AssertionError(f"Accepted malformed audit frame {data.hex()}")


assert audit.audit_request(2) == bytes.fromhex("ffffffffff0002000000")
assert audit.audit_request(2, datetime(2026, 12, 8, 16, 21, 18)) == bytes.fromhex("5205116bff0002000000")
for limit in (0, -1, 1025, True, "2"):
    try:
        audit.audit_request(limit)
    except ValueError:
        pass
    else:
        raise AssertionError(limit)
first = record()
second = record(sequence=2, event=0x27, source=42, argument=0x12345678)
padded = first + bytes(8) + second + bytes(8)
for chunk_size in (1, 7, 16, 32, len(padded)):
    stream = audit.AuditLogStream(2)
    for i in range(0, len(padded), chunk_size):
        stream.feed(padded[i:i + chunk_size])
    assert stream.completed and not stream.history_exhausted
    assert stream.records[0] == {
        "sequence": 1, "timestamp": "2026-12-08T16:21:18", "timestamp_raw": "5205116b",
        "event_code": 38, "event": "manual_lock", "source": 7, "argument": 0,
        "authentication_method": None, "user_id": None, "user_name": None,
        "raw": first[5:-1].hex(),
    }
    assert stream.records[1]["event"] == "unlocked"
    assert stream.records[1]["source"] == 42
    assert stream.records[1]["argument"] == 0x12345678
end = frame(b"\x05" + bytes(18))
for prefix in (b"", first + bytes(8)):
    stream = audit.AuditLogStream(2)
    stream.feed(prefix + end)
    assert stream.completed and stream.history_exhausted
    assert len(stream.records) == bool(prefix)
for i in range(len(first) + 1):
    stream = audit.AuditLogStream(2)
    stream.feed(first[:i])
    assert not stream.completed
for invalid in (first[:-1] + bytes([first[-1] ^ 1]), record(limit=3), record(sequence=2), frame(b"\x01"), frame(b"\x05"), frame(b"\0" + bytes(5)), b"\x7f\xff\xff", b"\x01"):
    must_fail(invalid)
stream = audit.AuditLogStream(2)
stream.feed(frame(b"\0\x02", command=0xD0) + first + bytes(8) + end)
assert stream.completed and len(stream.records) == 1
stream = audit.AuditLogStream(2)
stream.feed(record(event=0xFE, timestamp=bytes(4)))
assert stream.records[0]["event"] == "unknown" and stream.records[0]["event_code"] == 254
assert stream.records[0]["timestamp"] is None


# Firmware event paths, including source-specific state events and unknown sources.
for code, source, expected in (
    (0x10, 0x0E, "lockout_enabled"),
    (0x10, 0x0D, "unknown"),
    (0x21, 3, "unlock_authorized"),
    (0x22, 0, "unlock_denied"),
    (0x23, 3, "lock_authorized"),
    (0x24, 3, "lock_denied"),
    (0x25, 1, "unlock_blocked"),
    (0x26, 6, "auto_lock"),
    (0x26, 7, "manual_lock"),
    (0x26, 42, "locked"),
    (0x27, 7, "manual_unlock"),
    (0x27, 42, "unlocked"),
    (0xFE, 7, "unknown"),
):
    stream = audit.AuditLogStream(1)
    packet = record(limit=1, event=code, source=source, argument=12345)
    stream.feed(packet)
    result = stream.records[0]
    assert stream.completed
    assert result["event"] == expected, result
    assert (result["event_code"], result["source"], result["argument"]) == (code, source, 12345)
    assert result["raw"] == packet[5:-1].hex()


# User identity belongs to authorization records, not physical-state events.
for code, source, argument, method, uid in (
    (0x21, 0x80, 12345, "pin", 12345),
    (0x21, 0x81, 12345, "fingerprint", 12345),
    (0x23, 0x83, 0xF0000000, "bluetooth", 0xF0000000),
    (0x22, 0x80, 0xFFFFFFFF, "pin", None),
    (0x22, 0x81, 12345, "fingerprint", 12345),
    (0x24, 0x83, 0, "bluetooth", 0),
    (0x21, 0x82, 12345, "unknown", 12345),
    (0x21, 3, 12345, "unknown", 12345),
    (0x25, 1, 12345, "fingerprint", None),
    (0x26, 6, 0, None, None),
    (0x26, 7, 0, None, None),
    (0x27, 7, 0, None, None),
    (0x26, 0x81, 12345, None, None),
    (0xFE, 0x81, 12345, None, None),
):
    stream = audit.AuditLogStream(1)
    packet = record(limit=1, event=code, source=source, argument=argument)
    stream.feed(packet)
    result = stream.records[0]
    assert result["authentication_method"] == method, result
    assert result["user_id"] == uid, result
    assert (result["source"], result["argument"], result["raw"]) == (source, argument, packet[5:-1].hex())


# Cursor replies have a raw uint32 payload, without a status byte.
for cursor in (0, 255, 1024, 0xFFFFFFFF):
    stream = audit.AuditLogStream(1, response_command=0xCC)
    packet = frame(struct.pack("<I", cursor), command=0xCC)
    stream.feed(packet[:5])
    assert not stream.completed
    stream.feed(packet[5:])
    assert stream.completed and stream.cursor == cursor
try:
    audit.AuditLogStream(1, response_command=0xCC).feed(frame(b"\x01", command=0xCC))
except ValueError:
    pass
else:
    raise AssertionError("Accepted an unsupported cursor response")
