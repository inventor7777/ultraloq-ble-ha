import asyncio
from collections.abc import Awaitable, Callable
import datetime
import hashlib
import logging
import struct
import time
from typing import Any

from bleak import BleakClient
from bleak.backends.characteristic import BleakGATTCharacteristic
from bleak.backends.device import BLEDevice
from bleak.exc import BleakError
from bleak_retry_connector import BleakNotFoundError, establish_connection, get_device
from Crypto.Cipher import AES
from ecdsa import SECP128r1, SigningKey
from ecdsa.ellipticcurve import Point

from .. import DeviceDefinition, GenericLock, canonical_model, known_devices, logger
from ..audit import AuditLogStream
from ..const import BATTERY_LEVEL, DOOR_STATUS, LOCK_MODE, CRC8Table
from ..enums import (
    BLECommandCode,
    BleResponseCode,
    DeviceBatteryLevel,
    DeviceKeyUUID,
    DeviceLockStatus,
    DeviceServiceUUID,
)
from ..protocol import protocol_for_model
from ..users import USER_COMMANDS, UserResponse
from ..util import (
    bytes_to_ascii,
    bytes_to_int2,
    date_from_4bytes,
    decode_password,
    parse_autolock_response,
    parse_model_response,
)

RESPONSE_TIMEOUT_SECONDS = 15
COMMAND_LOCK_TIMEOUT_SECONDS = 90
# A marginal link can stall the key exchange. Nothing has reached the lock at
# that point, so the whole session can be repeated safely.
KEY_EXCHANGE_ATTEMPTS = 3
BATTERY_READ_FAILURE_LIMIT = 3


def _redacted_password(password: str | None) -> str:
    """Return a redacted password marker for debug logs."""

    if not password:
        return ""
    return "*" * len(password)


def _redacted_bytes(value: bytes | bytearray) -> str:
    """Return a redacted byte marker matching hexadecimal output length."""

    return "*" * (len(value) * 2)


def _present_key_methods(client: BleakClient) -> str:
    """Return the available lock key-exchange characteristics."""

    methods: list[str] = []
    for name, uuid in (
        ("STATIC", DeviceKeyUUID.STATIC.value),
        ("MD5", DeviceKeyUUID.MD5.value),
        ("ECC", DeviceKeyUUID.ECC.value),
    ):
        if client.services.get_characteristic(uuid):
            methods.append(name)
    return ",".join(methods) if methods else "none"


class UtecBleNotFoundError(Exception):
    def __init__(self, message: str, detail: str | None = None) -> None:
        super().__init__(message)
        self.detail = detail

    def __str__(self) -> str:
        return f"{self.args[0]} {self.detail}" if self.detail else str(self.args[0])


class UtecBleError(Exception):
    def __init__(self, message: str, detail: str | None = None) -> None:
        super().__init__(message)
        self.detail = detail

    def __str__(self) -> str:
        return f"{self.args[0]} {self.detail}" if self.detail else str(self.args[0])


class UtecBleDeviceError(Exception):
    def __init__(self, message: str, detail: str | None = None) -> None:
        super().__init__(message)
        self.detail = detail

    def __str__(self) -> str:
        return f"{self.args[0]} {self.detail}" if self.detail else str(self.args[0])


class UtecBleAuthenticationError(UtecBleDeviceError):
    """The lock rejected the supplied local identity or PIN."""


class UtecBleKeyExchangeError(UtecBleDeviceError):
    """The session key could not be negotiated; no command has been sent."""


class UtecBleDeviceBusyError(UtecBleDeviceError):
    """Raised when a previous command sequence does not finish in time."""


class UtecBleUnsupportedCommandError(UtecBleDeviceError):
    """The selected model or protocol does not implement a command."""


