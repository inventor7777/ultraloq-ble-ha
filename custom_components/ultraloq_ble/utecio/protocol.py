"""BLE wire behavior, independent of a lock model's feature capabilities."""

import asyncio

from . import canonical_model
from .enums import BLECommandCode as Command, DeviceServiceUUID


class LegacyProtocol:
    """Original session-authenticated protocol."""

    name = "legacy"
    reports_lock_state = True
    momentary_unlock = False
    reconnect_guard_seconds = 0.0
    bt264_layout = False
    workmode_command = Command.SET_WORK_MODE
    workmode_auth = True
    payload_only_commands = frozenset()
    login_password_only = False
    validation_read_command = Command.LOCK_STATUS

    def static_key(self, secret):
        return bytearray(b"Anviz.ut") + secret

    async def prepare_connection(self, client, notification_handler, lock):
        """Session protocols subscribe after exchanging keys."""
        return False

    def queue_login(self, lock):
        from .ble.device import UtecBleRequest

        lock.add_request(UtecBleRequest(Command.ADMIN_LOGIN, auth_required=True))

    def queue_control(self, lock, command, update, settle_seconds):
        from .ble.device import UtecBleRequest

        self.queue_login(lock)
        lock.add_request(UtecBleRequest(
            command, auth_required=True, delay_after=settle_seconds if update else 0
        ))
        if update:
            lock.add_request(UtecBleRequest(Command.LOCK_STATUS))

    def queue_status(self, lock):
        from .ble.device import UtecBleRequest

        self.queue_login(lock)
        lock.add_request(UtecBleRequest(Command.LOCK_STATUS))
        if not self.bt264_layout:
            lock.add_request(UtecBleRequest(Command.GET_LOCK_STATUS))
            lock.add_request(UtecBleRequest(Command.GET_BATTERY))
        if lock.capabilities.mutemode and not lock.lock_status_has_mute:
            lock.add_request(UtecBleRequest(Command.GET_MUTE))
        if lock.capabilities.autolock:
            lock.add_request(UtecBleRequest(Command.GET_AUTOLOCK))

    def queue_information(self, lock):
        from .ble.device import UtecBleRequest

        self.queue_login(lock)
        commands = [Command.LOCK_STATUS]
        if not self.bt264_layout:
            commands += [Command.GET_LOCK_STATUS, Command.GET_BATTERY]
        for feature, command in (
            ("autolock", Command.GET_AUTOLOCK), ("mutemode", Command.GET_MUTE),
            ("havesn", Command.GET_SN), ("needreadmodel", Command.GET_MODEL),
        ):
            if getattr(lock.capabilities, feature):
                commands.append(command)
        if not self.bt264_layout:
            commands.append(Command.READ_TIME)
        if lock.capabilities.doorsensor:
            commands.append(Command.DOORSENSOR)
        for command in commands:
            lock.add_request(UtecBleRequest(command, auth_required=False))

    def queue_workmode(self, lock, mode):
        from .ble.device import UtecBleRequest

        self.queue_login(lock)
        lock.add_request(UtecBleRequest(
            self.workmode_command, data=bytes([mode.value]),
            auth_required=self.workmode_auth,
        ))

    def queue_clock_write(self, lock, write):
        from .ble.device import UtecBleRequest

        self.queue_login(lock)
        lock.add_request(write)
        verify = UtecBleRequest(Command.LOCK_STATUS, auth_required=False)
        lock.add_request(verify)
        return verify

    def supports_command(self, command, capabilities):
        feature = {
            Command.GET_AUTOLOCK: "autolock", Command.SET_AUTOLOCK: "autolock",
            Command.GET_MUTE: "mutemode", Command.SET_MUTE: "mutemode",
            Command.GET_SN: "havesn", Command.GET_MODEL: "needreadmodel",
            Command.DOORSENSOR: "doorsensor", Command.REBOOT: "restart",
            Command.WRITE_TIME: "set_time",
        }.get(command)
        if feature is not None:
            return getattr(capabilities, feature, False)
        if command in {Command.SET_WORK_MODE, Command.SET_LOCK_STATUS}:
            return command == self.workmode_command
        return command in {
            Command.ADMIN_LOGIN, Command.LOCK_STATUS, Command.GET_LOCK_STATUS,
            Command.GET_BATTERY, Command.READ_TIME, Command.UNLOCK, Command.BOLT_LOCK,
        }


