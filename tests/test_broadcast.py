"""Broadcast mode: a strap is read next to the phone app and never written to.

Home Assistant connects as a second client, reads Device Information and the
Battery Level, and listens to the Heart Rate Measurement. Every test here
checks that nothing was written to the simulated strap for as long as it was
set up in broadcast mode.
"""

import asyncio
from collections.abc import Callable, Generator
from datetime import timedelta
from itertools import cycle, pairwise
import logging
import time
from typing import Any
from unittest.mock import patch

from bleak.exc import BleakError
import pytest

from custom_components.whoop_ble.const import (
    CONF_GENERATION,
    CONF_LIVE_HEART_RATE,
    CONF_MODE,
    CONF_STORED_RECORDS,
    DOMAIN,
    HEART_RATE_MAX_AGE,
    HRV_MAX_AGE,
    MANUFACTURER,
    STABLE_SESSION,
    Mode,
    StoredRecords,
)
from custom_components.whoop_ble.coordinator import (
    RSSI_REPORT_INTERVAL,
    WhoopCoordinator,
)
from custom_components.whoop_ble.protocol import Generation
from custom_components.whoop_ble.protocol.const import (
    UUID_BATTERY_LEVEL,
    UUID_BATTERY_SERVICE,
    UUID_DEVICE_INFORMATION_SERVICE,
    UUID_FIRMWARE_REVISION,
    UUID_GEN4_SERVICE,
    UUID_GEN5_SERVICE,
    UUID_HARDWARE_REVISION,
    UUID_HEART_RATE_MEASUREMENT,
    UUID_HEART_RATE_SERVICE,
    UUID_MODEL_NUMBER,
    UUID_SERIAL_NUMBER,
)
from homeassistant.components import bluetooth
from homeassistant.components.bluetooth.const import UNAVAILABLE_TRACK_SECONDS
from homeassistant.config_entries import RELOAD_AFTER_UPDATE_DELAY, ConfigEntryState
from homeassistant.const import (
    EVENT_STATE_CHANGED,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    EntityCategory,
)
from homeassistant.core import Event, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
)
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from . import STRAP_ADDRESS, STRAP_TITLE
from .common import (
    STRAP_BROADCAST_SERVICE_INFO,
    inject_service_info,
    make_service_info,
    setup_entry,
    strap_entry,
    wait_for,
)
from .conftest import USAGE_REPORT_LOGGER
from .helpers import MockConfigEntry, async_capture_events, async_fire_time_changed
from .sim import G4, G5, FakeClient, SimNetwork, SimStrap

COORDINATOR = "custom_components.whoop_ble.coordinator"

HEART_RATE = "sensor.whoop_0001_heart_rate"
HRV = "sensor.whoop_0001_heart_rate_variability"
RR_INTERVAL = "sensor.whoop_0001_r_r_interval"
BATTERY = "sensor.whoop_0001_battery"
SIGNAL_STRENGTH = "sensor.whoop_0001_signal_strength"
CONNECTED = "binary_sensor.whoop_0001_connectivity"

# What broadcast mode may read, and what it may listen to.
READABLE = {
    UUID_MODEL_NUMBER,
    UUID_SERIAL_NUMBER,
    UUID_HARDWARE_REVISION,
    UUID_FIRMWARE_REVISION,
    UUID_BATTERY_LEVEL,
}
NOTIFYING = {UUID_HEART_RATE_MEASUREMENT, UUID_BATTERY_LEVEL}

# Intervals of 1000 ms and 1050 ms, in the 1/1024 s a strap counts in.
TICKS_1000_MS = 1024
TICKS_1050_MS = 1075


class WatchedClient(FakeClient):
    """A connection that tells its strap what a client asks of it."""

    async def start_notify(
        self, uuid: str, callback: Callable[[Any, bytearray], None], **kwargs: Any
    ) -> None:
        device = self._device
        assert isinstance(device, WatchedStrap)
        if (error := device.notify_errors.pop(uuid, None)) is not None:
            raise error
        await super().start_notify(uuid, callback, **kwargs)

    async def clear_cache(self) -> bool:
        device = self._device
        assert isinstance(device, WatchedStrap)
        device.forgotten_while_connected.append(self.is_connected)
        if device.clear_cache_error is not None:
            raise device.clear_cache_error
        return await super().clear_cache()


class ClientWithoutCache(WatchedClient):
    """A connection of a Bluetooth stack that remembers no services."""

    clear_cache = None  # type: ignore[assignment]


class WatchedStrap(SimStrap):
    """A strap that keeps a record of everything a client does to it."""

    def __init__(self, address: str, **kwargs: Any) -> None:
        super().__init__(address, **kwargs)
        self.attempts: list[float] = []
        self.sessions: list[FakeClient] = []
        self.reads: list[str] = []
        self.writes: list[tuple[str, bytes]] = []
        # Raised once by the read of a characteristic.
        self.read_errors: dict[str, Exception] = {}
        # Raised once when notifications of a characteristic are asked for.
        self.notify_errors: dict[str, Exception] = {}
        # Services the strap leaves out of its table.
        self.missing_services: set[str] = set()
        # The connections a client makes, and what forgetting the services
        # they remember does.
        self.client_class: type[WatchedClient] = WatchedClient
        self.clear_cache_error: Exception | None = None
        # Whether the connection still stood each time a client was told to
        # forget the services.
        self.forgotten_while_connected: list[bool] = []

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
        client = self.client_class(self, on_disconnect)
        self.clients.append(client)
        self.sessions.append(client)
        return client

    def read(self, uuid: str) -> bytes:
        self.reads.append(uuid)
        if (error := self.read_errors.pop(uuid, None)) is not None:
            raise error
        return super().read(uuid)

    async def written(self, client: FakeClient, uuid: str, data: bytes) -> None:
        self.writes.append((uuid, data))
        await super().written(client, uuid, data)

    @property
    def paired(self) -> bool:
        """Return whether any client asked for an encrypted link."""
        return any(client.paired for client in self.sessions)

    @property
    def subscribed(self) -> set[str]:
        """Return every characteristic a client asked notifications of."""
        return {uuid for client in self.sessions for uuid in client.subscriptions}


def assert_never_written(strap: WatchedStrap) -> None:
    """Check that the strap was only read and listened to."""
    assert strap.writes == []
    assert strap.commands == []
    assert not strap.paired
    assert set(strap.reads) <= READABLE
    assert strap.subscribed <= NOTIFYING


def states(hass: HomeAssistant) -> dict[str, str]:
    return {state.entity_id: state.state for state in hass.states.async_all()}


def history(events: list[Event], entity_id: str) -> list[str]:
    """Return the states an entity went through."""
    return [
        event.data["new_state"].state
        for event in events
        if event.data["entity_id"] == entity_id and event.data["new_state"]
    ]


async def open_session(
    hass: HomeAssistant, entry: MockConfigEntry | None = None
) -> MockConfigEntry:
    """Let the strap be heard, set up its entry and wait for the session."""
    inject_service_info(hass, STRAP_BROADCAST_SERVICE_INFO)
    entry = entry or strap_entry()
    await setup_entry(hass, entry)
    await wait_for(lambda: entry.runtime_data.state.connected)
    return entry


async def unload(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert entry.state is ConfigEntryState.NOT_LOADED


def go_out_of_range(hass: HomeAssistant) -> None:
    """Let Home Assistant notice that no scanner hears the strap any more."""
    async_fire_time_changed(
        hass, dt_util.utcnow() + timedelta(seconds=UNAVAILABLE_TRACK_SECONDS + 1)
    )


def pass_time(hass: HomeAssistant, seconds: float) -> None:
    """Run what Home Assistant has scheduled for the next ``seconds``."""
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))


async def enable(hass: HomeAssistant, entry: MockConfigEntry, *entity_ids: str) -> None:
    """Enable entities that are disabled by default, and wait for the session.

    Home Assistant reloads the entry half a minute after an entity was
    enabled. That time is passed here, so that no reload is left waiting.
    """
    registry = er.async_get(hass)
    for entity_id in entity_ids:
        registry.async_update_entity(entity_id, disabled_by=None)
    before = entry.runtime_data
    pass_time(hass, RELOAD_AFTER_UPDATE_DELAY + 1)
    await hass.async_block_till_done()
    assert entry.runtime_data is not before
    await wait_for(lambda: entry.runtime_data.state.connected)


