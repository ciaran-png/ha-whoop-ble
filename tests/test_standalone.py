"""Standalone mode: the session Home Assistant holds with a strap directly.

Every test talks to a simulated strap. When a test ends, every command the
strap received is checked: none may be blocked, none may be outside the list
of the strap's generation, and none may ask for or acknowledge stored records
unless the test set the strap up to have them read.
"""

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator
import datetime as dt
import logging
import struct
import time
from typing import Any
from unittest.mock import call, patch

import pytest

from custom_components.whoop_ble.const import (
    CONF_GENERATION,
    CONF_MODE,
    CONF_STORED_RECORDS,
    DOMAIN,
    Mode,
    StoredRecords,
)
from custom_components.whoop_ble.coordinator import WhoopCoordinator
from custom_components.whoop_ble.link import StrapLink
from custom_components.whoop_ble.protocol import (
    BLOCKED_COMMANDS,
    GEN4_ALLOWED_COMMANDS,
    GEN5_ALLOWED_COMMANDS,
    HELLO_REVISIONS,
    Command,
    Generation,
    PowerPackInfo,
    parse_frame,
)
from custom_components.whoop_ble.protocol.const import (
    UUID_DEVICE_INFORMATION_SERVICE,
    UUID_FIRMWARE_REVISION,
    UUID_GEN4_EVENTS,
    UUID_GEN5_DATA,
    UUID_GEN5_EVENTS,
    UUID_HARDWARE_REVISION,
    UUID_MODEL_NUMBER,
    UUID_SERIAL_NUMBER,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EVENT_STATE_CHANGED, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
)
from homeassistant.helpers.entity_component import DATA_INSTANCES
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from . import STRAP_ADDRESS, STRAP_TITLE
from .common import (
    STRAP_SERVICE_INFO,
    inject_service_info,
    settle,
    setup_entry,
    strap_entry,
    wait_for,
)
from .helpers import MockConfigEntry, async_capture_events
from .sim import (
    Batch,
    EventId,
    FakeClient,
    SimNetwork,
    SimStrap,
    event_content,
    record_content,
    token,
)

G5 = Generation.GEN5
G4 = Generation.GEN4

# Commands by their number on the wire.
LIVE_HEART_RATE = 3
SET_CLOCK = 10
BUZZ_GEN5 = 19
ABORT_HISTORY = 20
SEND_HISTORY = 22
ACKNOWLEDGE_HISTORY = 23
BATTERY_LEVEL = 26
DATA_RANGE = 34
SEND_EVENTS = 48
BUZZ_GEN4 = 79
BODY_STATUS = 84
HELLO = 145
POWERPACK_INFO = 151

# The opening command in its two revisions. The newer one is sent first.
HELLO_3 = (HELLO, b"\x03")
HELLO_1 = (HELLO, b"\x01")

# The commands that open a generation 5 session, without the live heart rate.
# The simulated strap has firmware 50.38 unless a test says otherwise: it
# rejects the opening command of revision 3 and is sent the one of revision 1.
OPTIONAL = [SET_CLOCK, BODY_STATUS, POWERPACK_INFO, SEND_EVENTS]
OPENING = [HELLO, HELLO, *OPTIONAL]
OPENED = len(OPENING)
# What opens a session on firmware 50.44, which answers revision 3.
OPENING_50_44 = [HELLO, *OPTIONAL]

# Seconds the coordinator gives the command that ends a session, the wait for
# the link included, and seconds it gives the strap to answer it.
FINAL_COMMAND_BOUND = 4.0
FINAL_COMMAND_TIMEOUT = 3.0

# What a standalone strap has when its stored records stay on the strap, by
# the key of the entity, and whether the entity is enabled.
ENTITIES_KEEP = {
    "connected": True,
    "worn": True,
    "charging": True,
    "powerpack_attached": True,
    "buzz": True,
    "double_tap": True,
    "heart_rate": True,
    "hrv": True,
    "rr_interval": False,
    "battery": True,
    "battery_voltage": True,
    "rssi": False,
}
# What reading the stored records adds.
ENTITIES_STORED_RECORDS = {
    "skin_temperature": True,
    "steps": True,
    "activity": True,
    "movement": False,
    "rest_state": True,
    "blood_oxygen": True,
    "sleep_stage": True,
    "sleep_start": True,
    "sleep_end": True,
    "sleep_duration": True,
    "sleep_awake": True,
    "sleep_light": True,
    "sleep_deep": True,
    "sleep_rem": True,
    "sleep_time_in_bed": True,
    "sleep_restorative": True,
    "sleep_efficiency": True,
    "sleep_wake_events": True,
    "resting_heart_rate": True,
    "sleep_hrv": True,
    "respiratory_rate": True,
    "sleep_blood_oxygen": True,
    "sleep_skin_temperature": True,
    "last_sync": True,
}

type Start = Callable[..., Awaitable[WhoopCoordinator]]


class Audit:
    """What the straps of one test may have been sent."""

    def __init__(self) -> None:
        # Whether the test sets a strap up to have its stored records read.
        self.stored_records = False


@pytest.fixture(autouse=True)
def audit(network: SimNetwork) -> Generator[Audit]:
    """Check every command every simulated strap received during the test."""
    expected = Audit()
    yield expected
    for device in network.devices.values():
        if not isinstance(device, SimStrap):
            continue
        allowed = (
            GEN5_ALLOWED_COMMANDS if device.generation is G5 else GEN4_ALLOWED_COMMANDS
        )
        for command, _payload in device.commands:
            assert command not in BLOCKED_COMMANDS
            assert command in allowed
            if not expected.stored_records:
                assert command not in (SEND_HISTORY, ACKNOWLEDGE_HISTORY)


@pytest.fixture
async def start(hass: HomeAssistant, network: SimNetwork) -> AsyncGenerator[Start]:
    """Set up an entry and wait for its session; unload it when the test ends."""
    entries: list[MockConfigEntry] = []

    async def _start(
        entry: MockConfigEntry,
        *,
        wait: bool = True,
        relearns: bool = False,
        connections: int = 2,
        heard: bool = True,
    ) -> WhoopCoordinator:
        if heard:
            inject_service_info(hass, STRAP_SERVICE_INFO)
        entries.append(entry)
        if relearns:
            # The entry reloads itself once its first session has learned the
            # generation of the strap. Whether setting it up then counts as
            # done depends on how far that reload has come, so the result is
            # not looked at: what matters is the session after the reload.
            entry.add_to_hass(hass)
            await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()
            strap = network.devices[STRAP_ADDRESS]
            await wait_for(
                lambda: (
                    strap.connections == connections
                    and entry.state is ConfigEntryState.LOADED
                    and entry.runtime_data.state.connected
                )
            )
            return entry.runtime_data
        await setup_entry(hass, entry)
        coordinator: WhoopCoordinator = entry.runtime_data
        if wait:
            await wait_for(lambda: coordinator.state.connected)
        return coordinator

    yield _start

    for entry in entries:
        if entry.state is ConfigEntryState.LOADED:
            assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


class Clock:
    """Stands in for the ``time`` module in the coordinator, and can be put ahead.

    The limits the coordinator keeps are seconds and minutes long. A test
    moves this clock instead of waiting for them.
    """

    def __init__(self) -> None:
        self.ahead = 0.0

    def monotonic(self) -> float:
        return time.monotonic() + self.ahead

    def time(self) -> float:
        return time.time() + self.ahead

    def advance(self, seconds: float) -> None:
        """Let ``seconds`` pass at once."""
        self.ahead += seconds


class QuickBound:
    """Stands in for ``asyncio`` in the coordinator, with one bound cut short.

    The coordinator gives the command that ends a session 4 s in all. Here
    that bound lasts ``short`` seconds. ``bounds`` lists every bound the
    coordinator asked for, as it asked for it.
    """

    def __init__(self, short: float) -> None:
        self.short = short
        self.bounds: list[float | None] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(asyncio, name)

    def timeout(self, delay: float | None) -> asyncio.Timeout:
        self.bounds.append(delay)
        return asyncio.timeout(self.short if delay == FINAL_COMMAND_BOUND else delay)


@pytest.fixture
def short_command_timeout() -> Generator[None]:
    """Make a command the strap does not answer fail after a moment."""
    with patch("custom_components.whoop_ble.link.COMMAND_TIMEOUT", 0.05):
        yield


@pytest.fixture
def clock() -> Generator[Clock]:
    """Give the coordinator a clock a test can put ahead, and have it look often."""
    moved = Clock()
    with (
        patch("custom_components.whoop_ble.coordinator.time", moved),
        patch(
            "custom_components.whoop_ble.coordinator.HEART_RATE_CHECK_INTERVAL", 0.02
        ),
    ):
        yield moved


@pytest.fixture
def quick_final_command() -> Generator[QuickBound]:
    """Cut the time the command that ends a session may take in all."""
    quick = QuickBound(0.2)
    with patch("custom_components.whoop_ble.coordinator.asyncio", quick):
        yield quick


@pytest.fixture
def fast_battery_refresh() -> Generator[None]:
    """Read the battery of a standalone strap a few times a second."""
    with (
        patch("custom_components.whoop_ble.coordinator.BATTERY_REFRESH_INTERVAL", 0.01),
        patch(
            "custom_components.whoop_ble.coordinator.HEART_RATE_CHECK_INTERVAL", 0.25
        ),
    ):
        yield


@pytest.fixture
def busy_session() -> Generator[None]:
    """Read the battery of a standalone strap as often as the session allows."""
    with (
        patch("custom_components.whoop_ble.coordinator.BATTERY_REFRESH_INTERVAL", 0.01),
        patch(
            "custom_components.whoop_ble.coordinator.HEART_RATE_CHECK_INTERVAL", 0.02
        ),
    ):
        yield


@pytest.fixture
def pauses() -> Generator[list[float]]:
    """Note how long the session task waits before each new connection attempt."""
    noted: list[float] = []
    pause = WhoopCoordinator._async_pause

    async def _pause(
        self: WhoopCoordinator, seconds: float, *, until_seen: bool = False
    ) -> None:
        if not until_seen:
            noted.append(seconds)
        await pause(self, seconds, until_seen=until_seen)

    with patch.object(WhoopCoordinator, "_async_pause", _pause):
        yield noted


def standalone_entry(
    *,
    stored_records: StoredRecords = StoredRecords.KEEP,
    live_heart_rate: bool = True,
    generation: int | None = 5,
) -> MockConfigEntry:
    """Return an entry for a strap in standalone mode."""
    return strap_entry(
        mode=Mode.STANDALONE,
        stored_records=stored_records,
        live_heart_rate=live_heart_rate,
        generation=generation,
    )


def numbers(strap: SimStrap) -> list[int]:
    """Return the commands a strap received, without their payloads."""
    return [command for command, _payload in strap.commands]


def entity_id(hass: HomeAssistant, platform: str, key: str) -> str:
    """Return the entity of the strap with ``key``."""
    found = er.async_get(hass).async_get_entity_id(
        platform, DOMAIN, f"{STRAP_ADDRESS}_{key}"
    )
    assert found is not None, f"the strap has no {platform} for {key}"
    return found


def state_of(hass: HomeAssistant, platform: str, key: str) -> str:
    """Return the state of the entity of the strap with ``key``."""
    state = hass.states.get(entity_id(hass, platform, key))
    assert state is not None
    return state.state


def entities(hass: HomeAssistant, entry: MockConfigEntry) -> dict[str, bool]:
    """Return the registered entities of an entry, and whether each is enabled."""
    return {
        item.unique_id.removeprefix(f"{STRAP_ADDRESS}_"): item.disabled_by is None
        for item in er.async_entries_for_config_entry(
            er.async_get(hass), entry.entry_id
        )
    }


def assert_opening(
    commands: list[tuple[int, bytes]],
    earliest: int,
    latest: int,
    *,
    live_heart_rate: bool,
    revisions: tuple[int, ...] = (3, 1),
) -> None:
    """Check the commands that open a generation 5 session, in order.

    ``revisions`` are the revisions of the opening command the strap is sent.
    """
    hellos = [(HELLO, bytes([revision])) for revision in revisions]
    assert commands[: len(hellos)] == hellos
    rest = commands[len(hellos) :]
    expected = [*OPTIONAL, LIVE_HEART_RATE] if live_heart_rate else OPTIONAL
    assert [command for command, _payload in rest] == expected
    clock = rest[0][1]
    assert len(clock) == 9
    seconds, fraction = struct.unpack_from("<IH", clock)
    assert earliest <= seconds <= latest
    assert fraction == 0
    assert clock[6:] == bytes(3)
    assert rest[1:4] == [
        (BODY_STATUS, b"\x01"),
        (POWERPACK_INFO, b"\x01"),
        (SEND_EVENTS, b"\x01"),
    ]
    if live_heart_rate:
        assert rest[4] == (LIVE_HEART_RATE, b"\x01")


