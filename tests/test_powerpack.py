"""The Wireless PowerPack: read now and then, and not connected in between."""

import asyncio
from collections.abc import Callable, Generator
from datetime import datetime, timedelta
from itertools import pairwise
import logging
import time
from typing import Any
from unittest.mock import patch

from bleak.exc import BleakError
import pytest

from custom_components.whoop_ble.const import (
    DOMAIN,
    MANUFACTURER,
    POWERPACK_POLL_INTERVAL,
)
from custom_components.whoop_ble.coordinator import (
    RSSI_REPORT_INTERVAL,
    WhoopCoordinator,
)
from custom_components.whoop_ble.protocol.const import (
    UUID_BATTERY_LEVEL,
    UUID_BATTERY_SERVICE,
    UUID_FIRMWARE_REVISION,
    UUID_HARDWARE_REVISION,
    UUID_MODEL_NUMBER,
    UUID_POWERPACK_SERVICE,
    UUID_SERIAL_NUMBER,
)
from homeassistant.components import bluetooth
from homeassistant.components.bluetooth.const import UNAVAILABLE_TRACK_SECONDS
from homeassistant.config_entries import RELOAD_AFTER_UPDATE_DELAY, ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from . import POWERPACK_ADDRESS, POWERPACK_NAME, POWERPACK_TITLE
from .common import (
    POWERPACK_SERVICE_INFO,
    inject_service_info,
    make_service_info,
    powerpack_entry,
    setup_entry,
    wait_for,
)
from .helpers import MockConfigEntry, async_fire_time_changed
from .sim import FakeClient, SimNetwork, SimPowerPack

POLL_INTERVAL = "custom_components.whoop_ble.coordinator.POWERPACK_POLL_INTERVAL"

BATTERY = "sensor.whoop_powerpack_0001_battery"
LAST_SYNC = "sensor.whoop_powerpack_0001_last_sync"
SIGNAL_STRENGTH = "sensor.whoop_powerpack_0001_signal_strength"

# What one read of a PowerPack consists of, in order.
ONE_READ = [
    UUID_MODEL_NUMBER,
    UUID_SERIAL_NUMBER,
    UUID_HARDWARE_REVISION,
    UUID_FIRMWARE_REVISION,
    UUID_BATTERY_LEVEL,
]


class _GatedClient(FakeClient):
    """A connection whose reads wait until the PowerPack lets them through."""

    async def read_gatt_char(self, uuid: str) -> bytearray:
        device = self._device
        assert isinstance(device, WatchedPowerPack)
        device.reading.set()
        await device.gate.wait()
        return await super().read_gatt_char(uuid)


class WatchedPowerPack(SimPowerPack):
    """A PowerPack that keeps a record of everything a client does to it."""

    def __init__(self, address: str) -> None:
        super().__init__(address)
        self.attempts: list[float] = []
        self.sessions: list[FakeClient] = []
        self.reads: list[str] = []
        self.writes: list[tuple[str, bytes]] = []
        # Raised once by the read of a characteristic.
        self.read_errors: dict[str, Exception] = {}
        # Whether the connection is lost as soon as something is read.
        self.drops_on_read = False
        # Services the PowerPack leaves out of its table.
        self.missing_services: set[str] = set()
        # Reads wait while the gate is closed; ``reading`` tells that one waits.
        self.gate = asyncio.Event()
        self.gate.set()
        self.reading = asyncio.Event()

    def service_table(self) -> dict[str, list[str]]:
        return {
            service: characteristics
            for service, characteristics in super().service_table().items()
            if service not in self.missing_services
        }

    def connect(self, on_disconnect: Callable[[Any], None] | None) -> FakeClient:
        self.attempts.append(time.monotonic())
        if self.refuse_connections:
            raise BleakError("The device did not answer")
        self.connections += 1
        client = _GatedClient(self, on_disconnect)
        self.clients.append(client)
        self.sessions.append(client)
        return client

    def read(self, uuid: str) -> bytes:
        self.reads.append(uuid)
        if self.drops_on_read:
            self.drop()
            raise BleakError("Not connected")
        if (error := self.read_errors.pop(uuid, None)) is not None:
            raise error
        return super().read(uuid)

    async def written(self, client: FakeClient, uuid: str, data: bytes) -> None:
        self.writes.append((uuid, data))
        await super().written(client, uuid, data)

    @property
    def subscribed(self) -> set[str]:
        """Return every characteristic a client asked notifications of."""
        return {uuid for client in self.sessions for uuid in client.subscriptions}


