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
PROTOCOL_SRC = (ROOT / "custom_components/ultraloq_ble/utecio/protocol.py").read_text()
INIT_SRC = (ROOT / "custom_components/ultraloq_ble/utecio/__init__.py").read_text()


def test_ul3_source_contracts() -> None:
    assert 'secret[:8]) + bytearray(b"Anviz.ut")' in PROTOCOL_SRC
    assert '"UL3-BT": "SmartLockByBle"' in INIT_SRC
    assert '"SmartLockByBle": UL3' in PROTOCOL_SRC
    assert "password_only=True" in PROTOCOL_SRC
    assert "Command.SET_LOCK_STATUS" in PROTOCOL_SRC
    assert "auth_required=False" in PROTOCOL_SRC
    assert "bytes([mode.value])" in PROTOCOL_SRC
    assert "protocol_for_model" in DEVICE_SRC
    assert "record_battery_read_failure" in DEVICE_SRC
    assert "BleResponseCode.GET_MODEL" in DEVICE_SRC
    assert "parse_model_response" in DEVICE_SRC
    assert "needreadmodel" in PROTOCOL_SRC
    assert "GET_MODEL" in PROTOCOL_SRC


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


if not hasattr(datetime, "UTC"):
    datetime.UTC = datetime.timezone.utc  # type: ignore[attr-defined]


class UtecBleDeviceError(Exception):
    def __init__(self, *parts):
        super().__init__(" ".join(str(p) for p in parts))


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
    "_read_response",
}
ordered = [
    node for node in response_cls.body if getattr(node, "name", None) in wanted_names
]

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
    "parse_autolock_response": lambda *a, **k: (-1, -1),
    "parse_model_response": lambda data: ("model", "00.00.0000"),
    "bytes_to_int2": lambda b: int.from_bytes(b[:2], "little"),
    "bytes_to_ascii": lambda b: "",
    "date_from_4bytes": date_from_4bytes,
    "UtecBleDeviceError": UtecBleDeviceError,
}
exec(compile(ast.Module(ordered, []), __file__, "exec"), ns)


class FakeResponse:
    users = None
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
    _read_response = ns["_read_response"]


def _device(*, ul3: bool = True, **kwargs):
    base = dict(
        mac_uuid="AA:BB:CC:DD:EE:FF",
        name="Front door",
        battery=-1,
        battery_read_failures=0,
        last_battery_read=None,
        calendar=None,
        device_time_offset=None,
        lock_mode=-1,
        door_status=-1,
        mute=False,
        sn="",
        reported_model="",
        firmware_version="",
        autolock_time=-1,
        autolock_mode=-1,
        last_successful_communication=None,
        lock_status_has_mute=False,
        protocol=SimpleNamespace(
            payload_only_commands={"GET_BATTERY", "READ_TIME"} if ul3 else set(),
            bt264_layout=False,
        ),
        debug=MagicMock(),
        error=lambda exc: exc,
        record_battery_read_success=None,
        record_battery_read_failure=None,
        capabilities=SimpleNamespace(bt264=False),
    )
    base.update(kwargs)
    device = SimpleNamespace(**base)

    def success(level: int) -> None:
        device.battery = level
        device.battery_read_failures = 0
        device.last_battery_read = datetime.datetime.now(datetime.UTC)

    def failure() -> None:
        device.battery_read_failures += 1
        if device.battery_read_failures >= 3:
            device.battery = -1

    device.record_battery_read_success = success
    device.record_battery_read_failure = failure
    return device


def test_ul3_battery_and_time_parsing() -> None:
    # UL3 GET_BATTERY: level High (3) at byte 4 (live package 7f0300c30303)
    device = _device(ul3=True)
    resp = FakeResponse()
    resp.buffer = bytearray.fromhex("7f0300c3030300000000000000000000")
    resp.request = SimpleNamespace(command=SimpleNamespace(name="GET_BATTERY"), data=b"")
    resp.device = device
    assert resp.completed
    assert resp.command is BleResponseCode.GET_BATTERY
    assert resp.is_valid
    assert resp.success
    assert resp.data == bytes.fromhex("03")
    asyncio.run(resp._read_response())
    assert device.battery == 3
    assert device.last_battery_read is not None

    # UL3 Replace/Critical (0) must still parse byte 4 as level, not as status0
    device0 = _device(ul3=True)
    resp0 = FakeResponse()
    resp0.buffer = bytearray.fromhex("7f0300c300aa00000000000000000000")
    resp0.request = SimpleNamespace(command=SimpleNamespace(name="GET_BATTERY"), data=b"")
    resp0.device = device0
    assert resp0.success
    assert resp0.data == bytes.fromhex("00")
    asyncio.run(resp0._read_response())
    assert device0.battery == 0

    # Classic U-Bolt GET_BATTERY: status 0 at [4], Medium (2) at [5]
    device2 = _device(ul3=False, name="U-Bolt")
    resp2 = FakeResponse()
    resp2.buffer = bytearray.fromhex("7f0400c30002aa000000000000000000")
    resp2.request = SimpleNamespace(command=SimpleNamespace(name="GET_BATTERY"), data=b"")
    resp2.device = device2
    assert resp2.success
    assert resp2.data == bytes.fromhex("02")
    asyncio.run(resp2._read_response())
    assert device2.battery == 2

    # UL3 READ_TIME: 4-byte time starts at byte 4
    device3 = _device(ul3=True)
    resp3 = FakeResponse()
    resp3.buffer = bytearray.fromhex("7f0600c16408fd6a5f00000000000000")
    resp3.request = SimpleNamespace(command=SimpleNamespace(name="READ_TIME"), data=b"")
    resp3.device = device3
    assert resp3.command is BleResponseCode.READ_TIME
    assert resp3.success
    assert resp3.data == bytes.fromhex("6408fd6a")
    asyncio.run(resp3._read_response())
    assert device3.calendar is not None

    # An ACK-sized frame cannot supply a four-byte clock value.
    short_device = _device(ul3=True)
    short = FakeResponse()
    short.buffer = bytearray.fromhex("7f0300c100aa00000000000000000000")
    short.request = SimpleNamespace(command=SimpleNamespace(name="READ_TIME"), data=b"")
    short.device = short_device
    assert not short.success
    asyncio.run(short._read_response())
    assert short_device.calendar is None
    assert short_device.last_successful_communication is None

    # Optional GET_BATTERY failures clear stale level after limit
    fail_device = _device(ul3=True, battery=3)
    fail_device.record_battery_read_failure()
    fail_device.record_battery_read_failure()
    assert fail_device.battery == 3
    fail_device.record_battery_read_failure()
    assert fail_device.battery == -1


if __name__ == "__main__":
    test_ul3_source_contracts()
    test_ul3_battery_and_time_parsing()
    print("test_ul3_protocol OK")