# --- Opening a session -----------------------------------------------------


async def test_generation_5_session_opens_with_its_commands_in_order(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    earliest = int(time.time())
    coordinator = await start(standalone_entry())
    latest = int(time.time())

    assert_opening(strap.commands, earliest, latest, live_heart_rate=True)
    assert strap.live_heart_rate is True
    assert strap.connections == 1
    assert coordinator.state.counters == {"sessions": 1}
    assert state_of(hass, "binary_sensor", "connected") == "on"


async def test_generation_5_without_live_heart_rate_never_sends_command_3(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    earliest = int(time.time())
    entry = standalone_entry(live_heart_rate=False)
    await start(entry)

    assert_opening(strap.commands, earliest, int(time.time()), live_heart_rate=False)
    assert strap.live_heart_rate is False

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert numbers(strap) == OPENING
    assert not strap.connected


async def test_generation_4_session_reads_the_battery_then_starts_the_stream(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS, generation=G4, battery=64))
    entry = standalone_entry(generation=4)
    coordinator = await start(entry)

    assert strap.commands == [(BATTERY_LEVEL, b"\x00"), (LIVE_HEART_RATE, b"\x01")]
    assert strap.live_heart_rate is True
    # A generation 4 strap answers in tenths of a percent.
    assert coordinator.state.battery == 64.1
    assert state_of(hass, "sensor", "battery") == "64.1"
    assert coordinator.powerpack_info is None

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert strap.commands == [
        (BATTERY_LEVEL, b"\x00"),
        (LIVE_HEART_RATE, b"\x01"),
        (LIVE_HEART_RATE, b"\x00"),
    ]


async def test_generation_4_without_live_heart_rate_only_reads_the_battery(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS, generation=G4))
    entry = standalone_entry(generation=4, live_heart_rate=False)
    await start(entry)
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert strap.commands == [(BATTERY_LEVEL, b"\x00")]


async def test_the_hello_reply_fills_battery_serial_and_firmware(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS, battery=64))
    # Without these two the Device Information service cannot be the source.
    del strap.values[UUID_SERIAL_NUMBER]
    del strap.values[UUID_FIRMWARE_REVISION]
    entry = standalone_entry()
    coordinator = await start(entry)

    assert coordinator.state.battery == 64.1
    assert state_of(hass, "sensor", "battery") == "64.1"
    assert coordinator.state.serial == "5C00000001"
    assert coordinator.state.firmware_version == "50.38.1.0"

    devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert len(devices) == 1
    device = devices[0]
    assert device.name == STRAP_TITLE
    assert device.manufacturer == "WHOOP"
    assert device.model == "WHOOP 5.0"
    assert device.serial_number == "5C00000001"
    assert device.sw_version == "50.38.1.0"
    assert device.hw_version == "WG50_r45"
    assert (DOMAIN, STRAP_ADDRESS) in device.identifiers


class PlainStrap(SimStrap):
    """A strap without the Device Information service."""

    def service_table(self) -> dict[str, list[str]]:
        table = super().service_table()
        del table[UUID_DEVICE_INFORMATION_SERVICE]
        return table


@pytest.mark.parametrize(
    ("generation", "model", "serial", "firmware"),
    [
        # A strap of generation 5 says which model it is in its model number
        # only: without it there is nothing to show.
        (G5, None, "5C00000001", "50.38.1.0"),
        (G4, "WHOOP 4.0", None, None),
    ],
)
async def test_a_strap_without_device_information_shows_what_is_known_of_it(
    hass: HomeAssistant,
    network: SimNetwork,
    start: Start,
    generation: Generation,
    model: str | None,
    serial: str | None,
    firmware: str | None,
) -> None:
    network.add(PlainStrap(STRAP_ADDRESS, generation=generation))
    entry = standalone_entry(generation=int(generation))
    coordinator = await start(entry)

    assert coordinator.model_name == model
    devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert len(devices) == 1
    assert devices[0].model == model
    # A generation 5 strap tells both in its hello.
    assert devices[0].serial_number == serial
    assert devices[0].sw_version == firmware
    assert devices[0].hw_version is None