def assert_only_read(pack: WatchedPowerPack) -> None:
    """Check that the PowerPack was read, and nothing else."""
    assert pack.writes == []
    assert pack.subscribed == set()
    assert not any(client.paired for client in pack.sessions)
    assert set(pack.reads) <= set(ONE_READ)


def states(hass: HomeAssistant) -> dict[str, str]:
    return {state.entity_id: state.state for state in hass.states.async_all()}


def shown(moment: datetime) -> str:
    """Return a time as a timestamp sensor shows it."""
    return moment.isoformat(timespec="seconds")


async def wait_for_reads(entry: MockConfigEntry, count: int) -> None:
    """Wait until the PowerPack has been read ``count`` times and let go of."""
    state = entry.runtime_data.state
    await wait_for(
        lambda: state.counters.get("sessions") == count and not state.connected
    )


async def read_once(hass: HomeAssistant) -> MockConfigEntry:
    """Let the PowerPack be heard, set up its entry and wait for the first read."""
    inject_service_info(hass, POWERPACK_SERVICE_INFO)
    entry = powerpack_entry()
    await setup_entry(hass, entry)
    await wait_for_reads(entry, 1)
    return entry


async def unload(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert entry.state is ConfigEntryState.NOT_LOADED


def go_out_of_range(hass: HomeAssistant) -> None:
    """Let Home Assistant notice that no scanner hears the PowerPack any more."""
    async_fire_time_changed(
        hass, dt_util.utcnow() + timedelta(seconds=UNAVAILABLE_TRACK_SECONDS + 1)
    )


def pass_time(hass: HomeAssistant, seconds: float) -> None:
    """Run what Home Assistant has scheduled for the next ``seconds``."""
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))


def registered(
    hass: HomeAssistant, entry: MockConfigEntry
) -> tuple[str | None, str | None, str | None, str | None]:
    """Return what the device registry tells about the PowerPack."""
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, POWERPACK_ADDRESS), entry.entry_id
    )
    assert device is not None
    return (device.model, device.hw_version, device.sw_version, device.serial_number)


# What the device registry tells once the PowerPack has been read.
READ = ("Wireless PowerPack", "16", "3.30.7.0", "B5CP0000001")


@pytest.fixture
def pack(network: SimNetwork) -> WatchedPowerPack:
    """Return a PowerPack that serves what was read from a real one."""
    device = WatchedPowerPack(POWERPACK_ADDRESS)
    network.add(device)
    return device


@pytest.fixture
def pauses() -> Generator[list[float]]:
    """Record how long the session task waits before each further attempt."""
    requested: list[float] = []
    pause = WhoopCoordinator._async_pause

    async def recording_pause(
        coordinator: WhoopCoordinator, seconds: float, *, until_seen: bool = False
    ) -> None:
        if not until_seen:
            requested.append(seconds)
        await pause(coordinator, seconds, until_seen=until_seen)

    with patch.object(WhoopCoordinator, "_async_pause", recording_pause):
        yield requested


