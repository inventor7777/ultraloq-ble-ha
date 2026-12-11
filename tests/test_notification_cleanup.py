"""Regression check for one DATA notification subscription per connection."""

import ast
import asyncio
from pathlib import Path
import runpy
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

source = (
    Path(__file__).parents[1] / "custom_components/ultraloq_ble/utecio/ble/device.py"
).read_text()
module = ast.parse(source)
device = next(
    node
    for node in module.body
    if isinstance(node, ast.ClassDef) and node.name == "UtecBleDevice"
)
send_requests = next(
    node
    for node in device.body
    if isinstance(node, ast.AsyncFunctionDef) and node.name == "send_requests"
)
request = next(
    node
    for node in module.body
    if isinstance(node, ast.ClassDef) and node.name == "UtecBleRequest"
)
get_response = next(
    node
    for node in request.body
    if isinstance(node, ast.AsyncFunctionDef) and node.name == "_get_response"
)
assert "start_notify" in ast.unparse(send_requests)
assert "stop_notify" in ast.unparse(send_requests)
assert "start_notify" not in ast.unparse(get_response)
assert "stop_notify" not in ast.unparse(get_response)
assert "Could not stop data notifications" in source


def test_write_without_response() -> None:
    """Check the Bleak call for both model paths, regardless of local variables."""
    codes = runpy.run_path(
        str(Path(__file__).parents[1] / "custom_components/ultraloq_ble/utecio/enums.py")
    )["BLECommandCode"]
    namespace = {
        "asyncio": asyncio,
        "BleakClient": object,
        "BLECommandCode": codes,
        "logger": MagicMock(),
        "_redacted_bytes": lambda value: "redacted",
        "_redacted_password": lambda value: "redacted",
        "RESPONSE_TIMEOUT_SECONDS": 1,
    }

    def response(request, device):
        event = asyncio.Event()
        event.set()
        return SimpleNamespace(response_completed=event, success=True, receive_error=None)

    namespace["UtecBleResponse"] = response
    exec(compile(ast.Module([get_response], []), __file__, "exec"), namespace)

    async def check():
        for admin_login in (True, False):
            device = SimpleNamespace(
                protocol=SimpleNamespace(notify_before_key=not admin_login),
                mac_uuid="AA:BB:CC:DD:EE:FF", uid="123", password="123456",
                _active_response=None,
            )
            request = SimpleNamespace(
                _data_factory=None, device=device, package=b"packet", aes_key=b"key",
                encrypted_package=lambda key: b"ciphertext", auth_required=True,
                command=codes.UNLOCK, uuid="data", delay_after=0, response_timeout=1,
                on_response=None,
            )
            client = SimpleNamespace(write_gatt_char=AsyncMock())
            await namespace["_get_response"](request, client)
            client.write_gatt_char.assert_awaited_once_with(
                "data", b"ciphertext", response=False
            )
            assert device._active_response is None

    asyncio.run(check())


if __name__ == "__main__":
    test_write_without_response()
