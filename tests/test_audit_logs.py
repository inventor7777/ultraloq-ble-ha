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


assert audit.audit_request(2) == bytes.fromhex("ffffffff000002000000")
assert audit.audit_request(2, datetime(2026, 12, 8, 16, 21, 18)) == bytes.fromhex("5205116b000002000000")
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
        "raw": first[5:-1].hex(),
    }
    assert stream.records[1]["event"] == "manual_unlock"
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