async def test_body_status_and_powerpack_information_are_read_at_the_start(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    strap.worn = False
    coordinator = await start(standalone_entry())

    assert state_of(hass, "binary_sensor", "worn") == "off"
    assert coordinator.powerpack_info == PowerPackInfo(
        present=True, address="AA:BB:CC:50:00:02", serial="WBB5CP0000001", raw_charge=33
    )
    # Nothing has said yet whether the strap is charging.
    assert state_of(hass, "binary_sensor", "charging") == "unknown"
    assert state_of(hass, "sensor", "battery_voltage") == "unknown"
    assert state_of(hass, "sensor", "heart_rate") == "unknown"


@pytest.mark.parametrize("command", OPTIONAL)
async def test_an_optional_command_the_strap_rejects_does_not_end_the_session(
    hass: HomeAssistant, network: SimNetwork, start: Start, command: int
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    strap.failing.add(command)
    coordinator = await start(standalone_entry())

    assert numbers(strap) == [*OPENING, LIVE_HEART_RATE]
    assert strap.connections == 1
    assert coordinator.state.counters == {"sessions": 1}
    assert coordinator.state.battery == 87.1
    if command == BODY_STATUS:
        assert state_of(hass, "binary_sensor", "worn") == "unknown"
    else:
        assert state_of(hass, "binary_sensor", "worn") == "on"
    assert (coordinator.powerpack_info is None) == (command == POWERPACK_INFO)

    strap.send_live_heart_rate(66)
    assert state_of(hass, "sensor", "heart_rate") == "66"


@pytest.mark.usefixtures("short_command_timeout")
@pytest.mark.parametrize(
    "ignored",
    [
        [SET_CLOCK],
        [BODY_STATUS],
        [POWERPACK_INFO],
        [SEND_EVENTS],
        # Two in a row, at the start and at the end of what can be ignored.
        [SET_CLOCK, BODY_STATUS],
        [POWERPACK_INFO, SEND_EVENTS],
        # Three, with an answer in between and without.
        [SET_CLOCK, BODY_STATUS, SEND_EVENTS],
        [BODY_STATUS, POWERPACK_INFO, SEND_EVENTS],
        # Everything the session can do without.
        OPTIONAL,
    ],
)
async def test_optional_commands_the_strap_ignores_do_not_end_the_session(
    hass: HomeAssistant, network: SimNetwork, start: Start, ignored: list[int]
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    strap.silent.update(ignored)
    coordinator = await start(standalone_entry(live_heart_rate=False))
    # Long enough for a session that had been closed to be opened again.
    await asyncio.sleep(0.15)

    assert numbers(strap) == OPENING
    assert strap.connections == 1
    assert coordinator.state.connected
    assert coordinator.state.counters == {"sessions": 1}
    assert coordinator.state.battery == 87.1
    expected_worn = "unknown" if BODY_STATUS in ignored else "on"
    assert state_of(hass, "binary_sensor", "worn") == expected_worn
    assert (coordinator.powerpack_info is None) == (POWERPACK_INFO in ignored)
    # What the strap left unanswered while the session opened is not counted.
    assert coordinator._link is not None
    assert coordinator._link.unanswered == 0


@pytest.mark.usefixtures("short_command_timeout")
@pytest.mark.parametrize(
    ("ignored", "rejected"),
    [
        ([SET_CLOCK, BODY_STATUS, SEND_EVENTS], [POWERPACK_INFO]),
        ([], OPTIONAL),
    ],
)
async def test_optional_commands_the_strap_rejects_do_not_end_the_session(
    hass: HomeAssistant,
    network: SimNetwork,
    start: Start,
    ignored: list[int],
    rejected: list[int],
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    strap.silent.update(ignored)
    strap.failing.update(rejected)
    coordinator = await start(standalone_entry(live_heart_rate=False))
    await asyncio.sleep(0.15)

    assert numbers(strap) == OPENING
    assert strap.connections == 1
    assert coordinator.state.connected
    assert coordinator.state.counters == {"sessions": 1}


@pytest.mark.usefixtures("short_command_timeout")
async def test_an_answer_to_the_live_heart_rate_command_counts_as_an_answer(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    strap.silent.update([BODY_STATUS, POWERPACK_INFO, SEND_EVENTS])
    coordinator = await start(standalone_entry(live_heart_rate=True), wait=False)
    # The strap has answered the command that starts the stream.
    await wait_for(lambda: LIVE_HEART_RATE in numbers(strap))
    await asyncio.sleep(0.3)

    assert numbers(strap) == [*OPENING, LIVE_HEART_RATE]
    assert strap.connections == 1
    assert coordinator.state.connected
    assert coordinator.state.counters == {"sessions": 1}
    assert strap.live_heart_rate is True


# --- A strap that stops answering ------------------------------------------


class MoodyStrap(SimStrap):
    """A strap that treats each read of its battery as a list says.

    ``moods`` holds "ok", "silent" or "failing", one for each read. Once the
    list is used up the strap answers.
    """

    def __init__(self, address: str, moods: list[str]) -> None:
        super().__init__(address)
        self.moods = moods

    async def written(self, client: FakeClient, uuid: str, data: bytes) -> None:
        packet = parse_frame(self.generation, data)
        if packet is not None and packet.content[2] == BATTERY_LEVEL:
            mood = self.moods.pop(0) if self.moods else "ok"
            self.silent.discard(BATTERY_LEVEL)
            self.failing.discard(BATTERY_LEVEL)
            if mood != "ok":
                getattr(self, mood).add(BATTERY_LEVEL)
        await super().written(client, uuid, data)


@pytest.mark.usefixtures("short_command_timeout", "busy_session")
async def test_a_strap_that_leaves_three_commands_in_a_row_unanswered_is_reconnected(
    hass: HomeAssistant,
    network: SimNetwork,
    start: Start,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger="custom_components.whoop_ble.coordinator")
    strap = network.add(SimStrap(STRAP_ADDRESS))
    coordinator = await start(standalone_entry(live_heart_rate=False))
    assert numbers(strap) == OPENING
    # From here on the strap answers nothing the session asks now and then.
    strap.silent.add(BATTERY_LEVEL)

    await wait_for(lambda: strap.connections == 2 and coordinator.state.connected)
    # The session asked three times and was closed, not earlier and not later.
    assert numbers(strap)[: 2 * OPENED + 3] == [
        *OPENING,
        *[BATTERY_LEVEL] * 3,
        *OPENING,
    ]
    assert (
        f"Session with {STRAP_TITLE} ended: "
        "CommandTimeoutError('The strap stopped answering commands')"
    ) in caplog.messages

    # The count starts anew with each session.
    await wait_for(lambda: strap.connections == 3 and coordinator.state.connected)
    assert numbers(strap)[2 * OPENED + 3 : 3 * OPENED + 6] == [
        *[BATTERY_LEVEL] * 3,
        *OPENING,
    ]
    assert coordinator.state.counters["sessions"] == 3

    # Once the strap answers again, its session stays.
    strap.silent.clear()
    await wait_for(lambda: coordinator.state.connected)
    await settle(hass)
    connections = strap.connections
    asked = numbers(strap).count(BATTERY_LEVEL)
    await wait_for(lambda: numbers(strap).count(BATTERY_LEVEL) >= asked + 6)
    assert strap.connections == connections
    assert coordinator.state.connected
    assert coordinator.state.counters["sessions"] == connections
    assert state_of(hass, "binary_sensor", "connected") == "on"
    assert state_of(hass, "sensor", "battery") == "87.1"


@pytest.mark.usefixtures("short_command_timeout", "busy_session")
@pytest.mark.parametrize(
    "moods",
    [
        ["silent", "silent", "ok", "silent", "silent", "ok"],
        # A rejection is a response too.
        ["silent", "silent", "failing", "silent", "silent", "failing"],
        ["failing", "failing", "failing", "failing", "failing", "failing"],
    ],
    ids=["an answer in between", "a rejection in between", "only rejections"],
)
async def test_any_response_starts_the_count_of_unanswered_commands_anew(
    hass: HomeAssistant, network: SimNetwork, start: Start, moods: list[str]
) -> None:
    strap = network.add(MoodyStrap(STRAP_ADDRESS, moods))
    # The opening leaves four commands unanswered as well.
    strap.silent.update(OPTIONAL)
    coordinator = await start(standalone_entry(live_heart_rate=False))

    await wait_for(lambda: numbers(strap).count(BATTERY_LEVEL) >= 8)
    assert strap.moods == []
    assert strap.connections == 1
    assert coordinator.state.connected
    assert coordinator.state.counters == {"sessions": 1}
    assert numbers(strap)[:OPENED] == OPENING
    assert set(numbers(strap)[OPENED:]) == {BATTERY_LEVEL}


@pytest.mark.usefixtures("short_command_timeout", "busy_session")
async def test_two_unanswered_commands_after_the_opening_are_not_yet_too_many(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    strap = network.add(MoodyStrap(STRAP_ADDRESS, ["silent", "silent"]))
    strap.silent.update(OPTIONAL)
    coordinator = await start(standalone_entry(live_heart_rate=False))

    await wait_for(lambda: numbers(strap).count(BATTERY_LEVEL) >= 4)
    assert strap.connections == 1
    assert coordinator.state.connected
    assert coordinator._link is not None
    assert coordinator._link.unanswered == 0


@pytest.mark.usefixtures("short_command_timeout", "busy_session")
async def test_what_the_strap_sends_by_itself_is_no_answer(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    coordinator = await start(standalone_entry())
    strap.silent.add(BATTERY_LEVEL)

    # The strap goes on sending samples and events, and answers nothing.
    now = int(time.time())
    sent = 0
    while strap.connections == 1 and sent < 400:
        sent += 1
        strap.send_live_heart_rate(70)
        strap.send_event(EventId.CHARGING_ON, now + sent)
        await asyncio.sleep(0.005)
    assert strap.connections == 2
    await wait_for(lambda: coordinator.state.connected)
    first = [*OPENING, LIVE_HEART_RATE, *[BATTERY_LEVEL] * 3]
    assert numbers(strap)[: len(first)] == first
    # The stream was switched off before the connection was closed, as always.
    assert strap.commands[len(first)] == (LIVE_HEART_RATE, b"\x00")
    assert numbers(strap)[len(first) + 1 :][: OPENED + 1] == [
        *OPENING,
        LIVE_HEART_RATE,
    ]
    assert coordinator.state.counters["heart_rate_samples"] >= 3


@pytest.mark.usefixtures("short_command_timeout")
async def test_a_generation_4_strap_that_ignores_the_battery_command_keeps_its_session(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS, generation=G4))
    strap.silent.add(BATTERY_LEVEL)
    coordinator = await start(standalone_entry(generation=4))
    await asyncio.sleep(0.15)

    assert numbers(strap) == [BATTERY_LEVEL, LIVE_HEART_RATE]
    assert strap.connections == 1
    assert coordinator.state.connected
    assert coordinator.state.battery is None
    assert state_of(hass, "sensor", "battery") == "unknown"


# --- The opening command and its revisions ---------------------------------


class PickyStrap(SimStrap):
    """A strap that treats each revision of the opening command as a test says.

    ``hello`` maps a revision to "failing" or "silent". A revision that is
    not in it is treated as the firmware of the strap treats it.
    """

    def __init__(self, address: str, hello: dict[int, str], **kwargs: Any) -> None:
        super().__init__(address, **kwargs)
        self.hello = hello

    async def written(self, client: FakeClient, uuid: str, data: bytes) -> None:
        packet = parse_frame(self.generation, data)
        if packet is not None and packet.content[2] == HELLO:
            self.silent.discard(HELLO)
            self.failing.discard(HELLO)
            mood = self.hello.get(packet.content[3])
            if mood is not None:
                getattr(self, mood).add(HELLO)
        await super().written(client, uuid, data)


async def test_firmware_50_38_rejects_revision_3_and_is_asked_for_revision_1(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    assert HELLO_REVISIONS == (3, 1)
    strap = network.add(SimStrap(STRAP_ADDRESS, battery=64))
    assert strap.firmware == "50.38.1.0"
    # Without these two the Device Information service cannot be the source.
    del strap.values[UUID_SERIAL_NUMBER]
    del strap.values[UUID_FIRMWARE_REVISION]
    coordinator = await start(standalone_entry(live_heart_rate=False))

    assert strap.commands[:2] == [HELLO_3, HELLO_1]
    assert numbers(strap) == OPENING
    # The rejection carried a body as long as an answer, all zeros. Nothing
    # was taken from it.
    assert coordinator.state.battery == 64.1
    assert coordinator.state.serial == "5C00000001"
    assert coordinator.state.firmware_version == "50.38.1.0"
    assert coordinator.state.counters == {"sessions": 1}
    assert strap.connections == 1


async def test_firmware_50_44_is_sent_one_opening_command_and_answers_revision_3(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS, battery=64, firmware="50.44.1.0"))
    del strap.values[UUID_SERIAL_NUMBER]
    del strap.values[UUID_FIRMWARE_REVISION]
    earliest = int(time.time())
    entry = standalone_entry()
    coordinator = await start(entry)

    assert_opening(
        strap.commands,
        earliest,
        int(time.time()),
        live_heart_rate=True,
        revisions=(3,),
    )
    assert numbers(strap) == [*OPENING_50_44, LIVE_HEART_RATE]
    assert numbers(strap).count(HELLO) == 1
    # Battery, serial number and firmware come from the longer body.
    assert coordinator.state.battery == 64.1
    assert state_of(hass, "sensor", "battery") == "64.1"
    assert coordinator.state.serial == "5C00000001"
    assert coordinator.state.firmware_version == "50.44.1.0"
    devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert len(devices) == 1
    assert devices[0].serial_number == "5C00000001"
    assert devices[0].sw_version == "50.44.1.0"
    assert coordinator.state.counters == {"sessions": 1}

    # Each new session opens the same way.
    strap.drop()
    await wait_for(lambda: strap.connections == 2 and coordinator.state.connected)
    assert numbers(strap) == [
        *OPENING_50_44,
        LIVE_HEART_RATE,
        *OPENING_50_44,
        LIVE_HEART_RATE,
    ]


class TerseStrap(SimStrap):
    """A strap whose answer to the opening command is too short to be read."""

    def _answer(self, command: int, payload: bytes) -> bytes:
        if command == HELLO:
            return bytes(20)
        return super()._answer(command, payload)


async def test_an_opening_answer_that_cannot_be_read_opens_the_session_all_the_same(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    strap = network.add(TerseStrap(STRAP_ADDRESS, firmware="50.44.1.0"))
    entry = standalone_entry()
    coordinator = await start(entry)

    assert numbers(strap) == [*OPENING_50_44, LIVE_HEART_RATE]
    assert coordinator.state.counters == {"sessions": 1}
    # Nothing was taken from the answer. Serial number and firmware are the
    # ones of the Device Information service, and the battery is not known
    # until the strap tells.
    assert coordinator.state.battery is None
    assert state_of(hass, "sensor", "battery") == "unknown"
    assert coordinator.state.serial == "5C00000001"
    assert coordinator.state.firmware_version == "50.44.1.0"
    strap.send_event(EventId.BATTERY_LEVEL, int(time.time()), battery_tenths=655)
    assert state_of(hass, "sensor", "battery") == "65.5"


@pytest.mark.usefixtures("short_command_timeout")
@pytest.mark.parametrize(
    ("firmware", "hello", "sent"),
    [
        # A strap that rejects both revisions.
        ("50.38.1.0", {1: "failing"}, [HELLO_3, HELLO_1]),
        ("50.44.1.0", {3: "failing", 1: "failing"}, [HELLO_3, HELLO_1]),
        # A strap that does not answer revision 3 is not asked for revision 1.
        ("50.38.1.0", {3: "silent"}, [HELLO_3]),
        ("50.44.1.0", {3: "silent"}, [HELLO_3]),
        # One that rejects revision 3 and does not answer revision 1.
        ("50.38.1.0", {1: "silent"}, [HELLO_3, HELLO_1]),
    ],
    ids=[
        "50.38 rejects both",
        "50.44 rejects both",
        "50.38 ignores revision 3",
        "50.44 ignores revision 3",
        "50.38 ignores revision 1",
    ],
)
async def test_a_session_that_cannot_be_opened_ends_and_is_tried_again(
    hass: HomeAssistant,
    network: SimNetwork,
    start: Start,
    firmware: str,
    hello: dict[int, str],
    sent: list[tuple[int, bytes]],
) -> None:
    strap = network.add(PickyStrap(STRAP_ADDRESS, hello, firmware=firmware))
    coordinator = await start(standalone_entry(), wait=False)

    await wait_for(lambda: strap.connections >= 3 and not strap.connected)
    assert not coordinator.state.connected
    assert "sessions" not in coordinator.state.counters
    assert state_of(hass, "binary_sensor", "connected") == "off"
    # Each attempt got as far as the opening command and no further.
    attempts = strap.connections
    assert strap.commands == sent * attempts

    # Once the strap takes the opening command, the session opens.
    strap.hello.clear()
    await wait_for(lambda: coordinator.state.connected)
    opening = OPENING_50_44 if firmware.startswith("50.44") else OPENING
    assert numbers(strap)[-(len(opening) + 1) :] == [*opening, LIVE_HEART_RATE]
    assert coordinator.state.counters == {"sessions": 1}
    assert coordinator.state.battery == 87.1
    assert coordinator.state.firmware_version == firmware


async def test_the_session_waits_until_a_scanner_hears_the_strap(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    coordinator = await start(standalone_entry(), wait=False, heard=False)
    await asyncio.sleep(0.15)
    assert network.attempts == 0
    assert strap.commands == []
    assert not coordinator.state.connected
    assert state_of(hass, "binary_sensor", "connected") == "off"
    assert state_of(hass, "sensor", "battery") == "unavailable"
    assert state_of(hass, "binary_sensor", "worn") == "unavailable"
    assert state_of(hass, "button", "buzz") == "unavailable"
    # The event has no value that could be out of date.
    assert state_of(hass, "event", "double_tap") == "unknown"

    inject_service_info(hass, STRAP_SERVICE_INFO)
    await wait_for(lambda: coordinator.state.connected)
    assert numbers(strap) == [*OPENING, LIVE_HEART_RATE]
    assert network.attempts == 1
    assert state_of(hass, "sensor", "battery") == "87.1"


async def test_a_strap_that_refuses_the_connection_is_tried_again(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    strap.refuse_connections = True
    coordinator = await start(standalone_entry(), wait=False)

    await wait_for(lambda: network.attempts >= 3)
    assert strap.commands == []
    assert not coordinator.state.connected

    strap.refuse_connections = False
    await wait_for(lambda: coordinator.state.connected)
    assert numbers(strap) == [*OPENING, LIVE_HEART_RATE]


# --- The wait between two sessions -----------------------------------------

# What the ``network`` fixture makes of the shortest and the longest wait.
WAIT_MIN = 0.01
WAIT_MAX = 0.05


@pytest.mark.usefixtures("short_command_timeout")
@pytest.mark.parametrize("fault", ["failing", "silent", "refused"])
async def test_the_wait_doubles_while_no_session_opens(
    hass: HomeAssistant,
    network: SimNetwork,
    start: Start,
    pauses: list[float],
    fault: str,
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    if fault == "refused":
        strap.refuse_connections = True
    else:
        getattr(strap, fault).add(HELLO)
    coordinator = await start(standalone_entry(), wait=False)

    await wait_for(lambda: len(pauses) >= 6)
    assert pauses[:6] == [WAIT_MIN, 0.02, 0.04, WAIT_MAX, WAIT_MAX, WAIT_MAX]
    assert "sessions" not in coordinator.state.counters


class FleetingStrap(SimStrap):
    """A strap that breaks the connection a moment after each session opened."""

    fleeting = True

    def _after(self, command: int, payload: bytes) -> None:
        super()._after(command, payload)
        if self.fleeting and command == SEND_EVENTS:
            asyncio.get_running_loop().call_later(0.02, self.drop)


async def test_the_wait_goes_on_doubling_after_sessions_that_did_not_last(
    hass: HomeAssistant, network: SimNetwork, start: Start, pauses: list[float]
) -> None:
    strap = network.add(FleetingStrap(STRAP_ADDRESS))
    coordinator = await start(standalone_entry(live_heart_rate=False), wait=False)

    await wait_for(lambda: len(pauses) >= 5)
    # Every one of these sessions opened.
    assert coordinator.state.counters["sessions"] >= 5
    assert strap.connections >= 5
    assert pauses[:5] == [WAIT_MIN, 0.02, 0.04, WAIT_MAX, WAIT_MAX]
    assert set(numbers(strap)) == set(OPENING)


async def test_the_wait_is_short_again_after_a_session_that_lasted_a_minute(
    hass: HomeAssistant,
    network: SimNetwork,
    start: Start,
    pauses: list[float],
    clock: Clock,
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    strap.failing.add(HELLO)
    coordinator = await start(standalone_entry(live_heart_rate=False), wait=False)
    # Until the wait is as long as it gets.
    await wait_for(lambda: len(pauses) >= 4)
    strap.failing.clear()
    await wait_for(lambda: coordinator.state.connected)

    # A session of 50 s is not yet one that worked.
    before = len(pauses)
    clock.advance(50)
    strap.drop()
    await wait_for(lambda: len(pauses) == before + 1)
    assert pauses[before] == WAIT_MAX
    await wait_for(lambda: coordinator.state.connected)

    # One of 61 s is.
    clock.advance(61)
    strap.drop()
    await wait_for(lambda: len(pauses) == before + 2)
    assert pauses[before + 1] == WAIT_MIN
    await wait_for(lambda: coordinator.state.connected)

    # After it the wait doubles as it did at first.
    strap.drop()
    await wait_for(lambda: len(pauses) == before + 3)
    assert pauses[before + 2] == 0.02
    await wait_for(lambda: coordinator.state.connected)
    assert coordinator.state.counters["sessions"] == 4


# --- The live heart rate stream --------------------------------------------


async def test_live_heart_rate_is_shown_and_zero_means_unknown(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    coordinator = await start(standalone_entry())

    strap.send_live_heart_rate(97)
    assert state_of(hass, "sensor", "heart_rate") == "97"
    strap.send_live_heart_rate(101)
    assert state_of(hass, "sensor", "heart_rate") == "101"
    # The strap reports 0 while it has no reading.
    strap.send_live_heart_rate(0)
    assert coordinator.state.heart_rate is None
    assert state_of(hass, "sensor", "heart_rate") == "unknown"
    strap.send_live_heart_rate(58)
    assert state_of(hass, "sensor", "heart_rate") == "58"
    assert coordinator.state.counters["heart_rate_samples"] == 4


async def test_generation_5_intervals_count_in_1024ths_of_a_second(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    coordinator = await start(standalone_entry())

    # 1024 and 1075 ticks are 1000 and 1050 ms.
    for _ in range(4):
        strap.send_live_heart_rate(60, (1024, 1075))
    assert coordinator.state.rr_interval == 1050
    # Eight intervals are not enough for a value.
    assert coordinator.state.hrv_rmssd is None
    assert state_of(hass, "sensor", "hrv") == "unknown"

    strap.send_live_heart_rate(60, (1024, 1075))
    assert coordinator.state.rr_interval == 1050
    assert coordinator.state.hrv_rmssd == 50.0
    assert state_of(hass, "sensor", "hrv") == "50.0"

    strap.send_live_heart_rate(60, (1024,))
    assert coordinator.state.rr_interval == 1000


async def test_generation_4_intervals_count_in_milliseconds(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS, generation=G4))
    coordinator = await start(standalone_entry(generation=4))

    for _ in range(5):
        strap.send_live_heart_rate(60, (1000, 1050))
    assert coordinator.state.rr_interval == 1050
    assert coordinator.state.hrv_rmssd == 50.0
    assert state_of(hass, "sensor", "hrv") == "50.0"
    assert state_of(hass, "sensor", "heart_rate") == "60"

    strap.send_live_heart_rate(60, (1024,))
    assert coordinator.state.rr_interval == 1024


@pytest.mark.parametrize(
    ("generation", "beat", "ceiling", "too_short", "shown", "longer"),
    [
        # Generation 5 counts in 1/1024 s: 1075 ticks are 1050 ms, 1125 are
        # 1099 ms. The value a strap sends when it has no beat to report is
        # 2400, or 2344 ms.
        (G5, 1075, 2400, 300, 1050, 1099),
        # Generation 4 counts in milliseconds.
        (G4, 1050, 2400, 290, 1050, 1100),
    ],
)
async def test_only_an_interval_a_heart_could_have_made_is_shown(
    hass: HomeAssistant,
    network: SimNetwork,
    start: Start,
    clock: Clock,
    generation: Generation,
    beat: int,
    ceiling: int,
    too_short: int,
    shown: int,
    longer: int,
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS, generation=generation))
    entry = standalone_entry(generation=int(generation))
    entry.add_to_hass(hass)
    # The sensor of the interval is not enabled by default.
    er.async_get(hass).async_get_or_create(
        "sensor", DOMAIN, f"{STRAP_ADDRESS}_rr_interval", config_entry=entry
    )
    coordinator = await start(entry)
    assert state_of(hass, "sensor", "rr_interval") == "unknown"

    # The ceiling alone, before any beat: nothing to show.
    strap.send_live_heart_rate(60, (ceiling,))
    assert coordinator.state.rr_interval is None
    assert state_of(hass, "sensor", "heart_rate") == "60"

    # Of a beat and the ceiling after it, the beat is shown.
    strap.send_live_heart_rate(60, (beat, ceiling))
    assert coordinator.state.rr_interval == shown
    assert state_of(hass, "sensor", "rr_interval") == str(shown)

    # A reading without a usable interval keeps the one shown before it.
    for intervals in ((), (ceiling,), (too_short,), (ceiling, too_short)):
        strap.send_live_heart_rate(61, intervals)
        assert coordinator.state.rr_interval == shown
        assert state_of(hass, "sensor", "rr_interval") == str(shown)

    # The newest usable one of a reading replaces it.
    strap.send_live_heart_rate(61, (beat - 50, beat + 50, ceiling))
    assert coordinator.state.rr_interval == longer
    assert state_of(hass, "sensor", "rr_interval") == str(longer)

    # A strap that has no heart rate to report has no interval either.
    strap.send_live_heart_rate(0, (ceiling,))
    assert coordinator.state.heart_rate is None
    assert coordinator.state.rr_interval is None
    assert state_of(hass, "sensor", "rr_interval") == "unknown"
    # It does not come back with the heart rate, only with the next beat.
    strap.send_live_heart_rate(62)
    assert coordinator.state.rr_interval is None
    strap.send_live_heart_rate(62, (beat,))
    assert coordinator.state.rr_interval == shown

    # The same once a heart rate was dropped because it was not repeated.
    clock.advance(11)
    await wait_for(lambda: coordinator.state.heart_rate is None)
    assert coordinator.state.rr_interval is None
    strap.send_live_heart_rate(63, (ceiling,))
    assert state_of(hass, "sensor", "heart_rate") == "63"
    assert coordinator.state.rr_interval is None
    assert state_of(hass, "sensor", "rr_interval") == "unknown"
    strap.send_live_heart_rate(63, (beat,))
    assert state_of(hass, "sensor", "rr_interval") == str(shown)


async def test_heart_rate_variability_stays_while_no_intervals_arrive(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    coordinator = await start(standalone_entry())
    for _ in range(5):
        strap.send_live_heart_rate(60, (1024, 1075))
    assert state_of(hass, "sensor", "hrv") == "50.0"

    # The strap sends no intervals while the wrist moves.
    for heart_rate in (80, 95, 110):
        strap.send_live_heart_rate(heart_rate)
        assert state_of(hass, "sensor", "heart_rate") == str(heart_rate)
        assert state_of(hass, "sensor", "hrv") == "50.0"
        assert coordinator.state.rr_interval == 1050

    # More intervals move it again: steps of 100 ms join the steps of 50 ms.
    for _ in range(5):
        strap.send_live_heart_rate(60, (1024, 1126))
    assert coordinator.state.rr_interval == 1100
    assert coordinator.state.hrv_rmssd == 77.8


async def test_a_heart_rate_the_strap_stops_repeating_is_no_longer_shown(
    hass: HomeAssistant, network: SimNetwork, start: Start, clock: Clock
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    coordinator = await start(standalone_entry())
    strap.send_live_heart_rate(60, (1024, 1075))
    assert coordinator.state.rr_interval == 1050

    # For longer than a heart rate is kept, the strap goes on reporting.
    for _ in range(4):
        clock.advance(6)
        strap.send_live_heart_rate(71)
        await asyncio.sleep(0.06)
        assert state_of(hass, "sensor", "heart_rate") == "71"
        assert coordinator.state.rr_interval == 1050

    # Then it stops, as it does on its charger. After 7 s nothing has changed.
    clock.advance(7)
    await asyncio.sleep(0.1)
    assert state_of(hass, "sensor", "heart_rate") == "71"
    assert coordinator.state.rr_interval == 1050

    # After 11 s the heart rate is gone, and the interval with it. The
    # session stays open.
    clock.advance(4)
    await wait_for(lambda: coordinator.state.heart_rate is None)
    assert state_of(hass, "sensor", "heart_rate") == "unknown"
    assert coordinator.state.rr_interval is None
    assert coordinator.state.connected
    assert strap.connections == 1
    assert numbers(strap) == [*OPENING, LIVE_HEART_RATE]

    strap.send_live_heart_rate(64)
    assert state_of(hass, "sensor", "heart_rate") == "64"


async def test_the_time_a_heart_rate_is_kept_is_the_constant_of_the_moment(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    with (
        patch("custom_components.whoop_ble.coordinator.HEART_RATE_MAX_AGE", 0.3),
        patch(
            "custom_components.whoop_ble.coordinator.HEART_RATE_CHECK_INTERVAL", 0.02
        ),
    ):
        coordinator = await start(standalone_entry())
        strap.send_live_heart_rate(71, (1024,))
        started = time.monotonic()
        assert state_of(hass, "sensor", "heart_rate") == "71"
        await wait_for(lambda: coordinator.state.heart_rate is None, timeout=3)
        # Not at once, and long before the 10 s it is kept otherwise.
        assert 0.29 <= time.monotonic() - started < 3
        assert coordinator.state.rr_interval is None
        assert coordinator.state.connected


async def test_a_heart_rate_variability_without_new_intervals_is_dropped_in_the_end(
    hass: HomeAssistant, network: SimNetwork, start: Start, clock: Clock
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    coordinator = await start(standalone_entry())
    for _ in range(5):
        strap.send_live_heart_rate(60, (1024, 1075))
    assert state_of(hass, "sensor", "hrv") == "50.0"

    # The strap goes on reporting the heart rate, without intervals. Short
    # of ten minutes the value still stands.
    for _ in range(118):
        clock.advance(5)
        strap.send_live_heart_rate(72)
    await asyncio.sleep(0.1)
    assert state_of(hass, "sensor", "heart_rate") == "72"
    assert state_of(hass, "sensor", "hrv") == "50.0"

    # Past ten minutes it is gone. The heart rate is still current.
    for _ in range(3):
        clock.advance(4)
        strap.send_live_heart_rate(72)
    await wait_for(lambda: coordinator.state.hrv_rmssd is None)
    assert state_of(hass, "sensor", "hrv") == "unknown"
    assert state_of(hass, "sensor", "heart_rate") == "72"
    assert coordinator.state.connected

    # Its window was cleared with it: the intervals from before do not help
    # eight new ones to a value. Ten new ones make one.
    for _ in range(4):
        strap.send_live_heart_rate(60, (1024, 1126))
    assert coordinator.state.hrv_rmssd is None
    assert coordinator.state.rr_interval == 1100
    strap.send_live_heart_rate(60, (1024, 1126))
    assert coordinator.state.hrv_rmssd == 100.0
    assert state_of(hass, "sensor", "hrv") == "100.0"
    assert strap.connections == 1


async def test_unload_switches_the_stream_off_before_it_disconnects(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    entry = standalone_entry()
    coordinator = await start(entry)
    assert strap.live_heart_rate is True
    link = coordinator._link

    with patch.object(
        StrapLink, "request", autospec=True, side_effect=StrapLink.request
    ) as request:
        assert await hass.config_entries.async_unload(entry.entry_id)
    # The strap only takes a command while it is connected.
    assert strap.commands[-1] == (LIVE_HEART_RATE, b"\x00")
    assert numbers(strap) == [*OPENING, LIVE_HEART_RATE, LIVE_HEART_RATE]
    assert strap.live_heart_rate is False
    assert not strap.connected
    assert strap.connections == 1
    # The strap is given less time for this answer than for any other.
    assert request.call_args_list == [
        call(
            link,
            Command.TOGGLE_REALTIME_HR,
            b"\x00",
            timeout=FINAL_COMMAND_TIMEOUT,
        )
    ]


@pytest.mark.parametrize("fault", ["failing", "silent"])
async def test_unload_does_not_depend_on_the_answer_to_switching_the_stream_off(
    hass: HomeAssistant,
    network: SimNetwork,
    start: Start,
    quick_final_command: QuickBound,
    fault: str,
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    entry = standalone_entry()
    await start(entry)
    getattr(strap, fault).add(LIVE_HEART_RATE)

    started = time.monotonic()
    assert await hass.config_entries.async_unload(entry.entry_id)
    waited = time.monotonic() - started
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert strap.commands[-1] == (LIVE_HEART_RATE, b"\x00")
    assert numbers(strap) == [*OPENING, LIVE_HEART_RATE, LIVE_HEART_RATE]
    assert not strap.connected
    # One bound around the command, of 4 s. A strap that stays silent uses
    # it up: here it is cut short, or the strap would have had its 3 s.
    assert quick_final_command.bounds.count(FINAL_COMMAND_BOUND) == 1
    if fault == "silent":
        assert quick_final_command.short - 0.01 <= waited < FINAL_COMMAND_TIMEOUT
    else:
        assert waited < FINAL_COMMAND_TIMEOUT


async def test_unload_does_not_wait_for_another_command_that_holds_the_link(
    hass: HomeAssistant,
    network: SimNetwork,
    start: Start,
    quick_final_command: QuickBound,
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    entry = standalone_entry()
    coordinator = await start(entry)
    # A buzz the strap does not answer holds the link for the 8 s a command
    # may take.
    strap.silent.add(BUZZ_GEN5)
    buzz = asyncio.create_task(coordinator.async_buzz(2))
    await wait_for(lambda: numbers(strap)[-1] == BUZZ_GEN5)

    started = time.monotonic()
    assert await hass.config_entries.async_unload(entry.entry_id)
    waited = time.monotonic() - started
    # Unloading took as long as the command that ends the session may take
    # in all, its wait for the link included: 4 s, cut short here.
    assert quick_final_command.bounds.count(FINAL_COMMAND_BOUND) == 1
    assert quick_final_command.short - 0.01 <= waited < FINAL_COMMAND_TIMEOUT
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert not strap.connected
    # The link never came free, so the stream could not be switched off.
    assert numbers(strap) == [*OPENING, LIVE_HEART_RATE, BUZZ_GEN5]
    assert not buzz.done()

    buzz.cancel()
    with pytest.raises(asyncio.CancelledError):
        await buzz


class WatchedStrap(SimStrap):
    """A strap that shows the test each command before it acts on it."""

    on_command: Callable[[int, bytes], None] | None = None

    async def written(self, client: FakeClient, uuid: str, data: bytes) -> None:
        packet = parse_frame(self.generation, data)
        if packet is not None and self.on_command is not None:
            self.on_command(packet.content[2], packet.content[3:])
        await super().written(client, uuid, data)


async def test_unload_removes_the_entities_before_it_closes_the_session(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    strap = network.add(WatchedStrap(STRAP_ADDRESS))
    entry = standalone_entry()
    await start(entry)
    strap.send_live_heart_rate(71)
    heart_rate = entity_id(hass, "sensor", "heart_rate")
    seen: list[tuple[int, bytes, str | None, bool]] = []

    def _note(command: int, payload: bytes) -> None:
        state = hass.states.get(heart_rate)
        seen.append((command, payload, state and state.state, strap.connected))

    strap.on_command = _note
    assert await hass.config_entries.async_unload(entry.entry_id)
    # When the stream was switched off the sensor was gone already, and the
    # strap was still connected.
    assert seen == [(LIVE_HEART_RATE, b"\x00", "unavailable", True)]
    assert not strap.connected


async def test_the_session_goes_on_when_the_platforms_cannot_be_unloaded(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    entry = standalone_entry()
    coordinator = await start(entry)

    with patch.object(
        hass.config_entries, "async_unload_platforms", return_value=False
    ) as unload_platforms:
        assert not await hass.config_entries.async_unload(entry.entry_id)
    unload_platforms.assert_awaited_once()
    assert entry.state is ConfigEntryState.FAILED_UNLOAD

    # Nothing was said to the strap, and its session is still open.
    assert numbers(strap) == [*OPENING, LIVE_HEART_RATE]
    assert strap.connected
    assert strap.live_heart_rate is True
    assert coordinator.state.connected
    strap.send_live_heart_rate(64)
    assert state_of(hass, "sensor", "heart_rate") == "64"

    await coordinator.async_stop()
    assert strap.commands[-1] == (LIVE_HEART_RATE, b"\x00")
    assert not strap.connected
    # Stopping what is stopped does nothing.
    commands = list(strap.commands)
    await coordinator.async_stop()
    assert strap.commands == commands
    assert strap.connections == 1


async def test_unload_deletes_the_notice_that_the_heart_rate_broadcast_is_off(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS, heart_rate_broadcast=False))
    entry = strap_entry(mode=Mode.BROADCAST)
    await start(entry, wait=False)
    issues = ir.async_get(hass)
    issue_id = f"heart_rate_broadcast_off_{entry.entry_id}"
    await wait_for(lambda: issues.async_get_issue(DOMAIN, issue_id) is not None)

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert issues.async_get_issue(DOMAIN, issue_id) is None
    assert strap.commands == []
    assert not strap.connected


async def test_reload_switches_the_stream_off_and_the_new_session_on_again(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    entry = standalone_entry()
    first = await start(entry)

    assert await hass.config_entries.async_reload(entry.entry_id)
    await wait_for(lambda: entry.runtime_data.state.connected)
    assert entry.runtime_data is not first

    assert numbers(strap) == [
        *OPENING,
        LIVE_HEART_RATE,
        LIVE_HEART_RATE,
        *OPENING,
        LIVE_HEART_RATE,
    ]
    assert strap.commands[OPENED] == (LIVE_HEART_RATE, b"\x01")
    assert strap.commands[OPENED + 1] == (LIVE_HEART_RATE, b"\x00")
    assert strap.commands[2 * OPENED + 2] == (LIVE_HEART_RATE, b"\x01")
    assert strap.live_heart_rate is True
    assert strap.connections == 2


async def test_reload_without_live_heart_rate_never_sends_command_3(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    entry = standalone_entry(live_heart_rate=False)
    await start(entry)

    assert await hass.config_entries.async_reload(entry.entry_id)
    await wait_for(lambda: entry.runtime_data.state.connected)
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert numbers(strap) == [*OPENING, *OPENING]
    assert strap.connections == 2


# --- The battery, read now and then ----------------------------------------


@pytest.mark.usefixtures("fast_battery_refresh")
@pytest.mark.parametrize(
    ("event_tenths", "answer_tenths", "expected"),
    [
        # The hello said 87.1. The strap answers 87: the finer value stays.
        (None, 871, "87.1"),
        # An event said 87.9, the strap answers 87: still within a percent.
        (879, 871, "87.9"),
        # An event said 88.0, the strap answers 87: a whole percent apart.
        (880, 871, "87.0"),
        # The strap has dropped to 85.
        (None, 859, "85.0"),
    ],
)
async def test_battery_refresh_keeps_a_finer_value_within_a_percent(
    hass: HomeAssistant,
    network: SimNetwork,
    start: Start,
    event_tenths: int | None,
    answer_tenths: int,
    expected: str,
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    await start(standalone_entry(live_heart_rate=False))
    assert state_of(hass, "sensor", "battery") == "87.1"
    if event_tenths is not None:
        strap.send_event(
            EventId.BATTERY_LEVEL, int(time.time()), battery_tenths=event_tenths
        )
    strap.battery_tenths = answer_tenths

    await wait_for(lambda: (BATTERY_LEVEL, b"\x00") in strap.commands)
    await settle(hass)
    assert state_of(hass, "sensor", "battery") == expected
    # The session is still the first one, and it wrote nothing else.
    assert numbers(strap) == [*OPENING, BATTERY_LEVEL]
    assert strap.connections == 1


@pytest.mark.usefixtures("fast_battery_refresh")
async def test_a_battery_refresh_the_strap_rejects_changes_nothing(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    strap.failing.add(BATTERY_LEVEL)
    coordinator = await start(standalone_entry(live_heart_rate=False))

    await wait_for(lambda: BATTERY_LEVEL in numbers(strap))
    await settle(hass)
    assert state_of(hass, "sensor", "battery") == "87.1"
    assert coordinator.state.connected
    assert strap.connections == 1


# --- Events the strap pushes as they happen --------------------------------


async def test_a_battery_event_sets_percent_and_voltage(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    coordinator = await start(standalone_entry())
    assert state_of(hass, "sensor", "battery") == "87.1"

    strap.send_event(
        EventId.BATTERY_LEVEL, int(time.time()), battery_tenths=655, millivolts=3987
    )
    assert state_of(hass, "sensor", "battery") == "65.5"
    assert state_of(hass, "sensor", "battery_voltage") == "3.987"
    assert coordinator.state.battery_voltage == 3.987
    # A generation 5 battery event does not say whether the strap charges.
    assert state_of(hass, "binary_sensor", "charging") == "unknown"


async def test_a_generation_4_battery_event_also_says_whether_it_charges(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS, generation=G4))
    await start(standalone_entry(generation=4))
    now = int(time.time())

    content = bytearray(
        event_content(EventId.BATTERY_LEVEL, now, battery_tenths=655, millivolts=3987)
    )
    content[22] = 1
    strap.send(UUID_GEN4_EVENTS, bytes(content))
    assert state_of(hass, "sensor", "battery") == "65.5"
    assert state_of(hass, "sensor", "battery_voltage") == "3.987"
    assert state_of(hass, "binary_sensor", "charging") == "on"

    content[22] = 0
    strap.send(UUID_GEN4_EVENTS, bytes(content))
    assert state_of(hass, "binary_sensor", "charging") == "off"


async def test_charging_events_switch_the_charging_sensor(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    await start(standalone_entry())
    now = int(time.time())

    strap.send_event(EventId.CHARGING_ON, now)
    assert state_of(hass, "binary_sensor", "charging") == "on"
    strap.send_event(EventId.CHARGING_OFF, now + 40)
    assert state_of(hass, "binary_sensor", "charging") == "off"
    strap.send_event(EventId.CHARGING_ON, now + 90)
    assert state_of(hass, "binary_sensor", "charging") == "on"
    # Pushed as it happens, an event counts whatever its timestamp says.
    strap.send_event(EventId.CHARGING_OFF, now - 300)
    assert state_of(hass, "binary_sensor", "charging") == "off"
    strap.send_event(EventId.CHARGING_ON, now - 600)
    assert state_of(hass, "binary_sensor", "charging") == "on"
    # None of them says anything about the wrist.
    assert state_of(hass, "binary_sensor", "worn") == "on"


async def test_powerpack_events_switch_the_powerpack_sensor(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    coordinator = await start(standalone_entry())
    now = int(time.time())
    attached = entity_id(hass, "binary_sensor", "powerpack_attached")
    state = hass.states.get(attached)
    assert state is not None
    # What the strap remembers of the PowerPack it last met does not say
    # whether one is attached now.
    assert coordinator.powerpack_info is not None
    assert coordinator.powerpack_info.present
    assert state.state == "unknown"
    assert state.attributes["device_class"] == "plug"
    assert state.attributes["friendly_name"] == f"{STRAP_TITLE} PowerPack attached"
    item = er.async_get(hass).async_get(attached)
    assert item is not None
    assert item.entity_category is EntityCategory.DIAGNOSTIC
    assert item.translation_key == "powerpack_attached"

    seen = []
    for event, stamp in (
        (EventId.POWERPACK_CONNECTED, now),
        (EventId.POWERPACK_REMOVED, now + 40),
        # Connected again within the second it was removed.
        (EventId.POWERPACK_CONNECTED, now + 40),
        # The same event once more: nothing new.
        (EventId.POWERPACK_CONNECTED, now + 40),
        # Pushed as it happens, an event counts whatever its timestamp says.
        (EventId.POWERPACK_REMOVED, now - 300),
    ):
        strap.send_event(event, stamp)
        seen.append(state_of(hass, "binary_sensor", "powerpack_attached"))
    assert seen == ["on", "off", "on", "on", "off"]
    assert coordinator.state.powerpack_attached is False
    # None of them says anything about the charger or the wrist.
    assert state_of(hass, "binary_sensor", "charging") == "unknown"
    assert state_of(hass, "binary_sensor", "worn") == "on"

    # Nor do those say anything about the PowerPack.
    strap.send_event(EventId.CHARGING_ON, now + 50)
    strap.send_event(EventId.WRIST_OFF, now + 50)
    assert state_of(hass, "binary_sensor", "charging") == "on"
    assert state_of(hass, "binary_sensor", "worn") == "off"
    assert state_of(hass, "binary_sensor", "powerpack_attached") == "off"


async def test_wrist_events_switch_the_wrist_sensor_and_off_clears_the_heart_rate(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    coordinator = await start(standalone_entry())
    now = int(time.time())
    strap.send_live_heart_rate(71)
    assert state_of(hass, "sensor", "heart_rate") == "71"

    strap.send_event(EventId.WRIST_OFF, now)
    assert state_of(hass, "binary_sensor", "worn") == "off"
    assert coordinator.state.heart_rate is None
    assert state_of(hass, "sensor", "heart_rate") == "unknown"

    strap.send_event(EventId.WRIST_ON, now + 12)
    assert state_of(hass, "binary_sensor", "worn") == "on"
    # Putting the strap on is not a reading.
    assert state_of(hass, "sensor", "heart_rate") == "unknown"
    strap.send_live_heart_rate(64)
    assert state_of(hass, "sensor", "heart_rate") == "64"
    assert state_of(hass, "binary_sensor", "charging") == "unknown"


async def test_a_pushed_event_that_is_repeated_does_nothing(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    await start(standalone_entry())
    now = int(time.time())

    strap.send_event(EventId.WRIST_OFF, now)
    assert state_of(hass, "binary_sensor", "worn") == "off"
    strap.send_live_heart_rate(72)
    assert state_of(hass, "sensor", "heart_rate") == "72"

    # The same event once more: it does not clear the heart rate again.
    strap.send_event(EventId.WRIST_OFF, now)
    assert state_of(hass, "binary_sensor", "worn") == "off"
    assert state_of(hass, "sensor", "heart_rate") == "72"


async def test_wrist_off_and_on_within_the_same_second_ends_on(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    coordinator = await start(standalone_entry())
    now = int(time.time())
    strap.send_live_heart_rate(71)

    # The strap stamps its events to the second.
    strap.send_event(EventId.WRIST_OFF, now)
    assert state_of(hass, "binary_sensor", "worn") == "off"
    assert coordinator.state.heart_rate is None
    strap.send_event(EventId.WRIST_ON, now)
    assert state_of(hass, "binary_sensor", "worn") == "on"
    # And off once more, still in that second: it is not the event before it.
    strap.send_live_heart_rate(72)
    strap.send_event(EventId.WRIST_OFF, now)
    assert state_of(hass, "binary_sensor", "worn") == "off"
    assert state_of(hass, "sensor", "heart_rate") == "unknown"


async def test_charging_on_and_off_within_the_same_second_ends_off(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    await start(standalone_entry())
    now = int(time.time())

    seen = []
    for event in (
        EventId.CHARGING_ON,
        EventId.CHARGING_OFF,
        # The event before, again: nothing new.
        EventId.CHARGING_OFF,
        EventId.CHARGING_ON,
        EventId.CHARGING_OFF,
    ):
        strap.send_event(event, now)
        seen.append(state_of(hass, "binary_sensor", "charging"))
    assert seen == ["on", "off", "off", "on", "off"]
    # A charging event and a wrist event of one second do not get in each
    # other's way either.
    strap.send_event(EventId.WRIST_OFF, now)
    assert state_of(hass, "binary_sensor", "worn") == "off"
    assert state_of(hass, "binary_sensor", "charging") == "off"


async def test_an_event_too_short_to_carry_its_time_is_ignored(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    coordinator = await start(standalone_entry())
    taps: list[dt.datetime] = []
    coordinator.async_add_double_tap_listener(taps.append)

    for event in (
        EventId.DOUBLE_TAP,
        EventId.WRIST_OFF,
        EventId.CHARGING_ON,
        EventId.POWERPACK_CONNECTED,
    ):
        strap.send(UUID_GEN5_EVENTS, bytes([48, 0, event, 0]))
    assert taps == []
    assert state_of(hass, "binary_sensor", "worn") == "on"
    assert state_of(hass, "binary_sensor", "charging") == "unknown"
    assert state_of(hass, "binary_sensor", "powerpack_attached") == "unknown"
    assert coordinator.state.connected

    strap.send_event(EventId.DOUBLE_TAP, int(time.time()))
    assert len(taps) == 1


async def test_a_battery_event_without_usable_values_changes_nothing(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    coordinator = await start(standalone_entry())
    now = int(time.time())

    # More than 100 %, and a voltage no cell of a strap has.
    strap.send_event(EventId.BATTERY_LEVEL, now, battery_tenths=5000, millivolts=9000)
    # Too short to carry either.
    strap.send_event(EventId.BATTERY_LEVEL, now + 1)
    assert coordinator.state.battery == 87.1
    assert coordinator.state.battery_voltage is None
    assert state_of(hass, "sensor", "battery") == "87.1"
    assert state_of(hass, "sensor", "battery_voltage") == "unknown"
    assert state_of(hass, "binary_sensor", "charging") == "unknown"

    # One of the two can be usable without the other.
    strap.send_event(
        EventId.BATTERY_LEVEL, now + 2, battery_tenths=5000, millivolts=3987
    )
    assert state_of(hass, "sensor", "battery") == "87.1"
    assert state_of(hass, "sensor", "battery_voltage") == "3.987"
    strap.send_event(EventId.BATTERY_LEVEL, now + 3, battery_tenths=655, millivolts=1)
    assert state_of(hass, "sensor", "battery") == "65.5"
    assert state_of(hass, "sensor", "battery_voltage") == "3.987"


async def test_events_and_samples_that_say_nothing_to_the_integration_are_passed_over(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    coordinator = await start(standalone_entry())
    taps: list[dt.datetime] = []
    coordinator.async_add_double_tap_listener(taps.append)
    strap.send_live_heart_rate(71)
    before = {
        state.entity_id: state.state
        for state in hass.states.async_all()
        if state.entity_id != entity_id(hass, "sensor", "heart_rate")
    }
    now = int(time.time())

    # Events of kinds a strap sends and the integration does not act on.
    for event in (27, 29, 60, 100, 109):
        strap.send_event(event, now)
    # A sample of the live stream too short to carry a heart rate.
    strap.send(UUID_GEN5_DATA, bytes([40, 2, 0, 0]))
    await settle(hass)

    assert taps == []
    assert state_of(hass, "sensor", "heart_rate") == "71"
    assert coordinator.state.counters == {"sessions": 1, "heart_rate_samples": 1}
    assert {
        entity: hass.states.get(entity).state  # type: ignore[union-attr]
        for entity in before
    } == before
    assert coordinator.state.connected
    assert strap.connections == 1


def coordinator_errors(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    """Return the errors the coordinator has logged."""
    return [
        record
        for record in caplog.records
        if record.levelno == logging.ERROR
        and record.name == "custom_components.whoop_ble.coordinator"
    ]


async def test_an_entity_that_fails_when_a_session_ends_does_not_end_the_sessions(
    hass: HomeAssistant,
    network: SimNetwork,
    start: Start,
    caplog: pytest.LogCaptureFixture,
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    coordinator = await start(standalone_entry())
    failures = 0

    def _fail_once_the_session_has_ended() -> None:
        nonlocal failures
        if not coordinator.state.connected:
            failures += 1
            raise RuntimeError("the entity failed")

    # Stands in for an entity that cannot take the update.
    remove = coordinator.async_add_listener(_fail_once_the_session_has_ended)
    strap.drop()
    await wait_for(lambda: strap.connections == 2 and coordinator.state.connected)
    remove()

    assert failures == 1
    # Home Assistant reports the failure of a listener itself.
    errors = coordinator_errors(caplog)
    assert len(errors) == 1
    assert errors[0].getMessage().startswith("Unexpected error updating listener ")
    assert errors[0].getMessage().endswith(f" for {DOMAIN} {STRAP_TITLE}")
    assert errors[0].exc_info is not None
    assert isinstance(errors[0].exc_info[1], RuntimeError)
    # The session that followed is as good as any.
    assert coordinator.state.counters["sessions"] == 2
    strap.send_live_heart_rate(64)
    assert state_of(hass, "sensor", "heart_rate") == "64"


async def test_an_update_that_fails_when_a_session_ends_does_not_end_the_sessions(
    hass: HomeAssistant,
    network: SimNetwork,
    start: Start,
    caplog: pytest.LogCaptureFixture,
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    coordinator = await start(standalone_entry())
    update = WhoopCoordinator.async_update_listeners
    failures = 0

    def _update(self: WhoopCoordinator) -> None:
        nonlocal failures
        if not self.state.connected:
            failures += 1
            raise RuntimeError("the update failed")
        update(self)

    # As if telling the entities raised, which it does not on the releases
    # of Home Assistant this integration supports.
    with patch.object(WhoopCoordinator, "async_update_listeners", _update):
        strap.drop()
        await wait_for(lambda: strap.connections == 2 and coordinator.state.connected)

    assert failures == 1
    errors = coordinator_errors(caplog)
    assert len(errors) == 1
    assert errors[0].getMessage() == f"An entity of {STRAP_TITLE} failed to update"
    assert errors[0].exc_info is not None
    assert isinstance(errors[0].exc_info[1], RuntimeError)
    assert coordinator.state.counters["sessions"] == 2
    strap.send_live_heart_rate(64)
    assert state_of(hass, "sensor", "heart_rate") == "64"


async def test_a_double_tap_fires_the_event_entity(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    coordinator = await start(standalone_entry())
    tap = entity_id(hass, "event", "double_tap")
    before = hass.states.get(tap)
    assert before is not None
    assert before.state == "unknown"
    assert before.attributes["event_type"] is None
    assert before.attributes["event_types"] == ["double_tap"]

    earliest = dt_util.utcnow()
    strap.send_event(EventId.DOUBLE_TAP, int(time.time()))
    latest = dt_util.utcnow()

    after = hass.states.get(tap)
    assert after is not None
    assert after.attributes["event_type"] == "double_tap"
    assert (
        earliest <= dt.datetime.fromisoformat(after.attributes["tapped_at"]) <= latest
    )
    fired = dt.datetime.fromisoformat(after.state)
    assert abs(fired - earliest) < dt.timedelta(seconds=5)
    assert coordinator.state.counters["double_taps"] == 1


async def test_the_same_double_tap_arriving_again_does_not_fire_twice(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    coordinator = await start(standalone_entry())
    tap = entity_id(hass, "event", "double_tap")
    taps: list[dt.datetime] = []
    coordinator.async_add_double_tap_listener(taps.append)
    changes = async_capture_events(hass, EVENT_STATE_CHANGED)
    now = int(time.time())

    strap.send_event(EventId.DOUBLE_TAP, now)
    first = hass.states.get(tap)
    assert first is not None
    assert len(taps) == 1

    strap.send_event(EventId.DOUBLE_TAP, now)
    strap.send_event(EventId.DOUBLE_TAP, now)
    await settle(hass)
    second = hass.states.get(tap)
    assert second is not None
    assert len(taps) == 1
    assert second.state == first.state
    assert second.attributes["tapped_at"] == first.attributes["tapped_at"]
    assert coordinator.state.counters["double_taps"] == 1

    # A tap at another time is another tap.
    strap.send_event(EventId.DOUBLE_TAP, now + 3)
    await settle(hass)
    third = hass.states.get(tap)
    assert third is not None
    assert len(taps) == 2
    assert third.attributes["tapped_at"] != first.attributes["tapped_at"]
    assert coordinator.state.counters["double_taps"] == 2
    assert [event.data["entity_id"] for event in changes].count(tap) == 2


# --- Pairing, service table, generation ------------------------------------


async def test_a_strap_paired_with_a_phone_is_paired_before_it_is_listened_to(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    """Seen on a WHOOP 5.0: it refuses a subscription to an unpaired link."""
    strap = network.add(SimStrap(STRAP_ADDRESS))
    strap.refuses_unpaired_subscriptions = True
    paired: list[FakeClient] = []
    pair = FakeClient.pair

    async def _pair(client: FakeClient) -> None:
        paired.append(client)
        await pair(client)

    with patch.object(FakeClient, "pair", _pair):
        coordinator = await start(standalone_entry())
        # Paired once, at the first refusal, and the session opened as usual.
        assert len(paired) == 1
        assert strap.clients == paired
        assert numbers(strap) == [*OPENING, LIVE_HEART_RATE]
        assert coordinator.state.battery == 87.1
        assert coordinator.state.connected


async def test_a_strap_that_refuses_to_pair_is_asked_again_and_reported(
    hass: HomeAssistant,
    network: SimNetwork,
    issue_registry: ir.IssueRegistry,
) -> None:
    """Seen on a WHOOP 5.0 paired with a phone: it pairs only in pairing mode."""
    strap = network.add(SimStrap(STRAP_ADDRESS))
    strap.refuses_unpaired_subscriptions = True
    strap.accepts_pairing = False
    inject_service_info(hass, STRAP_SERVICE_INFO)
    entry = standalone_entry()
    issue_id = f"pairing_refused_{entry.entry_id}"
    # How long the session task asks to wait each time, without the wait.
    pauses: list[float] = []
    pause = WhoopCoordinator._async_pause

    async def _pause(
        self: WhoopCoordinator, seconds: float, *, until_seen: bool = False
    ) -> None:
        pauses.append(seconds)
        await pause(self, 0.01, until_seen=until_seen)

    with patch.object(WhoopCoordinator, "_async_pause", _pause):
        await setup_entry(hass, entry)
        coordinator = entry.runtime_data
        # The wait after a refusal is asked for a moment after the refusal
        # itself, so the waits are what is counted.
        await wait_for(lambda: strap.pairing_refusals >= 63 and len(pauses) >= 63)
        # Asked again every ten seconds sixty times, then every five minutes.
        assert pauses[:63] == [10.0] * 60 + [300.0] * 3
        assert not coordinator.state.connected
        assert strap.commands == []
        issue = issue_registry.async_get_issue(DOMAIN, issue_id)
        assert issue is not None
        assert issue.translation_key == "pairing_refused"
        assert issue.translation_placeholders == {"name": coordinator.state.name}

        # The wearer puts the strap in pairing mode: the next attempt pairs,
        # the session opens and the notice goes.
        strap.accepts_pairing = True
        await wait_for(lambda: coordinator.state.connected)
        await wait_for(lambda: coordinator.state.battery is not None)
        assert issue_registry.async_get_issue(DOMAIN, issue_id) is None
        assert coordinator.state.battery == 87.1
        assert strap.clients[0].paired

    # A notice that is still there goes when the entry is unloaded.
    coordinator._async_report_pairing(refused=True)
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is not None
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is None


async def test_a_strap_that_wants_pairing_is_paired_once_and_the_write_repeated(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    strap.wants_pairing = True
    paired: list[FakeClient] = []
    pair = FakeClient.pair

    async def _pair(client: FakeClient) -> None:
        paired.append(client)
        await pair(client)

    with patch.object(FakeClient, "pair", _pair):
        coordinator = await start(standalone_entry())
        # The refused hello was repeated: the strap took every command once.
        assert numbers(strap) == [*OPENING, LIVE_HEART_RATE]
        assert coordinator.state.battery == 87.1
        assert len(paired) == 1
        assert strap.clients == paired
        assert paired[0].paired

        await hass.services.async_call(
            "button",
            "press",
            {"entity_id": entity_id(hass, "button", "buzz")},
            blocking=True,
        )
        assert numbers(strap)[-1] == BUZZ_GEN5
        assert len(paired) == 1
    assert strap.connections == 1


class BareStrap(SimStrap):
    """A device that offers the standard services but neither strap service."""

    def service_table(self) -> dict[str, list[str]]:
        table = super().service_table()
        del table[self._uuids[0]]
        return table


async def test_without_a_strap_service_nothing_is_written_and_a_warning_logged(
    hass: HomeAssistant,
    network: SimNetwork,
    start: Start,
    caplog: pytest.LogCaptureFixture,
) -> None:
    strap = network.add(BareStrap(STRAP_ADDRESS))
    entry = standalone_entry(generation=None)
    coordinator = await start(entry, wait=False)

    await wait_for(lambda: strap.connections >= 2)
    assert strap.commands == []
    assert not coordinator.state.connected
    assert "sessions" not in coordinator.state.counters
    assert entry.data[CONF_GENERATION] is None
    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING
        and record.name.startswith("custom_components")
    ]
    assert warnings
    assert all(
        message
        == f"{STRAP_TITLE} offers neither WHOOP strap service; nothing to talk to"
        for message in warnings
    )
    assert state_of(hass, "binary_sensor", "connected") == "off"


async def test_a_strap_that_leaves_before_its_generation_is_known_is_tried_again(
    hass: HomeAssistant,
    network: SimNetwork,
    start: Start,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Its services are gone with the connection, which is not offering none."""
    strap = network.add(SimStrap(STRAP_ADDRESS))
    strap.drops_while_reading = UUID_MODEL_NUMBER
    entry = standalone_entry(generation=None)
    coordinator = await start(entry, relearns=True, connections=3)
    assert coordinator.state.connected
    assert entry.data[CONF_GENERATION] == 5
    assert "offers neither WHOOP strap service" not in caplog.text


async def test_a_strap_of_unknown_generation_learns_it_and_the_entry_reloads(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    entry = standalone_entry(generation=None)
    with patch.object(
        hass.config_entries,
        "async_schedule_reload",
        wraps=hass.config_entries.async_schedule_reload,
    ) as schedule_reload:
        coordinator = await start(entry, relearns=True)
    schedule_reload.assert_called_once_with(entry.entry_id)

    assert entry.data[CONF_GENERATION] == 5
    assert coordinator.state.generation is G5
    assert numbers(strap)[-(OPENED + 1) :] == [*OPENING, LIVE_HEART_RATE]
    assert entities(hass, entry) == ENTITIES_KEEP
    strap.send_live_heart_rate(77)
    assert state_of(hass, "sensor", "heart_rate") == "77"


async def test_a_generation_4_strap_of_unknown_generation_is_never_asked_for_records(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS, generation=G4))
    strap.batches = [Batch(token(314), [record_content(int(time.time()), steps=5)])]
    entry = standalone_entry(
        generation=None, stored_records=StoredRecords.READ_AND_CLEAR
    )
    coordinator = await start(entry, relearns=True)

    assert entry.data[CONF_GENERATION] == 4
    assert coordinator.state.generation is G4
    assert not coordinator.reads_stored_records
    assert set(numbers(strap)) == {BATTERY_LEVEL, LIVE_HEART_RATE}
    assert numbers(strap)[-2:] == [BATTERY_LEVEL, LIVE_HEART_RATE]
    assert len(strap.batches) == 1
    assert strap.acknowledged == []


async def test_a_generation_4_strap_of_unknown_generation_gets_no_record_sensors(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    network.add(SimStrap(STRAP_ADDRESS, generation=G4))
    entry = standalone_entry(
        generation=None, stored_records=StoredRecords.READ_AND_CLEAR
    )
    await start(entry, relearns=True)
    assert entry.data[CONF_GENERATION] == 4
    # While its generation was unknown the strap had the sensors of the stored
    # records. They do not stay behind.
    assert entities(hass, entry) == ENTITIES_KEEP


async def test_a_remote_disconnect_ends_the_session_and_reconnecting_restores_it(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    coordinator = await start(standalone_entry())
    for _ in range(5):
        strap.send_live_heart_rate(71, (1024, 1075))
    assert state_of(hass, "sensor", "heart_rate") == "71"
    assert state_of(hass, "sensor", "hrv") == "50.0"

    strap.refuse_connections = True
    strap.drop()
    await wait_for(lambda: not coordinator.state.connected)
    await settle(hass)
    assert state_of(hass, "binary_sensor", "connected") == "off"
    assert state_of(hass, "sensor", "heart_rate") == "unavailable"
    assert state_of(hass, "sensor", "hrv") == "unavailable"
    assert state_of(hass, "binary_sensor", "worn") == "unavailable"
    assert state_of(hass, "binary_sensor", "charging") == "unavailable"
    assert state_of(hass, "binary_sensor", "powerpack_attached") == "unavailable"
    assert state_of(hass, "button", "buzz") == "unavailable"
    # The event has no value that could be out of date: it stays as it was.
    assert state_of(hass, "event", "double_tap") == "unknown"
    # The battery is kept while a scanner still hears the strap.
    assert state_of(hass, "sensor", "battery") == "87.1"
    # Nothing could be written to the closed connection, and nothing was.
    assert numbers(strap) == [*OPENING, LIVE_HEART_RATE]

    strap.refuse_connections = False
    await wait_for(lambda: coordinator.state.connected)
    await settle(hass)
    assert strap.connections == 2
    assert numbers(strap) == [*OPENING, LIVE_HEART_RATE, *OPENING, LIVE_HEART_RATE]
    assert coordinator.state.counters["sessions"] == 2
    assert state_of(hass, "binary_sensor", "connected") == "on"
    # What was only true during the first session is gone.
    assert state_of(hass, "sensor", "heart_rate") == "unknown"
    assert state_of(hass, "sensor", "hrv") == "unknown"
    assert coordinator.state.rr_interval is None
    strap.send_live_heart_rate(64)
    assert state_of(hass, "sensor", "heart_rate") == "64"
    strap.send_event(EventId.CHARGING_ON, int(time.time()))
    assert state_of(hass, "binary_sensor", "charging") == "on"


async def test_what_a_session_knew_of_wrist_charger_and_powerpack_ends_with_it(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    coordinator = await start(standalone_entry())
    now = int(time.time())
    strap.send_event(EventId.CHARGING_ON, now)
    strap.send_event(EventId.POWERPACK_CONNECTED, now)
    strap.send_live_heart_rate(71, (1024, 1075))
    assert coordinator.state.worn is True
    assert coordinator.state.charging is True
    assert coordinator.state.powerpack_attached is True
    assert state_of(hass, "binary_sensor", "worn") == "on"
    assert state_of(hass, "binary_sensor", "charging") == "on"
    assert state_of(hass, "binary_sensor", "powerpack_attached") == "on"

    # While the strap is away it is taken off its PowerPack and off the wrist.
    strap.refuse_connections = True
    strap.drop()
    await wait_for(lambda: not coordinator.state.connected)
    assert coordinator.state.worn is None
    assert coordinator.state.charging is None
    assert coordinator.state.powerpack_attached is None
    assert coordinator.state.heart_rate is None
    assert coordinator.state.hrv_rmssd is None
    assert coordinator.state.rr_interval is None
    # What does not depend on the session is kept.
    assert coordinator.state.battery == 87.1
    strap.worn = False

    strap.refuse_connections = False
    await wait_for(lambda: coordinator.state.connected)
    await settle(hass)
    # The new session asked the strap whether it is worn.
    assert numbers(strap)[OPENED + 1 :] == [*OPENING, LIVE_HEART_RATE]
    assert coordinator.state.worn is False
    assert state_of(hass, "binary_sensor", "worn") == "off"
    # Nothing tells it whether the strap charges or has a PowerPack on,
    # until the strap does.
    assert coordinator.state.charging is None
    assert coordinator.state.powerpack_attached is None
    assert state_of(hass, "binary_sensor", "charging") == "unknown"
    assert state_of(hass, "binary_sensor", "powerpack_attached") == "unknown"
    strap.send_event(EventId.CHARGING_OFF, now + 30)
    assert state_of(hass, "binary_sensor", "charging") == "off"
    assert state_of(hass, "binary_sensor", "powerpack_attached") == "unknown"
    strap.send_event(EventId.POWERPACK_REMOVED, now + 30)
    assert state_of(hass, "binary_sensor", "powerpack_attached") == "off"


async def test_a_session_that_cannot_ask_for_the_wrist_starts_without_knowing(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    coordinator = await start(standalone_entry())
    assert state_of(hass, "binary_sensor", "worn") == "on"

    strap.failing.add(BODY_STATUS)
    strap.drop()
    await wait_for(lambda: strap.connections == 2 and coordinator.state.connected)
    await settle(hass)
    # Not what the session before knew.
    assert coordinator.state.worn is None
    assert state_of(hass, "binary_sensor", "worn") == "unknown"
    strap.send_event(EventId.WRIST_ON, int(time.time()))
    assert state_of(hass, "binary_sensor", "worn") == "on"


async def test_the_double_tap_event_is_untouched_by_a_session_that_ends_and_returns(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    coordinator = await start(standalone_entry())
    tap = entity_id(hass, "event", "double_tap")
    now = int(time.time())
    strap.send_event(EventId.DOUBLE_TAP, now)
    fired = hass.states.get(tap)
    assert fired is not None
    assert fired.attributes["event_type"] == "double_tap"
    changes = async_capture_events(hass, EVENT_STATE_CHANGED)

    strap.refuse_connections = True
    strap.drop()
    await wait_for(lambda: not coordinator.state.connected)
    await settle(hass)
    # What needs the session is unavailable. The event is not.
    assert state_of(hass, "button", "buzz") == "unavailable"
    away = hass.states.get(tap)
    assert away is not None
    assert away.state == fired.state
    assert away.attributes == fired.attributes
    assert away.last_changed == fired.last_changed

    strap.refuse_connections = False
    await wait_for(lambda: coordinator.state.connected)
    await settle(hass)
    back = hass.states.get(tap)
    assert back is not None
    assert back.state == fired.state
    assert back.attributes == fired.attributes
    assert back.last_changed == fired.last_changed
    # Its state never changed: an automation that triggers on it did not run.
    assert [event for event in changes if event.data["entity_id"] == tap] == []
    assert coordinator.state.counters["double_taps"] == 1

    # A tap in the new session fires it.
    strap.send_event(EventId.DOUBLE_TAP, now + 7)
    await settle(hass)
    assert [event.data["entity_id"] for event in changes].count(tap) == 1
    again = hass.states.get(tap)
    assert again is not None
    assert again.attributes["tapped_at"] != fired.attributes["tapped_at"]
    assert coordinator.state.counters["double_taps"] == 2


async def test_unloading_takes_the_double_tap_event_away(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    network.add(SimStrap(STRAP_ADDRESS))
    entry = standalone_entry()
    coordinator = await start(entry)
    assert len(coordinator._double_tap_listeners) == 1

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert state_of(hass, "event", "double_tap") == "unavailable"
    assert coordinator._double_tap_listeners == []


# --- What is known of the device -------------------------------------------


def device_details(
    hass: HomeAssistant, entry: MockConfigEntry
) -> tuple[str | None, ...]:
    """Return what the device registry holds about the strap of an entry."""
    devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert len(devices) == 1
    device = devices[0]
    return (
        device.model,
        device.hw_version,
        device.sw_version,
        device.serial_number,
    )


@pytest.mark.parametrize(
    ("generation", "details"),
    [
        (G4, ("WHOOP 4.0", "WG50_r45", "50.38.1.0", "5C00000001")),
        (G5, ("WHOOP 5.0", "WG50_r45", "50.38.1.0", "5C00000001")),
    ],
)
async def test_a_reload_while_the_strap_is_away_keeps_what_is_known_of_the_device(
    hass: HomeAssistant,
    network: SimNetwork,
    start: Start,
    generation: Generation,
    details: tuple[str, ...],
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS, generation=generation))
    entry = standalone_entry(generation=int(generation))
    await start(entry)
    assert device_details(hass, entry) == details

    # The strap goes out of reach, and the entry is loaded anew.
    strap.refuse_connections = True
    assert await hass.config_entries.async_reload(entry.entry_id)
    await wait_for(lambda: network.attempts >= 3)
    coordinator = entry.runtime_data
    assert not coordinator.state.connected
    # The new session has read nothing of this yet.
    assert coordinator.state.model is None
    assert coordinator.state.hardware_version is None
    assert coordinator.state.firmware_version is None
    assert coordinator.state.serial is None
    assert coordinator.model_name == ("WHOOP 4.0" if generation is G4 else None)
    assert device_details(hass, entry) == details

    # Nor does a session that opens and reads less than the one before.
    del strap.values[UUID_HARDWARE_REVISION]
    strap.refuse_connections = False
    await wait_for(lambda: entry.runtime_data.state.connected)
    assert coordinator.state.hardware_version is None
    assert device_details(hass, entry) == details


async def test_a_generation_5_strap_has_no_model_before_its_first_session(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    strap.refuse_connections = True
    entry = standalone_entry()
    coordinator = await start(entry, wait=False)
    await wait_for(lambda: network.attempts >= 2)

    assert coordinator.model_name is None
    assert device_details(hass, entry) == (None, None, None, None)

    strap.refuse_connections = False
    await wait_for(lambda: coordinator.state.connected)
    assert coordinator.model_name == "WHOOP 5.0"
    assert device_details(hass, entry) == (
        "WHOOP 5.0",
        "WG50_r45",
        "50.38.1.0",
        "5C00000001",
    )


async def test_updating_an_entity_on_request_changes_nothing_and_writes_nothing(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    assert await async_setup_component(hass, "homeassistant", {})
    strap = network.add(SimStrap(STRAP_ADDRESS))
    coordinator = await start(standalone_entry())
    strap.send_live_heart_rate(71)
    commands = list(strap.commands)

    await hass.services.async_call(
        "homeassistant",
        "update_entity",
        {
            "entity_id": [
                entity_id(hass, "sensor", "heart_rate"),
                entity_id(hass, "sensor", "battery"),
                entity_id(hass, "binary_sensor", "worn"),
            ]
        },
        blocking=True,
    )
    await settle(hass)
    # Nothing is fetched on request: the state is what the session made it.
    assert coordinator.last_update_success
    assert coordinator.data is coordinator.state
    assert state_of(hass, "sensor", "heart_rate") == "71"
    assert state_of(hass, "sensor", "battery") == "87.1"
    assert state_of(hass, "binary_sensor", "worn") == "on"
    assert strap.commands == commands
    assert strap.connections == 1


# --- The buzz --------------------------------------------------------------


async def test_the_buzz_button_sends_command_19_with_two_pulses(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    await start(standalone_entry())

    await hass.services.async_call(
        "button",
        "press",
        {"entity_id": entity_id(hass, "button", "buzz")},
        blocking=True,
    )
    assert numbers(strap) == [*OPENING, LIVE_HEART_RATE, BUZZ_GEN5]
    payload = strap.commands[-1][1]
    # One haptic effect and a pause, repeated once more. The frame pads the
    # payload with a zero byte.
    assert payload[:12] == bytes([1, 47, 152, 0, 0, 0, 0, 0, 0, 0, 0, 1])
    assert payload[12:] == b"\x00"


async def test_the_buzz_button_of_a_generation_4_strap_sends_command_79(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS, generation=G4))
    await start(standalone_entry(generation=4, live_heart_rate=False))

    await hass.services.async_call(
        "button",
        "press",
        {"entity_id": entity_id(hass, "button", "buzz")},
        blocking=True,
    )
    assert strap.commands == [
        (BATTERY_LEVEL, b"\x00"),
        (BUZZ_GEN4, bytes([1, 1, 0, 0, 0])),
    ]


@pytest.mark.usefixtures("short_command_timeout")
@pytest.mark.parametrize("fault", ["failing", "silent"])
async def test_the_buzz_button_raises_when_the_strap_does_not_buzz(
    hass: HomeAssistant, network: SimNetwork, start: Start, fault: str
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    coordinator = await start(standalone_entry())
    getattr(strap, fault).add(BUZZ_GEN5)

    with pytest.raises(HomeAssistantError) as raised:
        await hass.services.async_call(
            "button",
            "press",
            {"entity_id": entity_id(hass, "button", "buzz")},
            blocking=True,
        )
    assert raised.value.translation_domain == DOMAIN
    assert raised.value.translation_key == "buzz_failed"
    assert numbers(strap)[-1] == BUZZ_GEN5
    # The session goes on.
    assert coordinator.state.connected
    assert strap.connections == 1


async def test_the_buzz_button_raises_when_the_strap_is_not_connected(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    coordinator = await start(standalone_entry())
    button = hass.data[DATA_INSTANCES]["button"].get_entity(
        entity_id(hass, "button", "buzz")
    )
    assert button is not None
    assert button.available

    strap.refuse_connections = True
    strap.drop()
    await wait_for(lambda: not coordinator.state.connected)
    assert not button.available
    with pytest.raises(HomeAssistantError) as raised:
        await button.async_press()
    assert raised.value.translation_domain == DOMAIN
    assert raised.value.translation_key == "not_connected"
    assert BUZZ_GEN5 not in numbers(strap)


# --- Which entities a standalone strap has ---------------------------------


async def test_entities_when_the_stored_records_stay_on_the_strap(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    network.add(SimStrap(STRAP_ADDRESS))
    entry = standalone_entry(stored_records=StoredRecords.KEEP)
    coordinator = await start(entry)

    assert not coordinator.reads_stored_records
    found = entities(hass, entry)
    assert found == ENTITIES_KEEP
    assert not set(found) & set(ENTITIES_STORED_RECORDS)
    # A strap in standalone mode reports tenths of a percent.
    battery = hass.states.get(entity_id(hass, "sensor", "battery"))
    assert battery is not None
    assert battery.state == "87.1"


async def test_entities_when_the_stored_records_are_read(
    hass: HomeAssistant, network: SimNetwork, start: Start, audit: Audit
) -> None:
    audit.stored_records = True
    network.add(SimStrap(STRAP_ADDRESS))
    entry = standalone_entry(stored_records=StoredRecords.READ_AND_CLEAR)
    coordinator = await start(entry)

    assert coordinator.reads_stored_records
    assert entities(hass, entry) == ENTITIES_KEEP | ENTITIES_STORED_RECORDS
    # Movement is registered, but not enabled.
    registry = er.async_get(hass)
    item = registry.async_get(entity_id(hass, "sensor", "movement"))
    assert item is not None
    assert item.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert hass.states.get(item.entity_id) is None
    for key in (
        "skin_temperature",
        "steps",
        "activity",
        "rest_state",
        "blood_oxygen",
        "last_sync",
    ):
        assert hass.states.get(entity_id(hass, "sensor", key)) is not None


async def test_changing_what_the_records_are_used_for_changes_the_sensors(
    hass: HomeAssistant, network: SimNetwork, start: Start, audit: Audit
) -> None:
    audit.stored_records = True
    network.add(SimStrap(STRAP_ADDRESS))
    entry = standalone_entry(stored_records=StoredRecords.READ_AND_CLEAR)
    await start(entry)
    assert entities(hass, entry) == ENTITIES_KEEP | ENTITIES_STORED_RECORDS

    hass.config_entries.async_update_entry(
        entry, options={**entry.options, CONF_STORED_RECORDS: "keep"}
    )
    assert await hass.config_entries.async_reload(entry.entry_id)
    await wait_for(lambda: entry.runtime_data.state.connected)
    # The sensors of the stored records are gone, not left without a value.
    assert entities(hass, entry) == ENTITIES_KEEP
    registry = er.async_get(hass)
    for key in ENTITIES_STORED_RECORDS:
        unique_id = f"{STRAP_ADDRESS}_{key}"
        assert registry.async_get_entity_id("sensor", DOMAIN, unique_id) is None

    hass.config_entries.async_update_entry(
        entry, options={**entry.options, CONF_STORED_RECORDS: "read_and_clear"}
    )
    assert await hass.config_entries.async_reload(entry.entry_id)
    await wait_for(lambda: entry.runtime_data.state.connected)
    assert entities(hass, entry) == ENTITIES_KEEP | ENTITIES_STORED_RECORDS


async def test_changing_to_broadcast_removes_what_only_a_standalone_strap_has(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    entry = standalone_entry()
    await start(entry)
    assert entities(hass, entry) == ENTITIES_KEEP

    hass.config_entries.async_update_entry(
        entry, options={CONF_MODE: Mode.BROADCAST.value}
    )
    assert await hass.config_entries.async_reload(entry.entry_id)
    await wait_for(lambda: entry.runtime_data.state.connected)
    assert entities(hass, entry) == {
        "connected": True,
        "heart_rate": True,
        "hrv": True,
        "rr_interval": False,
        "battery": True,
        "rssi": False,
    }
    # The stream was switched off when the standalone session ended. Since
    # then nothing has been written to the strap.
    assert numbers(strap) == [*OPENING, LIVE_HEART_RATE, LIVE_HEART_RATE]
    assert strap.commands[-1] == (LIVE_HEART_RATE, b"\x00")
    strap.send_heart_rate_measurement(66)
    assert state_of(hass, "sensor", "heart_rate") == "66"
    assert numbers(strap) == [*OPENING, LIVE_HEART_RATE, LIVE_HEART_RATE]


@pytest.mark.parametrize(
    "stored_records", [StoredRecords.KEEP, StoredRecords.READ_AND_CLEAR]
)
async def test_entities_of_a_generation_4_strap(
    hass: HomeAssistant,
    network: SimNetwork,
    start: Start,
    stored_records: StoredRecords,
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS, generation=G4))
    entry = standalone_entry(generation=4, stored_records=stored_records)
    coordinator = await start(entry)

    assert not coordinator.reads_stored_records
    assert entities(hass, entry) == ENTITIES_KEEP
    assert numbers(strap) == [BATTERY_LEVEL, LIVE_HEART_RATE]
