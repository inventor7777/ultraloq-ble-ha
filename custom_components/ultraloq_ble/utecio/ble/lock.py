from collections.abc import Callable
import datetime

from .. import canonical_model
from ..audit import VERIFIED_AUDIT_MODELS, audit_request
from ..enums import BLECommandCode, DeviceLockStatus, DeviceLockWorkMode
from ..util import date_from_4bytes, date_to_4bytes, to_byte_array
from .device import (
    UtecBleDevice,
    UtecBleDeviceError,
    UtecBleNotFoundError,
    UtecBleRequest,
)

STATUS_SETTLE_SECONDS = 4


def build_autolock_payload(seconds: int, door_sensor: bool, enabled: bool) -> bytes:
    """Build the three-byte SET_AUTOLOCK payload."""

    if not 0 <= seconds <= 0xFFFF:
        raise ValueError("Auto-lock duration must be between 0 and 65535 seconds.")
    if not enabled:
        return bytes(3)
    return to_byte_array(seconds, 2) + bytes([not door_sensor])


def parse_autolock_hex(value: str) -> bytes:
    """Parse a manually supplied auto-lock payload."""

    value = value.strip()
    if value.lower().startswith("0x"):
        value = value[2:]
    try:
        payload = bytes.fromhex(value)
    except ValueError as err:
        raise ValueError("Manual payload must be valid hex.") from err
    if not payload:
        raise ValueError("Manual payload cannot be empty.")
    return payload


