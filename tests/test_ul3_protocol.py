"""UL3-BT / SmartLockByBle protocol regressions from phone HCI captures."""

from __future__ import annotations

import asyncio
import ast
import datetime
import struct
from enum import Enum
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

ROOT = Path(__file__).parents[1]
DEVICE_SRC = (
    ROOT / "custom_components/ultraloq_ble/utecio/ble/device.py"
).read_text()
LOCK_SRC = (ROOT / "custom_components/ultraloq_ble/utecio/ble/lock.py").read_text()
INIT_SRC = (ROOT / "custom_components/ultraloq_ble/utecio/__init__.py").read_text()


# --- Source contracts ---
assert 'secret[:8]) + bytearray(b"Anviz.ut")' in DEVICE_SRC
assert '"UL3-BT": "SmartLockByBle"' in INIT_SRC
assert 'known_devices["SmartLockByBle"].admin_login = False' in INIT_SRC
assert "password_only=True" in LOCK_SRC
assert "BLECommandCode.SET_LOCK_STATUS" in LOCK_SRC
assert "auth_required=False" in LOCK_SRC
assert "bytes([mode.value])" in LOCK_SRC
assert "_ul3_payload_at_4" in DEVICE_SRC


class BleResponseCode(Enum):
    LOCK_STATUS = 208
    GET_LOCK_STATUS = 209
    GET_BATTERY = 195
    UNLOCK = 213
    BOLT_LOCK = 214
    SET_LOCK_STATUS = 210
    GET_SN = 222
    GET_MUTE = 211
    SET_MUTE = 212
    GET_MODEL = 221
    DOORSENSOR = 245
    SET_AUTOLOCK = 217
    GET_AUTOLOCK = 218
    SET_WORK_MODE = 32
    ADMIN_LOGIN = 160
    READ_TIME = 193
    WRITE_TIME = 194


def date_from_4bytes(byte_array: bytes):
    if byte_array is None or len(byte_array) < 4:
        return None
    value = struct.unpack("<I", byte_array[:4])[0]
    seconds = value & 63
    year = ((value >> 26) & 63) + 2000
    month = (value >> 22) & 15
    day = (value >> 17) & 31
    hour = (value >> 12) & 31
    minute = (value >> 6) & 63
    return datetime.datetime(year, month, day, hour, minute, seconds)


module = ast.parse(DEVICE_SRC)
response_cls = next(
    node
    for node in module.body
    if isinstance(node, ast.ClassDef) and node.name == "UtecBleResponse"
)

wanted_names = {
    "_parameter",
    "is_valid",
    "completed",
    "length",
    "data_len",
    "package_len",
    "package",
    "command",
    "success",
    "data",
    "_ul3_payload_at_4",
    "_read_response",
}
ordered = [
    node for node in response_cls.body if getattr(node, "name", None) in wanted_names
]

# device.py uses datetime.UTC (3.11+); polyfill for older test runners.
if not hasattr(datetime, "UTC"):
    datetime.UTC = datetime.timezone.utc  # type: ignore[attr-defined]


class UtecBleDeviceError(Exception):
    def __init__(self, *parts):
        super().__init__(" ".join(str(p) for p in parts))


ns: dict = {
    "BleResponseCode": BleResponseCode,
    "Any": object,
    "logger": MagicMock(),
    "BATTERY_LEVEL": {-1: "Depleted", 0: "Replace", 1: "Low", 2: "Medium", 3: "High"},
    "LOCK_MODE": {0: "Normal", 1: "Passage Mode", 2: "Lockout Mode"},
    "DOOR_STATUS": {0: "Open", 1: "Closed"},
    "DeviceLockStatus": SimpleNamespace(
        UNLOCKED=SimpleNamespace(value=1), LOCKED=SimpleNamespace(value=2)
    ),
    "datetime": datetime,
    "parse_autolock_response": lambda *a, **k: (-1, -1, None),
    "bytes_to_int2": lambda b: int.from_bytes(b[:2], "little"),
    "bytes_to_ascii": lambda b: "",
    "date_from_4bytes": date_from_4bytes,
    "UtecBleDeviceError": UtecBleDeviceError,
}
exec(compile(ast.Module(ordered, []), __file__, "exec"), ns)


class FakeResponse:
    _parameter = ns["_parameter"]
    is_valid = ns["is_valid"]
    completed = ns["completed"]
    length = ns["length"]
    data_len = ns["data_len"]
    package_len = ns["package_len"]
    package = ns["package"]
    command = ns["command"]
    success = ns["success"]
    data = ns["data"]
    _ul3_payload_at_4 = ns["_ul3_payload_at_4"]
    _read_response = ns["_read_response"]


def _device(**kwargs):
    base = dict(
        mac_uuid="AA:BB:CC:DD:EE:FF",
        name="Front door",
        battery=-1,
        calendar=None,
        device_time_offset=None,
        lock_mode=-1,
        door_status=-1,
        mute=False,
        sn="",
        autolock_time=-1,
        autolock_enabled=None,
        autolock_mode=-1,
        last_successful_communication=None,
        lock_status_has_mute=False,
        debug=MagicMock(),
        error=lambda exc: exc,
        capabilities=SimpleNamespace(bt264=False),
    )
    base.update(kwargs)
    return SimpleNamespace(**base)


# UL3 GET_BATTERY HCI frame: level High (3) at byte 4
device = _device()
resp = FakeResponse()
resp.buffer = bytearray.fromhex("7f0600c3030300000000000000000000")
resp.request = SimpleNamespace(command=SimpleNamespace(name="GET_BATTERY"), data=b"")
resp.device = device
assert resp.completed
assert resp.command is BleResponseCode.GET_BATTERY
assert resp.is_valid
assert resp.success
assert resp._ul3_payload_at_4
asyncio.run(resp._read_response())
assert device.battery == 3

# Classic U-Bolt GET_BATTERY: status 0 at [4], Medium (2) at [5]
device2 = _device(name="U-Bolt")
resp2 = FakeResponse()
resp2.buffer = bytearray.fromhex("7f0400c30002aa000000000000000000")
resp2.request = SimpleNamespace(command=SimpleNamespace(name="GET_BATTERY"), data=b"")
resp2.device = device2
assert resp2.success
assert not resp2._ul3_payload_at_4
asyncio.run(resp2._read_response())
assert device2.battery == 2

# UL3 READ_TIME HCI frame: 4-byte time starts at byte 4
device3 = _device()
resp3 = FakeResponse()
resp3.buffer = bytearray.fromhex("7f0600c16408fd6a5f00000000000000")
resp3.request = SimpleNamespace(command=SimpleNamespace(name="READ_TIME"), data=b"")
resp3.device = device3
assert resp3.command is BleResponseCode.READ_TIME
assert resp3.success
asyncio.run(resp3._read_response())
assert device3.calendar is not None

print("test_ul3_protocol OK")