async def test_entities(
    hass: HomeAssistant, pack: WatchedPowerPack, entity_registry: er.EntityRegistry
) -> None:
    entry = await read_once(hass)

    registered = {
        entity.entity_id: (entity.unique_id, entity.disabled_by, entity.entity_category)
        for entity in er.async_entries_for_config_entry(entity_registry, entry.entry_id)
    }
    diagnostic = EntityCategory.DIAGNOSTIC
    assert registered == {
        BATTERY: (f"{POWERPACK_ADDRESS}_battery", None, diagnostic),
        LAST_SYNC: (f"{POWERPACK_ADDRESS}_last_sync", None, diagnostic),
        SIGNAL_STRENGTH: (
            f"{POWERPACK_ADDRESS}_rssi",
            er.RegistryEntryDisabler.INTEGRATION,
            diagnostic,
        ),
    }
    assert set(states(hass)) == {BATTERY, LAST_SYNC}

    battery = hass.states.get(BATTERY)
    assert battery.state == "3.0"
    assert battery.attributes["friendly_name"] == f"{POWERPACK_TITLE} Battery"
    assert battery.attributes["device_class"] == "battery"
    assert battery.attributes["unit_of_measurement"] == "%"
    assert battery.attributes["state_class"] == "measurement"
    synced = hass.states.get(LAST_SYNC)
    assert synced.attributes["friendly_name"] == f"{POWERPACK_TITLE} Last sync"
    assert synced.attributes["device_class"] == "timestamp"

    await unload(hass, entry)
    assert_only_read(pack)


async def test_values_and_device_registry(
    hass: HomeAssistant, pack: WatchedPowerPack, device_registry: dr.DeviceRegistry
) -> None:
    before = dt_util.utcnow()
    entry = await read_once(hass)
    coordinator = entry.runtime_data

    assert pack.reads == ONE_READ
    assert coordinator.state.battery == 3.0
    assert coordinator.state.counters == {"sessions": 1}
    assert before <= coordinator.state.last_sync <= dt_util.utcnow()
    assert states(hass) == {
        BATTERY: "3.0",
        LAST_SYNC: shown(coordinator.state.last_sync),
    }

    device = device_registry.async_get_device_by_identifier(
        (DOMAIN, POWERPACK_ADDRESS), entry.entry_id
    )
    assert dr.async_entries_for_config_entry(device_registry, entry.entry_id) == [
        device
    ]
    assert device.name == POWERPACK_TITLE
    assert device.manufacturer == MANUFACTURER
    assert device.connections == {(dr.CONNECTION_BLUETOOTH, POWERPACK_ADDRESS)}
    assert device.identifiers == {(DOMAIN, POWERPACK_ADDRESS)}
    assert device.model == "Wireless PowerPack"
    assert device.sw_version == "3.30.7.0"
    assert device.hw_version == "16"
    assert device.serial_number == "B5CP0000001"

    await unload(hass, entry)
    assert_only_read(pack)


async def test_device_before_the_first_read(
    hass: HomeAssistant, pack: WatchedPowerPack, device_registry: dr.DeviceRegistry
) -> None:
    pack.refuse_connections = True
    inject_service_info(hass, POWERPACK_SERVICE_INFO)
    entry = powerpack_entry()
    await setup_entry(hass, entry)
    await wait_for(lambda: len(pack.attempts) >= 1)

    device = device_registry.async_get_device_by_identifier(
        (DOMAIN, POWERPACK_ADDRESS), entry.entry_id
    )
    assert device.name == POWERPACK_TITLE
    assert device.manufacturer == MANUFACTURER
    # That it is a PowerPack is known from the entry, and names its model.
    # Of what only the PowerPack itself can tell, nothing is told yet.
    assert entry.runtime_data.model_name == "Wireless PowerPack"
    assert entry.runtime_data.state.model is None
    assert device.model == "Wireless PowerPack"
    assert device.sw_version is None
    assert device.hw_version is None
    assert device.serial_number is None
    # Heard, but not read yet.
    assert states(hass) == {BATTERY: STATE_UNKNOWN, LAST_SYNC: STATE_UNKNOWN}

    pack.refuse_connections = False
    await wait_for_reads(entry, 1)
    assert registered(hass, entry) == READ

    await unload(hass, entry)
    assert_only_read(pack)