class UtecBleLock(UtecBleDevice):
    def __init__(
        self,
        uid: str,
        password: str,
        mac_uuid: str,
        device_name: str,
        wurx_uuid: str = "",
        device_model: str = "",
    ):
        super().__init__(
            uid=uid,
            password=password,
            mac_uuid=mac_uuid,
            wurx_uuid=wurx_uuid,
            device_name=device_name,
            device_model=device_model,
        )

    async def async_unlock(self, update: bool = True):
        self.require_command(BLECommandCode.UNLOCK)
        ok = await self.execute_requests(
            lambda: self.protocol.queue_control(
                self, BLECommandCode.UNLOCK, update, STATUS_SETTLE_SECONDS
            )
        )
        if ok and self.protocol.momentary_unlock:
            if self.lock_mode != DeviceLockWorkMode.PASSAGE.value:
                self.lock_status = DeviceLockStatus.LOCKED.value
        return ok

    async def async_lock(self, update: bool = True):
        if self.protocol.momentary_unlock and self.lock_mode == DeviceLockWorkMode.PASSAGE.value:
            return await self.async_set_workmode(DeviceLockWorkMode.NORMAL)
        self.require_command(BLECommandCode.BOLT_LOCK)
        return await self.execute_requests(
            lambda: self.protocol.queue_control(
                self, BLECommandCode.BOLT_LOCK, update, STATUS_SETTLE_SECONDS
            )
        )

    async def async_get_audit_logs(
        self, limit: int = 15, before=None
    ) -> dict:
        """Return a bounded read-only history transfer; never clear stored logs."""
        self.require_command(BLECommandCode.GET_AUDIT_LOG)
        verified = canonical_model(self.model) in VERIFIED_AUDIT_MODELS
        request = UtecBleRequest(
            BLECommandCode.GET_AUDIT_LOG, data=audit_request(limit, before),
            auth_required=False, response_timeout=60,
        )

        def queue():
            self.protocol.queue_login(self)
            self.add_request(request)

        if not await self.execute_requests(queue):
            raise UtecBleDeviceError("Audit request was not sent.")
        stream = request.response.audit
        if stream is None or not stream.completed:
            raise UtecBleDeviceError("Audit transfer did not complete.")
        return {
            "records": stream.records,
            "count": len(stream.records),
            "limit": limit,
            "history_exhausted": stream.history_exhausted,
            "limit_reached": len(stream.records) == limit,
            "firmware_verified_model": verified,
        }

    async def async_reboot(self) -> bool:
        self.require_command(BLECommandCode.REBOOT)
        return await self.execute_requests(
            lambda: self.add_request(UtecBleRequest(BLECommandCode.REBOOT))
        )

    async def async_set_mute(self, muted: bool) -> None:
        self.require_command(BLECommandCode.SET_MUTE)

        def queue():
            self.protocol.queue_login(self)
            self.add_request(UtecBleRequest(BLECommandCode.SET_MUTE, data=bytes([muted])))
            self.add_request(UtecBleRequest(BLECommandCode.GET_MUTE))

        await self.execute_requests(queue)
        if self.mute != muted:
            raise UtecBleDeviceError("Lock did not confirm the requested mute setting.")

    async def async_get_device_information(self) -> dict[str, dict[str, str]]:
        """Probe the protocol's supported information and collect individual failures."""
        self.calendar = None
        self.device_time_offset = None
        requests = []

        def queue():
            self.protocol.queue_information(self)
            requests.extend(self._requests)

        await self.execute_requests(queue, continue_on_error=True)
        responses = {}
        errors = {}
        for request in requests:
            key = request.command.name.lower()
            if request.error:
                errors[key] = str(request.error)
            elif not request.response.success:
                errors[key] = "Rejected by lock"
            elif request.command != BLECommandCode.ADMIN_LOGIN:
                responses[key] = request.response.data.hex()
        return {"responses": responses, "errors": errors}

    async def async_set_device_time(
        self, device_time: datetime.datetime | Callable[[], datetime.datetime]
    ) -> dict:
        self.require_command(BLECommandCode.WRITE_TIME)
        if isinstance(device_time, datetime.datetime):
            sent_time = device_time.replace(microsecond=0)
            write_data = date_to_4bytes(sent_time)
        else:
            sent_time = None

            def write_data() -> bytes:
                nonlocal sent_time
                sent_time = device_time().replace(microsecond=0)
                return date_to_4bytes(sent_time)

        write = UtecBleRequest(
            BLECommandCode.WRITE_TIME, data=write_data, delay_after=STATUS_SETTLE_SECONDS
        )
        verify = None

        def queue():
            nonlocal verify
            verify = self.protocol.queue_clock_write(self, write)

        self.calendar = None
        self.device_time_offset = None
        await self.execute_requests(queue)
        result = {
            "requested_time": sent_time.isoformat(),
            "payload": write.data.hex(),
            "status_response": verify.response.data.hex(),
        }
        if write.response.is_valid:
            result["write_response"] = write.response.data.hex()
        try:
            read_back = date_from_4bytes(verify.response.data[5:9])
        except ValueError as err:
            result["read_back_error"] = str(err)
        else:
            if read_back:
                result["read_back"] = read_back.isoformat()
            else:
                result["read_back_error"] = "LOCK_STATUS did not include device time"
        return result

    async def async_set_workmode(self, mode: DeviceLockWorkMode):
        if mode == DeviceLockWorkMode.PASSAGE and not self.capabilities.passage:
            raise ValueError(f"{self.name} does not support Passage mode.")
        if mode == DeviceLockWorkMode.LOCKOUT and not self.capabilities.lockout:
            raise ValueError(f"{self.name} does not support Lockout mode.")
        if mode not in (DeviceLockWorkMode.NORMAL, DeviceLockWorkMode.PASSAGE, DeviceLockWorkMode.LOCKOUT):
            raise ValueError("Invalid lock mode.")
        self.require_command(self.protocol.workmode_command)
        ok = await self.execute_requests(lambda: self.protocol.queue_workmode(self, mode))
        if ok and not self.protocol.reports_lock_state:
            self.lock_mode = mode.value
            self.lock_status = (
                DeviceLockStatus.UNLOCKED.value
                if mode == DeviceLockWorkMode.PASSAGE else DeviceLockStatus.LOCKED.value
            )
        return ok

    async def async_set_autolock(self, payload: bytes):
        self.require_command(BLECommandCode.SET_AUTOLOCK)
        if not payload:
            raise ValueError("Auto-lock payload cannot be empty.")

        def queue():
            self.protocol.queue_login(self)
            self.add_request(UtecBleRequest(BLECommandCode.SET_AUTOLOCK, data=payload))
            self.add_request(UtecBleRequest(BLECommandCode.GET_AUTOLOCK))

        return await self.execute_requests(queue)

    async def async_update_status(self, skip_if_busy: bool = False):
        self.debug("(%s) %s - Updating lock data...", self.mac_uuid, self.name)
        updated = await self.execute_requests(
            lambda: self.protocol.queue_status(self), skip_if_busy
        )
        if updated:
            if self.capabilities.needreadmodel and not self._model_info_queried:
                self._model_info_queried = True
                try:
                    await self.execute_requests(
                        lambda: self.add_request(UtecBleRequest(BLECommandCode.GET_MODEL))
                    )
                except (UtecBleDeviceError, UtecBleNotFoundError, TimeoutError) as err:
                    self.debug("Could not read identification from %s: %s", self.name, err)
            self.debug("(%s) %s - Update Successful.", self.mac_uuid, self.name)
        return updated