def errors_logged(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    """Return what the integration logged as an error."""
    return [
        record
        for record in caplog.records
        if record.name.startswith("custom_components.whoop_ble")
        and record.levelno >= logging.ERROR
    ]


def send_ten_intervals(strap: SimStrap, heart_rate: int = 58) -> None:
    """Send ten intervals that alternate between 1000 ms and 1050 ms.

    Nine steps of 50 ms: the root mean square of the steps is 50 ms.
    """
    for _ in range(5):
        strap.send_heart_rate_measurement(heart_rate, (TICKS_1000_MS, TICKS_1050_MS))


class Clock:
    """Stands in for the ``time`` module as the coordinator uses it.

    The monotonic clock only moves when a test moves it, so the age of a
    heart rate or of a session is what the test says it is. The wall clock
    is the real one.
    """

    def __init__(self) -> None:
        self.now = 100000.0

    def monotonic(self) -> float:
        return self.now

    def time(self) -> float:
        return time.time()

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def strap(network: SimNetwork) -> WatchedStrap:
    """Return a strap that broadcasts its heart rate."""
    device = WatchedStrap(STRAP_ADDRESS)
    network.add(device)
    return device


@pytest.fixture
def clock() -> Generator[Clock]:
    """Give the coordinator a clock the test moves, and frequent checks of it."""
    stand_in = Clock()
    with (
        patch(f"{COORDINATOR}.time", stand_in),
        patch(f"{COORDINATOR}.HEART_RATE_CHECK_INTERVAL", 0.01),
    ):
        yield stand_in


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
    hass: HomeAssistant, strap: WatchedStrap, entity_registry: er.EntityRegistry
) -> None:
    entry = await open_session(hass)

    registered = {
        entity.entity_id: (entity.unique_id, entity.disabled_by, entity.entity_category)
        for entity in er.async_entries_for_config_entry(entity_registry, entry.entry_id)
    }
    by_integration = er.RegistryEntryDisabler.INTEGRATION
    diagnostic = EntityCategory.DIAGNOSTIC
    # Nothing of standalone mode: no wear or charging state, no buzz, no
    # double tap, no battery voltage and nothing from stored records.
    assert registered == {
        CONNECTED: (f"{STRAP_ADDRESS}_connected", None, diagnostic),
        HEART_RATE: (f"{STRAP_ADDRESS}_heart_rate", None, None),
        HRV: (f"{STRAP_ADDRESS}_hrv", None, None),
        RR_INTERVAL: (f"{STRAP_ADDRESS}_rr_interval", by_integration, None),
        BATTERY: (f"{STRAP_ADDRESS}_battery", None, diagnostic),
        SIGNAL_STRENGTH: (f"{STRAP_ADDRESS}_rssi", by_integration, diagnostic),
    }
    assert states(hass) == {
        CONNECTED: STATE_ON,
        HEART_RATE: STATE_UNKNOWN,
        HRV: STATE_UNKNOWN,
        BATTERY: "87.0",
    }

    heart_rate = hass.states.get(HEART_RATE)
    assert heart_rate.attributes["friendly_name"] == f"{STRAP_TITLE} Heart rate"
    assert heart_rate.attributes["unit_of_measurement"] == "bpm"
    assert heart_rate.attributes["state_class"] == "measurement"
    hrv = hass.states.get(HRV)
    assert hrv.attributes["friendly_name"] == f"{STRAP_TITLE} Heart rate variability"
    assert hrv.attributes["unit_of_measurement"] == "ms"
    battery = hass.states.get(BATTERY)
    assert battery.attributes["device_class"] == "battery"
    assert battery.attributes["unit_of_measurement"] == "%"
    assert hass.states.get(CONNECTED).attributes["device_class"] == "connectivity"

    await unload(hass, entry)
    assert_never_written(strap)


async def test_only_standard_characteristics_are_used(
    hass: HomeAssistant, strap: WatchedStrap
) -> None:
    entry = await open_session(hass)
    strap.send_heart_rate_measurement(97)

    assert strap.reads == [
        UUID_MODEL_NUMBER,
        UUID_SERIAL_NUMBER,
        UUID_HARDWARE_REVISION,
        UUID_FIRMWARE_REVISION,
        UUID_BATTERY_LEVEL,
    ]
    assert len(strap.sessions) == 1
    assert set(strap.sessions[0].subscriptions) == NOTIFYING
    assert strap.writes == []

    await unload(hass, entry)
    assert_never_written(strap)


async def test_waits_until_the_strap_is_heard(
    hass: HomeAssistant, network: SimNetwork, strap: WatchedStrap
) -> None:
    entry = strap_entry()
    await setup_entry(hass, entry)
    coordinator = entry.runtime_data

    # Several times the longest wait between two looks for the strap.
    await asyncio.sleep(0.2)
    assert network.attempts == 0
    assert not coordinator.state.in_range
    assert states(hass) == {
        CONNECTED: STATE_OFF,
        HEART_RATE: STATE_UNAVAILABLE,
        HRV: STATE_UNAVAILABLE,
        BATTERY: STATE_UNAVAILABLE,
    }

    inject_service_info(hass, STRAP_BROADCAST_SERVICE_INFO)
    await wait_for(lambda: coordinator.state.connected)
    assert network.attempts == 1
    assert states(hass) == {
        CONNECTED: STATE_ON,
        HEART_RATE: STATE_UNKNOWN,
        HRV: STATE_UNKNOWN,
        BATTERY: "87.0",
    }

    await unload(hass, entry)
    assert_never_written(strap)


async def test_heart_rate_notifications(
    hass: HomeAssistant, strap: WatchedStrap
) -> None:
    entry = await open_session(hass)
    coordinator = entry.runtime_data

    strap.send_heart_rate_measurement(97)
    assert hass.states.get(HEART_RATE).state == "97"
    strap.send_heart_rate_measurement(104)
    assert hass.states.get(HEART_RATE).state == "104"
    # A strap that has no reading, as when it is not worn, reports 0.
    strap.send_heart_rate_measurement(0)
    assert hass.states.get(HEART_RATE).state == STATE_UNKNOWN
    assert coordinator.state.heart_rate is None
    strap.send_heart_rate_measurement(61)
    assert hass.states.get(HEART_RATE).state == "61"
    assert coordinator.state.counters["heart_rate_samples"] == 4

    # Too short to hold a heart rate: ignored.
    strap.notify(UUID_HEART_RATE_MEASUREMENT, b"\x00")
    assert hass.states.get(HEART_RATE).state == "61"
    assert coordinator.state.counters["heart_rate_samples"] == 4

    assert hass.states.get(HRV).state == STATE_UNKNOWN
    assert hass.states.get(BATTERY).state == "87.0"

    await unload(hass, entry)
    assert_never_written(strap)


async def test_intervals_drive_heart_rate_variability(
    hass: HomeAssistant, strap: WatchedStrap
) -> None:
    entry = await open_session(hass)
    coordinator = entry.runtime_data

    # Ten intervals that alternate between 1000 ms and 1050 ms: nine steps of
    # 50 ms, so the root mean square of the steps is 50 ms. Nine intervals
    # are one too few for a value.
    for _ in range(4):
        strap.send_heart_rate_measurement(58, (TICKS_1000_MS, TICKS_1050_MS))
    strap.send_heart_rate_measurement(58, (TICKS_1000_MS,))
    assert hass.states.get(HRV).state == STATE_UNKNOWN
    assert coordinator.state.rr_interval == 1000
    strap.send_heart_rate_measurement(58, (TICKS_1050_MS,))
    assert hass.states.get(HRV).state == "50.0"
    assert coordinator.state.rr_interval == 1050

    # Samples without intervals, as while the wrist moves, keep the value.
    for heart_rate in (70, 84, 91):
        strap.send_heart_rate_measurement(heart_rate)
        assert hass.states.get(HEART_RATE).state == str(heart_rate)
        assert hass.states.get(HRV).state == "50.0"
    assert coordinator.state.rr_interval == 1050

    # A disconnect clears it, and the intervals it was computed from: nine
    # new intervals are again one too few.
    strap.drop()
    await wait_for(lambda: len(strap.sessions) == 2 and coordinator.state.connected)
    assert hass.states.get(HRV).state == STATE_UNKNOWN
    assert coordinator.state.rr_interval is None
    for _ in range(4):
        strap.send_heart_rate_measurement(58, (TICKS_1000_MS, TICKS_1050_MS))
    strap.send_heart_rate_measurement(58, (TICKS_1000_MS,))
    assert hass.states.get(HRV).state == STATE_UNKNOWN
    strap.send_heart_rate_measurement(58, (TICKS_1050_MS,))
    assert hass.states.get(HRV).state == "50.0"

    await unload(hass, entry)
    assert_never_written(strap)


async def test_battery_notifications(hass: HomeAssistant, strap: WatchedStrap) -> None:
    entry = await open_session(hass)
    events = async_capture_events(hass, EVENT_STATE_CHANGED)

    strap.send_battery_level(86)
    assert hass.states.get(BATTERY).state == "86.0"
    strap.send_battery_level(86)
    strap.send_battery_level(85)
    assert hass.states.get(BATTERY).state == "85.0"
    # Not a percentage, and nothing at all: ignored.
    strap.notify(UUID_BATTERY_LEVEL, bytes([255]))
    strap.notify(UUID_BATTERY_LEVEL, b"")
    assert hass.states.get(BATTERY).state == "85.0"
    assert history(events, BATTERY) == ["86.0", "85.0"]
    # The heart rate entities were not touched by it.
    assert history(events, HEART_RATE) == []

    await unload(hass, entry)
    assert_never_written(strap)


async def test_strap_without_battery_service(
    hass: HomeAssistant, strap: WatchedStrap
) -> None:
    strap.missing_services = {UUID_BATTERY_SERVICE}
    entry = await open_session(hass)

    assert hass.states.get(BATTERY).state == STATE_UNKNOWN
    assert UUID_BATTERY_LEVEL not in strap.reads
    assert set(strap.sessions[0].subscriptions) == {UUID_HEART_RATE_MEASUREMENT}
    strap.send_heart_rate_measurement(72)
    assert hass.states.get(HEART_RATE).state == "72"

    await unload(hass, entry)
    assert_never_written(strap)