async def test_disconnects_after_each_read(
    hass: HomeAssistant, pack: WatchedPowerPack, pauses: list[float]
) -> None:
    entry = await read_once(hass)

    assert len(pack.sessions) == 1
    assert pack.sessions[0].is_connected is False
    assert not pack.connected
    assert entry.runtime_data.state.connected is False
    # The next read is half an hour away.
    assert POWERPACK_POLL_INTERVAL == 1800.0
    assert pauses == [POWERPACK_POLL_INTERVAL]
    await asyncio.sleep(0.2)
    assert len(pack.attempts) == 1
    assert pack.reads == ONE_READ
    assert hass.states.get(BATTERY).state == "3.0"

    await unload(hass, entry)
    assert_only_read(pack)


async def test_reads_again_after_the_poll_interval(
    hass: HomeAssistant, pack: WatchedPowerPack, pauses: list[float]
) -> None:
    with patch(POLL_INTERVAL, 0.05):
        entry = await read_once(hass)
        coordinator = entry.runtime_data
        first_sync = coordinator.state.last_sync
        assert hass.states.get(BATTERY).state == "3.0"

        pack.values[UUID_BATTERY_LEVEL] = bytes([55])
        await wait_for(lambda: hass.states.get(BATTERY).state == "55.0")
        assert pauses[0] == 0.05
        assert pack.attempts[1] - pack.attempts[0] >= 0.05 - 0.002
        assert coordinator.state.last_sync > first_sync
        assert hass.states.get(LAST_SYNC).state == shown(coordinator.state.last_sync)

        pack.values[UUID_BATTERY_LEVEL] = bytes([56])
        await wait_for(lambda: hass.states.get(BATTERY).state == "56.0")
        reads = coordinator.state.counters["sessions"]
        assert reads >= 3
        assert pack.reads[: 5 * reads] == ONE_READ * reads
        # Between two reads the PowerPack is not connected.
        await wait_for(lambda: not coordinator.state.connected)
        assert [client.is_connected for client in pack.sessions[:reads]] == (
            [False] * reads
        )
        assert set(pauses) == {0.05}

        await unload(hass, entry)
    assert_only_read(pack)


async def test_availability_follows_advertising(
    hass: HomeAssistant, pack: WatchedPowerPack
) -> None:
    entry = await read_once(hass)
    coordinator = entry.runtime_data
    read = {BATTERY: "3.0", LAST_SYNC: shown(coordinator.state.last_sync)}
    assert states(hass) == read

    go_out_of_range(hass)
    await wait_for(lambda: not coordinator.state.in_range)
    assert states(hass) == {BATTERY: STATE_UNAVAILABLE, LAST_SYNC: STATE_UNAVAILABLE}

    # Heard again: what was read last is shown again, and the next read is
    # not brought forward.
    inject_service_info(hass, POWERPACK_SERVICE_INFO)
    await wait_for(lambda: coordinator.state.in_range)
    assert states(hass) == read
    await asyncio.sleep(0.1)
    assert len(pack.attempts) == 1

    await unload(hass, entry)
    assert states(hass) == {BATTERY: STATE_UNAVAILABLE, LAST_SYNC: STATE_UNAVAILABLE}
    assert_only_read(pack)


async def test_no_read_while_not_advertising(
    hass: HomeAssistant, pack: WatchedPowerPack
) -> None:
    with patch(POLL_INTERVAL, 0.05):
        entry = await read_once(hass)
        coordinator = entry.runtime_data

        go_out_of_range(hass)
        await wait_for(lambda: not coordinator.state.in_range)
        # A read that had started before may still end.
        await asyncio.sleep(0.1)
        attempts = len(pack.attempts)
        await asyncio.sleep(0.25)
        assert len(pack.attempts) == attempts
        assert states(hass) == {
            BATTERY: STATE_UNAVAILABLE,
            LAST_SYNC: STATE_UNAVAILABLE,
        }

        pack.values[UUID_BATTERY_LEVEL] = bytes([41])
        inject_service_info(hass, POWERPACK_SERVICE_INFO)
        await wait_for(lambda: hass.states.get(BATTERY).state == "41.0")
        assert len(pack.attempts) > attempts

        await unload(hass, entry)
    assert_only_read(pack)