class UtecBleDevice:
    def __init__(
        self,
        uid: str,
        password: str,
        mac_uuid: Any,
        device_name: str,
        wurx_uuid: Any = None,
        device_model: str = "",
        async_bledevice_callback: Callable[[str], Awaitable[BLEDevice | str]] = None,
        error_callback: Callable[[Exception], None] = None,
    ):
        self.mac_uuid = mac_uuid
        self.wurx_uuid = wurx_uuid
        self.uid = uid
        self.password: str = password
        self.name = device_name
        self.model: str = device_model
        self.protocol = protocol_for_model(device_model)
        self.reported_model: str = ""
        self.firmware_version: str = ""
        self._model_info_queried = False
        self._model_info_retry_at = 0.0
        self.capabilities: DeviceDefinition | Any = self._resolve_capabilities(
            device_model
        )
        self._requests: list[UtecBleRequest] = []
        self._active_response: UtecBleResponse | None = None
        self._last_disconnect_at: float | None = None
        self._command_lock = asyncio.Lock()
        self.config: dict[str, Any]
        self.async_bledevice_callback = async_bledevice_callback
        self.error_callback = error_callback
        self.lock_status: int = -1
        self.lock_mode: int = -1
        self.autolock_time: int = -1
        self.autolock_mode: int = -1
        self.battery: int = -1
        self.battery_read_failures: int = 0
        self.last_battery_read: datetime.datetime | None = None
        self.mute: bool = False
        self.lock_status_has_mute: bool = False
        self.door_status: int = -1
        self.sn: str = ""
        self.calendar: datetime.datetime | None = None
        self.device_time_offset: datetime.timedelta | None = None
        self.last_successful_communication: datetime.datetime | None = None

    @property
    def is_busy(self) -> bool:
        """Return whether another command sequence owns this lock."""

        return self._command_lock.locked()

    def record_battery_read_success(self, level: int) -> None:
        """Store a freshly read battery level."""

        self.battery = level
        self.battery_read_failures = 0
        self.last_battery_read = datetime.datetime.now(datetime.UTC)

    def record_battery_read_failure(self) -> None:
        """Track optional GET_BATTERY failures; clear stale level after repeats."""

        self.battery_read_failures += 1
        if self.battery_read_failures >= BATTERY_READ_FAILURE_LIMIT:
            self.battery = DeviceBatteryLevel.NOTSET.value
            self.debug(
                "(%s) Clearing battery after %s failed reads",
                self.mac_uuid,
                self.battery_read_failures,
            )

    @staticmethod
    def _resolve_capabilities(device_model: str) -> DeviceDefinition:
        """Return a capabilities instance for the provided model."""

        capabilities = known_devices.get(canonical_model(device_model))
        if isinstance(capabilities, DeviceDefinition):
            return capabilities
        if isinstance(capabilities, type) and issubclass(
            capabilities, DeviceDefinition
        ):
            return capabilities()

        logger.warning("Unknown Ultraloq model from API: %s", device_model)
        return GenericLock()

    @classmethod
    def from_json(cls, json_config: dict[str, Any]):
        decoded_password = decode_password(json_config["user"]["password"])
        new_device = cls(
            device_name=json_config["name"],
            uid=str(json_config["user"]["uid"]),
            password=decoded_password,
            mac_uuid=json_config["uuid"],
            device_model=json_config["model"],
        )
        if json_config["params"]["extend_ble"]:
            new_device.wurx_uuid = json_config["params"]["extend_ble"]
        # U-tec cloud often returns the placeholder "unknow" for UL3 / BLE-only locks.
        sn = str(json_config["params"].get("serialnumber") or "").strip()
        new_device.sn = "" if sn.lower() in {"", "unknow", "unknown", "n/a", "none"} else sn
        new_device.firmware_version = json_config["params"].get("version", "")
        new_device.model = json_config["model"]
        new_device.config = json_config
        logger.debug(
            "Loaded Ultraloq device name=%s model=%s mac=%s wurx=%s uid=%s password=%s",
            new_device.name,
            new_device.model,
            new_device.mac_uuid,
            new_device.wurx_uuid,
            new_device.uid,
            _redacted_password(new_device.password),
        )

        return new_device

    async def async_update_status(self):
        pass

    def error(self, e: Exception, note: str = "") -> Exception:
        if note:
            e.add_note(note)

        if self.error_callback:
            self.error_callback(e)

        self.debug("(%s) %s", self.mac_uuid, e)
        return e

    def debug(self, msg: object, *args: object):
        if logger.isEnabledFor(logging.DEBUG):
            logger.debug(msg, *args)

    def add_request(self, request: "UtecBleRequest", priority: bool = False):
        self.require_command(request.command)
        request.device = self
        request.ensure_auth()
        if priority:
            self._requests.insert(0, request)
        else:
            self._requests.append(request)

    def supports_command(self, command: BLECommandCode) -> bool:
        return self.protocol.supports_command(command, self.capabilities)

    def require_command(self, command: BLECommandCode) -> None:
        if not self.supports_command(command):
            raise UtecBleUnsupportedCommandError(
                f"{self.name} ({self.model}) does not support {command.name}."
            )

    async def execute_requests(
        self,
        queue_requests: Callable[[], None],
        skip_if_busy: bool = False,
        continue_on_error: bool = False,
    ) -> bool:
        """Queue and send one command sequence without interleaving requests."""

        if skip_if_busy and self.is_busy:
            self.debug(
                "(%s) Skipping request sequence while lock is busy.", self.mac_uuid
            )
            return False

        try:
            await asyncio.wait_for(
                self._command_lock.acquire(), timeout=COMMAND_LOCK_TIMEOUT_SECONDS
            )
        except TimeoutError:
            raise self.error(
                UtecBleDeviceBusyError(
                    f"Unable to process requests for {self.name}({self.mac_uuid}).",
                    f"Lock stayed busy for {COMMAND_LOCK_TIMEOUT_SECONDS} seconds.",
                )
            ) from None

        try:
            for attempt in range(1, KEY_EXCHANGE_ATTEMPTS + 1):
                queue_requests()
                if not self._requests:
                    return False
                try:
                    return await self.send_requests(continue_on_error)
                except UtecBleKeyExchangeError as err:
                    if attempt == KEY_EXCHANGE_ATTEMPTS:
                        raise self.error(err) from None
                    self.debug(
                        "(%s) Key exchange failed on attempt %s of %s; reconnecting",
                        self.mac_uuid,
                        attempt,
                        KEY_EXCHANGE_ATTEMPTS,
                    )
        finally:
            self._requests.clear()
            self._command_lock.release()


    async def _await_reconnect_guard(self) -> None:
        """Respect the protocol's delay between GATT sessions."""

        if not self.protocol.reconnect_guard_seconds or self._last_disconnect_at is None:
            return
        elapsed = time.monotonic() - self._last_disconnect_at
        remaining = self.protocol.reconnect_guard_seconds - elapsed
        if remaining > 0:
            self.debug(
                "(%s) Waiting %.1fs before next BLE connect",
                self.mac_uuid,
                remaining,
            )
            await asyncio.sleep(remaining)

    async def send_requests(self, continue_on_error: bool = False) -> bool:
        client: BleakClient = None
        notifications_started = False
        try:
            if len(self._requests) < 1:
                raise self.error(
                    UtecBleError(
                        f"Unable to process requests for {self.name}({self.mac_uuid}).",
                        "No commands to send.",
                    )
                )

            try:
                self.debug(
                    "(%s) Resolving BLE device for lock address=%s wurx=%s pending_requests=%s",
                    self.mac_uuid,
                    self.mac_uuid,
                    self.wurx_uuid or "none",
                    len(self._requests),
                )
                if not (device := await self._get_bledevice(self.mac_uuid)):
                    raise BleakNotFoundError()
                self.debug(
                    "(%s) Resolved BLE device name=%s address=%s details=%s",
                    self.mac_uuid,
                    getattr(device, "name", None),
                    getattr(device, "address", None),
                    getattr(device, "details", None),
                )
                self.debug(
                    "(%s) Establishing direct BLE connection max_attempts=%s",
                    self.mac_uuid,
                    1 if self.wurx_uuid else 2,
                )
                await self._await_reconnect_guard()
                client = await establish_connection(
                    client_class=BleakClient,
                    device=device,
                    name=self.mac_uuid,
                    max_attempts=1 if self.wurx_uuid else 2,
                    ble_device_callback=self._brc_get_lock_device,
                )
            except (BleakNotFoundError, BleakError, TimeoutError) as first_err:
                self.debug(
                    "(%s) Direct BLE connection failed: %s: %s",
                    self.mac_uuid,
                    type(first_err).__name__,
                    first_err,
                )
                try:
                    if not self.wurx_uuid:
                        raise

                    self.debug(
                        "(%s) Attempting wake-up path via %s",
                        self.mac_uuid,
                        self.wurx_uuid,
                    )
                    await self.async_wakeup_device()
                    if not (device := await self._get_bledevice(self.mac_uuid)):
                        raise BleakNotFoundError("Wakeup device not found.")
                    self.debug(
                        "(%s) Re-resolved BLE device after wake-up name=%s address=%s details=%s",
                        self.mac_uuid,
                        getattr(device, "name", None),
                        getattr(device, "address", None),
                        getattr(device, "details", None),
                    )
                    self.debug(
                        "(%s) Establishing post-wake BLE connection", self.mac_uuid
                    )

                    await self._await_reconnect_guard()
                    client = await establish_connection(
                        client_class=BleakClient,
                        device=device,
                        name=self.mac_uuid,
                        max_attempts=2,
                        ble_device_callback=self._brc_get_lock_device,
                    )
                except (BleakError, BleakNotFoundError, TimeoutError) as second_err:
                    raise self.error(
                        UtecBleNotFoundError(
                            f"Could not connect to device {self.name}({self.mac_uuid}).",
                            (
                                "Connection failed after direct and wake-up attempts. "
                                f"Direct error: {type(first_err).__name__}: {first_err}. "
                                f"Wake-up error: {type(second_err).__name__}: {second_err}."
                            ),
                        )
                    ) from None

            async def dispatch_notification(sender, data):
                if response := self._active_response:
                    await response._receive_write_response(sender, data)


            try:
                self.debug(
                    "(%s) Connected. Client address=%s service_count=%s key_methods=%s",
                    self.mac_uuid,
                    getattr(client, "address", None),
                    len(getattr(client.services, "services", {}) or {}),
                    _present_key_methods(client),
                )

                notifications_started = await self.protocol.prepare_connection(
                    client, dispatch_notification, self
                )

                self.debug("(%s) Starting shared key negotiation", self.mac_uuid)
                aes_key = await UtecBleDeviceKey.get_shared_key(
                    client=client, device=self
                )
                self.debug(
                    "(%s) Shared key negotiation complete key_len=%s",
                    self.mac_uuid,
                    len(aes_key),
                )
            except Exception as err:
                self.debug(
                    "(%s) Shared key negotiation failed: %s: %s",
                    self.mac_uuid,
                    type(err).__name__,
                    err,
                )
                # Reported by execute_requests once its retries are exhausted.
                raise UtecBleKeyExchangeError(
                    f"Error communicating with device {self.name}({self.mac_uuid}).",
                    "Could not retrieve shared key.",
                ) from None

            if not notifications_started:
                self.debug("(%s) Starting data notifications", self.mac_uuid)
                await client.start_notify(
                    DeviceServiceUUID.DATA.value, dispatch_notification
                )
                notifications_started = True

            successful = False
            for request in self._requests[:]:
                if not request.sent or not request.response.completed:
                    # logger.debug("(%s) Sending command - %s (%s)",self.mac_uuid,request.command.name,request.package.hex())
                    request.aes_key = aes_key
                    request.device = self
                    request.sent = True
                    try:
                        await request._get_response(client)
                        successful |= request.command in {
                            BLECommandCode.REBOOT,
                            BLECommandCode.WRITE_TIME,
                        } or request.response.success
                        self._requests.remove(request)

                    except Exception as err:
                        self.debug(
                            "(%s) Request %s failed: %s: %s",
                            self.mac_uuid,
                            request.command.name,
                            type(err).__name__,
                            err,
                        )
                        if continue_on_error or getattr(request, "optional", False):
                            request.error = err
                            if request.command == BLECommandCode.GET_BATTERY:
                                self.record_battery_read_failure()
                            self._requests.remove(request)
                            continue
                        raise self.error(
                            UtecBleDeviceError(
                                f"Error communicating with device {self.name}({self.mac_uuid}).",
                                f"Command {request.command.name} failed: {err}",
                            )
                        ) from None

            if not successful and not continue_on_error:
                raise self.error(
                    UtecBleDeviceError(
                        f"Error communicating with device {self.name}({self.mac_uuid}).",
                        "No commands succeeded.",
                    )
                )
            return successful

        finally:
            self._requests.clear()
            self._active_response = None
            if client:
                if notifications_started:
                    self.debug("(%s) Stopping data notifications", self.mac_uuid)
                    try:
                        await client.stop_notify(DeviceServiceUUID.DATA.value)
                    except Exception as err:
                        self.debug(
                            "(%s) Could not stop data notifications: %s: %s",
                            self.mac_uuid,
                            type(err).__name__,
                            err,
                        )
                    else:
                        self.debug("(%s) Data notifications stopped", self.mac_uuid)
                try:
                    await client.disconnect()
                except TimeoutError as err:
                    logger.warning(
                        "(%s) Timed out while disconnecting from %s: %s",
                        self.mac_uuid,
                        self.name,
                        err,
                    )
                except Exception as err:
                    logger.warning(
                        "(%s) Unexpected error while disconnecting from %s: %s",
                        self.mac_uuid,
                        self.name,
                        err,
                    )
                finally:
                    self._last_disconnect_at = time.monotonic()

    async def _get_bledevice(self, address: str) -> BLEDevice:
        self.debug("(%s) Looking up BLE device for address=%s", self.mac_uuid, address)
        device = (
            await self.async_bledevice_callback(address)
            if self.async_bledevice_callback
            else await get_device(address)
        )
        if device and (
            str(device.address).replace(":", "").lower()
            != address.replace(":", "").lower()
        ):
            self.debug(
                "(%s) BLE lookup for %s returned mismatched device %s; ignoring it",
                self.mac_uuid,
                address,
                device.address,
            )
            return None
        if device is None:
            self.debug(
                "(%s) BLE lookup returned no device for %s", self.mac_uuid, address
            )
        else:
            self.debug(
                "(%s) BLE lookup resolved address=%s as name=%s device_address=%s",
                self.mac_uuid,
                address,
                getattr(device, "name", None),
                getattr(device, "address", None),
            )
        return device

    async def _brc_get_lock_device(self) -> BLEDevice:
        return await self._get_bledevice(self.mac_uuid)

    async def _brc_get_wurx_device(self) -> BLEDevice:
        return await self._get_bledevice(self.wurx_uuid)

    async def async_wakeup_device(self):
        if not (device := await self._get_bledevice(self.wurx_uuid)):
            raise BleakNotFoundError()

        wclient: BleakClient = await establish_connection(
            client_class=BleakClient,
            device=device,
            name=self.wurx_uuid,
            max_attempts=2,
            ble_device_callback=self._brc_get_wurx_device,
        )
        self.debug("(%s) Wake-up reciever %s connected.", self.mac_uuid, self.wurx_uuid)
        try:
            await wclient.disconnect()
        except TimeoutError as err:
            logger.warning(
                "(%s) Timed out while disconnecting wake receiver %s: %s",
                self.mac_uuid,
                self.wurx_uuid,
                err,
            )
        except Exception as err:
            logger.warning(
                "(%s) Unexpected error while disconnecting wake receiver %s: %s",
                self.mac_uuid,
                self.wurx_uuid,
                err,
            )