async def test_remote_disconnect_and_reconnect(
    hass: HomeAssistant, strap: WatchedStrap
) -> None:
    events = async_capture_events(hass, EVENT_STATE_CHANGED)
    entry = await open_session(hass)
    coordinator = entry.runtime_data

    strap.send_heart_rate_measurement(97)
    strap.drop()
    await wait_for(lambda: len(strap.sessions) == 2 and coordinator.state.connected)
    strap.send_heart_rate_measurement(99)

    assert history(events, HEART_RATE) == [
        STATE_UNAVAILABLE,
        STATE_UNKNOWN,
        "97",
        STATE_UNAVAILABLE,
        STATE_UNKNOWN,
        "99",
    ]
    assert history(events, CONNECTED) == [STATE_OFF, STATE_ON, STATE_OFF, STATE_ON]
    # The battery level was read before the strap dropped the connection and
    # the strap is still heard: it stays.
    assert history(events, BATTERY) == [STATE_UNAVAILABLE, STATE_UNKNOWN, "87.0"]
    assert coordinator.state.counters["sessions"] == 2
    assert strap.sessions[0].is_connected is False
    assert strap.sessions[1].is_connected is True

    await unload(hass, entry)
    assert_never_written(strap)


async def test_battery_stays_available_between_sessions(
    hass: HomeAssistant, strap: WatchedStrap
) -> None:
    entry = await open_session(hass)
    coordinator = entry.runtime_data
    strap.send_heart_rate_measurement(97)
    strap.send_battery_level(64)

    strap.refuse_connections = True
    strap.drop()
    await wait_for(lambda: not coordinator.state.connected)
    # Still heard, and not for want of trying: three refused attempts.
    await wait_for(lambda: len(strap.attempts) >= 4)
    assert coordinator.state.in_range
    assert states(hass) == {
        CONNECTED: STATE_OFF,
        HEART_RATE: STATE_UNAVAILABLE,
        HRV: STATE_UNAVAILABLE,
        BATTERY: "64.0",
    }

    await unload(hass, entry)
    assert_never_written(strap)


async def test_out_of_range_and_back(hass: HomeAssistant, strap: WatchedStrap) -> None:
    entry = await open_session(hass)
    coordinator = entry.runtime_data
    strap.send_heart_rate_measurement(97)

    strap.refuse_connections = True
    strap.drop()
    await wait_for(lambda: not coordinator.state.connected)
    assert hass.states.get(BATTERY).state == "87.0"

    go_out_of_range(hass)
    await wait_for(lambda: not coordinator.state.in_range)
    assert coordinator.state.rssi is None
    assert states(hass) == {
        CONNECTED: STATE_OFF,
        HEART_RATE: STATE_UNAVAILABLE,
        HRV: STATE_UNAVAILABLE,
        BATTERY: STATE_UNAVAILABLE,
    }
    # A strap that is not heard is not connected to. An attempt that had
    # started before may still end.
    await asyncio.sleep(0.1)
    attempts = len(strap.attempts)
    await asyncio.sleep(0.2)
    assert len(strap.attempts) == attempts

    strap.refuse_connections = False
    inject_service_info(hass, STRAP_BROADCAST_SERVICE_INFO)
    await wait_for(lambda: coordinator.state.connected)
    assert len(strap.attempts) == attempts + 1
    assert states(hass) == {
        CONNECTED: STATE_ON,
        HEART_RATE: STATE_UNKNOWN,
        HRV: STATE_UNKNOWN,
        BATTERY: "87.0",
    }
    strap.send_heart_rate_measurement(88)
    assert hass.states.get(HEART_RATE).state == "88"

    await unload(hass, entry)
    assert_never_written(strap)


async def test_unload_and_reload(hass: HomeAssistant, strap: WatchedStrap) -> None:
    entry = await open_session(hass)
    strap.send_heart_rate_measurement(97)
    assert hass.states.get(HEART_RATE).state == "97"

    await unload(hass, entry)
    assert not strap.connected
    assert strap.sessions[0].is_connected is False
    assert states(hass) == {
        CONNECTED: STATE_UNAVAILABLE,
        HEART_RATE: STATE_UNAVAILABLE,
        HRV: STATE_UNAVAILABLE,
        BATTERY: STATE_UNAVAILABLE,
    }
    assert_never_written(strap)
    # Nothing connects on behalf of an entry that is not loaded.
    await asyncio.sleep(0.15)
    assert len(strap.attempts) == 1

    assert await hass.config_entries.async_setup(entry.entry_id)
    await wait_for(lambda: entry.runtime_data.state.connected)
    assert len(strap.sessions) == 2
    # The heart rate of the session before is gone.
    assert states(hass) == {
        CONNECTED: STATE_ON,
        HEART_RATE: STATE_UNKNOWN,
        HRV: STATE_UNKNOWN,
        BATTERY: "87.0",
    }
    strap.send_heart_rate_measurement(98)
    assert hass.states.get(HEART_RATE).state == "98"

    assert await hass.config_entries.async_reload(entry.entry_id)
    await wait_for(lambda: entry.runtime_data.state.connected)
    assert len(strap.sessions) == 3
    assert [client.is_connected for client in strap.sessions] == [False, False, True]
    strap.send_heart_rate_measurement(99)
    assert hass.states.get(HEART_RATE).state == "99"

    await unload(hass, entry)
    assert not strap.connected
    assert_never_written(strap)


async def test_buzz_is_refused(hass: HomeAssistant, strap: WatchedStrap) -> None:
    entry = await open_session(hass)

    with pytest.raises(HomeAssistantError) as raised:
        await entry.runtime_data.async_buzz(2)
    assert raised.value.translation_key == "buzz_needs_standalone"
    assert strap.writes == []

    await unload(hass, entry)
    assert_never_written(strap)