async def test_waits_for_a_powerpack_that_never_appears(
    hass: HomeAssistant,
    network: SimNetwork,
    pack: WatchedPowerPack,
    pauses: list[float],
) -> None:
    entry = powerpack_entry()
    await setup_entry(hass, entry)
    coordinator = entry.runtime_data

    # Several times the longest wait between two looks for the PowerPack.
    await asyncio.sleep(0.25)
    assert network.attempts == 0
    assert pack.attempts == []
    assert pauses == []
    assert coordinator.state.in_range is False
    assert states(hass) == {BATTERY: STATE_UNAVAILABLE, LAST_SYNC: STATE_UNAVAILABLE}

    inject_service_info(hass, POWERPACK_SERVICE_INFO)
    await wait_for_reads(entry, 1)
    assert network.attempts == 1
    assert states(hass) == {
        BATTERY: "3.0",
        LAST_SYNC: shown(coordinator.state.last_sync),
    }

    await unload(hass, entry)
    assert_only_read(pack)


async def test_failures_back_off_and_recover(
    hass: HomeAssistant, pack: WatchedPowerPack, pauses: list[float]
) -> None:
    pack.refuse_connections = True
    inject_service_info(hass, POWERPACK_SERVICE_INFO)
    entry = powerpack_entry()
    with patch(POLL_INTERVAL, 0.1):
        await setup_entry(hass, entry)
        coordinator = entry.runtime_data

        # The wait doubles, up to the time between two reads.
        await wait_for(lambda: len(pack.attempts) >= 7)
        assert pauses[:6] == [0.01, 0.02, 0.04, 0.08, 0.1, 0.1]
        for gap, pause in zip(pairwise(pack.attempts[:7]), pauses, strict=False):
            assert gap[1] - gap[0] >= pause - 0.002
        assert coordinator.state.counters == {}
        assert coordinator.state.last_sync is None
        assert states(hass) == {BATTERY: STATE_UNKNOWN, LAST_SYNC: STATE_UNKNOWN}

        pack.refuse_connections = False
        await wait_for_reads(entry, 1)
        assert hass.states.get(BATTERY).state == "3.0"
        failed = len(pack.attempts) - 1

        # After a read that worked, the waits start from the shortest again.
        pack.refuse_connections = True
        await wait_for(lambda: len(pack.attempts) >= failed + 4)
        assert pauses[failed : failed + 3] == [0.1, 0.01, 0.02]
        # What was read stays.
        assert hass.states.get(BATTERY).state == "3.0"

        pack.refuse_connections = False
        await wait_for_reads(entry, 2)
        await unload(hass, entry)
    assert_only_read(pack)


async def test_unexpected_error_does_not_end_the_session_task(
    hass: HomeAssistant,
    pack: WatchedPowerPack,
    pauses: list[float],
    caplog: pytest.LogCaptureFixture,
) -> None:
    pack.read_errors[UUID_BATTERY_LEVEL] = ValueError("not a battery level")
    inject_service_info(hass, POWERPACK_SERVICE_INFO)
    entry = powerpack_entry()
    await setup_entry(hass, entry)
    await wait_for_reads(entry, 1)

    errors = [
        record
        for record in caplog.records
        if record.name == "custom_components.whoop_ble.coordinator"
        and record.levelno >= logging.ERROR
    ]
    assert [record.getMessage() for record in errors] == [
        f"Reading {POWERPACK_TITLE} failed"
    ]
    assert errors[0].exc_info[0] is ValueError

    # The failed read was closed and tried again after the shortest wait.
    assert pauses[0] == 0.01
    assert len(pack.sessions) == 2
    assert pack.sessions[0].is_connected is False
    assert pack.reads == [*ONE_READ, *ONE_READ]
    assert hass.states.get(BATTERY).state == "3.0"

    await unload(hass, entry)
    assert_only_read(pack)