class UtecBleRequest:
    def __init__(
        self,
        command: BLECommandCode,
        device: UtecBleDevice = None,
        data: bytes | Callable[[], bytes] = b"",
        auth_required: bool | None = None,
        delay_after: float = 0,
        optional: bool = False,
        password_only: bool = False,
        response_timeout: float = RESPONSE_TIMEOUT_SECONDS,
        on_response: Callable[[], None] | None = None,
    ):
        if auth_required is None:
            auth_required = command in {
                BLECommandCode.ADMIN_LOGIN,
                BLECommandCode.UNLOCK,
                BLECommandCode.BOLT_LOCK,
                BLECommandCode.SET_LOCK_STATUS,
                BLECommandCode.SET_WORK_MODE,
            }

        self.command = command
        self.device = device
        self.uuid = DeviceServiceUUID.DATA.value
        self.response: UtecBleResponse
        self.aes_key: bytes
        self.sent = False
        self._data_factory = data if callable(data) else None
        self.data = b"" if self._data_factory else data
        self.auth_required = auth_required
        self.delay_after = delay_after
        self.optional = optional
        self.password_only = password_only
        self.response_timeout = response_timeout
        self.on_response = on_response
        self.error: Exception | None = None
        self._auth_appended = False
        self._build_packet()

    def ensure_auth(self) -> None:
        """Attach auth bytes once the request has a device reference."""

        if not self.auth_required or self._auth_appended:
            return
        if self.device is None:
            raise ValueError(f"Device is required for auth command {self.command.name}")

        self._build_packet()

    def _build_packet(self) -> None:
        """Build the current request buffer from scratch."""

        if (
            self.command == BLECommandCode.SET_LOCK_STATUS
            and self.device is not None
            and not self.device.protocol.workmode_auth
        ):
            self.auth_required = False
        self._auth_appended = False
        self.buffer = bytearray(5120)
        self.buffer[0] = 0x7F
        byte_array = bytearray(int.to_bytes(2, 2, "little"))
        self.buffer[1] = byte_array[0]
        self.buffer[2] = byte_array[1]
        self.buffer[3] = self.command.value
        self._write_pos = 4

        if self.auth_required and self.device is not None:
            uid = "" if self.password_only else self.device.uid
            self._append_auth(uid, self.device.password)
        if self.data:
            self._append_data(self.data)
        self._append_length()
        self._append_crc()

    def _append_data(self, data):
        data_len = len(data)
        self.buffer[self._write_pos : self._write_pos + data_len] = data
        self._write_pos += data_len

    def _append_auth(self, uid: str, password: str = ""):
        logger.debug(
            "Building auth payload uid=%s password=%s password_len=%s for %s",
            uid,
            _redacted_password(password),
            len(password) if password else 0,
            self.command.name,
        )
        if uid:
            byte_array = bytearray(int(uid).to_bytes(4, "little"))
            self.buffer[self._write_pos : self._write_pos + 4] = byte_array
            self._write_pos += 4
        if password:
            byte_array = bytearray(int(password).to_bytes(4, "little"))
            byte_array[3] = (len(password) << 4) | byte_array[3]
            self.buffer[self._write_pos : self._write_pos + 4] = byte_array[:4]
            self._write_pos += 4
        self._auth_appended = True

    def _append_length(self):
        byte_array = bytearray(int(self._write_pos - 2).to_bytes(2, "little"))
        self.buffer[1] = byte_array[0]
        self.buffer[2] = byte_array[1]

    def _append_crc(self):
        b = 0
        for i2 in range(3, self._write_pos):
            m_index = (b ^ self.buffer[i2]) & 0xFF
            b = CRC8Table[m_index]

        self.buffer[self._write_pos] = b
        self._write_pos += 1

    @property
    def package(self) -> bytearray:
        return self.buffer[: self._write_pos]

    def encrypted_package(self, aes_key: bytes):
        bArr2 = bytearray(self._write_pos)
        bArr2[: self._write_pos] = self.buffer[: self._write_pos]
        num_chunks = (self._write_pos // 16) + (1 if self._write_pos % 16 > 0 else 0)
        pkg = bytearray(num_chunks * 16)

        i2 = 0
        while i2 < num_chunks:
            i3 = i2 + 1
            if i3 < num_chunks:
                bArr = bArr2[i2 * 16 : (i2 + 1) * 16]
            else:
                i4 = self._write_pos - ((num_chunks - 1) * 16)
                bArr = bArr2[i2 * 16 : i2 * 16 + i4]

            initialValue = bytearray(16)
            encrypt_buffer = bytearray(16)
            encrypt_buffer[: len(bArr)] = bArr
            cipher = AES.new(aes_key, AES.MODE_CBC, initialValue)
            encrypt = cipher.encrypt(encrypt_buffer)
            if encrypt is None:
                encrypt = bytearray(16)

            pkg[i2 * 16 : (i2 + 1) * 16] = encrypt
            i2 = i3
        return pkg

    async def _get_response(self, client: BleakClient):
        if self._data_factory:
            self.data = self._data_factory()
            self._build_packet()
        self.response = UtecBleResponse(self, self.device)
        try:
            logger.debug(
                "(%s) Sending %s plain=%s encrypted=%s auth_required=%s uid=%s password=%s",
                self.device.mac_uuid,
                self.command.name,
                (
                    _redacted_bytes(self.package)
                    if self.auth_required or self.command.value in USER_COMMANDS
                    else self.package.hex()
                ),
                self.encrypted_package(self.aes_key).hex(),
                self.auth_required,
                self.device.uid,
                _redacted_password(self.device.password),
            )
            self.device._active_response = self.response
            payload = self.encrypted_package(self.aes_key)
            write_with_response = False
            await client.write_gatt_char(
                self.uuid, payload, response=write_with_response
            )
            if self.command in {BLECommandCode.REBOOT, BLECommandCode.WRITE_TIME}:
                self.device.debug(
                    "(%s) %s command sent; no response expected.",
                    self.device.mac_uuid,
                    self.command.name,
                )
                if self.delay_after:
                    await asyncio.sleep(self.delay_after)
                return
            try:
                while True:
                    await asyncio.wait_for(
                        self.response.response_completed.wait(),
                        timeout=self.response_timeout,
                    )
                    if (
                        self.command not in {BLECommandCode.GET_AUDIT_LOG, BLECommandCode.GET_USERS}
                        or self.response.receive_error is not None
                        or (self.command == BLECommandCode.GET_AUDIT_LOG and self.response.audit.completed)
                        or (self.command == BLECommandCode.GET_USERS and self.response.users.completed)
                    ):
                        break
                    # Streamed records restart the inactivity timeout.
                    self.response.response_completed.clear()
            except TimeoutError as err:
                audit = getattr(self.response, "audit", None)
                progress = (
                    f" Received {len(audit.records)} of {audit.limit} audit records; "
                    "no new valid record arrived before the timeout."
                    if audit is not None else ""
                )
                if self.command == BLECommandCode.GET_USERS:
                    users = self.response.users
                    progress = (
                        f" Received {len(users.records)} of {users.total if users.total is not None else 'unknown'} users. "
                        "The firmware may have stopped at an empty user slot; no partial directory is returned."
                    )
                raise self.device.error(
                    UtecBleDeviceError(
                        f"Error communicating with device {self.device.name}({self.device.mac_uuid}).",
                        (
                            f"Timed out waiting {self.response_timeout} seconds "
                            f"for {self.command.name} response.{progress}"
                        ),
                    )
                ) from err
            if self.response.receive_error is not None:
                raise self.device.error(UtecBleDeviceError(str(self.response.receive_error)))
            if (
                self.command
                in {
                    BLECommandCode.ADMIN_LOGIN,
                    BLECommandCode.UNLOCK,
                    BLECommandCode.BOLT_LOCK,
                    BLECommandCode.SET_LOCK_STATUS,
                    BLECommandCode.SET_MUTE,
                    BLECommandCode.GET_MUTE,
                    BLECommandCode.SET_AUTOLOCK,
                    BLECommandCode.SET_WORK_MODE,
                }
                and not self.response.success
            ):
                raise self.device.error(
                    UtecBleDeviceError(
                        f"Error communicating with device {self.device.name}({self.device.mac_uuid}).",
                        f"Command {self.command.name} was rejected by the lock.",
                    )
                )
            if self.on_response is not None:
                self.on_response()
            if self.delay_after:
                await asyncio.sleep(self.delay_after)
        except Exception as e:
            raise self.device.error(e)
        finally:
            if self.device._active_response is self.response:
                self.device._active_response = None


class UtecBleResponse:
    def __init__(self, request: UtecBleRequest, device: UtecBleDevice):
        self.buffer = bytearray()
        self.request = request
        self.response_completed = asyncio.Event()
        self.device = device
        self.receive_error: Exception | None = None
        self.audit = None
        self.users = None
        if request.command.value in USER_COMMANDS:
            target = int.from_bytes(request.data, "little") if request.command.name == "GET_USERS" and request.data else None
            self.users = UserResponse(request.command.value, target)
        if request.command.name == "GET_AUDIT_LOG":
            self.audit = AuditLogStream(int.from_bytes(request.data[6:10], "little"))
        elif request.command.name == "GET_AUDIT_CURSOR":
            self.audit = AuditLogStream(1, response_command=0xCC)

    async def _receive_write_response(
        self, sender: BleakGATTCharacteristic, data: bytearray
    ):
        if self.users is not None:
            try:
                count = len(self.users.records)
                cipher = AES.new(self.request.aes_key, AES.MODE_CBC, bytes(16))
                self.users.feed(cipher.decrypt(data))
                if self.users.completed:
                    self.device.last_successful_communication = datetime.datetime.now(datetime.UTC)
                if self.users.completed or len(self.users.records) > count:
                    self.response_completed.set()
            except (ValueError, TypeError) as err:
                self.receive_error = err
                self.response_completed.set()
            return
        if self.audit is not None:
            try:
                cipher = AES.new(self.request.aes_key, AES.MODE_CBC, bytes(16))
                count = len(self.audit.records)
                self.audit.feed(cipher.decrypt(data))
                if len(self.audit.records) > count:
                    self.device.debug(
                        "(%s) Audit progress: %s/%s records",
                        self.device.mac_uuid, len(self.audit.records), self.audit.limit,
                    )
                    self.response_completed.set()
                if self.audit.completed:
                    self.device.last_successful_communication = datetime.datetime.now(datetime.UTC)
                    self.response_completed.set()
            except (ValueError, TypeError) as err:
                self.receive_error = err
                self.response_completed.set()
            return
        try:
            logger.debug(
                "(%s) Notification chunk for %s sender=%s raw=%s",
                self.device.mac_uuid,
                self.request.command.name,
                getattr(sender, "uuid", sender),
                data.hex(),
            )
            self._append(data, bytearray(self.request.aes_key))
            if self.completed and self.is_valid:
                await self._read_response()
                self.response_completed.set()
        except Exception as e:
            e.add_note(f"({self.device.mac_uuid}) Error receiving write response.")
            raise self.device.error(e)

    def reset(self):
        self.buffer = bytearray(0)

    def _append(self, barr: bytearray, aes_key: bytearray):
        f495iv = bytearray(16)
        cipher = AES.new(aes_key, AES.MODE_CBC, f495iv)
        output = cipher.decrypt(barr)

        if (self.length > 0 and self.buffer[0] == 0x7F) or output[0] == 0x7F:
            self.buffer += output

    def _parameter(self, index):
        data_len = self.data_len
        if data_len < 3:
            return None

        param_size = (data_len - 2) - index
        bArr2 = bytearray([0] * param_size)
        bArr2[:] = self.buffer[index + 4 : index + 4 + param_size]

        return bytearray(bArr2)

    @property
    def is_valid(self):
        expected = BleResponseCode.__members__.get(self.request.command.name)
        return self.completed and expected is not None and self.command is expected

    @property
    def completed(self):
        if self.users is not None:
            return self.users.completed
        return True if self.length > 3 and self.length >= self.package_len else False

    @property
    def length(self):
        return len(self.buffer)

    @property
    def data_len(self):
        return (
            int.from_bytes(self.buffer[1:3], byteorder="little")
            if self.length > 3
            else 0
        )

    @property
    def package_len(self):
        return self.data_len + 4 if self.length > 3 else 0

    @property
    def package(self):
        return self.buffer[: self.package_len - 1]

    @property
    def command(self) -> BleResponseCode | Any:
        return BleResponseCode(self.buffer[3]) if self.completed else None

    @property
    def success(self) -> bool:
        if self.users is not None:
            return self.users.completed and self.receive_error is None
        if not self.completed or self.length <= 4:
            return False
        # UL3 data-bearing replies put payload at byte 4 (no status byte), including
        # Replace/Critical level 0. Detect by model, not by whether byte 4 is zero.
        if self.command.name in self.device.protocol.payload_only_commands:
            minimum_length = 6 if self.command == BleResponseCode.READ_TIME else 3
            return self.is_valid and self.data_len >= minimum_length
        return self.buffer[4] == 0

    @property
    def data(self) -> bytearray:
        if self.is_valid:
            if self.command.name in self.device.protocol.payload_only_commands:
                return self._parameter(0) or bytearray()
            return self._parameter(1) or bytearray()
        else:
            return bytearray()

    async def _read_response(self):
        try:
            logger.debug(
                "(%s) Parsed response cmd=%s success=%s package=%s data=%s",
                self.device.mac_uuid,
                self.command.name,
                self.success,
                self.package.hex(),
                self.data.hex(),
            )
            self.device.debug(
                "(%s) Response %s (%s): %s",
                self.device.mac_uuid,
                self.command.name,
                "Success" if self.success else "Failed",
                self.package.hex(),
            )
            if not self.success:
                logger.warning(
                    "(%s) Lock reported failure for %s: %s",
                    self.device.mac_uuid,
                    self.command.name,
                    self.package.hex(),
                )
                if self.command == BleResponseCode.GET_BATTERY:
                    self.device.record_battery_read_failure()
                return

            if self.command == BleResponseCode.GET_LOCK_STATUS:
                # UL3 ACK is often just success (7f 03 00 d1 00 <crc>) with no mode/door bytes.
                if len(self.data) >= 2:
                    self.device.lock_mode = int(self.data[0])
                    self.device.door_status = int(self.data[1])
                    self.device.debug(
                        "(%s) lock:%s (%s) | door:%s (%s)",
                        self.device.mac_uuid,
                        self.device.lock_mode,
                        LOCK_MODE.get(self.device.lock_mode, "Unknown"),
                        self.device.door_status,
                        DOOR_STATUS.get(self.device.door_status, "Unknown"),
                    )
                else:
                    self.device.debug(
                        "(%s) GET_LOCK_STATUS ack (no status payload): %s",
                        self.device.mac_uuid,
                        self.package.hex(),
                    )
            elif self.command == BleResponseCode.SET_LOCK_STATUS:
                if len(self.data) >= 1:
                    self.device.lock_mode = self.data[0]
                elif self.request.data:
                    self.device.lock_mode = self.request.data[0]
                self.device.debug(
                    f"({self.device.mac_uuid}) workmode:{self.device.lock_mode}"
                )

            elif self.command == BleResponseCode.GET_BATTERY:
                # UL3 HCI: level at byte 4 (package 7f0300c3<level><crc>).
                # U-Bolt: [4]=status0, level in data via _parameter(1).
                if len(self.data) >= 1:
                    level = int(self.data[0])
                else:
                    self.device.record_battery_read_failure()
                    return
                self.device.record_battery_read_success(level)
                self.device.debug(
                    f"({self.device.mac_uuid}) power level:{self.device.battery}, {BATTERY_LEVEL.get(self.device.battery, 'Unknown')}"
                )

            elif self.command == BleResponseCode.GET_AUTOLOCK:
                (self.device.autolock_time, self.device.autolock_mode) = (
                    parse_autolock_response(
                        self.data, bt264=self.device.protocol.bt264_layout
                    )
                )
                self.device.debug(
                    "(%s) autolock:%s mode:%s",
                    self.device.mac_uuid,
                    self.device.autolock_time,
                    self.device.autolock_mode,
                )

            elif self.command == BleResponseCode.SET_AUTOLOCK:
                if len(self.data) >= 2:
                    self.device.autolock_time = bytes_to_int2(self.data[:2])
                    self.device.debug(
                        "(%s) autolock:%s",
                        self.device.mac_uuid,
                        self.device.autolock_time,
                    )

            elif self.command == BleResponseCode.GET_MUTE:
                self.device.mute = bool(self.data[0])
                self.device.debug(
                    "(%s) mute:%s", self.device.mac_uuid, self.device.mute
                )

            elif self.command == BleResponseCode.GET_SN:
                self.device.sn = bytes_to_ascii(self.data) or ""
                self.device.debug(
                    "(%s) serial:%s", self.device.mac_uuid, self.device.sn
                )

            elif self.command == BleResponseCode.GET_MODEL:
                self.device.reported_model, self.device.firmware_version = (
                    parse_model_response(self.data)
                )

            elif self.command == BleResponseCode.READ_TIME:
                # UL3 HCI: 4-byte time starts at byte 4. U-Bolt: status0 then time in data.
                self.device.calendar = date_from_4bytes(self.data)
                if self.device.calendar:
                    self.device.device_time_offset = (
                        datetime.datetime.now() - self.device.calendar
                    )
                self.device.debug(
                    "(%s) device time:%s", self.device.mac_uuid, self.device.calendar
                )

            elif self.command == BleResponseCode.SET_WORK_MODE:
                if self.success:
                    self.device.lock_mode = self.data[0]
                    self.device.debug(
                        f"({self.device.mac_uuid}) workmode:{self.device.lock_mode}"
                    )

            elif self.command == BleResponseCode.UNLOCK:
                self.device.lock_status = DeviceLockStatus.UNLOCKED.value
                self.device.debug(
                    f"({self.device.mac_uuid}) {self.device.name} - Unlocked."
                )

            elif self.command == BleResponseCode.BOLT_LOCK:
                self.device.lock_status = DeviceLockStatus.LOCKED.value
                self.device.debug(
                    f"({self.device.mac_uuid}) {self.device.name} - Bolt Locked"
                )

            elif self.command == BleResponseCode.LOCK_STATUS:
                data = self.data
                if len(data) < 2:
                    raise ValueError(
                        f"LOCK_STATUS returned {len(data)} bytes; expected at least 2"
                    )
                self.device.lock_status = int(data[0])
                self.device.door_status = int(data[1])
                self.device.debug(
                    "(%s) lock:%s | door:%s",
                    self.device.mac_uuid,
                    self.device.lock_status,
                    self.device.door_status,
                )
                # Some U-Bolt Pro firmware stops after battery and lock mode.
                if len(data) >= 3:
                    self.device.battery = int(data[2])
                if len(data) >= 4:
                    self.device.lock_mode = int(data[3])
                self.device.lock_status_has_mute = len(data) >= 5
                if len(data) >= 5:
                    self.device.mute = bool(data[4])
                    if self.device.protocol.bt264_layout and len(data) >= 9:
                        self.device.calendar = date_from_4bytes(data[5:9])
                        self.device.device_time_offset = (
                            datetime.datetime.now() - self.device.calendar
                        )
                    self.device.debug(
                        f"({self.device.mac_uuid}) power level:{self.device.battery} | mute:{self.device.mute} | mode:{self.device.lock_mode}"
                    )

            self.device.last_successful_communication = datetime.datetime.now(
                datetime.UTC
            )
            self.device.debug(
                f"({self.device.mac_uuid}) Command Completed - {self.command.name}"
            )

        except Exception as e:
            raise self.device.error(
                UtecBleDeviceError(
                    f"Error updating lock data for {self.device.name}({self.device.mac_uuid}).",
                    f"While handling {self.command.name}: {e}",
                )
            )


class UtecBleDeviceKey:
    @staticmethod
    async def get_shared_key(client: BleakClient, device: UtecBleDevice) -> bytes:
        device.debug(
            "(%s) Inspecting key characteristics STATIC=%s MD5=%s ECC=%s",
            client.address,
            bool(client.services.get_characteristic(DeviceKeyUUID.STATIC.value)),
            bool(client.services.get_characteristic(DeviceKeyUUID.MD5.value)),
            bool(client.services.get_characteristic(DeviceKeyUUID.ECC.value)),
        )
        if client.services.get_characteristic(DeviceKeyUUID.STATIC.value):
            device.debug("(%s) Using STATIC key exchange.", client.address)
            device.debug(
                "(%s) Reading STATIC key characteristic %s",
                client.address,
                DeviceKeyUUID.STATIC.value,
            )
            secret = await client.read_gatt_char(DeviceKeyUUID.STATIC.value)
            device.debug(
                "(%s) STATIC key secret:%s", client.address, _redacted_bytes(secret)
            )
            return device.protocol.static_key(secret)
        elif client.services.get_characteristic(DeviceKeyUUID.MD5.value):
            device.debug("(%s) Using MD5 key exchange.", client.address)
            return await UtecBleDeviceKey.get_md5_key(client, device)
        elif client.services.get_characteristic(DeviceKeyUUID.ECC.value):
            device.debug("(%s) Using ECC key exchange.", client.address)
            return await UtecBleDeviceKey.get_ecc_key(client, device)
        else:
            raise NotImplementedError(f"({client.address}) Unknown encryption.")

    @staticmethod
    async def get_ecc_key(client: BleakClient, device: UtecBleDevice) -> bytes:
        try:
            private_key = SigningKey.generate(curve=SECP128r1)
            received_pubkey = []
            public_key = private_key.get_verifying_key()  # type: ignore
            pub_x = public_key.pubkey.point.x().to_bytes(16, "little")  # type: ignore
            pub_y = public_key.pubkey.point.y().to_bytes(16, "little")  # type: ignore

            notification_event = asyncio.Event()

            def notification_handler(sender, data):
                device.debug(
                    "(%s) ECC notification chunk sender=%s data=%s",
                    client.address,
                    getattr(sender, "uuid", sender),
                    data.hex(),
                )
                received_pubkey.append(data)
                if len(received_pubkey) == 2:
                    notification_event.set()

            device.debug("(%s) Starting ECC notify.", client.address)
            await client.start_notify(DeviceKeyUUID.ECC.value, notification_handler)
            try:
                device.debug(
                    "(%s) ECC notify active on %s",
                    client.address,
                    DeviceKeyUUID.ECC.value,
                )
                device.debug(
                    "(%s) Writing ECC public key X=%s", client.address, pub_x.hex()
                )
                await client.write_gatt_char(DeviceKeyUUID.ECC.value, pub_x)
                device.debug(
                    "(%s) Writing ECC public key Y=%s", client.address, pub_y.hex()
                )
                await client.write_gatt_char(DeviceKeyUUID.ECC.value, pub_y)
                device.debug("(%s) Waiting for ECC key response.", client.address)
                await asyncio.wait_for(
                    notification_event.wait(), timeout=RESPONSE_TIMEOUT_SECONDS
                )
            finally:
                await client.stop_notify(DeviceKeyUUID.ECC.value)
            device.debug(
                "(%s) Received ECC public key parts=%s",
                client.address,
                len(received_pubkey),
            )

            rec_key_point = Point(
                SECP128r1.curve,
                int.from_bytes(received_pubkey[0], "little"),
                int.from_bytes(received_pubkey[1], "little"),
            )
            shared_point = private_key.privkey.secret_multiplier * rec_key_point  # type: ignore
            shared_key = int.to_bytes(shared_point.x(), 16, "little")
            device.debug(
                "(%s) ECC key updated: %s", client.address, _redacted_bytes(shared_key)
            )
            return shared_key
        except Exception as e:
            e.add_note(f"({client.address}) Failed to update ECC key: {e}")
            raise device.error(e)

    @staticmethod
    async def get_md5_key(client: BleakClient, device: UtecBleDevice) -> bytes:
        try:
            device.debug(
                "(%s) Reading MD5 key characteristic %s",
                client.address,
                DeviceKeyUUID.MD5.value,
            )
            secret = await client.read_gatt_char(DeviceKeyUUID.MD5.value)

            device.debug(
                "(%s) MD5 key secret: %s", client.address, _redacted_bytes(secret)
            )

            if len(secret) != 16:
                raise device.error(
                    ValueError(f"({client.address}) Expected secret of length 16.")
                )

            part1 = struct.unpack("<Q", secret[:8])[0]  # Little-endian
            part2 = struct.unpack("<Q", secret[8:])[0]

            xor_val1 = (
                part1 ^ 0x716F6C6172744C55
            )  # this value corresponds to 'ULtraloq' in little-endian
            xor_val2_part1 = (part2 >> 56) ^ (part1 >> 56) ^ 0x71
            xor_val2_part2 = ((part2 >> 48) & 0xFF) ^ ((part1 >> 48) & 0xFF) ^ 0x6F
            xor_val2_part3 = ((part2 >> 40) & 0xFF) ^ ((part1 >> 40) & 0xFF) ^ 0x6C
            xor_val2_part4 = ((part2 >> 32) & 0xFF) ^ ((part1 >> 32) & 0xFF) ^ 0x61
            xor_val2_part5 = ((part2 >> 24) & 0xFF) ^ ((part1 >> 24) & 0xFF) ^ 0x72
            xor_val2_part6 = ((part2 >> 16) & 0xFF) ^ ((part1 >> 16) & 0xFF) ^ 0x74
            xor_val2_part7 = ((part2 >> 8) & 0xFF) ^ ((part1 >> 8) & 0xFF) ^ 0x4C
            xor_val2_part8 = (part2 & 0xFF) ^ (part1 & 0xFF) ^ 0x55

            xor_val2 = (
                (xor_val2_part1 << 56)
                | (xor_val2_part2 << 48)
                | (xor_val2_part3 << 40)
                | (xor_val2_part4 << 32)
                | (xor_val2_part5 << 24)
                | (xor_val2_part6 << 16)
                | (xor_val2_part7 << 8)
                | xor_val2_part8
            )

            xor_result = struct.pack("<QQ", xor_val1, xor_val2)

            m = hashlib.md5()
            m.update(xor_result)
            result = m.digest()

            bVar2 = (part1 & 0xFF) ^ 0x55
            if bVar2 & 1:
                m = hashlib.md5()
                m.update(result)
                result = m.digest()

            device.debug("(%s) MD5 key: %s", client.address, _redacted_bytes(result))
            return result

        except Exception as e:
            e.add_note(f"({client.address}) Failed to update MD5 key: {e}")
            raise device.error(e)