async def test_buzz_action_is_refused_without_a_usage_report(
    hass: HomeAssistant,
    strap: WatchedStrap,
    device_registry: dr.DeviceRegistry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    entry = await open_session(hass)
    device = device_registry.async_get_device_by_identifier(
        (DOMAIN, STRAP_ADDRESS), entry.entry_id
    )

    with pytest.raises(HomeAssistantError) as raised:
        await hass.services.async_call(
            DOMAIN, "buzz", {"device_id": device.id}, blocking=True
        )
    assert raised.value.translation_key == "buzz_needs_standalone"
    await unload(hass, entry)
    assert_never_written(strap)

    # Home Assistant found nothing to report in how the action looked up
    # the entry of the strap.
    assert [
        record.getMessage()
        for record in caplog.records
        if record.name == USAGE_REPORT_LOGGER and DOMAIN in record.getMessage()
    ] == []


async def test_strap_without_heart_rate_service(
    hass: HomeAssistant,
    strap: WatchedStrap,
    issue_registry: ir.IssueRegistry,
    pauses: list[float],
) -> None:
    strap.heart_rate_broadcast = False
    inject_service_info(hass, STRAP_BROADCAST_SERVICE_INFO)
    entry = strap_entry()
    await setup_entry(hass, entry)
    coordinator = entry.runtime_data
    issue_id = f"heart_rate_broadcast_off_{entry.entry_id}"

    await wait_for(lambda: issue_registry.async_get_issue(DOMAIN, issue_id))
    issue = issue_registry.async_get_issue(DOMAIN, issue_id)
    assert issue.severity is ir.IssueSeverity.WARNING
    assert issue.is_fixable is False
    assert issue.translation_key == "heart_rate_broadcast_off"
    assert issue.translation_placeholders == {"name": STRAP_TITLE}

    # The battery was read, and the connection given up again.
    await wait_for(lambda: not strap.sessions[0].is_connected)
    assert coordinator.state.heart_rate_service is False
    assert coordinator.state.connected is False
    assert "sessions" not in coordinator.state.counters
    assert states(hass) == {
        CONNECTED: STATE_OFF,
        HEART_RATE: STATE_UNAVAILABLE,
        HRV: STATE_UNAVAILABLE,
        BATTERY: "87.0",
    }

    # It is tried again, each time after the same wait and each time without
    # holding on to the connection.
    await wait_for(lambda: len(strap.sessions) >= 3)
    assert pauses[:2] == [0.05, 0.05]
    assert [client.is_connected for client in strap.sessions[:2]] == [False, False]
    assert strap.subscribed == set()
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is not None

    strap.heart_rate_broadcast = True
    await wait_for(lambda: coordinator.state.connected)
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is None
    assert coordinator.state.heart_rate_service is True
    assert coordinator.state.counters["sessions"] == 1
    strap.send_heart_rate_measurement(64)
    assert states(hass) == {
        CONNECTED: STATE_ON,
        HEART_RATE: "64",
        HRV: STATE_UNKNOWN,
        BATTERY: "87.0",
    }

    await unload(hass, entry)
    assert_never_written(strap)


@pytest.mark.parametrize(
    "uuid", [UUID_MODEL_NUMBER, UUID_FIRMWARE_REVISION, UUID_BATTERY_LEVEL]
)
async def test_strap_that_leaves_during_the_first_reads(
    hass: HomeAssistant,
    strap: WatchedStrap,
    pauses: list[float],
    uuid: str,
) -> None:
    """A strap that went out of reach has not turned its broadcast off.

    The proxy has forgotten its services by then, and an empty list says
    nothing about what the strap offers.
    """
    notices = async_capture_events(hass, ir.EVENT_REPAIRS_ISSUE_REGISTRY_UPDATED)
    strap.drops_while_reading = uuid
    inject_service_info(hass, STRAP_BROADCAST_SERVICE_INFO)
    entry = strap_entry()
    await setup_entry(hass, entry)
    coordinator = entry.runtime_data

    await wait_for(lambda: coordinator.state.connected)
    assert len(strap.sessions) == 2
    # It is tried again as after any lost connection, not after the long wait
    # for someone to turn the broadcast on, and with the services it had.
    assert pauses == [0.01]
    assert strap.caches_cleared == 0
    assert coordinator.state.heart_rate_service is True
    assert [event.data for event in notices] == []
    strap.send_heart_rate_measurement(72)
    assert hass.states.get(HEART_RATE).state == "72"


async def test_connection_refusals_back_off_and_recover(
    hass: HomeAssistant, strap: WatchedStrap, pauses: list[float]
) -> None:
    strap.refuse_connections = True
    inject_service_info(hass, STRAP_BROADCAST_SERVICE_INFO)
    entry = strap_entry()
    await setup_entry(hass, entry)
    coordinator = entry.runtime_data

    # The wait doubles from the shortest to the longest, and stays there.
    await wait_for(lambda: len(strap.attempts) >= 7)
    assert pauses[:6] == [0.01, 0.02, 0.04, 0.05, 0.05, 0.05]
    for gap, pause in zip(pairwise(strap.attempts[:7]), pauses, strict=False):
        assert gap[1] - gap[0] >= pause - 0.002
    assert coordinator.state.connected is False
    assert "sessions" not in coordinator.state.counters
    assert hass.states.get(CONNECTED).state == STATE_OFF

    strap.refuse_connections = False
    await wait_for(lambda: coordinator.state.connected)
    strap.send_heart_rate_measurement(75)
    assert hass.states.get(HEART_RATE).state == "75"

    # A session that opened and was lost at once is no reason to hurry: the
    # waits stay at the longest.
    failed = len(strap.attempts) - 1
    strap.refuse_connections = True
    strap.drop()
    await wait_for(lambda: len(strap.attempts) >= failed + 4)
    assert pauses[failed : failed + 3] == [0.05, 0.05, 0.05]

    strap.refuse_connections = False
    await wait_for(lambda: coordinator.state.connected)
    assert coordinator.state.counters["sessions"] == 2

    await unload(hass, entry)
    assert_never_written(strap)


async def test_unexpected_error_does_not_end_the_session_task(
    hass: HomeAssistant, strap: WatchedStrap, caplog: pytest.LogCaptureFixture
) -> None:
    strap.read_errors[UUID_BATTERY_LEVEL] = ValueError("not a battery level")
    entry = await open_session(hass)
    coordinator = entry.runtime_data

    errors = [
        record
        for record in caplog.records
        if record.name == "custom_components.whoop_ble.coordinator"
        and record.levelno >= logging.ERROR
    ]
    assert [record.getMessage() for record in errors] == [
        f"Session with {STRAP_TITLE} failed"
    ]
    assert errors[0].exc_info[0] is ValueError

    # The failed attempt was closed, and the next one opened the session.
    assert len(strap.sessions) == 2
    assert strap.sessions[0].is_connected is False
    assert coordinator.state.counters["sessions"] == 1
    strap.send_heart_rate_measurement(66)
    assert states(hass) == {
        CONNECTED: STATE_ON,
        HEART_RATE: "66",
        HRV: STATE_UNKNOWN,
        BATTERY: "87.0",
    }

    await unload(hass, entry)
    assert_never_written(strap)


@pytest.mark.parametrize(
    ("generation", "missing_services", "learned", "model"),
    [
        (G5, set(), 5, "WHOOP 5.0"),
        (G4, set(), 4, "WHOOP 4.0"),
        # Without Device Information there is no model number. Generation 4
        # is one model; the current generation is several, and none is named.
        (G4, {UUID_DEVICE_INFORMATION_SERVICE}, 4, "WHOOP 4.0"),
        (G5, {UUID_DEVICE_INFORMATION_SERVICE}, 5, None),
        # A strap that offers neither service says nothing about itself.
        (G5, {UUID_GEN5_SERVICE}, None, "WHOOP 5.0"),
        (G4, {UUID_GEN4_SERVICE, UUID_DEVICE_INFORMATION_SERVICE}, None, None),
    ],
)
async def test_generation_is_learned_from_the_service_table(
    hass: HomeAssistant,
    network: SimNetwork,
    device_registry: dr.DeviceRegistry,
    generation: Generation,
    missing_services: set[str],
    learned: int | None,
    model: str | None,
) -> None:
    strap = WatchedStrap(STRAP_ADDRESS, generation=generation)
    strap.missing_services = missing_services
    network.add(strap)
    # Found by its name alone: the advertisement names the heart rate service.
    assert STRAP_BROADCAST_SERVICE_INFO.service_uuids == [UUID_HEART_RATE_SERVICE]
    entry = strap_entry(generation=None)

    with patch.object(hass.config_entries, "async_schedule_reload") as reload:
        await open_session(hass, entry)
        coordinator = entry.runtime_data
        assert entry.data[CONF_GENERATION] == learned
        assert coordinator.state.generation == learned
        strap.send_heart_rate_measurement(59)
        assert hass.states.get(HEART_RATE).state == "59"
        await asyncio.sleep(0.05)

    # The session that learned it goes on: nothing was reloaded.
    reload.assert_not_called()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data is coordinator
    assert len(strap.sessions) == 1
    assert strap.sessions[0].is_connected is True
    device = device_registry.async_get_device_by_identifier(
        (DOMAIN, STRAP_ADDRESS), entry.entry_id
    )
    assert coordinator.model_name == model
    assert device.model == model

    await unload(hass, entry)
    assert_never_written(strap)


async def test_model_follows_the_learned_generation(
    hass: HomeAssistant, network: SimNetwork, device_registry: dr.DeviceRegistry
) -> None:
    # A generation 4 strap without a model number: its generation, learned
    # from the service table, is all there is to name its model by.
    strap = WatchedStrap(STRAP_ADDRESS, generation=G4)
    strap.missing_services = {UUID_DEVICE_INFORMATION_SERVICE}
    network.add(strap)
    strap.refuse_connections = True
    inject_service_info(hass, STRAP_BROADCAST_SERVICE_INFO)
    entry = strap_entry(generation=None)
    await setup_entry(hass, entry)
    await wait_for(lambda: len(strap.attempts) >= 1)
    coordinator = entry.runtime_data
    assert coordinator.model_name is None
    assert (
        device_registry.async_get_device_by_identifier(
            (DOMAIN, STRAP_ADDRESS), entry.entry_id
        ).model
        is None
    )

    # In the session that learns the generation, not only in the next one.
    strap.refuse_connections = False
    await wait_for(lambda: coordinator.state.connected)
    assert coordinator.state.generation is Generation.GEN4
    assert coordinator.model_name == "WHOOP 4.0"
    assert len(strap.sessions) == 1
    assert (
        device_registry.async_get_device_by_identifier(
            (DOMAIN, STRAP_ADDRESS), entry.entry_id
        ).model
        == "WHOOP 4.0"
    )

    strap.drop()
    await wait_for(lambda: len(strap.sessions) == 2 and coordinator.state.connected)
    assert (
        device_registry.async_get_device_by_identifier(
            (DOMAIN, STRAP_ADDRESS), entry.entry_id
        ).model
        == "WHOOP 4.0"
    )

    await unload(hass, entry)
    assert_never_written(strap)


def last_rssi(hass: HomeAssistant) -> int:
    """Return the strength of the latest advertisement Home Assistant has."""
    info = bluetooth.async_last_service_info(hass, STRAP_ADDRESS, connectable=True)
    assert info is not None
    return info.rssi


async def test_signal_strength_is_read_on_a_timer(
    hass: HomeAssistant, strap: WatchedStrap
) -> None:
    entry = await open_session(hass)
    assert hass.states.get(SIGNAL_STRENGTH) is None
    await enable(hass, entry, SIGNAL_STRENGTH)
    coordinator = entry.runtime_data
    # Taken as the strap was found.
    assert hass.states.get(SIGNAL_STRENGTH).state == "-60"
    events = async_capture_events(hass, EVENT_STATE_CHANGED)

    # A strap advertises several times a second. Home Assistant keeps the
    # strength of each advertisement; the strap's own state does not follow.
    services = cycle(([UUID_GEN5_SERVICE], [UUID_HEART_RATE_SERVICE]))
    for rssi in range(-61, -81, -1):
        inject_service_info(
            hass, make_service_info(service_uuids=next(services), rssi=rssi)
        )
        assert last_rssi(hass) == rssi
        assert coordinator.state.rssi == -60
    assert hass.states.get(SIGNAL_STRENGTH).state == "-60"

    # Nothing is looked at before the interval is over.
    assert RSSI_REPORT_INTERVAL == 30.0
    pass_time(hass, RSSI_REPORT_INTERVAL - 2)
    assert coordinator.state.rssi == -60
    assert history(events, SIGNAL_STRENGTH) == []
    pass_time(hass, RSSI_REPORT_INTERVAL + 1)
    assert coordinator.state.rssi == -80
    assert hass.states.get(SIGNAL_STRENGTH).state == "-80"

    # And again: twenty advertisements later the entity is written once.
    for rssi in range(-79, -59):
        inject_service_info(
            hass, make_service_info(service_uuids=next(services), rssi=rssi)
        )
    assert last_rssi(hass) == -60
    pass_time(hass, RSSI_REPORT_INTERVAL - 2)
    assert hass.states.get(SIGNAL_STRENGTH).state == "-80"
    pass_time(hass, RSSI_REPORT_INTERVAL + 1)
    assert hass.states.get(SIGNAL_STRENGTH).state == "-60"

    # A strength that did not change is not written again.
    pass_time(hass, RSSI_REPORT_INTERVAL + 1)
    assert history(events, SIGNAL_STRENGTH) == ["-80", "-60"]

    state = hass.states.get(SIGNAL_STRENGTH)
    assert state.attributes["device_class"] == "signal_strength"
    assert state.attributes["unit_of_measurement"] == "dBm"

    await unload(hass, entry)
    assert_never_written(strap)


async def test_signal_strength_follows_a_repeated_advertisement(
    hass: HomeAssistant, strap: WatchedStrap
) -> None:
    entry = await open_session(hass)
    await enable(hass, entry, SIGNAL_STRENGTH)
    coordinator = entry.runtime_data
    assert hass.states.get(SIGNAL_STRENGTH).state == "-60"
    heard: list[int] = []
    stop_listening = bluetooth.async_register_callback(
        hass,
        lambda info, change: heard.append(info.rssi),
        bluetooth.BluetoothCallbackMatcher(address=STRAP_ADDRESS, connectable=True),
        bluetooth.BluetoothScanningMode.ACTIVE,
    )
    assert heard == [-60]

    # The advertisement the strap was found by, received less strongly, which
    # is what a strap sends. Home Assistant has the new strength and tells no
    # one about it.
    inject_service_info(
        hass, make_service_info(service_uuids=[UUID_HEART_RATE_SERVICE], rssi=-72)
    )
    assert last_rssi(hass) == -72
    assert heard == [-60]
    assert coordinator.state.rssi == -60

    # The strap's entity has it once the timer has looked.
    pass_time(hass, RSSI_REPORT_INTERVAL + 1)
    assert coordinator.state.rssi == -72
    assert hass.states.get(SIGNAL_STRENGTH).state == "-72"

    stop_listening()
    await unload(hass, entry)
    assert_never_written(strap)


async def test_signal_strength_of_a_strap_that_comes_back(
    hass: HomeAssistant, strap: WatchedStrap
) -> None:
    entry = await open_session(hass)
    await enable(hass, entry, SIGNAL_STRENGTH)
    coordinator = entry.runtime_data
    strap.refuse_connections = True
    strap.drop()
    await wait_for(lambda: not coordinator.state.connected)
    assert hass.states.get(SIGNAL_STRENGTH).state == "-60"

    go_out_of_range(hass)
    await wait_for(lambda: not coordinator.state.in_range)
    assert coordinator.state.rssi is None
    assert hass.states.get(SIGNAL_STRENGTH).state == STATE_UNAVAILABLE
    # The timer finds nothing to show for a strap that is not heard.
    pass_time(hass, RSSI_REPORT_INTERVAL + 1)
    assert coordinator.state.rssi is None
    assert hass.states.get(SIGNAL_STRENGTH).state == STATE_UNAVAILABLE

    # Heard again, its strength is taken at once: the timer is not waited for.
    inject_service_info(
        hass, make_service_info(service_uuids=[UUID_HEART_RATE_SERVICE], rssi=-55)
    )
    await wait_for(lambda: coordinator.state.in_range)
    assert coordinator.state.rssi == -55
    assert hass.states.get(SIGNAL_STRENGTH).state == "-55"

    await unload(hass, entry)
    assert_never_written(strap)


async def test_device_registry(
    hass: HomeAssistant, strap: WatchedStrap, device_registry: dr.DeviceRegistry
) -> None:
    strap.refuse_connections = True
    inject_service_info(hass, STRAP_BROADCAST_SERVICE_INFO)
    entry = strap_entry()
    await setup_entry(hass, entry)
    await wait_for(lambda: len(strap.attempts) >= 1)

    device = device_registry.async_get_device_by_identifier(
        (DOMAIN, STRAP_ADDRESS), entry.entry_id
    )
    assert device.name == STRAP_TITLE
    assert device.manufacturer == MANUFACTURER
    assert device.connections == {(dr.CONNECTION_BLUETOOTH, STRAP_ADDRESS)}
    assert device.identifiers == {(DOMAIN, STRAP_ADDRESS)}
    assert dr.async_entries_for_config_entry(device_registry, entry.entry_id) == [
        device
    ]
    # Nothing has been read from the strap yet: which model of its
    # generation it is, is not known, and no name is made up for it.
    assert entry.runtime_data.model_name is None
    assert device.model is None
    assert device.hw_version is None
    assert device.sw_version is None
    assert device.serial_number is None

    strap.refuse_connections = False
    await wait_for(lambda: entry.runtime_data.state.connected)
    device = device_registry.async_get_device_by_identifier(
        (DOMAIN, STRAP_ADDRESS), entry.entry_id
    )
    assert device.name == STRAP_TITLE
    assert device.manufacturer == MANUFACTURER
    assert device.model == "WHOOP 5.0"
    assert device.hw_version == "WG50_r45"
    assert device.sw_version == "50.38.1.0"
    assert device.serial_number == "5C00000001"

    await unload(hass, entry)
    assert_never_written(strap)


async def test_device_information_that_cannot_be_read(
    hass: HomeAssistant, strap: WatchedStrap, device_registry: dr.DeviceRegistry
) -> None:
    # One value the strap refuses to hand over, one that is empty.
    del strap.values[UUID_SERIAL_NUMBER]
    strap.values[UUID_HARDWARE_REVISION] = b"\x00\x00"
    entry = await open_session(hass)

    device = device_registry.async_get_device_by_identifier(
        (DOMAIN, STRAP_ADDRESS), entry.entry_id
    )
    assert device.model == "WHOOP 5.0"
    assert device.sw_version == "50.38.1.0"
    assert device.hw_version is None
    assert device.serial_number is None
    strap.send_heart_rate_measurement(70)
    assert hass.states.get(HEART_RATE).state == "70"

    await unload(hass, entry)
    assert_never_written(strap)


async def test_repair_issue_goes_with_unload(
    hass: HomeAssistant, strap: WatchedStrap, issue_registry: ir.IssueRegistry
) -> None:
    strap.heart_rate_broadcast = False
    inject_service_info(hass, STRAP_BROADCAST_SERVICE_INFO)
    entry = strap_entry()
    await setup_entry(hass, entry)
    issue_id = f"heart_rate_broadcast_off_{entry.entry_id}"
    await wait_for(lambda: issue_registry.async_get_issue(DOMAIN, issue_id))

    # The notice is about a session that no longer exists.
    await unload(hass, entry)
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is None
    assert not strap.connected
    sessions = len(strap.sessions)
    await asyncio.sleep(0.15)
    assert len(strap.sessions) == sessions
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is None

    # Set up again, the strap still lacks the service: the notice is back.
    assert await hass.config_entries.async_setup(entry.entry_id)
    await wait_for(lambda: issue_registry.async_get_issue(DOMAIN, issue_id))
    assert len(strap.sessions) > sessions
    assert entry.runtime_data.state.heart_rate_service is False

    await unload(hass, entry)
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is None
    assert_never_written(strap)


async def test_repair_issue_goes_with_the_entry(
    hass: HomeAssistant, strap: WatchedStrap, issue_registry: ir.IssueRegistry
) -> None:
    strap.heart_rate_broadcast = False
    inject_service_info(hass, STRAP_BROADCAST_SERVICE_INFO)
    entry = strap_entry()
    await setup_entry(hass, entry)
    issue_id = f"heart_rate_broadcast_off_{entry.entry_id}"
    await wait_for(lambda: issue_registry.async_get_issue(DOMAIN, issue_id))

    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.config_entries.async_get_entry(entry.entry_id) is None
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is None
    assert not strap.connected
    assert_never_written(strap)


async def test_repair_issue_goes_when_the_strap_is_changed_to_standalone(
    hass: HomeAssistant, strap: WatchedStrap, issue_registry: ir.IssueRegistry
) -> None:
    strap.heart_rate_broadcast = False
    inject_service_info(hass, STRAP_BROADCAST_SERVICE_INFO)
    entry = strap_entry()
    await setup_entry(hass, entry)
    issue_id = f"heart_rate_broadcast_off_{entry.entry_id}"
    await wait_for(lambda: issue_registry.async_get_issue(DOMAIN, issue_id))
    assert_never_written(strap)

    # Standalone mode does not use the heart rate service.
    hass.config_entries.async_update_entry(
        entry,
        options={
            CONF_MODE: Mode.STANDALONE.value,
            CONF_STORED_RECORDS: StoredRecords.KEEP.value,
            CONF_LIVE_HEART_RATE: True,
        },
    )
    assert await hass.config_entries.async_reload(entry.entry_id)
    await wait_for(lambda: entry.runtime_data.state.connected)
    assert entry.runtime_data.standalone
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is None

    await unload(hass, entry)
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is None


# --- Values the strap no longer reports ------------------------------------------


async def test_heart_rate_expires_while_the_session_stays_open(
    hass: HomeAssistant, strap: WatchedStrap, clock: Clock
) -> None:
    entry = await open_session(hass)
    await enable(hass, entry, RR_INTERVAL)
    coordinator = entry.runtime_data
    sessions = len(strap.sessions)
    send_ten_intervals(strap)
    shown = {
        CONNECTED: STATE_ON,
        HEART_RATE: "58",
        HRV: "50.0",
        RR_INTERVAL: "1050",
        BATTERY: "87.0",
    }
    assert states(hass) == shown
    events = async_capture_events(hass, EVENT_STATE_CHANGED)

    # The strap sends nothing more, as it does on its charger. Just short
    # of ten seconds on, the heart rate is still the one it reported last.
    assert HEART_RATE_MAX_AGE == 10.0
    clock.advance(HEART_RATE_MAX_AGE - 0.5)
    await asyncio.sleep(0.05)
    assert states(hass) == shown

    # A second later it is not, and neither is the interval between two
    # beats. The variability over the last minutes stays.
    clock.advance(1.0)
    await wait_for(lambda: hass.states.get(HEART_RATE).state == STATE_UNKNOWN)
    assert states(hass) == shown | {
        HEART_RATE: STATE_UNKNOWN,
        RR_INTERVAL: STATE_UNKNOWN,
    }
    assert coordinator.state.heart_rate is None
    assert coordinator.state.rr_interval is None

    # The session was not closed for it.
    await asyncio.sleep(0.05)
    assert coordinator.state.connected
    assert coordinator.state.counters["sessions"] == 1
    assert len(strap.sessions) == sessions
    assert strap.sessions[-1].is_connected is True

    # The next notification brings both back.
    strap.send_heart_rate_measurement(61, (TICKS_1000_MS,))
    assert states(hass) == shown | {HEART_RATE: "61", RR_INTERVAL: "1000"}
    assert history(events, HEART_RATE) == [STATE_UNKNOWN, "61"]
    assert history(events, RR_INTERVAL) == [STATE_UNKNOWN, "1000"]
    assert history(events, HRV) == []
    assert history(events, CONNECTED) == []

    await unload(hass, entry)
    assert_never_written(strap)


async def test_heart_rate_that_is_repeated_does_not_expire(
    hass: HomeAssistant, strap: WatchedStrap, clock: Clock
) -> None:
    entry = await open_session(hass)
    events = async_capture_events(hass, EVENT_STATE_CHANGED)

    # A minute of the same heart rate, reported every nine seconds.
    for _ in range(7):
        strap.send_heart_rate_measurement(72)
        clock.advance(HEART_RATE_MAX_AGE - 1)
        await asyncio.sleep(0.03)
        assert hass.states.get(HEART_RATE).state == "72"
    assert history(events, HEART_RATE) == ["72"]

    clock.advance(2)
    await wait_for(lambda: hass.states.get(HEART_RATE).state == STATE_UNKNOWN)
    assert history(events, HEART_RATE) == ["72", STATE_UNKNOWN]

    await unload(hass, entry)
    assert_never_written(strap)


async def test_expired_interval_stays_unknown_until_a_new_one_arrives(
    hass: HomeAssistant, strap: WatchedStrap, clock: Clock
) -> None:
    entry = await open_session(hass)
    await enable(hass, entry, RR_INTERVAL)
    coordinator = entry.runtime_data
    strap.send_heart_rate_measurement(58, (TICKS_1050_MS,))
    assert hass.states.get(RR_INTERVAL).state == "1050"
    clock.advance(HEART_RATE_MAX_AGE + 1)
    await wait_for(lambda: hass.states.get(HEART_RATE).state == STATE_UNKNOWN)
    assert hass.states.get(RR_INTERVAL).state == STATE_UNKNOWN

    # Five minutes later the strap reports a heart rate again, at first
    # without an interval: the one from before the silence does not come
    # back with it.
    clock.advance(300)
    for heart_rate in (64, 65, 66):
        strap.send_heart_rate_measurement(heart_rate)
        assert hass.states.get(HEART_RATE).state == str(heart_rate)
        assert hass.states.get(RR_INTERVAL).state == STATE_UNKNOWN
        assert coordinator.state.rr_interval is None

    strap.send_heart_rate_measurement(67, (TICKS_1000_MS,))
    assert hass.states.get(RR_INTERVAL).state == "1000"
    # From here on a reading without an interval keeps it again.
    strap.send_heart_rate_measurement(68)
    assert hass.states.get(RR_INTERVAL).state == "1000"

    await unload(hass, entry)
    assert_never_written(strap)


async def test_ceiling_value_is_no_interval(
    hass: HomeAssistant, strap: WatchedStrap
) -> None:
    entry = await open_session(hass)
    await enable(hass, entry, RR_INTERVAL)
    coordinator = entry.runtime_data
    # 2400 is what the strap sends in place of an interval when it has no
    # beat to report: 2344 ms, longer than a heart goes between two beats.
    ceiling = 2400

    # Before any interval, it leaves the sensor without one.
    strap.send_heart_rate_measurement(58, (ceiling,))
    assert hass.states.get(HEART_RATE).state == "58"
    assert hass.states.get(RR_INTERVAL).state == STATE_UNKNOWN

    # Nine intervals: eight steps from one to the next, one too few for a
    # heart rate variability.
    for _ in range(4):
        strap.send_heart_rate_measurement(58, (TICKS_1000_MS, TICKS_1050_MS))
    strap.send_heart_rate_measurement(58, (TICKS_1000_MS,))
    assert hass.states.get(RR_INTERVAL).state == "1000"
    assert hass.states.get(HRV).state == STATE_UNKNOWN
    events = async_capture_events(hass, EVENT_STATE_CHANGED)

    # A notification with nothing but the ceiling: the heart rate is taken,
    # the interval shown stays, and the variability gains nothing.
    strap.send_heart_rate_measurement(60, (ceiling,))
    assert hass.states.get(HEART_RATE).state == "60"
    assert hass.states.get(RR_INTERVAL).state == "1000"
    assert coordinator.state.rr_interval == 1000
    assert hass.states.get(HRV).state == STATE_UNKNOWN
    assert history(events, RR_INTERVAL) == []

    # Next to a real interval it is passed over: the real one shows.
    strap.send_heart_rate_measurement(60, (TICKS_1050_MS, ceiling))
    assert hass.states.get(RR_INTERVAL).state == "1050"
    # Ten intervals and then eleven, and still eight steps: across a ceiling
    # two intervals are not neighbors, and each of these two has one before
    # it.
    assert hass.states.get(HRV).state == STATE_UNKNOWN
    strap.send_heart_rate_measurement(60, (TICKS_1000_MS,))
    assert hass.states.get(RR_INTERVAL).state == "1000"
    assert hass.states.get(HRV).state == STATE_UNKNOWN
    # The next interval follows one: the ninth step.
    strap.send_heart_rate_measurement(60, (TICKS_1050_MS,))
    assert hass.states.get(HRV).state == "50.0"
    assert history(events, RR_INTERVAL) == ["1050", "1000", "1050"]
    assert history(events, HRV) == ["50.0"]

    await unload(hass, entry)
    assert_never_written(strap)


async def test_reading_of_zero_clears_the_interval(
    hass: HomeAssistant, strap: WatchedStrap
) -> None:
    entry = await open_session(hass)
    await enable(hass, entry, RR_INTERVAL)
    coordinator = entry.runtime_data
    send_ten_intervals(strap)
    shown = {
        CONNECTED: STATE_ON,
        HEART_RATE: "58",
        HRV: "50.0",
        RR_INTERVAL: "1050",
        BATTERY: "87.0",
    }
    assert states(hass) == shown

    # The strap has no reading any more, as when it is taken off: there is
    # no heart rate, and no interval between two beats of it.
    strap.send_heart_rate_measurement(0)
    assert states(hass) == shown | {
        HEART_RATE: STATE_UNKNOWN,
        RR_INTERVAL: STATE_UNKNOWN,
    }
    assert coordinator.state.rr_interval is None

    # A heart rate comes back before an interval does.
    strap.send_heart_rate_measurement(71)
    assert states(hass) == shown | {HEART_RATE: "71", RR_INTERVAL: STATE_UNKNOWN}
    strap.send_heart_rate_measurement(72, (TICKS_1000_MS,))
    assert states(hass) == shown | {HEART_RATE: "72", RR_INTERVAL: "1000"}

    await unload(hass, entry)
    assert_never_written(strap)


async def test_reading_of_zero_with_an_interval_shows_none(
    hass: HomeAssistant, strap: WatchedStrap, clock: Clock
) -> None:
    entry = await open_session(hass)
    coordinator = entry.runtime_data
    strap.send_heart_rate_measurement(0, (TICKS_1000_MS,))
    at_once = (coordinator.state.heart_rate, coordinator.state.rr_interval)
    clock.advance(3600)
    await asyncio.sleep(0.05)
    an_hour_on = (coordinator.state.heart_rate, coordinator.state.rr_interval)

    await unload(hass, entry)
    assert_never_written(strap)
    assert an_hour_on == (None, None)
    assert at_once == (None, None)


async def test_heart_rate_expiry_follows_its_constants(
    hass: HomeAssistant, strap: WatchedStrap
) -> None:
    # The two constants as a test of another module would shorten them.
    with (
        patch(f"{COORDINATOR}.HEART_RATE_MAX_AGE", 0.1),
        patch(f"{COORDINATOR}.HEART_RATE_CHECK_INTERVAL", 0.01),
    ):
        entry = await open_session(hass)
        coordinator = entry.runtime_data
        events = async_capture_events(hass, EVENT_STATE_CHANGED)
        sent = time.monotonic()
        strap.send_heart_rate_measurement(97, (TICKS_1000_MS,))
        assert hass.states.get(HEART_RATE).state == "97"

        await wait_for(lambda: hass.states.get(HEART_RATE).state == STATE_UNKNOWN)
        assert 0.1 <= time.monotonic() - sent < 2.0
        assert coordinator.state.rr_interval is None
        assert history(events, HEART_RATE) == ["97", STATE_UNKNOWN]
        assert coordinator.state.connected

        await unload(hass, entry)
    assert_never_written(strap)


async def test_heart_rate_variability_expires_without_new_intervals(
    hass: HomeAssistant, strap: WatchedStrap, clock: Clock
) -> None:
    entry = await open_session(hass)
    coordinator = entry.runtime_data
    send_ten_intervals(strap)
    assert hass.states.get(HRV).state == "50.0"
    events = async_capture_events(hass, EVENT_STATE_CHANGED)

    # Just short of ten minutes of heart rates without an interval, as
    # while the wrist moves: the value stays.
    assert HRV_MAX_AGE == 600.0
    for heart_rate in range(100, 160):
        clock.advance((HRV_MAX_AGE - 0.5) / 60)
        strap.send_heart_rate_measurement(heart_rate)
    await asyncio.sleep(0.05)
    assert hass.states.get(HRV).state == "50.0"
    assert hass.states.get(HEART_RATE).state == "159"

    # Past ten minutes it says nothing about now. The heart rate, which
    # the strap keeps reporting, stays.
    clock.advance(1.0)
    strap.send_heart_rate_measurement(160)
    await wait_for(lambda: hass.states.get(HRV).state == STATE_UNKNOWN)
    assert coordinator.state.hrv_rmssd is None
    assert hass.states.get(HEART_RATE).state == "160"
    assert history(events, HRV) == [STATE_UNKNOWN]
    assert coordinator.state.connected

    # The intervals it was computed from are gone with it: one new interval
    # does not bring the old value back, and nine are one too few for a new.
    strap.send_heart_rate_measurement(58, (TICKS_1000_MS,))
    assert hass.states.get(HRV).state == STATE_UNKNOWN
    assert coordinator.state.rr_interval == 1000
    for _ in range(4):
        strap.send_heart_rate_measurement(58, (TICKS_1050_MS, TICKS_1000_MS))
    assert hass.states.get(HRV).state == STATE_UNKNOWN
    strap.send_heart_rate_measurement(58, (TICKS_1050_MS,))
    assert hass.states.get(HRV).state == "50.0"
    assert history(events, HRV) == [STATE_UNKNOWN, "50.0"]

    await unload(hass, entry)
    assert_never_written(strap)


# --- Sessions that do not last ----------------------------------------------------


async def test_sessions_that_fail_at_once_keep_backing_off(
    hass: HomeAssistant, strap: WatchedStrap, clock: Clock, pauses: list[float]
) -> None:
    entry = await open_session(hass)
    coordinator = entry.runtime_data

    async def lose_session(number: int) -> None:
        """Drop the connection of a session and wait for the one after it."""
        assert coordinator.state.counters["sessions"] == number
        strap.drop()
        await wait_for(
            lambda: (
                coordinator.state.counters["sessions"] == number + 1
                and coordinator.state.connected
            )
        )

    # Five sessions that open and are lost at once: the wait before the next
    # attempt doubles up to the longest, as if the strap had not been reached.
    for number in range(1, 6):
        await lose_session(number)
    assert pauses == [0.01, 0.02, 0.04, 0.05, 0.05]

    # A session that almost lasted a minute changes nothing about that.
    assert STABLE_SESSION == 60.0
    clock.advance(STABLE_SESSION - 0.5)
    await lose_session(6)
    assert pauses[5:] == [0.05]

    # After one that did, the next attempt follows after the shortest wait,
    # and the waits grow from there.
    clock.advance(STABLE_SESSION + 0.5)
    await lose_session(7)
    await lose_session(8)
    await lose_session(9)
    assert pauses[6:] == [0.01, 0.02, 0.04]
    assert len(strap.sessions) == 10

    await unload(hass, entry)
    assert_never_written(strap)


async def test_disconnect_reported_while_connecting_does_not_end_the_session(
    hass: HomeAssistant, network: SimNetwork, strap: WatchedStrap
) -> None:
    connect = network.establish_connection

    async def connect_at_the_second_attempt(
        client_class: type,
        device: Any,
        name: str,
        disconnected_callback: Callable[[Any], None] | None = None,
        **kwargs: Any,
    ) -> FakeClient:
        """Connect, lose the connection, and hand over the one made after it.

        The lost connection reports its disconnect to the same callback.
        """
        first = await connect(
            client_class, device, name, disconnected_callback, **kwargs
        )
        strap.drop()
        assert first.is_connected is False
        return await connect(
            client_class, device, name, disconnected_callback, **kwargs
        )

    with patch(f"{COORDINATOR}.establish_connection", connect_at_the_second_attempt):
        entry = await open_session(hass)
        coordinator = entry.runtime_data
        assert [client.is_connected for client in strap.sessions] == [False, True]

        # Many times the wait before a further attempt: the session that
        # opened is still the one.
        await asyncio.sleep(0.15)
        assert coordinator.state.connected
        assert coordinator.state.counters["sessions"] == 1
        assert [client.is_connected for client in strap.sessions] == [False, True]
        strap.send_heart_rate_measurement(77)
        assert hass.states.get(HEART_RATE).state == "77"

        # A disconnect of the connection that stands does end it.
        strap.drop()
        await wait_for(
            lambda: (
                coordinator.state.counters["sessions"] == 2
                and coordinator.state.connected
            )
        )
        assert [client.is_connected for client in strap.sessions] == [
            False,
            False,
            False,
            True,
        ]
        assert hass.states.get(HEART_RATE).state == STATE_UNKNOWN

        await unload(hass, entry)
    assert_never_written(strap)


async def test_connection_that_is_lost_as_it_is_handed_over(
    hass: HomeAssistant,
    network: SimNetwork,
    strap: WatchedStrap,
    pauses: list[float],
) -> None:
    connect = network.establish_connection
    lost: list[FakeClient] = []

    async def lose_the_first_connection(
        client_class: type,
        device: Any,
        name: str,
        disconnected_callback: Callable[[Any], None] | None = None,
        **kwargs: Any,
    ) -> FakeClient:
        client = await connect(
            client_class, device, name, disconnected_callback, **kwargs
        )
        if not lost:
            strap.drop()
            lost.append(client)
        return client

    with patch(f"{COORDINATOR}.establish_connection", lose_the_first_connection):
        entry = await open_session(hass)
        coordinator = entry.runtime_data

        # Nothing could be read or listened to over the first connection: no
        # session opened on it. The next attempt followed after the shortest
        # wait.
        assert [client.is_connected for client in strap.sessions] == [False, True]
        assert strap.sessions[0] is lost[0]
        assert strap.sessions[0].subscriptions == {}
        assert coordinator.state.counters["sessions"] == 1
        assert pauses == [0.01]
        assert states(hass) == {
            CONNECTED: STATE_ON,
            HEART_RATE: STATE_UNKNOWN,
            HRV: STATE_UNKNOWN,
            BATTERY: "87.0",
        }

        await unload(hass, entry)
    assert_never_written(strap)


async def test_listener_that_fails_at_the_end_of_a_session(
    hass: HomeAssistant, strap: WatchedStrap, caplog: pytest.LogCaptureFixture
) -> None:
    entry = await open_session(hass)
    coordinator = entry.runtime_data
    strap.send_heart_rate_measurement(97)
    events = async_capture_events(hass, EVENT_STATE_CHANGED)

    def fail_between_sessions() -> None:
        if not coordinator.state.connected:
            raise ValueError("nothing to show")

    stop_listening = coordinator.async_add_listener(fail_between_sessions)
    strap.drop()
    await wait_for(lambda: len(strap.sessions) == 2 and coordinator.state.connected)
    stop_listening()

    # Logged once, with the strap it happened for. Home Assistant catches
    # the failure of a listener itself, so the text is its own.
    (error,) = errors_logged(caplog)
    assert error.name == COORDINATOR
    assert error.exc_info[0] is ValueError
    assert STRAP_TITLE in error.getMessage()

    # The entities had been told that the session was over, and the task
    # that holds the sessions went on to the next one.
    assert history(events, HEART_RATE) == [STATE_UNAVAILABLE, STATE_UNKNOWN]
    assert history(events, CONNECTED) == [STATE_OFF, STATE_ON]
    assert coordinator.state.counters["sessions"] == 2
    strap.send_heart_rate_measurement(99)
    assert states(hass) == {
        CONNECTED: STATE_ON,
        HEART_RATE: "99",
        HRV: STATE_UNKNOWN,
        BATTERY: "87.0",
    }

    await unload(hass, entry)
    assert_never_written(strap)


async def test_failure_to_tell_the_entities_at_the_end_of_a_session(
    hass: HomeAssistant, strap: WatchedStrap, caplog: pytest.LogCaptureFixture
) -> None:
    entry = await open_session(hass)
    coordinator = entry.runtime_data
    strap.send_heart_rate_measurement(97)
    events = async_capture_events(hass, EVENT_STATE_CHANGED)
    update_listeners = WhoopCoordinator.async_update_listeners
    failed: list[bool] = []

    def fail_between_sessions(coordinator: WhoopCoordinator) -> None:
        """Tell the entities, then fail as an unguarded listener would."""
        update_listeners(coordinator)
        if not coordinator.state.connected:
            failed.append(True)
            raise ValueError("nothing to show")

    with patch.object(
        WhoopCoordinator, "async_update_listeners", fail_between_sessions
    ):
        strap.drop()
        await wait_for(lambda: len(strap.sessions) == 2 and coordinator.state.connected)

    assert failed == [True]
    (error,) = errors_logged(caplog)
    assert error.name == COORDINATOR
    assert error.getMessage() == f"An entity of {STRAP_TITLE} failed to update"
    assert error.exc_info[0] is ValueError

    # The task that holds the sessions went on to the next one.
    assert history(events, HEART_RATE) == [STATE_UNAVAILABLE, STATE_UNKNOWN]
    assert history(events, CONNECTED) == [STATE_OFF, STATE_ON]
    assert coordinator.state.counters["sessions"] == 2
    strap.send_heart_rate_measurement(99)
    assert hass.states.get(HEART_RATE).state == "99"

    await unload(hass, entry)
    assert_never_written(strap)


# --- Services an adapter remembers ------------------------------------------------


async def test_services_are_forgotten_when_the_heart_rate_service_is_missing(
    hass: HomeAssistant, strap: WatchedStrap
) -> None:
    strap.heart_rate_broadcast = False
    inject_service_info(hass, STRAP_BROADCAST_SERVICE_INFO)
    entry = strap_entry()
    await setup_entry(hass, entry)
    coordinator = entry.runtime_data
    await wait_for(lambda: len(strap.sessions) >= 3)
    assert strap.caches_cleared >= 2

    strap.heart_rate_broadcast = True
    await wait_for(lambda: coordinator.state.connected)

    # Each connection that showed no heart rate service was told to forget
    # the services it remembers, once, before it was closed. The one that
    # shows the service was not.
    without = len(strap.sessions) - 1
    assert without >= 3
    assert [client.is_connected for client in strap.sessions] == [
        *[False] * without,
        True,
    ]
    assert strap.caches_cleared == without
    assert strap.forgotten_while_connected == [True] * without
    strap.send_heart_rate_measurement(64)
    assert hass.states.get(HEART_RATE).state == "64"
    assert strap.caches_cleared == without

    await unload(hass, entry)
    assert strap.caches_cleared == without
    assert_never_written(strap)


async def test_services_are_forgotten_when_subscribing_fails(
    hass: HomeAssistant,
    strap: WatchedStrap,
    issue_registry: ir.IssueRegistry,
    pauses: list[float],
) -> None:
    # The table an adapter remembers still lists the heart rate measurement.
    # The strap no longer has it: asking for its notifications fails.
    strap.notify_errors[UUID_HEART_RATE_MEASUREMENT] = BleakError(
        "Characteristic was not found"
    )
    entry = await open_session(hass)
    coordinator = entry.runtime_data

    assert [client.is_connected for client in strap.sessions] == [False, True]
    assert strap.caches_cleared == 1
    assert strap.forgotten_while_connected == [True]
    # No session opened on the first connection. It was tried again after
    # the shortest wait, not after the one for a broadcast that is off.
    assert coordinator.state.counters["sessions"] == 1
    assert pauses == [0.01]
    assert coordinator.state.heart_rate_service is True
    assert (
        issue_registry.async_get_issue(
            DOMAIN, f"heart_rate_broadcast_off_{entry.entry_id}"
        )
        is None
    )
    strap.send_heart_rate_measurement(64)
    assert hass.states.get(HEART_RATE).state == "64"

    await unload(hass, entry)
    assert strap.caches_cleared == 1
    assert_never_written(strap)


@pytest.mark.parametrize(
    ("client_class", "error"),
    [
        pytest.param(ClientWithoutCache, None, id="no_cache"),
        pytest.param(WatchedClient, NotImplementedError(), id="not_implemented"),
        pytest.param(WatchedClient, BleakError("Not connected"), id="connection_lost"),
    ],
)
async def test_client_that_cannot_forget_the_services(
    hass: HomeAssistant,
    strap: WatchedStrap,
    issue_registry: ir.IssueRegistry,
    pauses: list[float],
    caplog: pytest.LogCaptureFixture,
    client_class: type[WatchedClient],
    error: Exception | None,
) -> None:
    strap.client_class = client_class
    strap.clear_cache_error = error
    strap.heart_rate_broadcast = False
    inject_service_info(hass, STRAP_BROADCAST_SERVICE_INFO)
    entry = strap_entry()
    await setup_entry(hass, entry)
    coordinator = entry.runtime_data
    await wait_for(lambda: len(strap.sessions) >= 3)

    # The connection is given up and tried again all the same.
    assert [client.is_connected for client in strap.sessions[:2]] == [False, False]
    assert pauses[:2] == [0.05, 0.05]
    assert strap.caches_cleared == 0
    # Where there is something to tell, it was told.
    assert strap.forgotten_while_connected[:2] == (
        [] if client_class is ClientWithoutCache else [True, True]
    )
    assert coordinator.state.heart_rate_service is False
    assert issue_registry.async_get_issue(
        DOMAIN, f"heart_rate_broadcast_off_{entry.entry_id}"
    )
    assert errors_logged(caplog) == []

    await unload(hass, entry)
    assert_never_written(strap)


# --- Reloading and updating -------------------------------------------------------


async def test_update_entity_action(
    hass: HomeAssistant, strap: WatchedStrap, caplog: pytest.LogCaptureFixture
) -> None:
    assert await async_setup_component(hass, "homeassistant", {})
    entry = await open_session(hass)
    coordinator = entry.runtime_data
    strap.send_heart_rate_measurement(97)
    shown = {
        CONNECTED: STATE_ON,
        HEART_RATE: "97",
        HRV: STATE_UNKNOWN,
        BATTERY: "87.0",
    }
    assert states(hass) == shown
    reads = list(strap.reads)

    for entity_id in shown:
        await hass.services.async_call(
            "homeassistant", "update_entity", {"entity_id": entity_id}, blocking=True
        )
    await hass.async_block_till_done()

    # There is nothing to fetch: the state is as current as the session.
    assert coordinator.last_update_success is True
    assert coordinator.data is coordinator.state
    assert states(hass) == shown
    assert strap.reads == reads
    assert errors_logged(caplog) == []
    strap.send_heart_rate_measurement(98)
    assert hass.states.get(HEART_RATE).state == "98"

    await unload(hass, entry)
    assert_never_written(strap)


def registered_details(
    hass: HomeAssistant, entry: MockConfigEntry
) -> tuple[str | None, str | None, str | None, str | None]:
    """Return what the device registry tells about the strap."""
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, STRAP_ADDRESS), entry.entry_id
    )
    assert device is not None
    return (device.model, device.hw_version, device.sw_version, device.serial_number)


