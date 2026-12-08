"""Captured manufacturer frames: checksum, framing and supported state fields."""

import importlib
import sys
from pathlib import Path
from types import ModuleType

package = ModuleType("advertisement_test")
package.__path__ = [str(Path(__file__).parents[1] / "custom_components/ultraloq_ble/utecio")]
sys.modules[package.__name__] = package
module = importlib.import_module("advertisement_test.advertisement")
parse = module.parse_advertisement

# Unmodified bytes from the December 8 captures, including the shorter E1 layout.
for frame, expected in (
    ("7f0800e102030000002fc0", (2, False)),
    ("7f0800e101030000002f99", (1, False)),
    ("7f0600e102030000f4", (2, False)),
    ("7f0c00e05205116b26070000000031", (2, True)),
    ("7f0c00e06606116b27070000000034", (1, True)),
    ("7f0c00e08d06116b270700000000ba", (1, True)),
):
    data = bytes.fromhex(frame)
    assert parse(data) == expected
    for length in range(len(data)):
        assert parse(data[:length]) is None
    assert parse(data + b"\0") is None
    for index in range(len(data)):
        damaged = bytearray(data)
        damaged[index] ^= 1
        assert parse(damaged) is None


def framed(command, payload):
    body = bytes([command]) + payload
    crc = 0
    for value in body:
        crc = module.CRC8Table[crc ^ value]
    return b"\x7f" + (len(body) + 1).to_bytes(2, "little") + body + bytes([crc])


# Firmware-derived fault fixtures, not captured from a jammed live lock.
for size in (4, 6):
    for bolt in (1, 2):
        for fault in (1, 255):
            payload = bytes([bolt, 3, fault]) + bytes(size - 3)
            assert parse(framed(0xE1, payload)) == (3, False)

for state in (0, 3, 255):
    assert parse(framed(0xE1, bytes([state, 3, 0, 0, 0, 47]))) is None
assert parse(framed(0xD0, bytes([2, 3, 0, 0, 0, 47]))) is None
assert parse(framed(0xE1, bytes([2, 3, 0]))) is None
for event, source in ((0x26, 6), (0x27, 8), (0x28, 7)):
    assert parse(framed(0xE0, bytes(4) + bytes([event, source]) + bytes(4))) is None
print("PASS: advertisement capture fixtures, invalid frames and unknown fields")