async def test_read_that_loses_the_connection_is_retried(
    hass: HomeAssistant, pack: WatchedPowerPack, pauses: list[float]
) -> None:
    pack.drops_on_read = True
    inject_service_info(hass, POWERPACK_SERVICE_INFO)
    entry = powerpack_entry()
    await setup_entry(hass, entry)
    coordinator = entry.runtime_data
    await wait_for(lambda: len(pack.attempts) >= 4)

    # Nothing was read, so nothing counts as read: the next attempt follows
    # after the shortest wait, and the waits double from there.
    assert pauses[:3] == [0.01, 0.02, 0.04]
    assert pack.reads[:3] == [UUID_MODEL_NUMBER] * 3
    assert coordinator.state.battery is None
    assert coordinator.state.model is None
    assert coordinator.state.last_sync is None
    assert coordinator.state.counters == {}
    assert states(hass) == {BATTERY: STATE_UNKNOWN, LAST_SYNC: STATE_UNKNOWN}

    pack.drops_on_read = False
    await wait_for_reads(entry, 1)
    assert hass.states.get(BATTERY).state == "3.0"
    assert hass.states.get(LAST_SYNC).state == shown(coordinator.state.last_sync)

    await unload(hass, entry)
    assert_only_read(pack)


@pytest.mark.parametrize(
    "fault", ["no_battery_service", "read_refused", "not_a_percentage", "empty"]
)
async def test_read_without_the_battery_level_is_a_failure(
    hass: HomeAssistant, pack: WatchedPowerPack, pauses: list[float], fault: str
) -> None:
    level = pack.values[UUID_BATTERY_LEVEL]
    if fault == "no_battery_service":
        pack.missing_services = {UUID_BATTERY_SERVICE}
    elif fault == "read_refused":
        del pack.values[UUID_BATTERY_LEVEL]
    elif fault == "not_a_percentage":
        pack.values[UUID_BATTERY_LEVEL] = bytes([101])
    else:
        pack.values[UUID_BATTERY_LEVEL] = b""
    inject_service_info(hass, POWERPACK_SERVICE_INFO)
    entry = powerpack_entry()
    with patch(POLL_INTERVAL, 0.1):
        await setup_entry(hass, entry)
        coordinator = entry.runtime_data
        await wait_for(lambda: len(pack.attempts) >= 6)

        # Each attempt was let go of and followed by another: the wait
        # doubles, up to the time between two reads.
        assert pauses[:5] == [0.01, 0.02, 0.04, 0.08, 0.1]
        assert [client.is_connected for client in pack.sessions[:5]] == [False] * 5
        asked = ONE_READ[:4] if fault == "no_battery_service" else ONE_READ
        assert pack.reads[: 5 * len(asked)] == asked * 5
        # Without a battery level there is no read to speak of.
        assert coordinator.state.battery is None
        assert coordinator.state.last_sync is None
        assert coordinator.state.counters == {}
        assert states(hass) == {BATTERY: STATE_UNKNOWN, LAST_SYNC: STATE_UNKNOWN}
        # What the PowerPack did tell about itself is kept.
        assert registered(hass, entry) == READ

        pack.missing_services = set()
        pack.values[UUID_BATTERY_LEVEL] = level
        await wait_for_reads(entry, 1)
        assert pauses[-1] == 0.1
        assert states(hass) == {
            BATTERY: "3.0",
            LAST_SYNC: shown(coordinator.state.last_sync),
        }

        await unload(hass, entry)
    assert_only_read(pack)


async def test_battery_level_that_cannot_be_read_keeps_the_last_one(
    hass: HomeAssistant, pack: WatchedPowerPack, pauses: list[float]
) -> None:
    with patch(POLL_INTERVAL, 0.05):
        entry = await read_once(hass)
        coordinator = entry.runtime_data
        synced = coordinator.state.last_sync
        assert pauses == [0.05]

        # From the second read on the battery level is not handed over.
        del pack.values[UUID_BATTERY_LEVEL]
        await wait_for(lambda: len(pack.attempts) >= 4)
        # The read that failed is tried again after the shortest wait.
        assert pauses[:3] == [0.05, 0.01, 0.02]
        assert coordinator.state.counters == {"sessions": 1}
        assert coordinator.state.last_sync == synced
        assert states(hass) == {BATTERY: "3.0", LAST_SYNC: shown(synced)}

        pack.values[UUID_BATTERY_LEVEL] = bytes([4])
        await wait_for(lambda: hass.states.get(BATTERY).state == "4.0")
        assert coordinator.state.last_sync > synced
        assert coordinator.state.counters == {"sessions": 2}

        await unload(hass, entry)
    assert_only_read(pack)


