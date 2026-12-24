"""Recognising WHOOP devices from what they advertise."""

from dataclasses import dataclass
from enum import StrEnum
import re

from .const import (
    POWERPACK_NAME_PREFIX,
    STRAP_NAME_PREFIX,
    UUID_GEN4_SERVICE,
    UUID_GEN5_SERVICE,
    UUID_POWERPACK_SERVICE,
    Generation,
)

_BASE_UUID_SUFFIX = "-0000-1000-8000-00805f9b34fb"
# A strap advertises "WHOOP " and its serial number: a digit, then capitals
# and digits. That keeps other devices whose name starts with the same five
# letters out.
_STRAP_NAME = re.compile(rf"^{STRAP_NAME_PREFIX} ([0-9][0-9A-Z]{{5,}})$")
# A PowerPack advertises "WB" and its serial number.
_POWERPACK_NAME = re.compile(
    rf"^{POWERPACK_NAME_PREFIX}(?=[0-9A-Z]*[0-9])([0-9A-Z]{{6,}})$"
)


class DeviceKind(StrEnum):
    """What kind of WHOOP device an advertisement comes from."""

    STRAP = "strap"
    POWERPACK = "powerpack"


@dataclass(frozen=True, slots=True)
class Classification:
    """What an advertisement says about its device."""

    kind: DeviceKind
    # None when a strap advertises only its name and the heart rate service,
    # which both generations do while they broadcast their heart rate.
    generation: Generation | None
    serial: str | None

    @property
    def serial_tail(self) -> str | None:
        """Return the last four characters of the serial number."""
        return self.serial[-4:] if self.serial else None


@dataclass(frozen=True, slots=True)
class RawAdvertisement:
    """The fields of a raw advertisement this integration reads."""

    local_name: str | None
    service_uuids: tuple[str, ...]


def classify(
    local_name: str | None, service_uuids: list[str] | tuple[str, ...]
) -> Classification | None:
    """Return what kind of WHOOP device advertises this, or None.

    A PowerPack is known by its service. A strap is known by its service, or
    by its name when it only advertises the heart rate service.
    """
    uuids = {uuid.lower() for uuid in service_uuids}
    name = (local_name or "").strip()
    if UUID_POWERPACK_SERVICE in uuids:
        match = _POWERPACK_NAME.match(name)
        return Classification(
            DeviceKind.POWERPACK, None, match.group(1) if match else None
        )
    match = _STRAP_NAME.match(name)
    serial = match.group(1) if match else None
    if UUID_GEN5_SERVICE in uuids:
        return Classification(DeviceKind.STRAP, Generation.GEN5, serial)
    if UUID_GEN4_SERVICE in uuids:
        return Classification(DeviceKind.STRAP, Generation.GEN4, serial)
    if match:
        return Classification(DeviceKind.STRAP, None, serial)
    return None


def _uuid16(raw: bytes) -> str:
    return f"0000{int.from_bytes(raw, 'little'):04x}{_BASE_UUID_SUFFIX}"


def _uuid128(raw: bytes) -> str:
    text = raw[::-1].hex()
    return f"{text[:8]}-{text[8:12]}-{text[12:16]}-{text[16:20]}-{text[20:]}"


def parse_raw_advertisement(raw: bytes) -> RawAdvertisement:
    """Read the name and services out of raw advertisement data.

    Some scanners hand over a fixed-size buffer with zero bytes after the
    data: a structure of length 0 ends it. A structure that claims to run
    past the buffer ends it too.
    """
    name: str | None = None
    complete = False
    uuids: list[str] = []
    offset = 0
    while offset < len(raw):
        length = raw[offset]
        if length == 0:
            break
        end = offset + 1 + length
        if end > len(raw):
            break
        kind = raw[offset + 1]
        value = raw[offset + 2 : end]
        if kind == 0x09:
            name = value.decode("utf-8", errors="replace")
            complete = True
        elif kind == 0x08 and not complete:
            # A shortened name only counts where there is no complete one.
            name = value.decode("utf-8", errors="replace")
        elif kind in (0x02, 0x03):
            uuids.extend(_uuid16(value[i : i + 2]) for i in range(0, len(value) - 1, 2))
        elif kind in (0x06, 0x07):
            uuids.extend(
                _uuid128(value[i : i + 16]) for i in range(0, len(value) - 15, 16)
            )
        offset = end
    return RawAdvertisement(name, tuple(uuids))
