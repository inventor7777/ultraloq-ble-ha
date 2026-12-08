"""Plaintext BT264 manufacturer frames verified against firmware and BLE captures."""

from .const import CRC8Table

MANUFACTURER_ID = 0x000D


def parse_advertisement(data: bytes) -> tuple[int, bool] | None:
    """Return (bolt state, is_event) for the verified E1/E0 layouts only."""
    if len(data) < 5 or data[0] != 0x7F:
        return None
    if int.from_bytes(data[1:3], "little") != len(data) - 3:
        return None
    crc = 0
    for value in data[3:-1]:
        crc = CRC8Table[crc ^ value]
    if crc != data[-1]:
        return None
    if data[3] == 0xE1 and len(data) in (9, 11):
        if data[4] in (1, 2):
            # The same fault getter forces D0 status to JAMMED in 02.34.
            return (3 if data[6] else data[4]), False
    # 02.34: timestamp[4], event, source, argument[4]; source 7 is the bolt path.
    if data[3] == 0xE0 and len(data) == 15 and data[9] == 7:
        state = {0x26: 2, 0x27: 1}.get(data[8])
        if state is not None:
            return state, True
    return None
