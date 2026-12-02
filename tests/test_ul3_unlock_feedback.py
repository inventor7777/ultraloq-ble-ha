"""Exercise the real entity action handlers without requiring Home Assistant."""

import ast
import asyncio
from pathlib import Path
import runpy
from types import MethodType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

ROOT = Path(__file__).parents[1] / "custom_components/ultraloq_ble"
enums = runpy.run_path(str(ROOT / "utecio/enums.py"))
status = enums["DeviceLockStatus"]
mode = enums["DeviceLockWorkMode"]
entity = next(
    node for node in ast.parse((ROOT / "lock.py").read_text()).body
    if isinstance(node, ast.ClassDef) and node.name == "UtecLock"
)
handlers = [
    node for node in entity.body
    if getattr(node, "name", None) in {"async_unlock", "async_lock"}
]


async def _check_feedback(new_action: str, pending_command: bool = False) -> None:
    timers = asyncio.Queue()

    async def sleep(seconds):
        assert seconds == 8
        resume = asyncio.Event()
        timers.put_nowait(resume)
        await resume.wait()

    namespace = {
        "asyncio": SimpleNamespace(sleep=sleep),
        "DeviceLockStatus": status, "DeviceLockWorkMode": mode,
        "UtecBleDeviceError": RuntimeError, "UtecBleNotFoundError": LookupError,
        "HomeAssistantError": RuntimeError,
    }
    exec(compile(ast.Module(handlers, []), __file__, "exec"), namespace)
    lock = SimpleNamespace(
        capabilities=SimpleNamespace(admin_login=False),
        lock_mode=mode.NORMAL.value, lock_status=status.LOCKED.value,
        async_unlock=AsyncMock(), async_lock=AsyncMock(),
    )
    obj = SimpleNamespace(
        lock=lock, _ul3_unlock_feedback_token=0,
        _schedule_transition_timeout=MagicMock(), async_write_ha_state=MagicMock(),
        _notify_lock_state_listeners=MagicMock(),
    )

    def sync():
        obj._attr_is_locked = lock.lock_status == status.LOCKED.value

    obj._sync_state_from_lock = MagicMock(side_effect=sync)
    for name in ("async_unlock", "async_lock"):
        setattr(obj, name, MethodType(namespace[name], obj))

    first = asyncio.create_task(obj.async_unlock())
    first_timer = await timers.get()
    assert obj._attr_is_locked is False
    second = None
    pending = asyncio.Event()
    started = asyncio.Event()
    second_timer = None
    if new_action == "passage":
        lock.lock_mode = mode.PASSAGE.value
        lock.lock_status = status.UNLOCKED.value
    else:
        action = f"async_{new_action}"
        if pending_command:
            async def backend():
                started.set()
                await pending.wait()

            setattr(lock, action, AsyncMock(side_effect=backend))
        second = asyncio.create_task(getattr(obj, action)())
        if pending_command:
            await started.wait()
        elif action == "async_unlock":
            second_timer = await timers.get()
        else:
            await second

    before = (obj._sync_state_from_lock.call_count, obj.async_write_ha_state.call_count)
    first_timer.set()
    await first
    if new_action == "passage":
        assert lock.lock_status == status.UNLOCKED.value
        assert obj._attr_is_locked is False
    else:
        assert before == (
            obj._sync_state_from_lock.call_count, obj.async_write_ha_state.call_count
        )
        if new_action == "unlock":
            assert obj._attr_is_locked is False
        pending.set()
        if pending_command and new_action == "unlock":
            second_timer = await timers.get()
        if second_timer is not None:
            second_timer.set()
        await second
        assert obj._attr_is_locked is True


def test_stale_unlock_feedback() -> None:
    for action, pending in (
        ("unlock", False), ("unlock", True),
        ("lock", False), ("lock", True), ("passage", False),
    ):
        asyncio.run(asyncio.wait_for(_check_feedback(action, pending), timeout=1))


if __name__ == "__main__":
    test_stale_unlock_feedback()
