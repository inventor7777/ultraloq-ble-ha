import asyncio
from collections.abc import Callable
import datetime
from time import monotonic

from .. import canonical_model
from ..audit import (
    AUDIT_PAGE_SIZE,
    MAX_AUDIT_RECORDS,
    VERIFIED_AUDIT_MODELS,
    audit_request,
)
from ..const import CRC8Table
from ..enums import BLECommandCode, DeviceLockStatus, DeviceLockWorkMode
from ..util import date_from_4bytes, date_to_4bytes, to_byte_array
from .device import (
    UtecBleAuthenticationError,
    UtecBleDevice,
    UtecBleDeviceError,
    UtecBleNotFoundError,
    UtecBleRequest,
)

STATUS_SETTLE_SECONDS = 4
MODEL_INFO_RETRY_SECONDS = 300
SETUP_OPTIONAL_READ_TIMEOUT_SECONDS = 3
SETUP_VALIDATION_TIMEOUT_SECONDS = 60
SETUP_OPTIONAL_BUDGET_SECONDS = 20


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
        # Retain user-operation ownership across reconnects for permission recovery.
        self._user_management_lock = asyncio.Lock()

    async def async_validate_credentials(self):
        """Authenticate and read state without unlocking, provisioning or writing."""
        login = UtecBleRequest(
            BLECommandCode.ADMIN_LOGIN, auth_required=True,
            password_only=self.protocol.login_password_only,
        )
        read = UtecBleRequest(
            self.protocol.validation_read_command,
            auth_required=False,
        )

        optional_reads = []

        def queue():
            self.protocol.queue_information(self)
            information = list(self._requests)
            self._requests.clear()
            self.add_request(login)
            self.add_request(read)
            seen = {login.command, read.command}
            for request in information:
                if request.command in seen:
                    continue
                seen.add(request.command)
                request.optional = True
                request.response_timeout = SETUP_OPTIONAL_READ_TIMEOUT_SECONDS
                optional_reads.append(request)
                self.add_request(request)

        def valid_frame(request):
            response = getattr(request, "response", None)
            if response is None:
                return False
            frame = response.package
            if not response.is_valid or len(frame) < 6 or frame[0] != 0x7F:
                return False
            if len(frame) != int.from_bytes(frame[1:3], "little") + 3:
                return False
            crc = 0
            for value in frame[3:-1]:
                crc = CRC8Table[crc ^ value]
            return crc == frame[-1]

        validated = False

        def validate_readback():
            nonlocal validated
            if not all(valid_frame(request) and request.response.success for request in (login, read)):
                raise UtecBleDeviceError("Lock did not confirm authentication and readback")
            if read.command == BLECommandCode.GET_BATTERY:
                if self.battery not in range(4):
                    raise UtecBleDeviceError("Lock returned an unsupported battery reply")
            elif self.lock_status not in (1, 2, 3):
                raise UtecBleDeviceError("Lock returned an unsupported status reply")
            validated = True
            deadline.reschedule(asyncio.get_running_loop().time() + SETUP_OPTIONAL_BUDGET_SECONDS)

        read.on_response = validate_readback
        try:
            async with asyncio.timeout(SETUP_VALIDATION_TIMEOUT_SECONDS) as deadline:
                await self.execute_requests(queue)
        except TimeoutError:
            if not validated:
                raise
            self.debug("Initial optional reads timed out for %s; retaining validated state", self.name)
        except UtecBleDeviceError as err:
            if valid_frame(login) and not login.response.success:
                raise UtecBleAuthenticationError("Lock rejected the user ID or PIN") from err
            raise
        if not validated:
            raise UtecBleDeviceError("Lock did not confirm authentication and readback")
        for request in optional_reads:
            if request.command == BLECommandCode.GET_MODEL:
                self._model_info_queried = (
                    request.error is None
                    and valid_frame(request)
                    and request.response.success
                    and bool(self.reported_model and self.firmware_version)
                )
                self._model_info_retry_at = monotonic() + MODEL_INFO_RETRY_SECONDS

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

    async def async_get_users(self, redact: bool = True):
        from .users import get_users

        async with self._user_management_lock:
            return await get_users(self, redact)

    async def async_set_user_pin(self, user_id: int, pin: str | None, redact: bool = True):
        from .users import set_user_pin

        async with self._user_management_lock:
            return await set_user_pin(self, user_id, pin, redact)

    async def async_get_audit_logs(
        self, limit: int = 15, before=None
    ) -> dict:
        """Return a bounded read-only history transfer; never clear stored logs."""
        self.require_command(BLECommandCode.GET_AUDIT_LOG)
        verified = canonical_model(self.model) in VERIFIED_AUDIT_MODELS
        payload = audit_request(limit, before)

        async def execute(requests):
            def queue():
                self.protocol.queue_login(self)
                for request in requests:
                    self.add_request(request)

            if not await self.execute_requests(queue):
                raise UtecBleDeviceError("Audit request was not sent.")
            if any(r.response.audit is None or not r.response.audit.completed for r in requests):
                raise UtecBleDeviceError("Audit transfer did not complete.")

        if limit <= AUDIT_PAGE_SIZE and before is None:
            request = UtecBleRequest(
                BLECommandCode.GET_AUDIT_LOG, data=payload,
                auth_required=False, response_timeout=60,
            )
            await execute([request])
            records = request.response.audit.records
            exhausted = request.response.audit.history_exhausted
        else:
            self.require_command(BLECommandCode.GET_AUDIT_CURSOR)
            records = []
            exhausted = False
            snapshot = None
            target = None
            anchor = int.from_bytes(payload[:4], "little")

            def cursor_request(value):
                return UtecBleRequest(
                    BLECommandCode.GET_AUDIT_CURSOR,
                    data=value.to_bytes(4, "little"), auth_required=False,
                )

            while len(records) < limit and not exhausted:
                newest = cursor_request(0xFFFFFFFF)
                start = newest if anchor == 0xFFFFFFFF else cursor_request(anchor)
                older = cursor_request(anchor - 1) if records and anchor else None
                end = cursor_request(0xFFFFFFFF)
                plan = {}

                def page_payload():
                    latest = newest.response.audit.cursor
                    if snapshot is not None and (latest != snapshot or start.response.audit.cursor == 0xFFFFFFFF):
                        raise UtecBleDeviceError("Audit history changed during pagination; retry the action.")
                    cursor = start.response.audit.cursor
                    desired = cursor if target is None else target
                    floor = max(0, latest - MAX_AUDIT_RECORDS + 1)
                    if latest == 0xFFFFFFFF or cursor == 0xFFFFFFFF:
                        plan.update(cursor=cursor, skip=0, forward=False, floor=0)
                        return anchor.to_bytes(4, "little") + audit_request(1)[4:]
                    candidates = [(anchor, cursor)]
                    if older is not None:
                        candidates.append((anchor - 1, older.response.audit.cursor))
                    backwards = [(value, index) for value, index in candidates
                                 if index != 0xFFFFFFFF and floor <= desired <= index
                                 and index - desired < AUDIT_PAGE_SIZE]
                    if backwards:
                        value, cursor = min(backwards, key=lambda item: item[1])
                        skip = cursor - desired
                        count = min(AUDIT_PAGE_SIZE, skip + limit - len(records), cursor - floor + 1)
                        forward = False
                    else:
                        forwards = [(value, index) for value, index in candidates
                                    if index != 0xFFFFFFFF and floor <= index <= desired
                                    and desired - index < AUDIT_PAGE_SIZE]
                        if not forwards:
                            raise UtecBleDeviceError(
                                "Firmware cannot expose the next audit page without a gap "
                                "(timestamp collision or clock change); refusing to omit records."
                            )
                        value, cursor = min(forwards, key=lambda item: item[1])
                        count = desired - cursor + 1
                        skip = 0
                        forward = True
                    plan.update(cursor=cursor, skip=skip, forward=forward, floor=floor)
                    return value.to_bytes(4, "little") + bytes([0xFF, int(forward)]) + count.to_bytes(4, "little")

                request = UtecBleRequest(
                    BLECommandCode.GET_AUDIT_LOG, data=page_payload,
                    auth_required=False, response_timeout=60,
                )
                queries = [newest]
                if start is not newest:
                    queries.append(start)
                if older is not None:
                    queries.append(older)
                await execute([*queries, request, end])
                latest = newest.response.audit.cursor
                if end.response.audit.cursor != latest:
                    raise UtecBleDeviceError("Audit history changed during pagination; retry the action.")
                snapshot = latest
                stream = request.response.audit
                page = stream.records
                # The firmware's index-zero shortcut ignores an anchor older than its first record.
                if (target is None and before is not None and plan["cursor"] == 0 and page
                        and int.from_bytes(bytes.fromhex(page[0]["timestamp_raw"]), "little") > anchor):
                    exhausted = True
                    break
                if plan["forward"]:
                    if len(page) != stream.limit:
                        raise UtecBleDeviceError("Audit history ended inside a cursor-verified page.")
                    page = list(reversed(page))
                    next_index = plan["cursor"] - 1
                else:
                    next_index = plan["cursor"] - len(page)
                    page = page[plan["skip"]:]
                if not page and not stream.history_exhausted:
                    raise UtecBleDeviceError("Audit pagination made no progress.")
                for record in page[:limit - len(records)]:
                    records.append({**record, "sequence": len(records) + 1})
                exhausted = stream.history_exhausted or next_index < plan["floor"]
                target = next_index
                if page:
                    anchor = int.from_bytes(bytes.fromhex(page[-1]["timestamp_raw"]), "little")
        return {
            "records": records,
            "count": len(records),
            "limit": limit,
            "history_exhausted": exhausted,
            "limit_reached": len(records) == limit,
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
            # A retried handshake replaces the previous attempt's unanswered requests.
            requests[:] = self._requests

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
            if (
                self.capabilities.needreadmodel
                and not self._model_info_queried
                and monotonic() >= self._model_info_retry_at
            ):
                self._model_info_retry_at = monotonic() + MODEL_INFO_RETRY_SECONDS
                try:
                    self._model_info_queried = await self.execute_requests(
                        lambda: self.add_request(UtecBleRequest(BLECommandCode.GET_MODEL))
                    )
                except (UtecBleDeviceError, UtecBleNotFoundError, TimeoutError) as err:
                    self.debug("Could not read identification from %s: %s", self.name, err)
            self.debug("(%s) %s - Update Successful.", self.mac_uuid, self.name)
        return updated