async def reload_while_away(
    hass: HomeAssistant, strap: WatchedStrap, entry: MockConfigEntry
) -> None:
    """Reload the entry of a strap that does not answer any more."""
    strap.refuse_connections = True
    strap.drop()
    await wait_for(lambda: not entry.runtime_data.state.connected)
    before = entry.runtime_data
    attempts = len(strap.attempts)
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert entry.runtime_data is not before
    await wait_for(lambda: len(strap.attempts) > attempts)


async def test_reload_while_the_strap_is_away_keeps_what_was_read(
    hass: HomeAssistant, strap: WatchedStrap
) -> None:
    entry = await open_session(hass)
    assert entry.data[CONF_GENERATION] == 5
    read = ("WHOOP 5.0", "WG50_r45", "50.38.1.0", "5C00000001")
    assert registered_details(hass, entry) == read

    await reload_while_away(hass, strap, entry)

    # Nothing has been read in this session. Of the strap only its
    # generation is known, which names no model: what the registry holds is
    # what the session before read, all four of it.
    state = entry.runtime_data.state
    assert (
        state.model,
        state.hardware_version,
        state.firmware_version,
        state.serial,
    ) == (None, None, None, None)
    assert entry.runtime_data.model_name is None
    assert registered_details(hass, entry) == read

    # And once more, with the strap still away.
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert registered_details(hass, entry) == read

    # Back in reach, it is read again.
    strap.refuse_connections = False
    await wait_for(lambda: entry.runtime_data.state.connected)
    assert registered_details(hass, entry) == read

    await unload(hass, entry)
    assert_never_written(strap)


