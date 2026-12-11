"""Recognize Ultraloq advertisements without starting a separate scanner."""

from fnmatch import fnmatchcase

from .utecio.advertisement import MANUFACTURER_ID, parse_advertisement
from .utecio.enums import DeviceServiceUUID

LOCAL_NAMES = (
    "U-Bolt*",
    "UL3*",
    "SmartLockByBle*",
    "ULTRALOQ*",
    "Ultraloq*",
    "Lever*",
    "LEVER*",
    "Latch*",
    "LATCH*",
    "UL1*",
    "UL300*",
    "Bolt*",
)


def is_ultraloq(info):
    """Names identify families, never an exact model or a wake-address pairing."""
    return (
        any(fnmatchcase(info.name or "", pattern) for pattern in LOCAL_NAMES)
        or DeviceServiceUUID.LOCK.value in info.service_uuids
        or parse_advertisement(info.manufacturer_data.get(MANUFACTURER_ID, b""))
        is not None
    )