async def test_reload_while_the_powerpack_is_away_keeps_what_was_read(
    hass: HomeAssistant, pack: WatchedPowerPack
) -> None:
    entry = await read_once(hass)
    assert registered(hass, entry) == READ

    pack.refuse_connections = True
    assert await hass.config_entries.async_reload(entry.entry_id)
    await wait_for(lambda: len(pack.attempts) >= 2)

    # Nothing has been read since the reload.
    state = entry.runtime_data.state
    assert (state.model, state.serial, state.firmware_version) == (None, None, None)
    assert state.counters == {}
    assert registered(hass, entry) == READ
    assert states(hass) == {BATTERY: STATE_UNKNOWN, LAST_SYNC: STATE_UNKNOWN}

    await unload(hass, entry)
    assert_only_read(pack)


async def test_reload_keeps_what_the_powerpack_no_longer_tells(
    hass: HomeAssistant, pack: WatchedPowerPack
) -> None:
    entry = await read_once(hass)
    assert registered(hass, entry) == READ

    # From now on the PowerPack refuses one value, hands over an empty one,
    # and tells a new firmware version.
    del pack.values[UUID_SERIAL_NUMBER]
    pack.values[UUID_HARDWARE_REVISION] = b""
    pack.values[UUID_FIRMWARE_REVISION] = b"3.31.0.0"
    assert await hass.config_entries.async_reload(entry.entry_id)
    await wait_for_reads(entry, 1)

    # What this read did not get is not taken for gone.
    state = entry.runtime_data.state
    assert (state.hardware_version, state.serial) == (None, None)
    assert registered(hass, entry) == (
        "Wireless PowerPack",
        "16",
        "3.31.0.0",
        "B5CP0000001",
    )

    await unload(hass, entry)
    assert_only_read(pack)


async def test_reload_while_away_keeps_the_model_number_that_was_read(
    hass: HomeAssistant, pack: WatchedPowerPack
) -> None:
    pack.values[UUID_MODEL_NUMBER] = b"Wireless PowerPack 2"
    entry = await read_once(hass)
    read = registered(hass, entry)

    pack.refuse_connections = True
    assert await hass.config_entries.async_reload(entry.entry_id)
    await wait_for(lambda: len(pack.attempts) >= 2)
    kept = registered(hass, entry)

    await unload(hass, entry)
    assert_only_read(pack)
    assert read == ("Wireless PowerPack 2", "16", "3.30.7.0", "B5CP0000001")
    assert kept == read


async def test_signal_strength_is_read_on_a_timer(
    hass: HomeAssistant, pack: WatchedPowerPack, entity_registry: er.EntityRegistry
) -> None:
    entry = await read_once(hass)
    assert hass.states.get(SIGNAL_STRENGTH) is None
    # Home Assistant reloads the entry half a minute after an entity was
    # enabled.
    entity_registry.async_update_entity(SIGNAL_STRENGTH, disabled_by=None)
    pass_time(hass, RELOAD_AFTER_UPDATE_DELAY + 1)
    await hass.async_block_till_done()
    await wait_for_reads(entry, 1)
    coordinator = entry.runtime_data
    assert len(pack.attempts) == 2
    assert hass.states.get(SIGNAL_STRENGTH).state == "-60"

    # The same advertisement, received less strongly: Home Assistant does
    # not hand it on.
    inject_service_info(
        hass,
        make_service_info(
            address=POWERPACK_ADDRESS,
            name=POWERPACK_NAME,
            service_uuids=[UUID_POWERPACK_SERVICE],
            rssi=-71,
        ),
    )
    latest = bluetooth.async_last_service_info(
        hass, POWERPACK_ADDRESS, connectable=True
    )
    assert latest.rssi == -71
    assert coordinator.state.rssi == -60

    assert RSSI_REPORT_INTERVAL == 30.0
    pass_time(hass, RSSI_REPORT_INTERVAL - 2)
    assert hass.states.get(SIGNAL_STRENGTH).state == "-60"
    pass_time(hass, RSSI_REPORT_INTERVAL + 1)
    assert coordinator.state.rssi == -71
    assert hass.states.get(SIGNAL_STRENGTH).state == "-71"
    # Looking at the signal strength reads nothing from the PowerPack.
    assert len(pack.attempts) == 2

    await unload(hass, entry)
    assert_only_read(pack)


