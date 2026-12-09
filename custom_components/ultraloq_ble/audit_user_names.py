"""Optional cloud directory enrichment for locally retrieved audit records."""

import asyncio
from time import monotonic

from aiohttp import ClientError

from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import CONF_CLOUD_ACCESS, DOMAIN, LOGGER, UTEC_LOCKDATA
from .utecio.api import InvalidCredentials, InvalidResponse, UtecClient


async def async_add_audit_user_names(hass, lock, records):
    """Use a per-entry, per-lock directory cache; cloud errors never hide logs."""
    for record in records:
        record.setdefault("user_name", None)
    if not any(record.get("user_id") is not None and not record["user_name"] for record in records):
        return
    for entry_id, runtime in hass.data.get(DOMAIN, {}).items():
        if lock not in runtime.get(UTEC_LOCKDATA, []):
            continue
        entry = hass.config_entries.async_get_entry(entry_id)
        if (entry is None or not entry.data.get(CONF_CLOUD_ACCESS, True)
                or not entry.data.get(CONF_EMAIL) or not entry.data.get(CONF_PASSWORD)):
            return
        cache = runtime.setdefault("audit_user_names", {}).setdefault(
            str(lock.mac_uuid), {"names": {}, "refresh_after": 0, "lock": asyncio.Lock()}
        )
        async with cache["lock"]:
            if monotonic() >= cache["refresh_after"]:
                # Back off on failure, including empty/unsupported directory replies.
                cache["refresh_after"] = monotonic() + 60
                client = UtecClient(
                    entry.data[CONF_EMAIL], entry.data[CONF_PASSWORD],
                    session=async_get_clientsession(hass),
                )
                client.timeout = 10
                try:
                    async with asyncio.timeout(15):
                        names = await client.get_user_names(str(lock.mac_uuid))
                except (ClientError, TimeoutError, InvalidCredentials, InvalidResponse) as err:
                    LOGGER.warning(
                        "Audit user-name lookup failed for %s (%s); returning logs with cached names when available",
                        lock.name, type(err).__name__,
                    )
                else:
                    cache["names"] = names
                    cache["refresh_after"] = monotonic() + 3600
            for record in records:
                if not record["user_name"]:
                    record["user_name"] = cache["names"].get(record.get("user_id"))
        return
