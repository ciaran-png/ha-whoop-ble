"""Helpers shared by the tests: advertisements, entries and waiting."""

import asyncio
from collections.abc import Callable
import time
from typing import Any

from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData

from custom_components.whoop_ble.const import (
    CONF_GENERATION,
    CONF_KIND,
    CONF_LIVE_HEART_RATE,
    CONF_MODE,
    CONF_SERIAL_TAIL,
    CONF_STORED_RECORDS,
    DOMAIN,
    Mode,
    StoredRecords,
)
from custom_components.whoop_ble.protocol import parse_raw_advertisement
from custom_components.whoop_ble.protocol.const import (
    UUID_GEN5_SERVICE,
    UUID_HEART_RATE_SERVICE,
    UUID_POWERPACK_SERVICE,
)
from homeassistant.components import bluetooth
from homeassistant.components.bluetooth import SOURCE_LOCAL, BluetoothServiceInfoBleak
from homeassistant.core import HomeAssistant

from . import (
    POWERPACK_ADDRESS,
    POWERPACK_NAME,
    POWERPACK_TITLE,
    STRAP_ADDRESS,
    STRAP_NAME,
    STRAP_TITLE,
)
from .helpers import MockConfigEntry


def make_service_info(
    *,
    address: str = STRAP_ADDRESS,
    name: str | None = STRAP_NAME,
    service_uuids: list[str] | None = None,
    rssi: int = -60,
    connectable: bool = True,
    source: str = SOURCE_LOCAL,
    raw: bytes | None = None,
) -> BluetoothServiceInfoBleak:
    """Build the service info a scanner would report for one advertisement."""
    uuids = [UUID_GEN5_SERVICE] if service_uuids is None else service_uuids
    advertisement = AdvertisementData(
        local_name=name,
        manufacturer_data={},
        service_data={},
        service_uuids=uuids,
        tx_power=-127,
        rssi=rssi,
        platform_data=(),
    )
    return BluetoothServiceInfoBleak(
        name=name or address,
        address=address,
        rssi=rssi,
        manufacturer_data={},
        service_data={},
        service_uuids=uuids,
        source=source,
        device=BLEDevice(address, name, {}),
        advertisement=advertisement,
        connectable=connectable,
        time=time.monotonic(),
        tx_power=None,
        raw=raw,
    )


def service_info_from_raw(
    raw: bytes, address: str, rssi: int = -60
) -> BluetoothServiceInfoBleak:
    """Build service info from raw advertisement data, as a proxy reports it."""
    parsed = parse_raw_advertisement(raw)
    return make_service_info(
        address=address,
        name=parsed.local_name,
        service_uuids=list(parsed.service_uuids),
        rssi=rssi,
        raw=raw,
    )


STRAP_SERVICE_INFO = make_service_info()
STRAP_BROADCAST_SERVICE_INFO = make_service_info(
    service_uuids=[UUID_HEART_RATE_SERVICE]
)
POWERPACK_SERVICE_INFO = make_service_info(
    address=POWERPACK_ADDRESS,
    name=POWERPACK_NAME,
    service_uuids=[UUID_POWERPACK_SERVICE],
)


def inject_service_info(hass: HomeAssistant, info: BluetoothServiceInfoBleak) -> None:
    """Feed one advertisement to the Bluetooth manager."""
    bluetooth.async_get_advertisement_callback(hass)(info)


def strap_entry(
    *,
    mode: Mode = Mode.BROADCAST,
    stored_records: StoredRecords | None = None,
    live_heart_rate: bool = True,
    generation: int | None = 5,
    address: str = STRAP_ADDRESS,
) -> MockConfigEntry:
    """Return a config entry for a strap."""
    options: dict[str, Any] = {CONF_MODE: mode.value}
    if mode is Mode.STANDALONE:
        options[CONF_LIVE_HEART_RATE] = live_heart_rate
        if stored_records is not None:
            options[CONF_STORED_RECORDS] = stored_records.value
    return MockConfigEntry(
        domain=DOMAIN,
        title=STRAP_TITLE,
        unique_id=address,
        data={
            CONF_KIND: "strap",
            CONF_GENERATION: generation,
            CONF_SERIAL_TAIL: "0001",
        },
        options=options,
    )


def powerpack_entry() -> MockConfigEntry:
    """Return a config entry for a PowerPack."""
    return MockConfigEntry(
        domain=DOMAIN,
        title=POWERPACK_TITLE,
        unique_id=POWERPACK_ADDRESS,
        data={CONF_KIND: "powerpack", CONF_GENERATION: None, CONF_SERIAL_TAIL: "0001"},
    )


async def setup_entry(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Add an entry to Home Assistant and set it up."""
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def wait_for(condition: Callable[[], Any], *, timeout: float = 5.0) -> None:
    """Wait until ``condition`` holds. The session runs in a background task."""
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("the condition was not met in time")
        await asyncio.sleep(0.005)


async def settle(hass: HomeAssistant, rounds: int = 20) -> None:
    """Let the background session and the state machine catch up."""
    for _ in range(rounds):
        await asyncio.sleep(0)
    await hass.async_block_till_done()
