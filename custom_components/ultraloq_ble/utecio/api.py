"""Python script for fetching account ID and password."""

### Original code courtesy of RobertD502
from __future__ import annotations

from collections.abc import Mapping
import json
import secrets
import string
import time
from typing import Any

from aiohttp import ClientResponse, ClientSession

from . import canonical_model, known_devices, logger
from .ble.lock import UtecBleLock

### Headers

CONTENT_TYPE = "application/x-www-form-urlencoded"
ACCEPT_ENCODING = "gzip, deflate, br"
USER_AGENT = "U-tec/2.1.14 (iPhone; iOS 15.1; Scale/3.00)"
ACCEPT_LANG = "en-US;q=1, it-US;q=0.9"
HEADERS = {
    "accept": "*/*",
    "content-type": CONTENT_TYPE,
    "accept-encoding": ACCEPT_ENCODING,
    "user-agent": USER_AGENT,
    "accept-language": ACCEPT_LANG,
}

### Token Body
APP_ID = "13ca0de1e6054747c44665ae13e36c2c"
CLIENT_ID = "1375ac0809878483ee236497d57f371f"
TIME_ZONE = "-4"
VERSION = "V3.2"


class InvalidResponse(Exception):
    """Unknown response from UTEC servers."""


class InvalidCredentials(Exception):
    """Could not login to UTEC servers."""


def build_ble_devices(api_devices: list[dict[str, Any]]) -> list[UtecBleLock]:
    """Build BLE lock objects from raw API metadata."""

    devices = []
    for api_device in api_devices:
        # The account can include non-lock devices (e.g. U-tec smart plugs)
        # that have no "user" credentials; skip them instead of crashing.
        user = api_device.get("user") if isinstance(api_device, dict) else None
        if not isinstance(user, dict) or "password" not in user:
            logger.debug(
                "Skipping non-lock device %s",
                api_device.get("name") if isinstance(api_device, dict) else api_device,
            )
            continue
        device = UtecBleLock.from_json(api_device)
        if device.capabilities.bluetooth:
            devices.append(device)
        else:
            logger.debug("Skipping non-BLE Ultraloq model %s", device.model)
            continue
        if canonical_model(device.model) not in known_devices:
            logger.warning(
                "Treating unknown Ultraloq model as BLE-capable: %s", device.model
            )
    return devices