class BT264Protocol(LegacyProtocol):
    """Session authentication with BT264 status and settings layouts."""

    name = "bt264"
    bt264_layout = True
    workmode_command = Command.SET_LOCK_STATUS
    workmode_auth = False

    def supports_command(self, command, capabilities):
        if command in {Command.GET_USERS, Command.SET_USER_PIN, Command.SET_USER_ACCESS}:
            return capabilities.user_management
        return command in {Command.GET_AUDIT_LOG, Command.GET_AUDIT_CURSOR} or super().supports_command(command, capabilities)


class UL3Protocol(LegacyProtocol):
    """Original SmartLockByBle protocol, as captured from the official app."""

    name = "ul3"
    reports_lock_state = False
    momentary_unlock = True
    reconnect_guard_seconds = 3.0
    workmode_command = Command.SET_LOCK_STATUS
    workmode_auth = False
    payload_only_commands = frozenset({"GET_BATTERY", "READ_TIME"})
    login_password_only = True
    validation_read_command = Command.GET_BATTERY

    def static_key(self, secret):
        if len(secret) < 8:
            raise ValueError("UL3 STATIC key requires an eight-byte secret.")
        return bytearray(secret[:8]) + bytearray(b"Anviz.ut")

    async def prepare_connection(self, client, notification_handler, lock):
        """The UL3 app negotiates MTU and subscribes before reading STATIC."""
        try:
            backend = getattr(client, "_backend", None)
            if hasattr(client, "exchange_mtu"):
                await client.exchange_mtu(259)
            elif backend is not None and hasattr(backend, "exchange_mtu"):
                await backend.exchange_mtu(259)
        except Exception as err:
            lock.debug("(%s) MTU negotiate skipped: %s", lock.mac_uuid, err)
        await client.start_notify(DeviceServiceUUID.DATA.value, notification_handler)
        await asyncio.sleep(0.2)
        return True

    def queue_login(self, lock):
        """Control commands authenticate themselves."""

    def queue_session_reads(self, lock):
        from .ble.device import UtecBleRequest

        lock.add_request(UtecBleRequest(
            Command.ADMIN_LOGIN, auth_required=True, password_only=True, optional=True
        ))
        for command in (Command.GET_BATTERY, Command.READ_TIME):
            lock.add_request(UtecBleRequest(command, auth_required=False, optional=True))

    def queue_status(self, lock):
        from .ble.device import UtecBleRequest

        lock.add_request(UtecBleRequest(
            Command.GET_LOCK_STATUS, auth_required=False, optional=True
        ))
        self.queue_session_reads(lock)

    queue_information = queue_status

    def queue_control(self, lock, command, update, settle_seconds):
        from .ble.device import UtecBleRequest

        lock.add_request(UtecBleRequest(
            Command.GET_LOCK_STATUS, auth_required=False, optional=True
        ))
        lock.add_request(UtecBleRequest(
            command, auth_required=True, delay_after=settle_seconds if update else 0
        ))
        if update:
            self.queue_session_reads(lock)

    def queue_workmode(self, lock, mode):
        from .ble.device import UtecBleRequest

        lock.add_request(UtecBleRequest(
            Command.GET_LOCK_STATUS, auth_required=False, optional=True
        ))
        lock.add_request(UtecBleRequest(
            Command.ADMIN_LOGIN, auth_required=True, password_only=True
        ))
        lock.add_request(UtecBleRequest(
            Command.SET_LOCK_STATUS, data=bytes([mode.value]), auth_required=False
        ))
        for command in (Command.GET_BATTERY, Command.READ_TIME):
            lock.add_request(UtecBleRequest(command, auth_required=False, optional=True))

    def supports_command(self, command, capabilities):
        return command in {
            Command.ADMIN_LOGIN, Command.GET_LOCK_STATUS, Command.GET_BATTERY,
            Command.READ_TIME, Command.UNLOCK, Command.BOLT_LOCK, Command.SET_LOCK_STATUS,
        } and super().supports_command(command, capabilities)


LEGACY = LegacyProtocol()
BT264 = BT264Protocol()
UL3 = UL3Protocol()

# Keep model assignment explicit: a feature flag does not select a wire protocol.
MODEL_PROTOCOLS = {
    **dict.fromkeys(("UL1-BT", "UL300"), LEGACY),
    **dict.fromkeys((
        "Latch-5-F", "Latch-5-NFC", "Bolt-NFC", "LEVER", "U-Bolt", "U-Bolt-Pro",
        "U-Bolt-WiFi", "U-Bolt-Pro-WiFi", "U-Bolt-ZWave", "U-Bolt-Pro-ZWave",
        "UL3-2ND",
    ), BT264),
    "SmartLockByBle": UL3,
}


def protocol_for_model(model):
    # Preserve the historical generic BT264 fallback for unrecognized models.
    return MODEL_PROTOCOLS.get(canonical_model(model), BT264)
