from collections.abc import Callable
import datetime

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

    def _add_admin_login(self) -> None:
        """Queue ADMIN_LOGIN when the model requires a login session."""

        if self.capabilities.admin_login:
            self.add_request(
                UtecBleRequest(BLECommandCode.ADMIN_LOGIN, auth_required=True)
            )

    def _status_auth_required(self) -> bool:
        """UL3-style locks authenticate each command instead of logging in first."""

        return not self.capabilities.admin_login


    def _add_ul3_session_reads(self) -> None:
        """Queue UL3 post-login reads used by the official app (battery/time)."""

        self.add_request(
            UtecBleRequest(
                BLECommandCode.ADMIN_LOGIN,
                auth_required=True,
                password_only=True,
                optional=True,
            )
        )
        self.add_request(
            UtecBleRequest(BLECommandCode.GET_BATTERY, auth_required=False, optional=True)
        )
        self.add_request(
            UtecBleRequest(BLECommandCode.READ_TIME, auth_required=False, optional=True)
        )

    def _wants_status_followup(self) -> bool:
        """UL3 ignores LOCK_STATUS; official app only sends UNLOCK/BOLT_LOCK."""

        return self.capabilities.admin_login


    async def async_unlock(self, update: bool = True):
        def queue():
            self._add_admin_login()
            # Official UL3 app sends unauth GET_LOCK_STATUS (0x51) before UNLOCK.
            if not self.capabilities.admin_login:
                self.add_request(
                    UtecBleRequest(
                        BLECommandCode.GET_LOCK_STATUS,
                        auth_required=False,
                        optional=True,
                    )
                )
            self.add_request(
                UtecBleRequest(
                    BLECommandCode.UNLOCK,
                    auth_required=True,
                    delay_after=STATUS_SETTLE_SECONDS if update else 0,
                )
            )
            if update and not self.capabilities.admin_login:
                self._add_ul3_session_reads()
            if update and self._wants_status_followup():
                self.add_request(UtecBleRequest(BLECommandCode.LOCK_STATUS))

        ok = await self.execute_requests(queue)
        # UL3 electronic unlock is momentary unless Passage mode is active.
        # UNLOCK ack handler may set UNLOCKED; revert rest-state here for non-Passage.
        if ok and not self.capabilities.admin_login:
            if self.lock_mode != DeviceLockWorkMode.PASSAGE.value:
                self.lock_status = DeviceLockStatus.LOCKED.value
        return ok

    async def async_lock(self, update: bool = True):
        # UL3 lever: leaving Passage is the practical "lock" action.
        if (
            not self.capabilities.admin_login
            and self.lock_mode == DeviceLockWorkMode.PASSAGE.value
        ):
            return await self.async_set_workmode(DeviceLockWorkMode.NORMAL)

        def queue():
            self._add_admin_login()
            if not self.capabilities.admin_login:
                self.add_request(
                    UtecBleRequest(
                        BLECommandCode.GET_LOCK_STATUS,
                        auth_required=False,
                        optional=True,
                    )
                )
            self.add_request(
                UtecBleRequest(
                    BLECommandCode.BOLT_LOCK,
                    auth_required=True,
                    delay_after=STATUS_SETTLE_SECONDS if update else 0,
                )
            )
            if update and not self.capabilities.admin_login:
                self._add_ul3_session_reads()
            if update and self._wants_status_followup():
                self.add_request(UtecBleRequest(BLECommandCode.LOCK_STATUS))

        return await self.execute_requests(queue)

    async def async_reboot(self) -> bool:
        return await self.execute_requests(
            lambda: self.add_request(UtecBleRequest(BLECommandCode.REBOOT))
        )

    async def async_set_mute(self, muted: bool) -> None:
        """Set mute and read the actual setting back in the same connection."""

        if not self.capabilities.mutemode:
            raise ValueError(f"{self.name} does not support mute.")

        def queue():
            self.add_request(UtecBleRequest(BLECommandCode.ADMIN_LOGIN))
            self.add_request(
                UtecBleRequest(BLECommandCode.SET_MUTE, data=bytes([muted]))
            )
            self.add_request(UtecBleRequest(BLECommandCode.GET_MUTE))

        await self.execute_requests(queue)
        if self.mute != muted:
            raise UtecBleDeviceError("Lock did not confirm the requested mute setting.")

    async def async_get_device_information(self) -> dict[str, dict[str, str]]:
        """Probe supported information without aborting after one failure."""

        commands = (
            [BLECommandCode.ADMIN_LOGIN, BLECommandCode.LOCK_STATUS]
            if self.capabilities.admin_login
            else [BLECommandCode.LOCK_STATUS]
        )
        if not self.capabilities.bt264:
            commands.extend(
                (BLECommandCode.GET_LOCK_STATUS, BLECommandCode.GET_BATTERY)
            )
        if self.capabilities.autolock:
            commands.append(BLECommandCode.GET_AUTOLOCK)
        if self.capabilities.mutemode:
            commands.append(BLECommandCode.GET_MUTE)
        if self.capabilities.havesn:
            commands.append(BLECommandCode.GET_SN)
        if self.capabilities.needreadmodel:
            commands.append(BLECommandCode.GET_MODEL)
        if not self.capabilities.bt264:
            commands.append(BLECommandCode.READ_TIME)
        if self.capabilities.doorsensor:
            commands.append(BLECommandCode.DOORSENSOR)

        self.calendar = None
        self.device_time_offset = None
        status_auth = self._status_auth_required()
        requests = []
        for command in commands:
            if command == BLECommandCode.ADMIN_LOGIN:
                requests.append(
                    UtecBleRequest(command, auth_required=True)
                )
            else:
                requests.append(
                    UtecBleRequest(command, auth_required=status_auth)
                )

        def queue() -> None:
            for request in requests:
                self.add_request(request)

        await self.execute_requests(queue, continue_on_error=True)
        responses: dict[str, str] = {}
        errors: dict[str, str] = {}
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
        """Set the lock's local clock and attempt to read it back."""

        if isinstance(device_time, datetime.datetime):
            sent_time = device_time.replace(microsecond=0)
            write_data = date_to_4bytes(sent_time)
        else:
            sent_time = None

            def write_data() -> bytes:
                nonlocal sent_time
                sent_time = device_time().replace(microsecond=0)
                return date_to_4bytes(sent_time)

        login = (
            UtecBleRequest(BLECommandCode.ADMIN_LOGIN, auth_required=True)
            if self.capabilities.admin_login
            else None
        )
        write = UtecBleRequest(
            BLECommandCode.WRITE_TIME,
            data=write_data,
            delay_after=STATUS_SETTLE_SECONDS,
        )
        # UL3 ignores LOCK_STATUS; verify with the app's READ_TIME session instead.
        if self.capabilities.admin_login:
            verify = UtecBleRequest(
                BLECommandCode.LOCK_STATUS,
                auth_required=self._status_auth_required(),
            )
            session_login = None
        else:
            session_login = UtecBleRequest(
                BLECommandCode.ADMIN_LOGIN,
                auth_required=True,
                password_only=True,
                optional=True,
            )
            verify = UtecBleRequest(
                BLECommandCode.READ_TIME, auth_required=False
            )

        def queue() -> None:
            for request in (login, write, session_login, verify):
                if request is not None:
                    self.add_request(request)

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
        if not self.capabilities.admin_login:
            if self.calendar:
                result["read_back"] = self.calendar.isoformat()
            else:
                result["read_back_error"] = "READ_TIME did not include device time"
            return result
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
        def queue():
            self._add_admin_login()
            if not self.capabilities.admin_login:
                # UL3 HCI: GET_LOCK_STATUS, pwd-only ADMIN_LOGIN, unauth SET_LOCK_STATUS.
                self.add_request(
                    UtecBleRequest(
                        BLECommandCode.GET_LOCK_STATUS,
                        auth_required=False,
                        optional=True,
                    )
                )
                self.add_request(
                    UtecBleRequest(
                        BLECommandCode.ADMIN_LOGIN,
                        auth_required=True,
                        password_only=True,
                    )
                )
                self.add_request(
                    UtecBleRequest(
                        BLECommandCode.SET_LOCK_STATUS,
                        data=bytes([mode.value]),
                        auth_required=False,
                    )
                )
                self.add_request(
                    UtecBleRequest(
                        BLECommandCode.GET_BATTERY, auth_required=False, optional=True
                    )
                )
                self.add_request(
                    UtecBleRequest(
                        BLECommandCode.READ_TIME, auth_required=False, optional=True
                    )
                )
                return
            command = (
                BLECommandCode.SET_LOCK_STATUS
                if self.capabilities.bt264
                else BLECommandCode.SET_WORK_MODE
            )
            self.add_request(UtecBleRequest(command, data=bytes([mode.value])))

        ok = await self.execute_requests(queue)
        if ok and not self.capabilities.admin_login:
            self.lock_mode = mode.value
            # Passage keeps the latch free; otherwise treat as locked at rest.
            if mode == DeviceLockWorkMode.PASSAGE:
                self.lock_status = DeviceLockStatus.UNLOCKED.value
            elif mode in (DeviceLockWorkMode.NORMAL, DeviceLockWorkMode.LOCKOUT):
                self.lock_status = DeviceLockStatus.LOCKED.value
        return ok

    async def async_set_autolock(self, payload: bytes):
        if not self.capabilities.autolock:
            raise ValueError(f"{self.name} does not support auto-lock.")
        if not payload:
            raise ValueError("Auto-lock payload cannot be empty.")

        def queue():
            self._add_admin_login()
            self.add_request(UtecBleRequest(BLECommandCode.SET_AUTOLOCK, data=payload))
            self.add_request(UtecBleRequest(BLECommandCode.GET_AUTOLOCK))

        return await self.execute_requests(queue)

    async def async_update_status(self, skip_if_busy: bool = False):
        self.debug("(%s) %s - Updating lock data...", self.mac_uuid, self.name)

        # UL3 has no LOCK_STATUS poll; read battery/time via the app's pwd-only session.
        if not self.capabilities.admin_login:
            if self.lock_status < 0:
                self.lock_status = DeviceLockStatus.LOCKED.value

            def ul3_queue():
                self.add_request(
                    UtecBleRequest(
                        BLECommandCode.GET_LOCK_STATUS,
                        auth_required=False,
                        optional=True,
                    )
                )
                self._add_ul3_session_reads()

            updated = await self.execute_requests(ul3_queue, skip_if_busy)
            if updated:
                self.debug("(%s) %s - UL3 update successful.", self.mac_uuid, self.name)
            return updated

        def queue():
            self._add_admin_login()
            self.add_request(UtecBleRequest(BLECommandCode.LOCK_STATUS))
            if not self.capabilities.bt264:
                self.add_request(UtecBleRequest(BLECommandCode.GET_LOCK_STATUS))
                self.add_request(UtecBleRequest(BLECommandCode.GET_BATTERY))
            # Some U-Bolt Pro firmware omits mute from LOCK_STATUS.
            if self.capabilities.mutemode and not self.lock_status_has_mute:
                self.add_request(UtecBleRequest(BLECommandCode.GET_MUTE))
            if self.capabilities.autolock:
                self.add_request(UtecBleRequest(BLECommandCode.GET_AUTOLOCK))

        updated = await self.execute_requests(queue, skip_if_busy)
        if updated:
            if self.capabilities.needreadmodel and not self._model_info_queried:
                # Query static identification once per load; retry via Get device information.
                self._model_info_queried = True
                try:
                    await self.execute_requests(
                        lambda: self.add_request(
                            UtecBleRequest(BLECommandCode.GET_MODEL)
                        )
                    )
                except (UtecBleDeviceError, UtecBleNotFoundError, TimeoutError) as err:
                    self.debug(
                        "Could not read identification from %s: %s", self.name, err
                    )
            self.debug("(%s) %s - Update Successful.", self.mac_uuid, self.name)
        return updated