class UtecClient:
    """U-Tec Client."""

    def __init__(
        self, email: str, password: str, session: ClientSession = None
    ) -> None:
        """Initialize U-Tec client using the user provided email and password.

        session: aiohttp.ClientSession
        """

        self.mobile_uuid: str | None = None
        self.email: str = email
        self.password: str = password
        self.session = session
        self.token: str | None = None
        self.timeout: int = 5 * 60
        self.addresses: list = []
        self.rooms: list = []
        self.devices: list = []
        self._generate_random_mobile_uuid(32)

    def _generate_random_mobile_uuid(self, length: int) -> None:
        """Generates a random mobile device UUID."""

        letters_nums = string.ascii_uppercase + string.digits
        self.mobile_uuid = "".join(secrets.choice(letters_nums) for i in range(length))

    @staticmethod
    def _is_error_response(response: Mapping[str, Any]) -> bool:
        """Return True when the API response clearly indicates failure."""

        error = response.get("error")
        if isinstance(error, str):
            return bool(error.strip())
        if error not in (None, False, 0, "0", ""):
            return True

        success = response.get("success")
        if success is not None:
            return not bool(success)

        code = response.get("code")
        if code is not None:
            return str(code) not in {"0", "200"}

        status = response.get("status")
        if isinstance(status, str):
            return status.lower() not in {"0", "200", "ok", "success"}

        return False

    @classmethod
    def _ensure_success(cls, response: dict[str, Any], message: str) -> dict[str, Any]:
        """Validate a response and raise a meaningful exception when it fails."""

        if not isinstance(response, dict) or not response:
            raise InvalidResponse(message)

        if cls._is_error_response(response):
            raise InvalidResponse(
                response.get("message")
                or response.get("msg")
                or response.get("error")
                or message
            )

        return response

    @classmethod
    def _response_list(
        cls, response: dict[str, Any], message: str
    ) -> list[dict[str, Any]]:
        """Reject failed or malformed listings instead of returning partial metadata."""

        records = cls._ensure_success(response, message).get("data")
        if not isinstance(records, list) or any(
            not isinstance(record, dict) for record in records
        ):
            raise InvalidResponse(message)
        return records

    async def _fetch_token(self) -> None:
        """Fetch the token that is used to log into the app."""

        url = "https://uemc.u-tec.com/app/token"
        data = {
            "appid": APP_ID,
            "clientid": CLIENT_ID,
            "timezone": TIME_ZONE,
            "uuid": self.mobile_uuid,
            "version": VERSION,
        }

        response = self._ensure_success(
            await self._post(url, HEADERS, data),
            "Error fetching token from UTEC servers.",
        )

        token = response.get("data", {}).get("token")
        if not token:
            raise InvalidResponse("Token missing from UTEC response.")

        self.token = token

    async def _login(self) -> None:
        """Log in to account using previous token obtained."""

        url = "https://cloud.u-tec.com/app/user/login"
        auth_data = {
            "email": self.email,
            "timestamp": str(time.time()),
            "password": self.password,
        }
        data = {"data": json.dumps(auth_data), "token": self.token}

        response = await self._post(url, HEADERS, data)
        try:
            self._ensure_success(response, "Login/password combination not found.")
        except InvalidResponse as err:
            logger.debug("UTEC login failed: %s", err)
            raise InvalidCredentials(str(err)) from err

    async def _get_addresses(self) -> None:
        """Fetch all addresses associated with an account."""

        url = "https://cloud.u-tec.com/app/address"
        body_data = {"timestamp": str(time.time())}
        data = {"data": json.dumps(body_data), "token": self.token}

        response = await self._post(url, HEADERS, data)
        for address in self._response_list(response, "Could not fetch Utec addresses."):
            self.addresses.append(address)

    async def _get_rooms_at_address(self, address) -> None:
        """Get all the room IDs within an address."""

        url = "https://cloud.u-tec.com/app/room"
        body_data = {"id": address["id"], "timestamp": str(time.time())}
        data = {"data": json.dumps(body_data), "token": self.token}

        response = await self._post(url, HEADERS, data)
        for room in self._response_list(response, "Could not fetch Utec rooms."):
            self.rooms.append(room)

    async def _get_devices_in_room(self, room) -> None:
        """Fetches all the devices that are located in a room."""

        url = "https://cloud.u-tec.com/app/device/list"
        body_data = {"room_id": room["id"], "timestamp": str(time.time())}
        data = {"data": json.dumps(body_data), "token": self.token}

        response = await self._post(url, HEADERS, data)
        for api_device in self._response_list(
            response, "Could not fetch Utec devices."
        ):
            self.devices.append(api_device)

    async def get_user_names(self, uuid: str) -> dict[int, str]:
        """Fetch a lock's directory, retaining only IDs and display names."""
        await self.connect()
        response = await self._post(
            "https://cloud.u-tec.com/app/device/lock/user", HEADERS,
            {"data": json.dumps({"uuid": uuid}), "token": self.token},
        )
        names = {}
        for user in self._response_list(response, "Could not fetch lock user names."):
            uid, name = user.get("uid"), user.get("name")
            if isinstance(uid, str) and len(uid) <= 10 and uid.isascii() and uid.isdecimal():
                uid = int(uid)
            if (type(uid) is not int or not 0 <= uid < 0xFFFFFFFF
                    or not isinstance(name, str) or not name.strip()):
                continue
            if uid in names and names[uid] != name.strip():
                raise InvalidResponse("Conflicting names for the same lock user ID.")
            names[uid] = name.strip()
        return names

    async def _post(
        self, url: str, headers: dict[str, str], data: dict[str, str]
    ) -> dict[str, Any]:
        """Make POST API call."""
        if not self.session:
            self.session = ClientSession()

        async with self.session.post(
            url, headers=headers, data=data, timeout=self.timeout
        ) as resp:
            return await self._response(resp)

    @staticmethod
    async def _response(resp: ClientResponse) -> dict[str, Any]:
        """Return response from API call."""

        try:
            response: dict[str, Any] = await resp.json()
        except Exception as err:
            logger.debug("Failed to decode UTEC response: %s", err)
        else:
            return response
        return {}

    async def connect(self):
        await self._fetch_token()
        await self._login()

    async def sync_devices(self):
        self.addresses.clear()
        self.rooms.clear()
        self.devices.clear()
        await self.connect()
        await self._get_addresses()
        for address in self.addresses:
            await self._get_rooms_at_address(address)
        for room in self.rooms:
            await self._get_devices_in_room(room)

    async def get_json(self) -> list:
        await self.sync_devices()

        return self.devices

    async def get_ble_devices(self, sync: bool = True) -> list[UtecBleLock]:
        """Return API devices converted to BLE lock objects."""

        if sync:
            await self.sync_devices()
        return build_ble_devices(self.devices)