async def test_reload_keeps_what_the_strap_no_longer_tells(
    hass: HomeAssistant, strap: WatchedStrap
) -> None:
    entry = await open_session(hass)
    assert registered_details(hass, entry) == (
        "WHOOP 5.0",
        "WG50_r45",
        "50.38.1.0",
        "5C00000001",
    )

    # From now on the strap refuses one value, hands over an empty one, and
    # tells a new firmware version.
    del strap.values[UUID_SERIAL_NUMBER]
    strap.values[UUID_HARDWARE_REVISION] = b"\x00\x00"
    strap.values[UUID_FIRMWARE_REVISION] = b"50.44.1.0"
    assert await hass.config_entries.async_reload(entry.entry_id)
    await wait_for(lambda: entry.runtime_data.state.connected)

    # What the new session could not read is not taken for gone. What it
    # read anew replaces what was there.
    state = entry.runtime_data.state
    assert (state.hardware_version, state.serial) == (None, None)
    assert registered_details(hass, entry) == (
        "WHOOP 5.0",
        "WG50_r45",
        "50.44.1.0",
        "5C00000001",
    )

    await unload(hass, entry)
    assert_never_written(strap)


async def test_reload_while_a_generation_4_strap_is_away_keeps_the_model(
    hass: HomeAssistant, network: SimNetwork
) -> None:
    strap = WatchedStrap(STRAP_ADDRESS, generation=G4, serial="4A0000001")
    network.add(strap)
    entry = await open_session(hass, strap_entry(generation=4))
    read = ("WHOOP 4.0", "WG50_r45", "50.38.1.0", "4A0000001")
    assert registered_details(hass, entry) == read

    await reload_while_away(hass, strap, entry)
    assert entry.runtime_data.state.model is None
    assert registered_details(hass, entry) == read

    await unload(hass, entry)
    assert_never_written(strap)


async def test_reload_while_away_keeps_model_number_of_generation_4_strap(
    hass: HomeAssistant, network: SimNetwork
) -> None:
    strap = WatchedStrap(STRAP_ADDRESS, generation=G4, serial="4A0000001")
    strap.values[UUID_MODEL_NUMBER] = b"4.0 Pro"
    network.add(strap)
    entry = await open_session(hass, strap_entry(generation=4))
    read = registered_details(hass, entry)

    await reload_while_away(hass, strap, entry)
    kept = registered_details(hass, entry)

    await unload(hass, entry)
    assert_never_written(strap)
    assert read == ("WHOOP 4.0 Pro", "WG50_r45", "50.38.1.0", "4A0000001")
    assert kept == read