async def test_update_entity_action(
    hass: HomeAssistant, pack: WatchedPowerPack, caplog: pytest.LogCaptureFixture
) -> None:
    assert await async_setup_component(hass, "homeassistant", {})
    entry = await read_once(hass)
    coordinator = entry.runtime_data
    read = {BATTERY: "3.0", LAST_SYNC: shown(coordinator.state.last_sync)}
    assert states(hass) == read

    for entity_id in read:
        await hass.services.async_call(
            "homeassistant", "update_entity", {"entity_id": entity_id}, blocking=True
        )
    await hass.async_block_till_done()

    # The PowerPack is read on its own schedule, not on request.
    assert coordinator.last_update_success is True
    assert coordinator.data is coordinator.state
    assert states(hass) == read
    assert len(pack.attempts) == 1
    assert pack.reads == ONE_READ
    assert [
        record.getMessage()
        for record in caplog.records
        if record.name.startswith("custom_components.whoop_ble")
        and record.levelno >= logging.ERROR
    ] == []

    await unload(hass, entry)
    assert_only_read(pack)


async def test_unload_while_waiting_to_be_heard(
    hass: HomeAssistant, network: SimNetwork, pack: WatchedPowerPack
) -> None:
    entry = powerpack_entry()
    await setup_entry(hass, entry)
    await asyncio.sleep(0.08)

    await unload(hass, entry)
    assert states(hass) == {BATTERY: STATE_UNAVAILABLE, LAST_SYNC: STATE_UNAVAILABLE}
    # An advertisement does not wake what was unloaded.
    inject_service_info(hass, POWERPACK_SERVICE_INFO)
    await asyncio.sleep(0.15)
    assert network.attempts == 0
    assert_only_read(pack)


async def test_unload_while_waiting_for_the_next_read(
    hass: HomeAssistant, pack: WatchedPowerPack
) -> None:
    with patch(POLL_INTERVAL, 0.1):
        entry = await read_once(hass)

        await unload(hass, entry)
        assert states(hass) == {
            BATTERY: STATE_UNAVAILABLE,
            LAST_SYNC: STATE_UNAVAILABLE,
        }
        # The read that was due does not happen.
        await asyncio.sleep(0.3)
        assert len(pack.attempts) == 1
    assert_only_read(pack)


async def test_unload_during_a_read(
    hass: HomeAssistant, pack: WatchedPowerPack
) -> None:
    pack.gate.clear()
    inject_service_info(hass, POWERPACK_SERVICE_INFO)
    entry = powerpack_entry()
    await setup_entry(hass, entry)
    coordinator = entry.runtime_data
    await wait_for(pack.reading.is_set)
    assert pack.connected
    assert coordinator.state.connected is True

    await unload(hass, entry)
    # The connection was closed, and what had not been read was left alone.
    assert not pack.connected
    assert pack.sessions[0].is_connected is False
    assert coordinator.state.connected is False
    assert coordinator.state.last_sync is None
    assert coordinator.state.counters == {}
    pack.gate.set()
    await asyncio.sleep(0.1)
    assert pack.reads == []
    assert len(pack.attempts) == 1

    # Set up again, the PowerPack is read as usual.
    assert await hass.config_entries.async_setup(entry.entry_id)
    await wait_for_reads(entry, 1)
    assert pack.reads == ONE_READ
    assert hass.states.get(BATTERY).state == "3.0"

    await unload(hass, entry)
    assert_only_read(pack)
