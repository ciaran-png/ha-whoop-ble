"""Reading a strap's stored records, and what must never be sent for it.

A strap discards a batch of stored records once the batch is acknowledged.
The tests here therefore watch three things besides the values: that nothing
asks for or acknowledges stored records unless the strap is a generation 5
strap set up to have them read; that a batch is acknowledged only after it
arrived whole and was taken in, only with the token of its own end marker,
only once, and only when its start was seen in the running transfer; and that
no strap ever receives a command that is blocked or outside the list of its
generation. The last two are checked again for every strap when a test ends.
"""

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator
from dataclasses import dataclass, field
import datetime as dt
import logging
import struct
import time
from typing import Any
from unittest.mock import patch

import pytest

from custom_components.whoop_ble.const import (
    BLOOD_OXYGEN_MAX_AGE,
    CONF_GENERATION,
    CONF_KIND,
    CONF_LIVE_HEART_RATE,
    CONF_MODE,
    CONF_SERIAL_TAIL,
    CONF_STORED_RECORDS,
    DOMAIN,
    DOUBLE_TAP_MAX_AGE,
    HEART_RATE_MAX_AGE,
    HISTORY_IDLE_TIMEOUT,
    HISTORY_INTERVAL,
    HISTORY_MAX_DURATION,
    STORED_EVENT_MAX_AGE,
    Mode,
    StoredRecords,
)
from custom_components.whoop_ble.coordinator import (
    CLOCK_SETTLING_TIME,
    HISTORY_BATCH_ATTEMPTS,
    HISTORY_CONNECTION_INTERVAL,
    HISTORY_CONNECTION_TIMEOUT,
    MAX_BATCH_EVENTS,
    MAX_CLOCK_AHEAD,
    WhoopCoordinator,
)
from custom_components.whoop_ble.link import StrapLink
from custom_components.whoop_ble.protocol import (
    BLOCKED_COMMANDS,
    GEN4_ALLOWED_COMMANDS,
    GEN5_ALLOWED_COMMANDS,
    Command,
    CommandNotAllowedError,
    DataRange,
    Generation,
    MetadataKind,
    PacketType,
    history_acknowledge_payload,
    parse_frame,
    wrap_content,
)
from custom_components.whoop_ble.protocol.const import (
    UUID_GEN4_DATA,
    UUID_GEN5_DATA,
    UUID_GEN5_EVENTS,
)
from custom_components.whoop_ble.sleep import SleepTracker
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    EVENT_HOMEASSISTANT_FINAL_WRITE,
    EVENT_STATE_CHANGED,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import Event, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from homeassistant.util.file import WriteError

from . import STRAP_ADDRESS, STRAP_TITLE
from .common import (
    STRAP_SERVICE_INFO,
    inject_service_info,
    settle,
    setup_entry,
    strap_entry,
    wait_for,
)
from .helpers import MockConfigEntry, async_capture_events, async_fire_time_changed
from .nights import SHORT_NIGHT, contents, deep, light, lying_still, night, up_and_about
from .sim import (
    Batch,
    EventId,
    FakeClient,
    SimNetwork,
    SimStrap,
    event_content,
    live_heart_rate_content,
    load_fixture,
    marker_content,
    record_content,
    token,
)

G5 = Generation.GEN5
G4 = Generation.GEN4

# Commands by their number on the wire.
LIVE_HEART_RATE = 3
SET_CLOCK = 10
ABORT_HISTORY = 20
SEND_HISTORY = 22
ACKNOWLEDGE_HISTORY = 23
BATTERY_LEVEL = 26
DATA_RANGE = 34
SEND_EVENTS = 48
BODY_STATUS = 84
HELLO = 145
POWERPACK_INFO = 151

# The commands that open a generation 5 session, without the live heart rate.
# The simulated strap has firmware 50.38: it rejects the opening command of
# revision 3 and is sent the one of revision 1.
OPENING = [HELLO, HELLO, SET_CLOCK, BODY_STATUS, POWERPACK_INFO, SEND_EVENTS]
OPENED = len(OPENING)
# The commands of a transfer of stored records.
TRANSFER = (ABORT_HISTORY, SEND_HISTORY, ACKNOWLEDGE_HISTORY, DATA_RANGE)

ASK_RANGE = (DATA_RANGE, b"\x00")
ASK_RECORDS = (SEND_HISTORY, b"\x00")
ABORT = (ABORT_HISTORY, b"\x00")
# A batch that comes up short is asked for again, so often, before the
# transfer is given up until the next one: each time the strap is told to
# stop, and all but the last time asked for its records again.
ATTEMPTS = HISTORY_BATCH_ATTEMPTS
GIVEN_UP = [ABORT, ASK_RECORDS] * (ATTEMPTS - 1) + [ABORT]

START_MARKER = marker_content(MetadataKind.BATCH_START)
COMPLETE_MARKER = marker_content(MetadataKind.COMPLETE)

# Tokens mean nothing to the integration: they go back as they came.
TOKEN_A = bytes.fromhex("0102030405060708")
TOKEN_B = bytes.fromhex("f1e2d3c4b5a69788")
TOKEN_C = token(316)
TOKEN_STRAY = bytes.fromhex("dead0000beef0000")

# Bytes a notification carries with the default connection parameters.
NOTIFICATION_SIZE = 20

# The binary sensors that follow events of the strap, by their key.
EVENT_SENSORS = ("worn", "charging", "powerpack_attached")

type Start = Callable[..., Awaitable[WhoopCoordinator]]


class Lost(bytes):
    """The content of a frame that is damaged on its way: its checksum fails."""


class Cut(bytes):
    """The content of a frame of which one notification does not arrive."""


def acknowledgement(batch_token: bytes) -> tuple[int, bytes]:
    """Return the command that acknowledges the batch that ended with a token."""
    return (ACKNOWLEDGE_HISTORY, b"\x01" + batch_token)


def end_marker(batch_token: bytes, count: int = 1) -> bytes:
    """Return the marker that ends a batch of ``count`` frames."""
    return marker_content(MetadataKind.BATCH_END, token=batch_token, count=count)


def console_content(length: int = 62) -> bytes:
    """Return the content of a console frame, its text blanked as in the fixtures."""
    return bytes([PacketType.CONSOLE_LOG, 0]) + b" " * length


def pack_event_content() -> bytes:
    """Return the content of a PowerPack event frame, its body blanked."""
    return bytes([PacketType.PACK_EVENT, 0]) + b" " * 14


@dataclass
class _Sent:
    """What a strap has sent of the batch it is sending."""

    frames: int = 0
    live_samples: int = 0
    # False once a frame of the batch did not arrive.
    arrived: bool = True
    # The frames that did arrive.
    contents: list[bytes] = field(default_factory=list)


class HistoryStrap(SimStrap):
    """A strap that keeps a journal of its transfers and can be made to falter."""

    def __init__(self, address: str, **kwargs: Any) -> None:
        super().__init__(address, **kwargs)
        # What happened, in order: "session", "transfer", "start", "end",
        # "pieced", "broken", "complete", "abort" and "acknowledged", with the
        # token if any. "end" is the end marker of a batch that arrived whole,
        # "pieced" that of a batch of which every frame has arrived in one
        # sending or another, and "broken" the end marker of any other.
        self.journal: list[tuple[str, bytes]] = []
        # Called with the token when an acknowledgement is written, before
        # the strap acts on it.
        self.on_acknowledge: Callable[[bytes], None] | None = None
        # Called once, when the request for the stored records is written and
        # the strap does not have it yet.
        self.before_request: Callable[[], None] | None = None
        # Answer the request for stored records, but send nothing until
        # ``release`` is called.
        self.hold = False
        # The number of the batch of a transfer, from 0, of which the start
        # and the frames are sent, but not the end.
        self.stall: int | None = None
        # Do not send the marker that completes a transfer.
        self.hold_complete = False
        # Break the connection right after the end marker of the next batch.
        self.drop_after_end = False
        # Deliver responses one turn of the event loop late, so that what the
        # strap sends on the data characteristic meanwhile arrives first.
        self.late_replies = False
        # Contents to send for a transfer in place of the batches.
        self.script: list[bytes] | None = None
        self._batches_sent = 0
        self._sent: _Sent | None = None
        # The frames of each batch that arrived, over all its sendings.
        self._pieces: dict[bytes, set[bytes]] = {}

    def connect(self, on_disconnect: Callable[[Any], None] | None) -> FakeClient:
        client = super().connect(on_disconnect)
        self.journal.append(("session", b""))
        self._sent = None
        return client

    def _note(self, content: bytes, arrives: bool) -> None:
        """Enter what goes out on the data characteristic into the journal."""
        sent = self._sent
        if content[0] != PacketType.METADATA:
            if sent is None:
                return
            if not arrives:
                sent.arrived = False
            elif content[0] == PacketType.REALTIME_DATA:
                sent.live_samples += 1
            else:
                sent.frames += 1
                sent.contents.append(bytes(content))
            return
        kind = content[2]
        if not arrives:
            # Whoever listens never saw it. Without its start, no batch can
            # be told to have arrived whole.
            if kind == MetadataKind.BATCH_START:
                self._sent = None
            return
        if kind == MetadataKind.BATCH_START:
            self._sent = _Sent()
            self.journal.append(("start", b""))
        elif kind == MetadataKind.BATCH_END:
            if len(content) < 21:
                # Too short to be read as a marker.
                return
            (count,) = struct.unpack_from("<I", content, 9)
            batch_token = bytes(content[13:21])
            # A strap does not count the live samples that fall into a batch.
            whole = sent is not None and sent.arrived and count == sent.frames
            if whole:
                self.journal.append(("end", batch_token))
            elif sent is None:
                self.journal.append(("broken", batch_token))
            else:
                # Every frame of it may have arrived in one sending or another.
                seen = self._pieces.setdefault(batch_token, set())
                seen.update(sent.contents)
                pieced = len(seen) == count
                self.journal.append(("pieced" if pieced else "broken", batch_token))
            self._sent = None
        else:
            if kind == MetadataKind.COMPLETE:
                self.journal.append(("complete", b""))
            self._sent = None

    def send(self, channel_uuid: str, content: bytes) -> None:
        if channel_uuid == self._uuids[4]:
            self._note(content, not isinstance(content, Lost | Cut))
        if self.late_replies and channel_uuid == self._uuids[2]:
            asyncio.get_running_loop().call_soon(super().send, channel_uuid, content)
            return
        if isinstance(content, Lost):
            frame = bytearray(wrap_content(self.generation, content))
            frame[-1] ^= 0xFF
            self.notify(channel_uuid, bytes(frame))
        elif isinstance(content, Cut):
            frame = wrap_content(self.generation, content)
            for start in range(0, len(frame), NOTIFICATION_SIZE):
                if start != NOTIFICATION_SIZE:
                    self.notify(channel_uuid, frame[start : start + NOTIFICATION_SIZE])
        else:
            super().send(channel_uuid, content)

    async def written(self, client: FakeClient, uuid: str, data: bytes) -> None:
        packet = parse_frame(self.generation, data)
        if packet is not None and packet.packet_type == PacketType.COMMAND:
            command = packet.content[2]
            if command == SEND_HISTORY:
                if self.before_request is not None:
                    before, self.before_request = self.before_request, None
                    before()
                self.journal.append(("transfer", b""))
                self._batches_sent = 0
                self._sent = None
            elif command == ABORT_HISTORY:
                self.journal.append(("abort", b""))
            elif command == ACKNOWLEDGE_HISTORY:
                acknowledged = bytes(packet.content[4:12])
                self.journal.append(("acknowledged", acknowledged))
                if self.on_acknowledge is not None:
                    self.on_acknowledge(acknowledged)
        await super().written(client, uuid, data)

    def _after(self, command: int, payload: bytes) -> None:
        if self.script is None or command not in (SEND_HISTORY, ACKNOWLEDGE_HISTORY):
            super()._after(command, payload)
        elif command == SEND_HISTORY:
            for content in self.script:
                self.send(self._uuids[4], content)
        else:
            self.acknowledged.append(payload[1:9])

    def _send_next_batch(self) -> None:
        if self.hold:
            return
        if self._sending and self.stall == self._batches_sent:
            data = self._uuids[4]
            self.send(data, START_MARKER)
            for content in self._sending[0].contents:
                self.send(data, content)
            return
        if not self._sending and self.hold_complete:
            return
        sends_batch = bool(self._sending)
        self._batches_sent += sends_batch
        super()._send_next_batch()
        if sends_batch and self.drop_after_end:
            self.drop_after_end = False
            self.drop()

    def release(self) -> None:
        """Start sending what ``hold`` held back."""
        self.hold = False
        self._send_next_batch()


def assert_acknowledgements_sound(strap: HistoryStrap) -> None:
    """Check that each acknowledgement names a batch that arrived whole.

    A batch counts when its start marker, all of its frames and its end
    marker were sent, and arrived, in the running transfer of the running
    session, or when that sending brought the last of its frames that no
    earlier sending had. Batches are acknowledged in the order in which they
    ended, each at most once, and none after the strap was told to stop.
    """
    started = False
    ended: list[bytes] = []
    for what, value in strap.journal:
        if what in ("session", "transfer", "abort"):
            started = False
            ended.clear()
        elif what == "start":
            started = True
        elif what in ("end", "pieced"):
            if started:
                ended.append(value)
            started = False
        elif what in ("broken", "complete"):
            started = False
        elif what == "acknowledged":
            assert ended, "a batch was acknowledged that had not arrived whole"
            assert value == ended.pop(0), "a batch was acknowledged out of turn"


class Audit:
    """What the straps of one test may have been sent."""

    def __init__(self) -> None:
        # Whether the test sets a strap up to have its stored records read.
        self.stored_records = True
        # Whether the journal of each strap is checked when the test ends. A
        # test that shows a fault in what is acknowledged checks it itself.
        self.journal = True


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
        for command, payload in device.commands:
            assert command not in BLOCKED_COMMANDS
            assert command in allowed
            if not expected.stored_records:
                assert command not in (SEND_HISTORY, ACKNOWLEDGE_HISTORY)
            if command == ACKNOWLEDGE_HISTORY:
                assert len(payload) == 9
                assert payload[0] == 1
        if isinstance(device, HistoryStrap) and expected.journal:
            assert_acknowledgements_sound(device)


@pytest.fixture
async def start(hass: HomeAssistant, network: SimNetwork) -> AsyncGenerator[Start]:
    """Set up an entry and wait for its session; unload it when the test ends."""
    entries: list[MockConfigEntry] = []

    async def _start(entry: MockConfigEntry, *, wait: bool = True) -> WhoopCoordinator:
        inject_service_info(hass, STRAP_SERVICE_INFO)
        entries.append(entry)
        if hass.config_entries.async_get_entry(entry.entry_id) is None:
            await setup_entry(hass, entry)
        else:
            assert await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()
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
        # By how much the time of day is off.
        self.wrong = 0.0

    def monotonic(self) -> float:
        return time.monotonic() + self.ahead

    def time(self) -> float:
        return time.time() + self.ahead + self.wrong

    def advance(self, seconds: float) -> None:
        """Let ``seconds`` pass at once."""
        self.ahead += seconds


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
def settled_clock() -> Generator[None]:
    """Have Home Assistant up for long enough to trust its own clock."""
    with patch("custom_components.whoop_ble.coordinator.CLOCK_SETTLING_TIME", -1.0):
        yield


@pytest.fixture
def short_command_timeout() -> Generator[None]:
    """Make a command the strap does not answer fail after a moment."""
    with patch("custom_components.whoop_ble.link.COMMAND_TIMEOUT", 0.05):
        yield


@pytest.fixture
def frequent_transfers() -> Generator[None]:
    """Read the stored records a few times a second."""
    with (
        patch("custom_components.whoop_ble.coordinator.HISTORY_INTERVAL", 0.01),
        patch(
            "custom_components.whoop_ble.coordinator.HEART_RATE_CHECK_INTERVAL", 0.25
        ),
    ):
        yield


@pytest.fixture
def frequent_battery_reads() -> Generator[None]:
    """Read the battery as often as the session allows."""
    with patch(
        "custom_components.whoop_ble.coordinator.BATTERY_REFRESH_INTERVAL", 0.01
    ):
        yield


@pytest.fixture
def one_sending(network: SimNetwork) -> Generator[None]:
    """Do not ask again for a batch that came up short while a test looks."""
    with patch("custom_components.whoop_ble.coordinator.HISTORY_REPEAT_QUIET", 60.0):
        yield


@pytest.fixture
def impatient_transfers() -> Generator[None]:
    """Abandon a transfer as soon as it is found silent."""
    with patch("custom_components.whoop_ble.coordinator.HISTORY_IDLE_TIMEOUT", 0.05):
        yield


def reading_entry(
    *, live_heart_rate: bool = False, generation: int | None = 5
) -> MockConfigEntry:
    """Return an entry for a standalone strap whose stored records are read."""
    return strap_entry(
        mode=Mode.STANDALONE,
        stored_records=StoredRecords.READ_AND_CLEAR,
        live_heart_rate=live_heart_rate,
        generation=generation,
    )


def numbers(strap: SimStrap) -> list[int]:
    """Return the commands a strap received, without their payloads."""
    return [command for command, _payload in strap.commands]


def transfer_commands(strap: SimStrap) -> list[tuple[int, bytes]]:
    """Return the commands a strap received that belong to a transfer."""
    return [item for item in strap.commands if item[0] in TRANSFER]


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


def event_states(hass: HomeAssistant) -> dict[str, str]:
    """Return the states of the binary sensors that follow events of the strap."""
    return {key: state_of(hass, "binary_sensor", key) for key in EVENT_SENSORS}


def taken(
    changes: list[Event], hass: HomeAssistant, key: str, platform: str = "sensor"
) -> list[str]:
    """Return the states an entity of the strap took, of the changes captured."""
    wanted = entity_id(hass, platform, key)
    return [
        event.data["new_state"].state
        for event in changes
        if event.data["entity_id"] == wanted and event.data["new_state"] is not None
    ]


def moment(timestamp: int) -> dt.datetime:
    """Return the time a strap means by a timestamp."""
    return dt_util.utc_from_timestamp(timestamp)


def last_said(coordinator: WhoopCoordinator, name: str) -> Any:
    """Return what the newest record said, shown or kept aside.

    While a strap is away, and until it has caught up when it is back, what
    its newest record said is kept aside and not shown.
    """
    value = getattr(coordinator.state, name)
    return coordinator._held.get(name) if value is None else value


def send_batch(strap: SimStrap, batch: Batch) -> None:
    """Make a strap send a whole batch that nothing asked for."""
    data = UUID_GEN5_DATA if strap.generation is G5 else UUID_GEN4_DATA
    strap.send(data, START_MARKER)
    for content in batch.contents:
        strap.send(data, content)
    strap.send(data, end_marker(batch.token, len(batch.contents)))


def three_batches(now: int) -> list[Batch]:
    """Return three batches of one record each, the oldest first."""
    return [
        Batch(
            TOKEN_A, [record_content(now - 30, steps=100, skin_raw=3310, activity=1)]
        ),
        Batch(
            TOKEN_B, [record_content(now - 20, steps=200, skin_raw=3320, activity=2)]
        ),
        Batch(
            TOKEN_C, [record_content(now - 10, steps=300, skin_raw=3330, activity=0)]
        ),
    ]


# --- A transfer ------------------------------------------------------------


async def test_one_batch_is_taken_in_then_acknowledged_with_its_token_then_shown(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = [
        Batch(TOKEN_A, [record_content(now - 5, steps=321, skin_raw=3310, activity=1)])
    ]
    seen: list[tuple[Any, ...]] = []

    def _note(batch_token: bytes) -> None:
        coordinator = entry.runtime_data
        newest = coordinator._newest_record
        seen.append(
            (
                batch_token,
                newest and newest.steps,
                dict(coordinator.state.counters),
                coordinator.state.steps,
                state_of(hass, "sensor", "steps"),
                state_of(hass, "sensor", "skin_temperature"),
            )
        )

    strap.on_acknowledge = _note
    entry = reading_entry()
    coordinator = await start(entry)
    await wait_for(lambda: coordinator.state.last_sync is not None)

    assert numbers(strap)[:OPENED] == OPENING
    assert strap.commands[OPENED:] == [
        ASK_RANGE,
        ASK_RECORDS,
        acknowledgement(TOKEN_A),
    ]
    assert strap.acknowledged == [TOKEN_A]
    assert strap.batches == []
    # When the acknowledgement was written the batch had been taken in: its
    # record was counted and remembered. The sensors did not show it yet.
    assert seen == [
        (
            TOKEN_A,
            321,
            {"sessions": 1, "history_records": 1},
            None,
            "unknown",
            "unknown",
        )
    ]
    # They do now that the transfer has ended.
    assert state_of(hass, "sensor", "steps") == "321"
    assert state_of(hass, "sensor", "skin_temperature") == "33.1"
    assert state_of(hass, "sensor", "activity") == "walk"
    assert coordinator.state.last_record == moment(now - 5)
    assert coordinator.data_range == DataRange(
        read_page=313,
        write_page=314,
        trim_page=313,
        capacity_pages=131072,
        estimated_records=1,
        last_written=0,
    )
    assert coordinator.state.counters == {
        "sessions": 1,
        "history_records": 1,
        "history_batches": 1,
    }


@pytest.mark.parametrize("late_replies", [False, True])
async def test_batches_are_acknowledged_in_order_each_with_its_own_token(
    hass: HomeAssistant, network: SimNetwork, start: Start, late_replies: bool
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    # With late responses the whole next batch is there before the strap has
    # answered the acknowledgement of the one before.
    strap.late_replies = late_replies
    strap.batches = three_batches(now)
    seen: list[tuple[Any, ...]] = []

    def _note(batch_token: bytes) -> None:
        coordinator = entry.runtime_data
        newest = coordinator._newest_record
        seen.append(
            (
                batch_token,
                newest and newest.steps,
                coordinator.state.counters.get("history_batches", 0),
                state_of(hass, "sensor", "steps"),
            )
        )

    strap.on_acknowledge = _note
    entry = reading_entry()
    coordinator = await start(entry)
    await wait_for(lambda: coordinator.state.last_sync is not None)

    # Each batch was taken in before it was acknowledged, and counted after.
    assert seen == [
        (TOKEN_A, 100, 0, "unknown"),
        (TOKEN_B, 200, 1, "unknown"),
        (TOKEN_C, 300, 2, "unknown"),
    ]
    assert transfer_commands(strap) == [
        ASK_RANGE,
        ASK_RECORDS,
        acknowledgement(TOKEN_A),
        acknowledgement(TOKEN_B),
        acknowledgement(TOKEN_C),
    ]
    assert strap.acknowledged == [TOKEN_A, TOKEN_B, TOKEN_C]
    assert strap.batches == []
    assert state_of(hass, "sensor", "steps") == "300"
    assert coordinator.state.counters["history_batches"] == 3
    assert coordinator.state.counters["history_records"] == 3
    assert strap.connections == 1


async def test_a_strap_with_nothing_stored_is_not_acknowledged_anything(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    coordinator = await start(reading_entry())
    await wait_for(lambda: coordinator.state.last_sync is not None)

    assert transfer_commands(strap) == [ASK_RANGE, ASK_RECORDS]
    assert strap.acknowledged == []
    assert coordinator.state.counters == {"sessions": 1}
    assert coordinator.data_range is not None
    assert coordinator.data_range.pending_pages == 0
    for key in ("skin_temperature", "steps", "activity"):
        assert state_of(hass, "sensor", key) == "unknown"


async def test_a_batch_without_frames_is_acknowledged(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = [
        Batch(TOKEN_A, []),
        Batch(TOKEN_B, [record_content(now - 5, steps=5)]),
    ]
    coordinator = await start(reading_entry())
    await wait_for(lambda: coordinator.state.last_sync is not None)

    assert strap.acknowledged == [TOKEN_A, TOKEN_B]
    assert state_of(hass, "sensor", "steps") == "5"
    assert coordinator.state.counters == {
        "sessions": 1,
        "history_records": 1,
        "history_batches": 2,
    }


async def test_the_transfer_follows_the_opening_and_the_live_heart_rate(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = [Batch(TOKEN_A, [record_content(int(time.time()) - 5)])]
    coordinator = await start(reading_entry(live_heart_rate=True))
    await wait_for(lambda: coordinator.state.last_sync is not None)

    assert numbers(strap) == [
        *OPENING,
        LIVE_HEART_RATE,
        DATA_RANGE,
        SEND_HISTORY,
        ACKNOWLEDGE_HISTORY,
    ]


async def test_a_strap_with_firmware_50_44_is_read_the_same_way(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS, firmware="50.44.1.0"))
    strap.batches = [Batch(TOKEN_A, [record_content(now - 5, steps=44)])]
    coordinator = await start(reading_entry())
    await wait_for(lambda: coordinator.state.last_sync is not None)

    # This firmware answers the first opening command.
    assert strap.commands[0] == (HELLO, b"\x03")
    assert numbers(strap) == [
        *OPENING[1:],
        DATA_RANGE,
        SEND_HISTORY,
        ACKNOWLEDGE_HISTORY,
    ]
    assert strap.acknowledged == [TOKEN_A]
    assert state_of(hass, "sensor", "steps") == "44"
    assert coordinator.state.firmware_version == "50.44.1.0"


async def test_a_rejected_data_range_does_not_stop_the_transfer(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.failing.add(DATA_RANGE)
    strap.batches = [Batch(TOKEN_A, [record_content(int(time.time()) - 5, steps=7)])]
    coordinator = await start(reading_entry())
    await wait_for(lambda: coordinator.state.last_sync is not None)

    assert transfer_commands(strap) == [
        ASK_RANGE,
        ASK_RECORDS,
        acknowledgement(TOKEN_A),
    ]
    assert coordinator.data_range is None
    assert coordinator.diagnostics()["data_range"] is None
    assert state_of(hass, "sensor", "steps") == "7"


async def test_the_transfer_repeats_every_two_minutes(
    hass: HomeAssistant, network: SimNetwork, start: Start, clock: Clock
) -> None:
    assert HISTORY_INTERVAL == 120.0
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    coordinator = await start(reading_entry())
    await wait_for(lambda: coordinator.state.last_sync is not None)
    assert transfer_commands(strap) == [ASK_RANGE, ASK_RECORDS]
    first_sync = coordinator.state.last_sync

    # A record the strap stores between two reads.
    strap.batches = [Batch(TOKEN_B, [record_content(int(time.time()), steps=41)])]
    clock.advance(HISTORY_INTERVAL - 10)
    await asyncio.sleep(0.2)
    assert transfer_commands(strap) == [ASK_RANGE, ASK_RECORDS]
    assert strap.batches != []

    clock.advance(11)
    await wait_for(lambda: coordinator.state.last_sync != first_sync)
    assert transfer_commands(strap) == [
        ASK_RANGE,
        ASK_RECORDS,
        ASK_RANGE,
        ASK_RECORDS,
        acknowledgement(TOKEN_B),
    ]
    assert state_of(hass, "sensor", "steps") == "41"
    assert coordinator.state.last_sync > first_sync
    # And not again before two more minutes have passed.
    clock.advance(HISTORY_INTERVAL - 10)
    await asyncio.sleep(0.2)
    assert numbers(strap).count(SEND_HISTORY) == 2
    # The same session all along.
    assert strap.connections == 1
    assert coordinator.state.counters["sessions"] == 1


async def test_last_sync_is_set_by_the_complete_marker_only(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.hold_complete = True
    strap.batches = [Batch(TOKEN_A, [record_content(int(time.time()) - 5, steps=9)])]
    coordinator = await start(reading_entry())
    await wait_for(lambda: strap.acknowledged == [TOKEN_A])
    await settle(hass)

    # The batch is acknowledged, but the strap has not said that this was
    # all: the transfer goes on, and what it brought is not shown yet.
    assert coordinator.state.counters["history_batches"] == 1
    assert coordinator.state.steps is None
    assert state_of(hass, "sensor", "steps") == "unknown"
    assert coordinator.state.last_sync is None
    assert state_of(hass, "sensor", "last_sync") == "unknown"

    earliest = dt_util.utcnow()
    strap.send(UUID_GEN5_DATA, COMPLETE_MARKER)
    await wait_for(lambda: coordinator.state.last_sync is not None)
    latest = dt_util.utcnow()
    assert earliest <= coordinator.state.last_sync <= latest
    shown = dt.datetime.fromisoformat(state_of(hass, "sensor", "last_sync"))
    assert shown == coordinator.state.last_sync.replace(microsecond=0)
    assert state_of(hass, "sensor", "steps") == "9"


async def test_counters_tell_batches_and_records(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = [
        Batch(
            TOKEN_A,
            [
                record_content(now - 50),
                record_content(now - 49),
                event_content(EventId.CHARGING_ON, now - 49),
                record_content(now - 48),
            ],
        ),
        Batch(TOKEN_B, [record_content(now - 47), record_content(now - 46)]),
    ]
    coordinator = await start(reading_entry())
    await wait_for(lambda: coordinator.state.last_sync is not None)

    counters = {"sessions": 1, "history_batches": 2, "history_records": 5}
    assert coordinator.state.counters == counters
    diagnostics = coordinator.diagnostics()
    assert diagnostics["state"]["counters"] == counters
    assert diagnostics["stored_records"] == "read_and_clear"
    assert diagnostics["data_range"] == {
        "read_page": 313,
        "write_page": 315,
        "trim_page": 313,
        "capacity_pages": 131072,
        "estimated_records": 2,
        "last_written": 0,
    }
    assert diagnostics["link"] == {
        "dropped_bytes": 0,
        "rejected_frames": 0,
        "unmatched_replies": 0,
    }


# --- The values of the records ---------------------------------------------


async def test_the_values_of_a_record_reach_the_sensors(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = [
        Batch(
            TOKEN_A,
            [
                record_content(
                    now - 5,
                    heart_rate=62,
                    steps=4321,
                    skin_raw=3345,
                    activity=2,
                    rest_state=2,
                    movement=0.25,
                    intervals=(1000, 1050),
                )
            ],
        )
    ]
    entry = reading_entry()
    entry.add_to_hass(hass)
    # Movement and rest state are not enabled by default.
    registry = er.async_get(hass)
    for key in ("movement", "rest_state"):
        registry.async_get_or_create(
            "sensor", DOMAIN, f"{STRAP_ADDRESS}_{key}", config_entry=entry
        )
    coordinator = await start(entry)
    await wait_for(lambda: coordinator.state.last_sync is not None)

    assert state_of(hass, "sensor", "skin_temperature") == "33.45"
    assert state_of(hass, "sensor", "steps") == "4321"
    assert state_of(hass, "sensor", "activity") == "run"
    assert state_of(hass, "sensor", "movement") == "0.25"
    assert state_of(hass, "sensor", "rest_state") == "sleep"
    assert coordinator.state.last_record == moment(now - 5)
    assert strap.acknowledged == [TOKEN_A]


async def test_the_newest_record_of_a_batch_wins_whatever_the_order(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = [
        Batch(
            TOKEN_A,
            [
                record_content(now - 20, steps=200, skin_raw=3300),
                record_content(now - 5, steps=499, skin_raw=3340, activity=1),
                record_content(now - 5, steps=500, skin_raw=3350, activity=2),
                record_content(now - 40, steps=100, skin_raw=3200),
                record_content(now - 10, steps=400, skin_raw=3320),
            ],
        )
    ]
    coordinator = await start(reading_entry())
    await wait_for(lambda: coordinator.state.last_sync is not None)

    # Of two records of the same second the one that came later counts.
    assert state_of(hass, "sensor", "steps") == "500"
    assert state_of(hass, "sensor", "skin_temperature") == "33.5"
    assert state_of(hass, "sensor", "activity") == "run"
    assert coordinator.state.last_record == moment(now - 5)
    assert coordinator.state.counters["history_records"] == 5


async def test_the_sensors_change_once_when_the_transfer_has_ended(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.hold = True
    strap.batches = three_batches(now)
    coordinator = await start(reading_entry())
    changes = async_capture_events(hass, EVENT_STATE_CHANGED)
    keys = ("steps", "skin_temperature", "activity")
    seen: list[tuple[bytes, list[list[str]]]] = []
    strap.on_acknowledge = lambda batch_token: seen.append(
        (batch_token, [taken(changes, hass, key) for key in keys])
    )
    strap.release()
    await wait_for(lambda: coordinator.state.last_sync is not None)
    await settle(hass)

    # No sensor had changed when the last batch was acknowledged.
    assert seen == [
        (TOKEN_A, [[], [], []]),
        (TOKEN_B, [[], [], []]),
        (TOKEN_C, [[], [], []]),
    ]
    # Then each changed once, to what the newest record of all three says.
    assert taken(changes, hass, "steps") == ["300"]
    assert taken(changes, hass, "skin_temperature") == ["33.3"]
    assert taken(changes, hass, "activity") == ["still"]
    assert coordinator.state.last_record == moment(now - 10)


async def test_a_backlog_does_not_run_the_sensors_through_what_lay_in_between(
    hass: HomeAssistant, network: SimNetwork, start: Start, clock: Clock
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = [
        Batch(TOKEN_A, [record_content(now - 7200, steps=1000, activity=1)])
    ]
    coordinator = await start(reading_entry())
    await wait_for(lambda: coordinator.state.last_sync is not None)
    first_sync = coordinator.state.last_sync
    assert state_of(hass, "sensor", "steps") == "1000"
    assert state_of(hass, "sensor", "activity") == "walk"
    changes = async_capture_events(hass, EVENT_STATE_CHANGED)

    # The strap was out of reach for two hours. It comes back with a record
    # for every minute of them, in four batches, the steps going up and the
    # activity changing all the way.
    backlog = [
        Batch(
            token(400 + number),
            [
                record_content(
                    now - 7140 + 60 * minute,
                    steps=1010 + 10 * minute,
                    activity=minute % 3,
                    skin_raw=3200 + minute,
                )
                for minute in range(30 * number, 30 * number + 30)
            ],
        )
        for number in range(4)
    ]
    # And, last, a batch that is older than all of those.
    backlog.append(Batch(token(404), [record_content(now - 7170, steps=1005)]))
    strap.batches = list(backlog)
    clock.advance(HISTORY_INTERVAL + 1)
    await wait_for(lambda: coordinator.state.last_sync != first_sync)
    await settle(hass)

    assert strap.acknowledged == [TOKEN_A, *(batch.token for batch in backlog)]
    assert coordinator.state.counters["history_records"] == 122
    assert coordinator.state.counters["history_batches"] == 6
    # The record of the last minute: 119 minutes after the first of them.
    assert coordinator.state.last_record == moment(now)
    assert taken(changes, hass, "steps") == ["2200"]
    assert taken(changes, hass, "activity") == ["run"]
    assert taken(changes, hass, "skin_temperature") == ["33.19"]


async def test_an_older_batch_does_not_move_the_sensors_back(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = [
        Batch(TOKEN_A, [record_content(now - 30, steps=300, skin_raw=3300)]),
        Batch(TOKEN_B, [record_content(now - 10, steps=500, skin_raw=3350)]),
        Batch(TOKEN_C, [record_content(now - 60, steps=100, skin_raw=3100)]),
    ]
    seen: list[tuple[bytes, int | None]] = []

    def _note(batch_token: bytes) -> None:
        newest = entry.runtime_data._newest_record
        seen.append((batch_token, newest and newest.steps))

    strap.on_acknowledge = _note
    entry = reading_entry()
    coordinator = await start(entry)
    await wait_for(lambda: coordinator.state.last_sync is not None)

    # The oldest batch came last and did not take the place of the newest.
    assert seen == [(TOKEN_A, 300), (TOKEN_B, 500), (TOKEN_C, 500)]
    assert state_of(hass, "sensor", "steps") == "500"
    assert state_of(hass, "sensor", "skin_temperature") == "33.5"
    assert coordinator.state.last_record == moment(now - 10)
    # The older batch was read and acknowledged all the same.
    assert strap.acknowledged == [TOKEN_A, TOKEN_B, TOKEN_C]
    assert coordinator.state.counters["history_records"] == 3

    # In a later session an older batch still changes nothing.
    older = bytes.fromhex("1111111122222222")
    strap.on_acknowledge = None
    strap.batches = [Batch(older, [record_content(now - 90, steps=50, skin_raw=3000)])]
    strap.drop()
    await wait_for(lambda: coordinator.state.counters["history_batches"] == 4)
    await wait_for(lambda: coordinator.state.connected)
    await settle(hass)
    assert strap.acknowledged[-1] == older
    assert state_of(hass, "sensor", "steps") == "500"
    assert state_of(hass, "sensor", "skin_temperature") == "33.5"
    assert coordinator.state.last_record == moment(now - 10)


# --- Blood oxygen and the rest state ---------------------------------------


async def test_a_blood_oxygen_reading_reaches_its_sensor(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    # While it measures, the strap fills the byte with status codes until it
    # has a reading. The records after the half minute have none.
    codes_then_readings = [20, 132, 16, 95, 96, 96]
    strap.batches = [
        Batch(
            TOKEN_A,
            [
                record_content(now - 40 + second, rest_state=2, oxygen=value)
                for second, value in enumerate(codes_then_readings)
            ]
            + [record_content(now - 30, rest_state=2)],
        )
    ]
    coordinator = await start(reading_entry())
    await wait_for(lambda: coordinator.state.last_sync is not None)

    assert state_of(hass, "sensor", "blood_oxygen") == "96"
    assert state_of(hass, "sensor", "rest_state") == "sleep"
    assert coordinator.state.blood_oxygen == 96
    assert coordinator.state.blood_oxygen_at == moment(now - 35)
    assert coordinator.state.last_record == moment(now - 30)
    assert strap.acknowledged == [TOKEN_A]


@pytest.mark.parametrize("code", [0, 4, 8, 20, 40, 69, 101, 132, 168])
async def test_a_status_code_in_place_of_a_reading_is_not_shown(
    hass: HomeAssistant, network: SimNetwork, start: Start, code: int
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = [
        Batch(TOKEN_A, [record_content(now - 5, rest_state=2, oxygen=code)])
    ]
    coordinator = await start(reading_entry())
    await wait_for(lambda: coordinator.state.last_sync is not None)

    assert state_of(hass, "sensor", "blood_oxygen") == "unknown"
    assert coordinator.state.blood_oxygen is None
    assert coordinator.state.blood_oxygen_at is None
    assert state_of(hass, "sensor", "rest_state") == "sleep"


async def test_the_newest_reading_of_a_transfer_is_the_one_shown(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = [
        Batch(TOKEN_A, [record_content(now - 30, rest_state=2, oxygen=97)]),
        # An older batch that comes later does not take its place.
        Batch(TOKEN_B, [record_content(now - 600, rest_state=2, oxygen=93)]),
    ]
    coordinator = await start(reading_entry())
    await wait_for(lambda: coordinator.state.last_sync is not None)

    assert state_of(hass, "sensor", "blood_oxygen") == "97"
    assert coordinator.state.blood_oxygen_at == moment(now - 30)
    assert strap.acknowledged == [TOKEN_A, TOKEN_B]


@pytest.mark.usefixtures("settled_clock")
async def test_a_reading_stamped_in_the_future_is_not_shown(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = [
        Batch(
            TOKEN_A,
            [
                record_content(now - 5, rest_state=2),
                record_content(now + MAX_CLOCK_AHEAD + 60, rest_state=2, oxygen=96),
            ],
        )
    ]
    coordinator = await start(reading_entry())
    await wait_for(lambda: coordinator.state.last_sync is not None)

    assert state_of(hass, "sensor", "blood_oxygen") == "unknown"
    assert coordinator.state.last_record == moment(now - 5)


async def test_a_reading_stands_until_the_strap_would_have_measured_again(
    hass: HomeAssistant, network: SimNetwork, start: Start, clock: Clock
) -> None:
    """The strap measures every twenty minutes while it has the wearer asleep."""
    now = int(time.time())
    measured = now - 3600
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = [
        Batch(TOKEN_A, [record_content(measured, rest_state=2, oxygen=95)])
    ]
    coordinator = await start(reading_entry())
    await wait_for(lambda: coordinator.state.last_sync is not None)
    assert state_of(hass, "sensor", "blood_oxygen") == "95"

    # Records up to twenty-five minutes newer leave it standing.
    synced = coordinator.state.last_sync
    still_current = measured + int(BLOOD_OXYGEN_MAX_AGE)
    strap.batches = [Batch(TOKEN_B, [record_content(still_current, rest_state=2)])]
    clock.advance(HISTORY_INTERVAL + 1)
    await wait_for(lambda: coordinator.state.last_sync != synced)
    assert state_of(hass, "sensor", "blood_oxygen") == "95"
    assert coordinator.state.last_record == moment(still_current)

    # A record newer than that, and the strap has let a measurement pass.
    synced = coordinator.state.last_sync
    strap.batches = [Batch(TOKEN_C, [record_content(still_current + 1, rest_state=3)])]
    clock.advance(HISTORY_INTERVAL + 1)
    await wait_for(lambda: coordinator.state.last_sync != synced)
    assert state_of(hass, "sensor", "blood_oxygen") == "unknown"
    assert state_of(hass, "sensor", "rest_state") == "up"
    # When it was measured is kept: an older reading must not come back.
    assert coordinator.state.blood_oxygen_at == moment(measured)

    # The next measurement is shown again.
    synced = coordinator.state.last_sync
    again = bytes.fromhex("1111111122222222")
    strap.batches = [
        Batch(again, [record_content(still_current + 600, rest_state=2, oxygen=97)])
    ]
    clock.advance(HISTORY_INTERVAL + 1)
    await wait_for(lambda: coordinator.state.last_sync != synced)
    assert state_of(hass, "sensor", "blood_oxygen") == "97"
    assert strap.acknowledged == [TOKEN_A, TOKEN_B, TOKEN_C, again]


async def test_the_records_of_a_night_are_shown_transfer_by_transfer(
    hass: HomeAssistant, network: SimNetwork, start: Start, clock: Clock
) -> None:
    """Slices of a real night, one transfer each, as the sensors showed them."""
    frames = load_fixture("whoop5_night_records.json")["frames"]
    slices: list[list[bytes]] = []
    before: int | None = None
    for frame in frames:
        content = bytes.fromhex(frame["hex"])[8:-4]
        (recorded,) = struct.unpack_from("<I", content, 7)
        if before is None or recorded - before > 60:
            slices.append([])
        slices[-1].append(content)
        before = recorded
    assert [len(contents) for contents in slices] == [11, 11, 39, 40, 49, 10, 10, 37]

    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = [Batch(token(100), slices[0])]
    coordinator = await start(reading_entry())
    state = coordinator.state
    shown: list[tuple[str, str, str, str]] = []

    async def next_sync(after: dt.datetime | None) -> dt.datetime:
        await wait_for(lambda: state.last_sync not in (None, after))
        assert state.last_sync is not None
        return state.last_sync

    synced = None
    for number, records in enumerate(slices):
        if number:
            strap.batches = [Batch(token(100 + number), records)]
            clock.advance(HISTORY_INTERVAL + 1)
        synced = await next_sync(synced)
        shown.append(
            (
                state_of(hass, "sensor", "rest_state"),
                state_of(hass, "sensor", "blood_oxygen"),
                state_of(hass, "sensor", "skin_temperature"),
                state_of(hass, "sensor", "steps"),
            )
        )

    assert shown == [
        # Lying still, then asleep by the strap's reckoning.
        ("still", "unknown", "29.57", "23"),
        ("sleep", "unknown", "35.69", "23"),
        # The first measurement of the night.
        ("sleep", "96", "35.37", "23"),
        # Forty records of version 26: nothing in them is shown.
        ("sleep", "96", "35.37", "23"),
        # The second measurement, and the wearer stirring a minute later.
        ("up", "96", "34.28", "23"),
        # Asleep again 83 minutes on: the reading is no longer current.
        ("sleep", "unknown", "34.92", "23"),
        # Out of bed.
        ("wake", "unknown", "33.34", "36"),
        # The measurement of 06:47, which ended on a reading.
        ("sleep", "98", "34.44", "36"),
    ]
    assert state.counters["history_records"] == 207
    assert state.counters["history_batches"] == 8
    assert strap.acknowledged == [token(100 + number) for number in range(8)]


# --- The estimate of sleep ---------------------------------------------------

SLEEP_STORE = "whoop_ble.sleep."
NIGHT_STORE = "whoop_ble.night."
LAST_SLEEP_SENSORS = (
    "sleep_start",
    "sleep_end",
    "sleep_duration",
    "sleep_awake",
    "sleep_light",
    "sleep_deep",
    "sleep_rem",
    "sleep_time_in_bed",
    "sleep_restorative",
    "sleep_efficiency",
    "sleep_wake_events",
    "resting_heart_rate",
    "sleep_hrv",
    "respiratory_rate",
    "sleep_blood_oxygen",
    "sleep_skin_temperature",
)


def in_batches(records: list[bytes], size: int = 300) -> list[Batch]:
    """Return records as the batches of one transfer, five minutes to a batch."""
    return [
        Batch(token(500 + number), records[first : first + size])
        for number, first in enumerate(range(0, len(records), size))
    ]


def short_night_ending(now: int) -> tuple[int, list[Batch]]:
    """Return a made-up sleep of an hour and a half that ended 25 minutes ago."""
    first = now - 131 * 60
    first -= first % 600
    return first, in_batches(contents(night(first, SHORT_NIGHT)))


async def test_a_night_of_records_gives_the_last_sleep(
    hass: HomeAssistant,
    network: SimNetwork,
    start: Start,
    hass_storage: dict[str, Any],
) -> None:
    now = int(time.time())
    first, batches = short_night_ending(now)
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = list(batches)
    entry = reading_entry()
    coordinator = await start(entry)
    await wait_for(lambda: coordinator.state.last_sync is not None, timeout=60)

    # Lying down for a quarter of an hour, then asleep for an hour and a half:
    # half an hour each of light, deep and light sleep. The heart was coming
    # down for two minutes before that.
    assert state_of(hass, "sensor", "sleep_start") == moment(first + 13 * 60).isoformat(
        timespec="seconds"
    )
    assert state_of(hass, "sensor", "sleep_end") == moment(first + 105 * 60).isoformat(
        timespec="seconds"
    )
    # 64.5 and 27.5 minutes, in whole ones.
    assert state_of(hass, "sensor", "sleep_awake") == "0"
    assert state_of(hass, "sensor", "sleep_light") == "64"
    assert state_of(hass, "sensor", "sleep_deep") == "28"
    assert state_of(hass, "sensor", "sleep_rem") == "0"
    assert state_of(hass, "sensor", "sleep_duration") == "92"
    assert state_of(hass, "sensor", "sleep_time_in_bed") == "92"
    assert state_of(hass, "sensor", "sleep_restorative") == "28"
    assert float(state_of(hass, "sensor", "sleep_efficiency")) == 100.0
    assert state_of(hass, "sensor", "sleep_wake_events") == "0"
    assert float(state_of(hass, "sensor", "resting_heart_rate")) == 58.0
    assert float(state_of(hass, "sensor", "sleep_hrv")) == pytest.approx(20.8, abs=0.2)
    assert float(state_of(hass, "sensor", "respiratory_rate")) == pytest.approx(
        15.0, abs=0.1
    )
    assert float(state_of(hass, "sensor", "sleep_blood_oxygen")) == pytest.approx(
        95.8, abs=0.1
    )
    assert float(state_of(hass, "sensor", "sleep_skin_temperature")) == pytest.approx(
        34.8, abs=0.05
    )
    # The wearer has been up for 25 minutes: no stage.
    assert state_of(hass, "sensor", "sleep_stage") == "unknown"
    assert state_of(hass, "sensor", "rest_state") == "wake"
    assert strap.acknowledged == [batch.token for batch in batches]
    assert coordinator.state.counters["history_records"] == 7800

    # It is kept, without its epochs, a second later.
    key = SLEEP_STORE + entry.entry_id
    assert key not in hass_storage
    async_fire_time_changed(hass, dt_util.utcnow() + dt.timedelta(seconds=2))
    await hass.async_block_till_done()
    kept = hass_storage[key]["data"]
    assert kept == coordinator.state.last_sleep.as_dict()
    assert kept["start"] == first + 13 * 60
    assert kept["end"] == first + 105 * 60
    assert kept["minutes"] == {"awake": 0.0, "light": 64.5, "deep": 27.5, "rem": 0.0}
    assert kept["wake_events"] == 0
    assert "stages" not in kept
    assert coordinator.state.last_sleep.stages == ()


async def test_the_last_sleep_is_there_after_a_restart_and_with_the_strap_away(
    hass: HomeAssistant,
    network: SimNetwork,
    start: Start,
    hass_storage: dict[str, Any],
) -> None:
    now = int(time.time())
    _, batches = short_night_ending(now)
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = list(batches)
    entry = reading_entry()
    coordinator = await start(entry)
    await wait_for(lambda: coordinator.state.last_sync is not None, timeout=60)
    async_fire_time_changed(hass, dt_util.utcnow() + dt.timedelta(seconds=2))
    await hass.async_block_till_done()
    shown = {key: state_of(hass, "sensor", key) for key in LAST_SLEEP_SENSORS}
    assert STATE_UNKNOWN not in shown.values()

    # The entry is loaded anew, as after a restart, and the strap is out of
    # reach.
    attempts = network.attempts
    strap.refuse_connections = True
    assert await hass.config_entries.async_reload(entry.entry_id)
    await wait_for(lambda: network.attempts >= attempts + 2)
    again = entry.runtime_data
    assert again is not coordinator
    assert not again.state.connected
    assert again.state.last_sleep == coordinator.state.last_sleep
    assert {key: state_of(hass, "sensor", key) for key in LAST_SLEEP_SENSORS} == shown
    # What needs the strap does not have a value.
    assert state_of(hass, "sensor", "sleep_stage") == STATE_UNAVAILABLE
    assert state_of(hass, "sensor", "skin_temperature") == STATE_UNAVAILABLE


async def test_removing_the_strap_forgets_its_last_sleep(
    hass: HomeAssistant,
    network: SimNetwork,
    start: Start,
    hass_storage: dict[str, Any],
) -> None:
    now = int(time.time())
    _, batches = short_night_ending(now)
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = list(batches)
    entry = reading_entry()
    coordinator = await start(entry)
    await wait_for(lambda: coordinator.state.last_sync is not None, timeout=60)
    async_fire_time_changed(hass, dt_util.utcnow() + dt.timedelta(seconds=2))
    await hass.async_block_till_done()
    keys = {SLEEP_STORE + entry.entry_id, NIGHT_STORE + entry.entry_id}
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert keys <= set(hass_storage)

    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert not keys & set(hass_storage)


async def test_a_restart_in_the_night_does_not_cut_it_in_two(
    hass: HomeAssistant,
    network: SimNetwork,
    start: Start,
    clock: Clock,
    hass_storage: dict[str, Any],
) -> None:
    """The strap does not send again what it was told has arrived."""
    first = int(time.time()) - 61 * 60
    first -= first % 600
    batches = in_batches(contents(night(first, SHORT_NIGHT)))
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    # The hour until now, and then Home Assistant is restarted.
    strap.batches = batches[:12]
    entry = reading_entry()
    coordinator = await start(entry)
    await wait_for(lambda: coordinator.state.last_sync is not None, timeout=60)
    assert coordinator.state.last_sleep is None
    assert await hass.config_entries.async_unload(entry.entry_id)
    kept = hass_storage[NIGHT_STORE + entry.entry_id]["data"]
    assert len(kept["epochs"]) == 120

    # Seventy minutes later the strap has the rest of the night.
    clock.advance(70 * 60)
    strap.batches = batches[12:]
    assert await hass.config_entries.async_setup(entry.entry_id)
    again = entry.runtime_data
    assert again is not coordinator
    await wait_for(lambda: again.state.last_sleep is not None, timeout=60)
    assert again.state.last_sleep.start == first + 13 * 60
    assert again.state.last_sleep.end == first + 105 * 60
    assert again.state.last_sleep.missing_minutes == 0


async def test_the_night_so_far_is_written_every_ten_minutes(
    hass: HomeAssistant,
    network: SimNetwork,
    start: Start,
    hass_storage: dict[str, Any],
) -> None:
    now = int(time.time())
    _, batches = short_night_ending(now)
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    # A quarter of an hour of records.
    strap.batches = batches[-3:]
    entry = reading_entry()
    coordinator = await start(entry)
    await wait_for(lambda: coordinator.state.last_sync is not None, timeout=60)
    key = NIGHT_STORE + entry.entry_id
    async_fire_time_changed(hass, dt_util.utcnow() + dt.timedelta(minutes=9))
    await hass.async_block_till_done()
    assert key not in hass_storage
    async_fire_time_changed(hass, dt_util.utcnow() + dt.timedelta(minutes=11))
    await hass.async_block_till_done()
    assert coordinator.sleep is not None
    assert hass_storage[key]["data"]["epochs"][-1][0] == coordinator.sleep._newest


async def test_hours_of_records_are_written_at_once(
    hass: HomeAssistant,
    network: SimNetwork,
    start: Start,
    hass_storage: dict[str, Any],
) -> None:
    """The strap was told they arrived, so a power cut would lose them all."""
    now = int(time.time())
    _, batches = short_night_ending(now)
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = list(batches)
    entry = reading_entry()
    coordinator = await start(entry)
    await wait_for(lambda: coordinator.state.last_sync is not None, timeout=60)
    async_fire_time_changed(hass, dt_util.utcnow() + dt.timedelta(seconds=2))
    await hass.async_block_till_done()
    assert coordinator.sleep is not None
    kept = hass_storage[NIGHT_STORE + entry.entry_id]["data"]["epochs"]
    assert kept[-1][0] == coordinator.sleep._newest
    assert len(kept) == len(coordinator.sleep._epochs) > 200


async def test_hours_of_records_are_written_while_the_rest_comes_in(
    hass: HomeAssistant,
    network: SimNetwork,
    start: Start,
    hass_storage: dict[str, Any],
) -> None:
    """A night away takes a quarter of an hour to read."""
    now = int(time.time())
    first, batches = short_night_ending(now)
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    # The strap falls silent with its fifth batch: twenty minutes are here.
    strap.batches = list(batches)
    strap.stall = 4
    entry = reading_entry()
    coordinator = await start(entry)
    await wait_for(lambda: len(strap.acknowledged) == 4)
    key = NIGHT_STORE + entry.entry_id
    assert key not in hass_storage
    async_fire_time_changed(hass, dt_util.utcnow() + dt.timedelta(seconds=2))
    await hass.async_block_till_done()
    assert coordinator.state.last_sync is None
    kept = hass_storage[key]["data"]["epochs"]
    assert (kept[0][0], len(kept)) == (first // 30, 40)


async def test_what_comes_in_after_the_night_was_written_waits_to_be_written(
    hass: HomeAssistant,
    network: SimNetwork,
    start: Start,
    clock: Clock,
    hass_storage: dict[str, Any],
) -> None:
    """Home Assistant writes what waits when it stops."""
    now = int(time.time())
    _, batches = short_night_ending(now)
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = batches[:2]
    entry = reading_entry()
    coordinator = await start(entry)
    await wait_for(lambda: coordinator.state.last_sync is not None)
    first_sync = coordinator.state.last_sync
    async_fire_time_changed(hass, dt_util.utcnow() + dt.timedelta(minutes=11))
    await hass.async_block_till_done()
    key = NIGHT_STORE + entry.entry_id
    assert len(hass_storage[key]["data"]["epochs"]) == 20

    strap.batches = batches[2:3]
    clock.advance(HISTORY_INTERVAL + 1)
    await wait_for(lambda: coordinator.state.last_sync != first_sync)
    assert len(hass_storage[key]["data"]["epochs"]) == 20
    hass.bus.async_fire(EVENT_HOMEASSISTANT_FINAL_WRITE)
    await hass.async_block_till_done()
    assert len(hass_storage[key]["data"]["epochs"]) == 30


async def test_a_sleep_that_has_just_ended_is_there_after_a_reload(
    hass: HomeAssistant,
    network: SimNetwork,
    start: Start,
    hass_storage: dict[str, Any],
) -> None:
    """It is written a second later, which a reload or a removal does not wait for."""
    now = int(time.time())
    _, batches = short_night_ending(now)
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = list(batches)
    entry = reading_entry()
    coordinator = await start(entry)
    await wait_for(lambda: coordinator.state.last_sleep is not None, timeout=60)
    key = SLEEP_STORE + entry.entry_id
    assert key not in hass_storage
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert hass_storage[key]["data"] == coordinator.state.last_sleep.as_dict()
    assert entry.runtime_data is not coordinator
    assert entry.runtime_data.state.last_sleep == coordinator.state.last_sleep


async def test_a_full_disk_does_not_keep_a_strap_from_unloading(
    hass: HomeAssistant,
    network: SimNetwork,
    start: Start,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Home Assistant raises the error from 2027.1 on, and logged it before."""
    _, batches = short_night_ending(int(time.time()))
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = list(batches)
    entry = reading_entry()
    coordinator = await start(entry)
    await wait_for(lambda: coordinator.state.last_sleep is not None, timeout=60)
    with patch.object(
        Store, "async_save", side_effect=WriteError("No space left on device")
    ) as save:
        assert await hass.config_entries.async_unload(entry.entry_id)
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert save.await_count == 2, "the second is tried although the first failed"
    assert caplog.text.count("could not be saved: No space left on device") == 2


async def test_nothing_of_a_strap_comes_back_after_it_was_removed(
    hass: HomeAssistant,
    network: SimNetwork,
    start: Start,
    hass_storage: dict[str, Any],
) -> None:
    now = int(time.time())
    _, batches = short_night_ending(now)
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = list(batches)
    entry = reading_entry()
    coordinator = await start(entry)
    await wait_for(lambda: coordinator.state.last_sleep is not None, timeout=60)
    assert await hass.config_entries.async_remove(entry.entry_id)
    for later in (dt.timedelta(seconds=2), dt.timedelta(minutes=12)):
        async_fire_time_changed(hass, dt_util.utcnow() + later)
        await hass.async_block_till_done()
        assert not [key for key in hass_storage if key.startswith("whoop_ble.")]


async def test_a_last_sleep_of_a_clock_that_was_ahead_is_replaced(
    hass: HomeAssistant,
    network: SimNetwork,
    start: Start,
    hass_storage: dict[str, Any],
) -> None:
    """One that seems to have ended after now would otherwise stay until then."""
    now = int(time.time())
    first, batches = short_night_ending(now)
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = list(batches)
    entry = reading_entry()
    minutes = {"awake": 5.0, "light": 60.0, "deep": 20.0, "rem": 0.0}
    hass_storage[SLEEP_STORE + entry.entry_id] = {
        "version": 1,
        "key": SLEEP_STORE + entry.entry_id,
        "data": {"start": now + 40 * 3600, "end": now + 42 * 3600, "minutes": minutes},
    }
    coordinator = await start(entry)
    await wait_for(lambda: coordinator.state.last_sync is not None, timeout=60)
    assert coordinator.state.last_sleep is not None
    assert coordinator.state.last_sleep.end == first + 105 * 60


@pytest.mark.parametrize("ahead", [10, 48, 24 * 400])
async def test_a_kept_night_of_a_clock_that_was_ahead_does_not_keep_the_next_one_out(
    hass: HomeAssistant,
    network: SimNetwork,
    start: Start,
    hass_storage: dict[str, Any],
    ahead: int,
) -> None:
    now = int(time.time())
    wrong = SleepTracker()
    wrong.add_many(night(now + ahead * 3600, [up_and_about(20)]))
    entry = reading_entry()
    key = NIGHT_STORE + entry.entry_id
    hass_storage[key] = {"version": 1, "key": key, "data": wrong.as_dict()}
    first, batches = short_night_ending(now)
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = list(batches)
    coordinator = await start(entry)
    await wait_for(lambda: coordinator.state.last_sync is not None, timeout=60)
    assert coordinator.state.last_sleep is not None
    assert coordinator.state.last_sleep.end == first + 105 * 60
    assert coordinator.sleep is not None
    assert coordinator.sleep.newest < now


async def test_the_stage_of_a_sleep_that_is_going_on_is_shown(
    hass: HomeAssistant, network: SimNetwork, start: Start, clock: Clock
) -> None:
    now = int(time.time())
    first = now - 76 * 60
    first -= first % 600
    # Asleep since an hour ago and in deep sleep for the last half hour.
    records = night(first, [lying_still(15), light(30), deep(30)])
    records = [record for record in records if record.timestamp < now - 5]
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = in_batches(contents(records))
    coordinator = await start(reading_entry())
    await wait_for(lambda: coordinator.state.last_sync is not None, timeout=60)

    assert state_of(hass, "sensor", "sleep_stage") == "deep"
    assert state_of(hass, "sensor", "rest_state") == "sleep"
    # The sleep has not ended: nothing of it is shown as the last one.
    assert coordinator.state.last_sleep is None
    assert {state_of(hass, "sensor", key) for key in LAST_SLEEP_SENSORS} == {
        STATE_UNKNOWN
    }


async def test_a_strap_taken_off_on_waking_up_gives_the_last_sleep(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    now = int(time.time())
    first = now - 130 * 60
    first -= first % 600
    # Asleep until half an hour ago. Off the wrist since: no more records.
    records = night(first, [lying_still(15), light(30), deep(30), light(20)])
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = in_batches(contents(records))
    coordinator = await start(reading_entry())
    await wait_for(lambda: coordinator.state.last_sync is not None, timeout=60)
    await settle(hass)

    assert state_of(hass, "sensor", "sleep_stage") == "unknown"
    assert coordinator.state.last_sleep is not None
    assert coordinator.state.last_sleep.end == first + 95 * 60


async def test_a_few_minutes_of_records_are_no_sleep(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = [
        Batch(
            TOKEN_A,
            [record_content(now - 60 + second, rest_state=2) for second in range(50)],
        )
    ]
    coordinator = await start(reading_entry())
    await wait_for(lambda: coordinator.state.last_sync is not None)

    assert state_of(hass, "sensor", "rest_state") == "sleep"
    assert state_of(hass, "sensor", "sleep_stage") == "unknown"
    assert coordinator.state.last_sleep is None
    assert coordinator.sleep is not None
    assert len(coordinator.sleep._epochs) == 2 or len(coordinator.sleep._epochs) == 3


@pytest.mark.usefixtures("impatient_transfers")
@pytest.mark.parametrize("fault", ["silent", "incomplete"])
async def test_what_was_acknowledged_is_shown_when_the_transfer_is_stopped(
    hass: HomeAssistant, network: SimNetwork, start: Start, fault: str
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = three_batches(now)
    if fault == "silent":
        # The second batch starts and does not end.
        strap.stall = 1
    else:
        # The second batch ends with fewer frames than its end marker says.
        strap.batches[1].announced = 2
    coordinator = await start(reading_entry())
    changes = async_capture_events(hass, EVENT_STATE_CHANGED)
    # A batch that goes silent is given up at once; one that comes up short
    # is asked for again a few times first.
    stops = 1 if fault == "silent" else ATTEMPTS
    await wait_for(lambda: numbers(strap).count(ABORT_HISTORY) == stops)
    await settle(hass)

    assert transfer_commands(strap) == [
        ASK_RANGE,
        ASK_RECORDS,
        acknowledgement(TOKEN_A),
        *([ABORT] if fault == "silent" else GIVEN_UP),
    ]
    assert strap.acknowledged == [TOKEN_A]
    # The first batch is shown. Of the second nothing is, though its record
    # is the newer one and had arrived.
    assert state_of(hass, "sensor", "steps") == "100"
    assert state_of(hass, "sensor", "skin_temperature") == "33.1"
    assert state_of(hass, "sensor", "activity") == "walk"
    assert coordinator.state.last_record == moment(now - 30)
    assert coordinator.state.counters["history_records"] == 1
    assert coordinator.state.counters["history_batches"] == 1
    assert coordinator.state.last_sync is None
    if fault == "silent":
        # It was shown when the transfer was given up, not before.
        assert taken(changes, hass, "steps") == ["100"]
        assert "history_incomplete_batches" not in coordinator.state.counters
    else:
        assert coordinator.state.counters["history_incomplete_batches"] == ATTEMPTS


async def test_what_was_acknowledged_is_kept_when_the_strap_disconnects(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.stall = 1
    strap.batches = three_batches(now)
    coordinator = await start(reading_entry())
    await wait_for(lambda: strap.journal[-1:] == [("start", b"")])
    assert strap.acknowledged == [TOKEN_A]
    # The transfer is still running: nothing of it is shown.
    assert coordinator.state.steps is None

    strap.refuse_connections = True
    strap.drop()
    await wait_for(lambda: not coordinator.state.connected)
    # Kept aside while the strap is away, for when it is back.
    assert coordinator.state.steps is None
    assert last_said(coordinator, "steps") == 100
    assert last_said(coordinator, "skin_temperature") == 33.1
    assert last_said(coordinator, "activity") == "walk"
    assert coordinator.state.last_record == moment(now - 30)
    assert coordinator.state.counters == {
        "sessions": 1,
        "history_records": 1,
        "history_batches": 1,
    }
    assert coordinator.state.last_sync is None

    strap.stall = None
    strap.refuse_connections = False
    await wait_for(lambda: coordinator.state.last_sync is not None)
    assert strap.acknowledged == [TOKEN_A, TOKEN_B, TOKEN_C]
    assert state_of(hass, "sensor", "steps") == "300"
    assert coordinator.state.counters["sessions"] == 2


# --- The heart rate of the records -----------------------------------------


@pytest.mark.parametrize(("heart_rate", "shown"), [(62, "62"), (0, "unknown")])
async def test_without_live_heart_rate_the_newest_record_gives_the_heart_rate(
    hass: HomeAssistant,
    network: SimNetwork,
    start: Start,
    heart_rate: int,
    shown: str,
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    # Six records with two beat intervals each: enough of them for a heart
    # rate variability, if they were used.
    strap.batches = [
        Batch(
            TOKEN_A,
            [
                *(
                    record_content(
                        now - 60 + 10 * index,
                        heart_rate=88 - index,
                        intervals=(1000, 1050),
                    )
                    for index in range(5)
                ),
                record_content(now - 5, heart_rate=heart_rate, intervals=(1000, 1050)),
            ],
        )
    ]
    coordinator = await start(reading_entry(live_heart_rate=False))
    await wait_for(lambda: coordinator.state.last_sync is not None)

    assert LIVE_HEART_RATE not in numbers(strap)
    assert coordinator.state.counters["history_records"] == 6
    assert state_of(hass, "sensor", "heart_rate") == shown
    # Records are minutes apart: their beat intervals say nothing about
    # variability, and are left out.
    assert coordinator.state.rr_interval is None
    assert coordinator.state.hrv_rmssd is None
    assert state_of(hass, "sensor", "hrv") == "unknown"
    assert "heart_rate_samples" not in coordinator.state.counters


async def test_the_heart_rate_of_a_record_is_shown_for_two_intervals_and_ten_seconds(
    hass: HomeAssistant, network: SimNetwork, start: Start, clock: Clock
) -> None:
    limit = 2 * HISTORY_INTERVAL + HEART_RATE_MAX_AGE
    assert limit == 250.0
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = [Batch(TOKEN_A, [record_content(now - 5, heart_rate=62)])]
    coordinator = await start(reading_entry(live_heart_rate=False))
    await wait_for(lambda: coordinator.state.last_sync is not None)
    assert state_of(hass, "sensor", "heart_rate") == "62"

    # Longer than a heart rate of the live stream is kept, by far.
    clock.advance(60)
    await asyncio.sleep(0.1)
    assert state_of(hass, "sensor", "heart_rate") == "62"

    # The transfers in between bring no newer record. Short of the limit
    # the value still stands.
    clock.advance(limit - 80)
    await wait_for(lambda: numbers(strap).count(SEND_HISTORY) >= 2)
    await asyncio.sleep(0.1)
    assert state_of(hass, "sensor", "heart_rate") == "62"

    # Past it the value is gone.
    clock.advance(25)
    await wait_for(lambda: coordinator.state.heart_rate is None)
    assert state_of(hass, "sensor", "heart_rate") == "unknown"
    assert strap.acknowledged == [TOKEN_A]
    assert strap.connections == 1
    assert coordinator.state.connected


async def test_each_transfer_with_a_newer_record_renews_the_heart_rate(
    hass: HomeAssistant, network: SimNetwork, start: Start, clock: Clock
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = [Batch(TOKEN_A, [record_content(now - 5, heart_rate=62)])]
    coordinator = await start(reading_entry(live_heart_rate=False))
    await wait_for(lambda: coordinator.state.last_sync is not None)
    first_sync = coordinator.state.last_sync
    assert state_of(hass, "sensor", "heart_rate") == "62"

    # Two minutes on the strap has a newer record.
    strap.batches = [Batch(TOKEN_B, [record_content(now + 115, heart_rate=70)])]
    clock.advance(HISTORY_INTERVAL + 1)
    await wait_for(lambda: coordinator.state.last_sync != first_sync)
    assert state_of(hass, "sensor", "heart_rate") == "70"

    # Its value stands for the whole time again, counted from this transfer.
    clock.advance(230)
    await wait_for(lambda: numbers(strap).count(SEND_HISTORY) >= 3)
    await asyncio.sleep(0.1)
    assert state_of(hass, "sensor", "heart_rate") == "70"
    clock.advance(25)
    await wait_for(lambda: coordinator.state.heart_rate is None)
    assert state_of(hass, "sensor", "heart_rate") == "unknown"


async def test_with_live_heart_rate_the_heart_rate_of_the_record_is_not_used(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = [
        Batch(
            TOKEN_A,
            [record_content(now - 5, heart_rate=62, steps=12, intervals=(1000, 1050))],
        ),
        Batch(TOKEN_B, [record_content(now - 1, heart_rate=55, steps=13)]),
    ]
    seen: list[tuple[bytes, str, int | None]] = []

    def _note(batch_token: bytes) -> None:
        seen.append(
            (
                batch_token,
                state_of(hass, "sensor", "heart_rate"),
                entry.runtime_data.state.rr_interval,
            )
        )
        if batch_token == TOKEN_A:
            # A sample of the live stream, between the two batches.
            strap.send_live_heart_rate(97)

    strap.on_acknowledge = _note
    entry = reading_entry(live_heart_rate=True)
    coordinator = await start(entry)
    await wait_for(lambda: coordinator.state.last_sync is not None)

    assert seen == [(TOKEN_A, "unknown", None), (TOKEN_B, "97", None)]
    # The records left the heart rate to the live stream.
    assert state_of(hass, "sensor", "steps") == "13"
    assert state_of(hass, "sensor", "heart_rate") == "97"
    assert coordinator.state.rr_interval is None
    assert coordinator.state.counters["heart_rate_samples"] == 1
    assert strap.acknowledged == [TOKEN_A, TOKEN_B]


# --- Records and events with a wrong time, and too many events --------------


@pytest.mark.usefixtures("settled_clock")
@pytest.mark.parametrize(
    ("ahead", "newest"),
    [(MAX_CLOCK_AHEAD - 60, True), (MAX_CLOCK_AHEAD + 180, False), (86400, False)],
    ids=["within what a clock may be ahead", "beyond it", "a day ahead"],
)
async def test_a_record_stamped_in_the_future_is_never_the_newest(
    hass: HomeAssistant,
    network: SimNetwork,
    start: Start,
    ahead: int,
    newest: bool,
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = [
        Batch(
            TOKEN_A,
            [
                record_content(now - 10, steps=100, skin_raw=3300),
                # Stored while the clock of the strap was wrong.
                record_content(now + ahead, steps=9000, skin_raw=3400),
                record_content(now - 20, steps=90, skin_raw=3290),
            ],
        ),
        Batch(TOKEN_B, [record_content(now - 5, steps=105, skin_raw=3305)]),
    ]
    coordinator = await start(reading_entry())
    await wait_for(lambda: coordinator.state.last_sync is not None)

    # It is read, counted and acknowledged with the others.
    assert strap.acknowledged == [TOKEN_A, TOKEN_B]
    assert coordinator.state.counters["history_records"] == 4
    if newest:
        assert state_of(hass, "sensor", "steps") == "9000"
        assert coordinator.state.last_record == moment(now + ahead)
    else:
        # It did not keep the records after it from being shown either.
        assert state_of(hass, "sensor", "steps") == "105"
        assert state_of(hass, "sensor", "skin_temperature") == "33.05"
        assert coordinator.state.last_record == moment(now - 5)


@pytest.mark.usefixtures("settled_clock")
async def test_a_batch_of_nothing_but_future_records_is_acknowledged_all_the_same(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = [
        Batch(
            TOKEN_A,
            [
                record_content(now + 3600, steps=9000),
                record_content(now + 3601, steps=9001),
            ],
        )
    ]
    coordinator = await start(reading_entry())
    await wait_for(lambda: coordinator.state.last_sync is not None)

    assert strap.acknowledged == [TOKEN_A]
    assert coordinator.state.counters["history_records"] == 2
    # Nothing of it is shown.
    assert coordinator.state.steps is None
    assert coordinator.state.last_record is None
    assert state_of(hass, "sensor", "steps") == "unknown"
    assert state_of(hass, "sensor", "heart_rate") == "unknown"


@pytest.mark.parametrize("ahead", ["a record", "an event"])
async def test_what_is_ahead_of_a_clock_that_may_be_behind_stays_on_the_strap(
    hass: HomeAssistant, network: SimNetwork, start: Start, clock: Clock, ahead: str
) -> None:
    """After a power cut a machine without a battery clock starts in the past."""
    behind = 3 * 3600
    now = int(time.time())
    clock.wrong = -behind
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    last = (
        record_content(now - 60, steps=300)
        if ahead == "a record"
        else event_content(EventId.WRIST_ON, now - 60)
    )
    strap.batches = [
        Batch(TOKEN_A, [record_content(now - behind - 60, steps=100)]),
        Batch(TOKEN_B, [record_content(now - behind - 30, steps=200), last]),
    ]
    coordinator = await start(reading_entry())
    await wait_for(lambda: ("abort", b"") in strap.journal)
    await settle(hass)

    # What is not ahead was taken. The rest waits, and is asked for again.
    assert strap.acknowledged == [TOKEN_A]
    assert state_of(hass, "sensor", "steps") == "100"
    clock.advance(HISTORY_INTERVAL + 1)
    await wait_for(lambda: strap.journal.count(("abort", b"")) == 2)
    assert strap.acknowledged == [TOKEN_A]
    given = [payload for command, payload in strap.commands if command == SET_CLOCK]
    assert len(given) == 1

    # The right time comes from the network. The strap is given it at once.
    clock.wrong = 0.0
    clock.advance(HISTORY_INTERVAL + 1)
    await wait_for(lambda: coordinator.state.last_sync is not None)
    assert strap.acknowledged == [TOKEN_A, TOKEN_B]
    assert state_of(hass, "sensor", "steps") == (
        "300" if ahead == "a record" else "200"
    )
    given = [payload for command, payload in strap.commands if command == SET_CLOCK]
    assert len(given) == 2
    wrong, right = (struct.unpack_from("<I", payload)[0] for payload in given)
    assert right - wrong == pytest.approx(behind + 2 * HISTORY_INTERVAL, abs=30)


async def test_what_is_ahead_of_the_clock_for_long_does_not_block_the_strap(
    hass: HomeAssistant, network: SimNetwork, start: Start, clock: Clock
) -> None:
    """Then it was the clock of the strap that was wrong."""
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = [
        Batch(TOKEN_A, [record_content(now + 7200, steps=9000)]),
        Batch(TOKEN_B, [record_content(now - 5, steps=105)]),
    ]
    coordinator = await start(reading_entry())
    await wait_for(lambda: ("abort", b"") in strap.journal)
    clock.advance(CLOCK_SETTLING_TIME - 60)
    await wait_for(lambda: strap.journal.count(("abort", b"")) == 2)
    assert strap.acknowledged == []

    clock.advance(HISTORY_INTERVAL + 1)
    await wait_for(lambda: coordinator.state.last_sync is not None)
    assert strap.acknowledged == [TOKEN_A, TOKEN_B]
    assert state_of(hass, "sensor", "steps") == "105"


async def test_only_the_last_events_of_a_batch_are_kept(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    assert MAX_BATCH_EVENTS == 2000
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.hold = True
    strap.batches = [
        Batch(
            TOKEN_A,
            [
                *(
                    event_content(EventId.DOUBLE_TAP, now - 50 + 10 * index)
                    for index in range(5)
                ),
                record_content(now - 5, steps=3),
            ],
        )
    ]
    with patch("custom_components.whoop_ble.coordinator.MAX_BATCH_EVENTS", 3):
        coordinator = await start(reading_entry())
        taps: list[dt.datetime] = []
        coordinator.async_add_double_tap_listener(taps.append)
        strap.release()
        await wait_for(lambda: coordinator.state.last_sync is not None)

    # All six frames were counted: the batch arrived whole.
    assert strap.acknowledged == [TOKEN_A]
    assert state_of(hass, "sensor", "steps") == "3"
    # Of its five events the last three were kept.
    assert taps == [moment(now - 30), moment(now - 20), moment(now - 10)]
    assert coordinator.state.counters["double_taps"] == 3


# --- An event the strap pushes, and its stored copy -------------------------


@pytest.mark.parametrize(
    ("event", "key", "state"),
    [
        (EventId.DOUBLE_TAP, None, None),
        (EventId.WRIST_OFF, "worn", "off"),
        (EventId.WRIST_ON, "worn", "on"),
        (EventId.CHARGING_ON, "charging", "on"),
        (EventId.CHARGING_OFF, "charging", "off"),
        (EventId.POWERPACK_CONNECTED, "powerpack_attached", "on"),
        (EventId.POWERPACK_REMOVED, "powerpack_attached", "off"),
    ],
    ids=[
        "double tap",
        "wrist off",
        "wrist on",
        "charging on",
        "charging off",
        "PowerPack connected",
        "PowerPack removed",
    ],
)
async def test_an_event_pushed_and_read_back_seconds_later_counts_once(
    hass: HomeAssistant,
    network: SimNetwork,
    start: Start,
    event: int,
    key: str | None,
    state: str | None,
) -> None:
    now = int(time.time())
    # As a strap does it: the event is pushed on the events characteristic
    # the moment it happens, and a copy of it, byte for byte, comes on the
    # data characteristic with the stored records a few seconds later.
    content = event_content(event, now - 3)
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.hold = True
    strap.batches = [Batch(TOKEN_A, [content, record_content(now - 1, steps=3)])]
    coordinator = await start(reading_entry(live_heart_rate=True))
    taps: list[dt.datetime] = []
    coordinator.async_add_double_tap_listener(taps.append)
    strap.send_live_heart_rate(71)

    strap.send(UUID_GEN5_EVENTS, content)
    fired = 1 if key is None else 0
    assert len(taps) == fired
    if key is not None:
        assert state_of(hass, "binary_sensor", key) == state
    before = event_states(hass)
    heart_rate = state_of(hass, "sensor", "heart_rate")
    assert heart_rate == ("unknown" if event == EventId.WRIST_OFF else "71")
    changes = async_capture_events(hass, EVENT_STATE_CHANGED)

    strap.release()
    await wait_for(lambda: coordinator.state.last_sync is not None)
    await settle(hass)
    # The batch with the copy is read and acknowledged.
    assert strap.acknowledged == [TOKEN_A]
    assert state_of(hass, "sensor", "steps") == "3"
    # The tap fired once, and no state flipped: nothing changed at all.
    assert len(taps) == fired
    assert coordinator.state.counters.get("double_taps", 0) == fired
    assert taken(changes, hass, "double_tap", "event") == []
    assert event_states(hass) == before
    for sensor in EVENT_SENSORS:
        assert taken(changes, hass, sensor, "binary_sensor") == []
    assert state_of(hass, "sensor", "heart_rate") == heart_rate


async def test_taps_the_strap_pushed_do_not_fire_again_when_their_copies_are_read(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    now = int(time.time())
    # Three taps within half a minute, and one transfer after them.
    stamps = [now - 30, now - 20, now - 6]
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.hold = True
    strap.batches = [
        Batch(
            TOKEN_A,
            [
                *(event_content(EventId.DOUBLE_TAP, stamp) for stamp in stamps),
                record_content(now - 5, steps=3),
            ],
        )
    ]
    coordinator = await start(reading_entry())
    taps: list[dt.datetime] = []
    coordinator.async_add_double_tap_listener(taps.append)
    for stamp in stamps:
        strap.send_event(EventId.DOUBLE_TAP, stamp)
    assert len(taps) == 3

    strap.release()
    await wait_for(lambda: coordinator.state.last_sync is not None)
    await settle(hass)
    assert strap.acknowledged == [TOKEN_A]
    assert len(taps) == 3
    assert coordinator.state.counters["double_taps"] == 3


async def test_a_stored_tap_the_strap_did_not_push_fires_next_to_one_it_did(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.hold = True
    strap.batches = [
        Batch(
            TOKEN_A,
            [
                event_content(EventId.DOUBLE_TAP, now - 30),
                # A later tap that was not pushed.
                event_content(EventId.DOUBLE_TAP, now - 10),
                record_content(now - 5, steps=3),
            ],
        )
    ]
    coordinator = await start(reading_entry())
    taps: list[dt.datetime] = []
    coordinator.async_add_double_tap_listener(taps.append)
    strap.send_event(EventId.DOUBLE_TAP, now - 30)
    assert len(taps) == 1

    strap.release()
    await wait_for(lambda: coordinator.state.last_sync is not None)
    assert strap.acknowledged == [TOKEN_A]
    assert taps[1:] == [moment(now - 10)]
    assert coordinator.state.counters["double_taps"] == 2


@pytest.mark.parametrize("wrist_known_at_the_start", [True, False])
async def test_the_stored_copies_of_pushed_events_do_not_flip_the_states_back(
    hass: HomeAssistant,
    network: SimNetwork,
    start: Start,
    wrist_known_at_the_start: bool,
) -> None:
    now = int(time.time())
    # Each of the three goes one way and, seconds later, back again.
    pushed = [
        (EventId.CHARGING_ON, now - 40),
        (EventId.POWERPACK_CONNECTED, now - 40),
        (EventId.WRIST_OFF, now - 30),
        (EventId.DOUBLE_TAP, now - 20),
        (EventId.CHARGING_OFF, now - 10),
        (EventId.POWERPACK_REMOVED, now - 8),
        (EventId.WRIST_ON, now - 5),
    ]
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.hold = True
    if not wrist_known_at_the_start:
        strap.failing.add(BODY_STATUS)
    strap.batches = [
        Batch(
            TOKEN_A,
            [
                *(event_content(event, stamp) for event, stamp in pushed),
                record_content(now - 4, steps=3),
            ],
        )
    ]
    coordinator = await start(reading_entry(live_heart_rate=True))
    taps: list[dt.datetime] = []
    coordinator.async_add_double_tap_listener(taps.append)

    # The events as the strap pushed them when they happened.
    for event, stamp in pushed:
        strap.send_event(event, stamp)
    strap.send_live_heart_rate(71)
    assert len(taps) == 1
    ended = {"worn": "on", "charging": "off", "powerpack_attached": "off"}
    assert event_states(hass) == ended
    changes = async_capture_events(hass, EVENT_STATE_CHANGED)

    # Then the same seven events come back with the stored records.
    strap.release()
    await wait_for(lambda: coordinator.state.last_sync is not None)
    await settle(hass)
    assert strap.acknowledged == [TOKEN_A]
    assert state_of(hass, "sensor", "steps") == "3"
    assert event_states(hass) == ended
    for sensor in EVENT_SENSORS:
        assert taken(changes, hass, sensor, "binary_sensor") == []
    assert state_of(hass, "sensor", "heart_rate") == "71"
    assert len(taps) == 1
    assert coordinator.state.counters["double_taps"] == 1


async def test_the_stored_copies_of_two_pushed_events_of_one_second_change_nothing(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    now = int(time.time())
    # The strap stamps its events to the second.
    stamp = now - 20
    events = [
        EventId.CHARGING_ON,
        EventId.POWERPACK_CONNECTED,
        EventId.WRIST_OFF,
        EventId.CHARGING_OFF,
        EventId.POWERPACK_REMOVED,
        EventId.WRIST_ON,
    ]
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.hold = True
    strap.failing.add(BODY_STATUS)
    strap.batches = [
        Batch(
            TOKEN_A,
            [
                *(event_content(event, stamp) for event in events),
                record_content(now - 5, steps=3),
            ],
        )
    ]
    coordinator = await start(reading_entry(live_heart_rate=True))
    # Pushed as they happened, all within one second.
    for event in events:
        strap.send_event(event, stamp)
    strap.send_live_heart_rate(71)
    ended = {"worn": "on", "charging": "off", "powerpack_attached": "off"}
    assert event_states(hass) == ended
    changes = async_capture_events(hass, EVENT_STATE_CHANGED)

    strap.release()
    await wait_for(lambda: coordinator.state.last_sync is not None)
    await settle(hass)
    assert strap.acknowledged == [TOKEN_A]
    assert state_of(hass, "sensor", "steps") == "3"
    # The copies were applied in the order the strap stored them, and ended
    # where the pushed events had: no sensor showed anything in between.
    assert event_states(hass) == ended
    for sensor in EVENT_SENSORS:
        assert taken(changes, hass, sensor, "binary_sensor") == []
    assert state_of(hass, "sensor", "heart_rate") == "71"


@pytest.mark.parametrize(
    ("key", "first", "then"),
    [
        ("charging", EventId.CHARGING_ON, EventId.CHARGING_OFF),
        ("powerpack_attached", EventId.POWERPACK_CONNECTED, EventId.POWERPACK_REMOVED),
    ],
)
async def test_the_stored_copy_of_a_pushed_event_does_nothing_after_the_clock_went_back(
    hass: HomeAssistant,
    network: SimNetwork,
    start: Start,
    key: str,
    first: int,
    then: int,
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.hold = True
    strap.batches = [
        Batch(TOKEN_A, [event_content(first, now - 40), record_content(now - 10)])
    ]
    coordinator = await start(reading_entry(live_heart_rate=True))
    strap.send_event(first, now - 40)
    # Pushed after it, by a strap whose clock had gone back.
    strap.send_event(then, now - 400)
    assert state_of(hass, "binary_sensor", key) == "off"

    strap.release()
    await wait_for(lambda: coordinator.state.last_sync is not None)
    await settle(hass)
    assert strap.acknowledged == [TOKEN_A]
    assert state_of(hass, "binary_sensor", key) == "off"


@pytest.mark.parametrize(
    ("age", "restored"),
    [(3, "on"), (int(STORED_EVENT_MAX_AGE) + 30, "unknown")],
    ids=["recent", "too old to say anything about now"],
)
async def test_after_a_reconnect_a_recent_stored_copy_brings_the_state_back(
    hass: HomeAssistant,
    network: SimNetwork,
    start: Start,
    age: int,
    restored: str,
) -> None:
    now = int(time.time())
    events = [
        event_content(EventId.CHARGING_ON, now - age),
        event_content(EventId.POWERPACK_CONNECTED, now - age),
    ]
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    coordinator = await start(reading_entry(live_heart_rate=True))
    await wait_for(lambda: coordinator.state.last_sync is not None)
    for content in events:
        strap.send(UUID_GEN5_EVENTS, content)
    assert state_of(hass, "binary_sensor", "charging") == "on"
    assert state_of(hass, "binary_sensor", "powerpack_attached") == "on"

    # The session ends before the stored copies were read. With it ends
    # what was known of the charger and the PowerPack.
    strap.batches = [Batch(TOKEN_A, [*events, record_content(now - 1, steps=3)])]
    strap.drop()
    await wait_for(lambda: coordinator.state.counters.get("history_batches") == 1)
    await wait_for(lambda: coordinator.state.connected)
    await settle(hass)
    assert strap.connections == 2
    assert strap.acknowledged == [TOKEN_A]
    # The copies say it again, if they are recent enough to.
    assert state_of(hass, "binary_sensor", "charging") == restored
    assert state_of(hass, "binary_sensor", "powerpack_attached") == restored


async def test_a_tap_pushed_in_one_session_does_not_fire_from_its_copy_in_the_next(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    now = int(time.time())
    tap = event_content(EventId.DOUBLE_TAP, now - 3)
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    coordinator = await start(reading_entry())
    await wait_for(lambda: coordinator.state.last_sync is not None)
    taps: list[dt.datetime] = []
    coordinator.async_add_double_tap_listener(taps.append)
    strap.send(UUID_GEN5_EVENTS, tap)
    assert len(taps) == 1

    # The session ends before the stored copy was read.
    strap.batches = [Batch(TOKEN_A, [tap, record_content(now - 1, steps=3)])]
    strap.drop()
    await wait_for(lambda: coordinator.state.counters.get("history_batches") == 1)
    await wait_for(lambda: coordinator.state.connected)
    await settle(hass)
    assert strap.connections == 2
    assert strap.acknowledged == [TOKEN_A]
    assert len(taps) == 1
    assert coordinator.state.counters["double_taps"] == 1


# --- Events the strap stored and did not push -------------------------------


@pytest.mark.parametrize("newest_first", [False, True])
async def test_stored_events_follow_the_newest_timestamp(
    hass: HomeAssistant, network: SimNetwork, start: Start, newest_first: bool
) -> None:
    now = int(time.time())
    events = [
        event_content(EventId.CHARGING_OFF, now - 200),
        event_content(EventId.POWERPACK_CONNECTED, now - 180),
        event_content(EventId.WRIST_ON, now - 150),
        event_content(EventId.CHARGING_ON, now - 100),
        event_content(EventId.POWERPACK_REMOVED, now - 80),
        event_content(EventId.WRIST_OFF, now - 50),
    ]
    if newest_first:
        events.reverse()
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    # A strap that does not say whether it is worn when the session opens.
    strap.failing.add(BODY_STATUS)
    strap.batches = [Batch(TOKEN_A, [*events, record_content(now - 40)])]
    coordinator = await start(reading_entry(live_heart_rate=True))
    await wait_for(lambda: coordinator.state.last_sync is not None)

    assert event_states(hass) == {
        "worn": "off",
        "charging": "on",
        "powerpack_attached": "off",
    }
    assert strap.acknowledged == [TOKEN_A]


async def test_a_stored_wrist_event_from_before_the_session_opened_does_nothing(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = [
        Batch(
            TOKEN_A,
            [
                event_content(EventId.WRIST_OFF, now - 30),
                event_content(EventId.CHARGING_ON, now - 30),
                event_content(EventId.POWERPACK_CONNECTED, now - 30),
                record_content(now - 5, steps=3),
            ],
        )
    ]
    coordinator = await start(reading_entry(live_heart_rate=True))
    await wait_for(lambda: coordinator.state.last_sync is not None)

    assert strap.acknowledged == [TOKEN_A]
    assert state_of(hass, "sensor", "steps") == "3"
    # The strap said that it is worn when the session opened, after the
    # event: the event has nothing newer to say. The session does not ask
    # whether the strap charges or has a PowerPack on: there the stored
    # events of the same second count.
    assert event_states(hass) == {
        "worn": "on",
        "charging": "on",
        "powerpack_attached": "on",
    }


async def test_a_stored_wrist_event_from_after_the_session_opened_counts(
    hass: HomeAssistant, network: SimNetwork, start: Start, clock: Clock
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.hold = True
    # Stamped half a minute after the session opens.
    strap.batches = [
        Batch(
            TOKEN_A,
            [event_content(EventId.WRIST_OFF, now + 30), record_content(now + 31)],
        )
    ]
    coordinator = await start(reading_entry(live_heart_rate=True))
    assert state_of(hass, "binary_sensor", "worn") == "on"

    # A minute into the session the records are read, right after a sample
    # of the live stream.
    clock.advance(60)
    strap.send_live_heart_rate(71)
    strap.release()
    await wait_for(lambda: coordinator.state.last_sync is not None)
    assert strap.acknowledged == [TOKEN_A]
    assert state_of(hass, "binary_sensor", "worn") == "off"
    # A stored event tells what was, not what is: the heart rate stays.
    assert state_of(hass, "sensor", "heart_rate") == "71"


@pytest.mark.parametrize(
    ("age", "applied"),
    [(int(STORED_EVENT_MAX_AGE) - 60, True), (int(STORED_EVENT_MAX_AGE) + 30, False)],
    ids=["recent", "too old to say anything about now"],
)
async def test_a_stored_event_counts_only_while_it_is_recent(
    hass: HomeAssistant,
    network: SimNetwork,
    start: Start,
    age: int,
    applied: bool,
) -> None:
    assert STORED_EVENT_MAX_AGE == 270.0
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.failing.add(BODY_STATUS)
    strap.batches = [
        Batch(
            TOKEN_A,
            [
                event_content(EventId.CHARGING_ON, now - age),
                event_content(EventId.POWERPACK_CONNECTED, now - age),
                event_content(EventId.WRIST_OFF, now - age),
                record_content(now - 5, steps=3),
            ],
        )
    ]
    coordinator = await start(reading_entry(live_heart_rate=True))
    await wait_for(lambda: coordinator.state.last_sync is not None)

    # The batch is read and acknowledged either way.
    assert strap.acknowledged == [TOKEN_A]
    assert state_of(hass, "sensor", "steps") == "3"
    if applied:
        assert event_states(hass) == {
            "worn": "off",
            "charging": "on",
            "powerpack_attached": "on",
        }
    else:
        assert event_states(hass) == dict.fromkeys(EVENT_SENSORS, "unknown")


async def test_stored_events_never_override_a_newer_pushed_event(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.hold = True
    strap.failing.add(BODY_STATUS)
    strap.batches = [
        Batch(
            TOKEN_A,
            [
                event_content(EventId.CHARGING_OFF, now - 30),
                event_content(EventId.POWERPACK_REMOVED, now - 30),
                event_content(EventId.WRIST_OFF, now - 30),
                record_content(now - 30, steps=3),
            ],
        )
    ]
    coordinator = await start(reading_entry(live_heart_rate=True))
    strap.send_event(EventId.CHARGING_ON, now)
    strap.send_event(EventId.POWERPACK_CONNECTED, now)
    strap.send_event(EventId.WRIST_ON, now)
    strap.send_live_heart_rate(71)
    assert event_states(hass) == dict.fromkeys(EVENT_SENSORS, "on")

    strap.release()
    await wait_for(lambda: coordinator.state.last_sync is not None)
    assert strap.acknowledged == [TOKEN_A]
    assert state_of(hass, "sensor", "steps") == "3"
    assert event_states(hass) == dict.fromkeys(EVENT_SENSORS, "on")
    assert state_of(hass, "sensor", "heart_rate") == "71"


async def test_a_stored_event_newer_than_the_pushed_one_is_applied(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.hold = True
    strap.failing.add(BODY_STATUS)
    strap.batches = [
        Batch(
            TOKEN_A,
            [
                event_content(EventId.CHARGING_OFF, now - 30),
                event_content(EventId.POWERPACK_REMOVED, now - 30),
                event_content(EventId.WRIST_OFF, now - 30),
                record_content(now - 30),
            ],
        )
    ]
    coordinator = await start(reading_entry(live_heart_rate=True))
    strap.send_event(EventId.CHARGING_ON, now - 60)
    strap.send_event(EventId.POWERPACK_CONNECTED, now - 60)
    strap.send_event(EventId.WRIST_ON, now - 60)
    strap.send_live_heart_rate(71)
    assert event_states(hass) == dict.fromkeys(EVENT_SENSORS, "on")

    strap.release()
    await wait_for(lambda: coordinator.state.last_sync is not None)
    assert event_states(hass) == dict.fromkeys(EVENT_SENSORS, "off")
    # Only a wrist-off the strap pushes as it happens clears the heart rate.
    assert state_of(hass, "sensor", "heart_rate") == "71"


async def test_a_pushed_event_counts_whatever_the_stored_ones_said(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    now = int(time.time())
    batch = Batch(
        TOKEN_A,
        [
            event_content(EventId.CHARGING_ON, now - 10),
            event_content(EventId.POWERPACK_CONNECTED, now - 10),
            event_content(EventId.WRIST_OFF, now - 10),
            event_content(EventId.DOUBLE_TAP, now - 10),
            record_content(now - 10, steps=3),
        ],
    )
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.hold = True
    strap.failing.add(BODY_STATUS)
    strap.batches = [batch]
    coordinator = await start(reading_entry(live_heart_rate=True))
    taps: list[dt.datetime] = []
    coordinator.async_add_double_tap_listener(taps.append)
    strap.release()
    await wait_for(lambda: coordinator.state.last_sync is not None)
    assert event_states(hass) == {
        "worn": "off",
        "charging": "on",
        "powerpack_attached": "on",
    }
    assert taps == [moment(now - 10)]

    # Pushed as they happen, with timestamps before those of the stored ones.
    strap.send_event(EventId.CHARGING_OFF, now - 500)
    strap.send_event(EventId.POWERPACK_REMOVED, now - 500)
    strap.send_event(EventId.WRIST_ON, now - 500)
    strap.send_event(EventId.DOUBLE_TAP, now - 500)
    assert event_states(hass) == {
        "worn": "on",
        "charging": "off",
        "powerpack_attached": "off",
    }
    assert len(taps) == 2

    # The stored tap does not fire again when the strap sends it once more.
    strap.batches = [batch]
    strap.drop()
    await wait_for(lambda: coordinator.state.counters["history_batches"] == 2)
    await wait_for(lambda: coordinator.state.connected)
    await settle(hass)
    assert strap.acknowledged == [TOKEN_A, TOKEN_A]
    assert len(taps) == 2
    assert coordinator.state.counters["double_taps"] == 2


@pytest.mark.parametrize("last", ["on", "off"])
async def test_two_stored_events_of_one_kind_in_one_second_both_count(
    hass: HomeAssistant, network: SimNetwork, start: Start, last: str
) -> None:
    now = int(time.time())
    # The strap stamps its events to the second.
    stamp = now - 20
    groups = [
        (EventId.CHARGING_OFF, EventId.POWERPACK_REMOVED, EventId.WRIST_OFF),
        (EventId.CHARGING_ON, EventId.POWERPACK_CONNECTED, EventId.WRIST_ON),
    ]
    if last == "off":
        groups.reverse()
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.failing.add(BODY_STATUS)
    strap.batches = [
        Batch(
            TOKEN_A,
            [
                *(event_content(event, stamp) for group in groups for event in group),
                record_content(now - 5),
            ],
        )
    ]
    coordinator = await start(reading_entry(live_heart_rate=True))
    await wait_for(lambda: coordinator.state.last_sync is not None)

    # The one the strap stored last stands.
    assert strap.acknowledged == [TOKEN_A]
    assert event_states(hass) == dict.fromkeys(EVENT_SENSORS, last)


@pytest.mark.usefixtures("settled_clock")
async def test_stored_events_stamped_in_the_future_are_ignored_and_block_nothing(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    now = int(time.time())
    future = now + 3600
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.hold = True
    strap.failing.add(BODY_STATUS)
    strap.batches = [
        # Stored while the clock of the strap was an hour ahead.
        Batch(
            TOKEN_A,
            [
                event_content(EventId.CHARGING_ON, future),
                event_content(EventId.POWERPACK_CONNECTED, future),
                event_content(EventId.WRIST_ON, future),
                event_content(EventId.DOUBLE_TAP, future),
                record_content(now - 60, steps=3),
            ],
        ),
        # Stored after the clock was set.
        Batch(
            TOKEN_B,
            [
                event_content(EventId.CHARGING_OFF, now - 20),
                event_content(EventId.POWERPACK_REMOVED, now - 20),
                event_content(EventId.WRIST_OFF, now - 20),
                event_content(EventId.DOUBLE_TAP, now - 20),
                record_content(now - 20, steps=4),
            ],
        ),
    ]
    taps: list[dt.datetime] = []
    seen: list[tuple[bytes, dict[str, str], int]] = []
    strap.on_acknowledge = lambda batch_token: seen.append(
        (batch_token, event_states(hass), len(taps))
    )
    coordinator = await start(reading_entry(live_heart_rate=True))
    coordinator.async_add_double_tap_listener(taps.append)
    strap.release()
    await wait_for(lambda: coordinator.state.last_sync is not None)

    # The first batch changed nothing, and did not stand in the way of the
    # stored events of the second. Events are applied with their batch,
    # before it is acknowledged.
    assert seen == [
        (TOKEN_A, dict.fromkeys(EVENT_SENSORS, "unknown"), 0),
        (TOKEN_B, dict.fromkeys(EVENT_SENSORS, "off"), 1),
    ]
    assert taps == [moment(now - 20)]
    assert strap.acknowledged == [TOKEN_A, TOKEN_B]

    # Nor in the way of what the strap pushes now.
    strap.send_event(EventId.CHARGING_ON, now)
    strap.send_event(EventId.POWERPACK_CONNECTED, now)
    strap.send_event(EventId.WRIST_ON, now)
    strap.send_event(EventId.DOUBLE_TAP, now)
    assert event_states(hass) == dict.fromkeys(EVENT_SENSORS, "on")
    assert len(taps) == 2
    assert coordinator.state.counters["double_taps"] == 2


@pytest.mark.usefixtures("settled_clock")
@pytest.mark.parametrize(
    ("ahead", "applied"),
    [(MAX_CLOCK_AHEAD - 60, True), (MAX_CLOCK_AHEAD + 180, False)],
    ids=["within what a clock may be ahead", "beyond it"],
)
async def test_the_clock_of_the_strap_may_be_a_little_ahead(
    hass: HomeAssistant,
    network: SimNetwork,
    start: Start,
    ahead: int,
    applied: bool,
) -> None:
    assert MAX_CLOCK_AHEAD == 120
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.hold = True
    strap.batches = [
        Batch(
            TOKEN_A,
            [
                event_content(EventId.CHARGING_ON, now + ahead),
                event_content(EventId.POWERPACK_CONNECTED, now + ahead),
                event_content(EventId.WRIST_OFF, now + ahead),
                event_content(EventId.DOUBLE_TAP, now + ahead),
                record_content(now - 5, steps=3),
            ],
        )
    ]
    coordinator = await start(reading_entry())
    taps: list[dt.datetime] = []
    coordinator.async_add_double_tap_listener(taps.append)
    strap.release()
    await wait_for(lambda: coordinator.state.last_sync is not None)

    assert strap.acknowledged == [TOKEN_A]
    if applied:
        assert event_states(hass) == {
            "worn": "off",
            "charging": "on",
            "powerpack_attached": "on",
        }
        assert taps == [moment(now + ahead)]
    else:
        assert event_states(hass) == {
            "worn": "on",
            "charging": "unknown",
            "powerpack_attached": "unknown",
        }
        assert taps == []


async def test_stored_battery_events_are_ignored(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = [
        Batch(
            TOKEN_A,
            [
                event_content(
                    EventId.BATTERY_LEVEL, now - 30, battery_tenths=123, millivolts=3500
                ),
                record_content(now - 30, steps=3),
            ],
        )
    ]
    coordinator = await start(reading_entry())
    await wait_for(lambda: coordinator.state.last_sync is not None)

    assert state_of(hass, "sensor", "steps") == "3"
    assert state_of(hass, "sensor", "battery") == "87.1"
    assert state_of(hass, "sensor", "battery_voltage") == "unknown"
    assert coordinator.state.battery_voltage is None
    assert strap.acknowledged == [TOKEN_A]


@pytest.mark.parametrize(
    "age", [3600, int(DOUBLE_TAP_MAX_AGE) + 10], ids=["an hour", "just too old"]
)
async def test_a_stale_stored_double_tap_does_not_fire(
    hass: HomeAssistant, network: SimNetwork, start: Start, age: int
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.hold = True
    strap.batches = [
        Batch(
            TOKEN_A,
            [event_content(EventId.DOUBLE_TAP, now - age), record_content(now - 5)],
        )
    ]
    coordinator = await start(reading_entry())
    taps: list[dt.datetime] = []
    coordinator.async_add_double_tap_listener(taps.append)
    strap.release()
    await wait_for(lambda: coordinator.state.last_sync is not None)

    assert strap.acknowledged == [TOKEN_A]
    assert taps == []
    assert "double_taps" not in coordinator.state.counters
    assert state_of(hass, "event", "double_tap") == "unknown"


async def test_a_recent_stored_double_tap_fires_once_even_if_the_batch_comes_again(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    now = int(time.time())
    tapped = now - int(DOUBLE_TAP_MAX_AGE) + 60
    batch = Batch(
        TOKEN_A,
        [event_content(EventId.DOUBLE_TAP, tapped), record_content(now - 5, steps=8)],
    )
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.hold = True
    strap.batches = [batch]
    coordinator = await start(reading_entry())
    taps: list[dt.datetime] = []
    coordinator.async_add_double_tap_listener(taps.append)
    strap.release()
    await wait_for(lambda: coordinator.state.last_sync is not None)

    assert strap.acknowledged == [TOKEN_A]
    # The event carries the time of the tap, not the time it was read.
    assert taps == [moment(tapped)]
    state = hass.states.get(entity_id(hass, "event", "double_tap"))
    assert state is not None
    assert state.attributes["event_type"] == "double_tap"
    assert state.attributes["tapped_at"] == taps[0].isoformat()
    assert coordinator.state.counters["double_taps"] == 1

    # The strap offers the same batch again, in the next session.
    strap.batches = [batch]
    strap.drop()
    await wait_for(lambda: coordinator.state.counters["history_batches"] == 2)
    await wait_for(lambda: coordinator.state.connected)
    await settle(hass)
    assert strap.acknowledged == [TOKEN_A, TOKEN_A]
    assert len(taps) == 1
    assert coordinator.state.counters["double_taps"] == 1
    again = hass.states.get(entity_id(hass, "event", "double_tap"))
    assert again is not None
    assert again.state == state.state


async def test_two_recent_stored_double_taps_fire_one_event_each(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.hold = True
    strap.batches = [
        Batch(
            TOKEN_A,
            [
                event_content(EventId.DOUBLE_TAP, now - 20),
                event_content(EventId.DOUBLE_TAP, now - 3600),
                event_content(EventId.DOUBLE_TAP, now - 40),
                record_content(now - 5),
            ],
        )
    ]
    coordinator = await start(reading_entry())
    taps: list[dt.datetime] = []
    coordinator.async_add_double_tap_listener(taps.append)
    strap.release()
    await wait_for(lambda: coordinator.state.last_sync is not None)

    assert taps == [moment(now - 40), moment(now - 20)]


async def test_a_stored_wrist_off_leaves_the_heart_rate_of_a_record_alone(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.failing.add(BODY_STATUS)
    strap.batches = [
        Batch(
            TOKEN_A,
            [
                event_content(EventId.WRIST_ON, now - 60),
                record_content(now - 30, heart_rate=62),
                # After the record, and the last word on the wrist.
                event_content(EventId.WRIST_OFF, now - 20),
            ],
        )
    ]
    coordinator = await start(reading_entry(live_heart_rate=False))
    await wait_for(lambda: coordinator.state.last_sync is not None)

    assert strap.acknowledged == [TOKEN_A]
    assert state_of(hass, "binary_sensor", "worn") == "off"
    assert state_of(hass, "sensor", "heart_rate") == "62"


# --- Markers and frames out of place ---------------------------------------


async def test_an_end_marker_without_a_start_stops_the_transfer_at_once(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.script = [
        # The end of a batch that never started, with a record before it.
        record_content(now, steps=9001),
        end_marker(TOKEN_STRAY),
        # A whole batch after it, and the end of the transfer.
        START_MARKER,
        record_content(now - 50, steps=321),
        end_marker(TOKEN_A),
        COMPLETE_MARKER,
    ]
    coordinator = await start(reading_entry())
    await wait_for(lambda: ABORT in strap.commands)
    await settle(hass)

    # The strap waits for an acknowledgement that must not be given: it is
    # told to stop, and nothing that came after is looked at.
    assert transfer_commands(strap) == [ASK_RANGE, ASK_RECORDS, ABORT]
    assert strap.acknowledged == []
    assert coordinator.state.steps is None
    assert state_of(hass, "sensor", "steps") == "unknown"
    assert coordinator.state.last_sync is None
    assert coordinator.state.counters == {"sessions": 1}
    assert coordinator.state.connected
    assert strap.connections == 1


async def test_a_second_end_marker_for_a_batch_is_passed_over(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.script = [
        START_MARKER,
        record_content(now - 50, steps=321),
        end_marker(TOKEN_A),
        # The same end once more, as a strap sends it while it waits.
        end_marker(TOKEN_A),
        START_MARKER,
        record_content(now - 40, steps=322),
        end_marker(TOKEN_B),
        end_marker(TOKEN_B),
        end_marker(TOKEN_B),
        COMPLETE_MARKER,
    ]
    coordinator = await start(reading_entry())
    await wait_for(lambda: coordinator.state.last_sync is not None)
    await settle(hass)

    # Neither is acknowledged twice, and the transfer goes on.
    assert transfer_commands(strap) == [
        ASK_RANGE,
        ASK_RECORDS,
        acknowledgement(TOKEN_A),
        acknowledgement(TOKEN_B),
    ]
    assert strap.acknowledged == [TOKEN_A, TOKEN_B]
    assert state_of(hass, "sensor", "steps") == "322"
    assert coordinator.state.counters == {
        "sessions": 1,
        "history_records": 2,
        "history_batches": 2,
    }


async def test_an_end_marker_that_crosses_its_acknowledgement_is_passed_over(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = [
        Batch(TOKEN_A, [record_content(now - 50, steps=321)]),
        Batch(TOKEN_B, [record_content(now - 40, steps=322)]),
    ]
    # The strap repeats the end of a batch while the acknowledgement of it is
    # on its way.
    strap.on_acknowledge = lambda batch_token: strap.send(
        UUID_GEN5_DATA, end_marker(batch_token)
    )
    coordinator = await start(reading_entry())
    await wait_for(lambda: coordinator.state.last_sync is not None)
    await settle(hass)

    assert transfer_commands(strap) == [
        ASK_RANGE,
        ASK_RECORDS,
        acknowledgement(TOKEN_A),
        acknowledgement(TOKEN_B),
    ]
    assert strap.batches == []
    assert state_of(hass, "sensor", "steps") == "322"


async def test_the_end_of_another_batch_without_a_start_is_not_passed_over(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    # The start of the second batch did not arrive. Its end follows the one
    # that was acknowledged, and is not a repeat of it.
    strap.script = [
        START_MARKER,
        record_content(now - 50, steps=321),
        end_marker(TOKEN_A),
        record_content(now - 40, steps=322),
        end_marker(TOKEN_B),
        COMPLETE_MARKER,
    ]
    coordinator = await start(reading_entry())
    await wait_for(
        lambda: coordinator.state.last_sync is not None or ABORT in strap.commands
    )
    await settle(hass)

    assert transfer_commands(strap) == [
        ASK_RANGE,
        ASK_RECORDS,
        acknowledgement(TOKEN_A),
        ABORT,
    ]
    assert strap.acknowledged == [TOKEN_A]
    assert coordinator.state.last_sync is None
    assert state_of(hass, "sensor", "steps") == "321"


async def test_a_repeated_end_is_passed_over_for_twenty_seconds(
    hass: HomeAssistant, network: SimNetwork, start: Start, clock: Clock
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.script = [
        START_MARKER,
        record_content(now - 50, steps=321),
        end_marker(TOKEN_A),
    ]
    # The answer to the acknowledgement takes five seconds. They do not count.
    strap.on_acknowledge = lambda _token: clock.advance(5)
    coordinator = await start(reading_entry())
    await wait_for(lambda: coordinator.state.counters.get("history_batches") == 1)

    for seconds in (10, 9):
        clock.advance(seconds)
        strap.send(UUID_GEN5_DATA, end_marker(TOKEN_A))
        await settle(hass)
        assert ABORT not in strap.commands
    clock.advance(1.5)
    strap.send(UUID_GEN5_DATA, end_marker(TOKEN_A))
    await wait_for(lambda: ABORT in strap.commands)
    assert strap.acknowledged == [TOKEN_A]


@pytest.mark.usefixtures("impatient_transfers")
async def test_a_strap_that_keeps_repeating_an_acknowledged_end_is_told_to_stop(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.script = [
        START_MARKER,
        record_content(now - 50, steps=321),
        end_marker(TOKEN_A),
    ]
    coordinator = await start(reading_entry())
    await wait_for(lambda: strap.acknowledged == [TOKEN_A])
    # It does not take the acknowledgement. Its repeats must not keep the
    # transfer going for ever: they are never far enough apart for silence.
    for _ in range(200):
        if ABORT in strap.commands:
            break
        strap.send(UUID_GEN5_DATA, end_marker(TOKEN_A))
        await asyncio.sleep(0.01)
    await settle(hass)

    assert transfer_commands(strap) == [
        ASK_RANGE,
        ASK_RECORDS,
        acknowledgement(TOKEN_A),
        ABORT,
    ]
    assert strap.acknowledged == [TOKEN_A]
    # The batch that was acknowledged is shown.
    assert state_of(hass, "sensor", "steps") == "321"
    assert coordinator.state.last_sync is None


@pytest.mark.usefixtures("frequent_transfers")
async def test_the_end_of_a_batch_from_an_earlier_transfer_is_not_acknowledged(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.stall = 0
    strap.batches = [Batch(TOKEN_A, [record_content(now - 5, steps=321)])]
    coordinator = await start(reading_entry())
    assert ("start", b"") in strap.journal

    # In the next transfer the strap sends the end that was missing, and no
    # start. First it ends the transfer without having ended the batch.
    strap.script = [end_marker(TOKEN_A), COMPLETE_MARKER]
    strap.send(UUID_GEN5_DATA, COMPLETE_MARKER)
    await wait_for(lambda: coordinator.state.last_sync is not None)
    assert strap.acknowledged == []
    assert coordinator.state.steps is None

    await wait_for(lambda: ABORT in strap.commands)
    await settle(hass)
    assert transfer_commands(strap)[:5] == [
        ASK_RANGE,
        ASK_RECORDS,
        ASK_RANGE,
        ASK_RECORDS,
        ABORT,
    ]
    assert ACKNOWLEDGE_HISTORY not in numbers(strap)
    assert strap.acknowledged == []
    assert coordinator.state.steps is None
    assert "history_batches" not in coordinator.state.counters
    assert strap.connections == 1


async def test_a_batch_cut_short_by_the_complete_marker_is_not_acknowledged(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.script = [
        START_MARKER,
        record_content(now - 5, steps=321),
        COMPLETE_MARKER,
        end_marker(TOKEN_A),
    ]
    coordinator = await start(reading_entry())
    await wait_for(lambda: coordinator.state.last_sync is not None)
    await settle(hass)

    assert transfer_commands(strap) == [ASK_RANGE, ASK_RECORDS]
    assert strap.acknowledged == []
    assert coordinator.state.steps is None
    assert state_of(hass, "sensor", "steps") == "unknown"
    assert coordinator.state.counters == {"sessions": 1}


async def test_a_batch_whose_start_marker_did_not_arrive_is_not_acknowledged(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.script = [
        Lost(START_MARKER),
        record_content(now - 5, steps=321),
        end_marker(TOKEN_A),
        COMPLETE_MARKER,
    ]
    coordinator = await start(reading_entry())
    await wait_for(lambda: ABORT in strap.commands)
    await settle(hass)

    assert transfer_commands(strap) == [ASK_RANGE, ASK_RECORDS, ABORT]
    assert strap.acknowledged == []
    assert coordinator.state.steps is None
    assert coordinator.state.counters == {"sessions": 1}
    assert coordinator.diagnostics()["link"]["rejected_frames"] == 1


async def test_a_marker_of_another_kind_ends_the_batch_without_an_acknowledgement(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.script = [
        START_MARKER,
        record_content(now - 5, steps=321),
        marker_content(9),
        end_marker(TOKEN_A),
        COMPLETE_MARKER,
    ]
    coordinator = await start(reading_entry())
    await wait_for(lambda: ABORT in strap.commands)
    await settle(hass)

    assert transfer_commands(strap) == [ASK_RANGE, ASK_RECORDS, ABORT]
    assert strap.acknowledged == []
    assert coordinator.state.steps is None
    assert coordinator.state.counters == {"sessions": 1}


async def test_a_second_start_marker_starts_the_batch_over(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.script = [
        START_MARKER,
        record_content(now - 9, steps=111),
        record_content(now - 8, steps=112),
        # The strap starts the batch again and sends it in one piece.
        START_MARKER,
        record_content(now - 5, steps=321),
        end_marker(TOKEN_A, 1),
        COMPLETE_MARKER,
    ]
    coordinator = await start(reading_entry())
    await wait_for(lambda: coordinator.state.last_sync is not None)

    # What came before the second start is not part of the batch: the one
    # frame its end marker speaks of is the one after it.
    assert strap.acknowledged == [TOKEN_A]
    assert state_of(hass, "sensor", "steps") == "321"
    assert coordinator.state.counters == {
        "sessions": 1,
        "history_records": 1,
        "history_batches": 1,
    }


async def test_an_end_marker_too_short_to_be_read_is_passed_over(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.script = [
        START_MARKER,
        record_content(now - 5, steps=321),
        # No room for the number of frames and the token.
        end_marker(TOKEN_STRAY)[:9],
        end_marker(TOKEN_A),
        COMPLETE_MARKER,
    ]
    coordinator = await start(reading_entry())
    await wait_for(lambda: coordinator.state.last_sync is not None)

    assert transfer_commands(strap) == [
        ASK_RANGE,
        ASK_RECORDS,
        acknowledgement(TOKEN_A),
    ]
    assert strap.acknowledged == [TOKEN_A]
    assert state_of(hass, "sensor", "steps") == "321"


async def test_frames_outside_a_batch_are_ignored(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.script = [
        # Before the first batch.
        record_content(now, steps=9001),
        event_content(EventId.CHARGING_ON, now),
        START_MARKER,
        record_content(now - 50, steps=321),
        end_marker(TOKEN_A),
        # Between two batches.
        record_content(now, steps=9002),
        event_content(EventId.WRIST_OFF, now),
        event_content(EventId.POWERPACK_CONNECTED, now),
        START_MARKER,
        record_content(now - 40, steps=322),
        end_marker(TOKEN_B),
        # After the last one.
        record_content(now, steps=9003),
        event_content(EventId.DOUBLE_TAP, now),
        COMPLETE_MARKER,
    ]
    coordinator = await start(reading_entry())
    await wait_for(lambda: coordinator.state.last_sync is not None)
    await settle(hass)

    assert strap.acknowledged == [TOKEN_A, TOKEN_B]
    assert state_of(hass, "sensor", "steps") == "322"
    assert coordinator.state.last_record == moment(now - 40)
    assert event_states(hass) == {
        "worn": "on",
        "charging": "unknown",
        "powerpack_attached": "unknown",
    }
    assert state_of(hass, "event", "double_tap") == "unknown"
    assert coordinator.state.counters == {
        "sessions": 1,
        "history_batches": 2,
        "history_records": 2,
    }

    # And once the transfer is over.
    strap.send(UUID_GEN5_DATA, record_content(now, steps=9004))
    strap.send(UUID_GEN5_DATA, event_content(EventId.CHARGING_ON, now))
    await settle(hass)
    assert state_of(hass, "sensor", "steps") == "322"
    assert state_of(hass, "binary_sensor", "charging") == "unknown"
    assert coordinator.state.counters["history_records"] == 2


async def test_a_batch_nothing_asked_for_is_not_acknowledged(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = [Batch(TOKEN_A, [record_content(now - 50, steps=321)])]
    coordinator = await start(reading_entry())
    await wait_for(lambda: coordinator.state.last_sync is not None)
    assert strap.acknowledged == [TOKEN_A]
    commands = list(strap.commands)

    # The transfer is over. The strap sends another batch by itself.
    send_batch(strap, Batch(TOKEN_B, [record_content(now, steps=9001)]))
    strap.send(UUID_GEN5_DATA, COMPLETE_MARKER)
    await settle(hass)
    assert strap.commands == commands
    assert strap.acknowledged == [TOKEN_A]
    assert state_of(hass, "sensor", "steps") == "321"
    assert coordinator.state.counters["history_batches"] == 1


async def test_an_end_marker_that_arrives_while_the_records_are_asked_for_stops_it(
    hass: HomeAssistant, network: SimNetwork, start: Start, clock: Clock
) -> None:
    now = int(time.time())
    batch = Batch(TOKEN_A, [record_content(now - 5, steps=321)])
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = [batch]
    # A strap that waits for an acknowledgement sends the end marker of its
    # batch again every few seconds. Here one of them arrives when the next
    # request for the records is written and the strap does not have it yet.
    strap.before_request = lambda: strap.send(UUID_GEN5_DATA, end_marker(TOKEN_A))
    coordinator = await start(reading_entry())
    await wait_for(lambda: ABORT in strap.commands)
    await settle(hass)

    # It is the end of a batch whose start this transfer has not seen. The
    # batch the strap then sent from its start is not looked at.
    assert strap.journal[-5:] == [
        ("broken", TOKEN_A),
        ("transfer", b""),
        ("start", b""),
        ("end", TOKEN_A),
        ("abort", b""),
    ]
    assert transfer_commands(strap) == [ASK_RANGE, ASK_RECORDS, ABORT]
    assert strap.acknowledged == []
    assert strap.batches == [batch]
    assert coordinator.state.steps is None
    assert coordinator.state.counters == {"sessions": 1}

    # The next transfer reads it.
    clock.advance(HISTORY_INTERVAL + 1)
    await wait_for(lambda: coordinator.state.last_sync is not None)
    assert strap.acknowledged == [TOKEN_A]
    assert state_of(hass, "sensor", "steps") == "321"


async def test_a_whole_batch_that_arrives_while_the_records_are_asked_for_is_taken(
    hass: HomeAssistant, network: SimNetwork, start: Start, audit: Audit
) -> None:
    # The journal counts a transfer from the moment the strap has the
    # request, and would call this batch one that nothing asked for.
    audit.journal = False
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = [Batch(TOKEN_A, [record_content(now - 5, steps=321)])]
    early = Batch(TOKEN_STRAY, [record_content(now - 50, steps=9001)])
    # A whole batch arrives when the request for the records is written and
    # the strap does not have it yet.
    strap.before_request = lambda: send_batch(strap, early)
    coordinator = await start(reading_entry())
    await wait_for(lambda: coordinator.state.last_sync is not None)
    await settle(hass)

    # The markers of a transfer are collected from before the request is
    # written: nothing can tell a strap that answered fast from one that was
    # sending already. The batch is whole by its own count and is
    # acknowledged with its own token, like the one after it.
    assert strap.journal[:5] == [
        ("session", b""),
        ("start", b""),
        ("end", TOKEN_STRAY),
        ("transfer", b""),
        ("start", b""),
    ]
    assert transfer_commands(strap) == [
        ASK_RANGE,
        ASK_RECORDS,
        acknowledgement(TOKEN_STRAY),
        acknowledgement(TOKEN_A),
    ]
    assert strap.acknowledged == [TOKEN_STRAY, TOKEN_A]
    assert coordinator.state.counters == {
        "sessions": 1,
        "history_records": 2,
        "history_batches": 2,
    }
    # The newest record of the two is shown.
    assert state_of(hass, "sensor", "steps") == "321"


# --- A batch that does not arrive whole ------------------------------------


@pytest.mark.parametrize("fault", ["announced", "damaged", "cut", "surplus"])
async def test_a_batch_that_did_not_arrive_whole_is_not_acknowledged(
    hass: HomeAssistant,
    network: SimNetwork,
    start: Start,
    clock: Clock,
    fault: str,
) -> None:
    now = int(time.time())
    events = [
        event_content(EventId.CHARGING_ON, now - 20),
        event_content(EventId.DOUBLE_TAP, now - 20),
    ]
    records = [
        record_content(now - 30 + index, steps=100 + index, skin_raw=3310)
        for index in range(3)
    ]
    whole = Batch(TOKEN_A, [*events, *records])
    if fault == "announced":
        # The strap sent six frames, and five arrived.
        broken = Batch(TOKEN_A, list(whole.contents), announced=6)
    elif fault == "damaged":
        # The strap sent five frames, and one arrived with a wrong checksum.
        broken = Batch(TOKEN_A, [*events, records[0], Lost(records[1]), records[2]])
    elif fault == "cut":
        # The strap sent five frames, and a piece of one did not arrive.
        broken = Batch(TOKEN_A, [*events, records[0], Cut(records[1]), records[2]])
    else:
        # More frames arrived than the strap says it sent.
        broken = Batch(TOKEN_A, list(whole.contents), announced=4)
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.hold = True
    strap.batches = [broken]
    coordinator = await start(reading_entry())
    taps: list[dt.datetime] = []
    coordinator.async_add_double_tap_listener(taps.append)
    strap.release()
    await wait_for(lambda: numbers(strap).count(ABORT_HISTORY) == ATTEMPTS)
    await settle(hass)

    # No acknowledgement, however often the strap sends it: the same frames
    # are missing every time. The strap is told to stop, and keeps the batch.
    assert transfer_commands(strap) == [ASK_RANGE, ASK_RECORDS, *GIVEN_UP]
    assert strap.acknowledged == []
    assert strap.batches == [broken]
    assert coordinator.state.counters == {
        "sessions": 1,
        "history_incomplete_batches": ATTEMPTS,
    }
    rejected = ATTEMPTS if fault in ("damaged", "cut") else 0
    assert coordinator.diagnostics()["link"]["rejected_frames"] == rejected
    # Nothing of it is shown, and its events were not applied.
    assert coordinator.state.steps is None
    assert coordinator.state.skin_temperature is None
    assert coordinator.state.last_record is None
    assert state_of(hass, "sensor", "steps") == "unknown"
    assert state_of(hass, "binary_sensor", "charging") == "unknown"
    assert taps == []
    assert coordinator.state.last_sync is None
    assert coordinator.state.connected
    assert strap.connections == 1

    # The next time, the strap sends the batch from its start, and whole.
    strap.batches = [whole]
    clock.advance(HISTORY_INTERVAL + 1)
    await wait_for(lambda: coordinator.state.last_sync is not None)
    assert transfer_commands(strap) == [
        ASK_RANGE,
        ASK_RECORDS,
        *GIVEN_UP,
        ASK_RANGE,
        ASK_RECORDS,
        acknowledgement(TOKEN_A),
    ]
    assert strap.acknowledged == [TOKEN_A]
    assert strap.batches == []
    assert coordinator.state.counters == {
        "sessions": 1,
        "history_incomplete_batches": ATTEMPTS,
        "history_records": 3,
        "history_batches": 1,
        "double_taps": 1,
    }
    assert state_of(hass, "sensor", "steps") == "102"
    assert state_of(hass, "sensor", "skin_temperature") == "33.1"
    assert state_of(hass, "binary_sensor", "charging") == "on"
    assert taps == [moment(now - 20)]


async def test_an_incomplete_batch_stops_the_transfer_behind_the_batches_before_it(
    hass: HomeAssistant, network: SimNetwork, start: Start, clock: Clock
) -> None:
    now = int(time.time())
    first, second, third = three_batches(now)
    broken = Batch(TOKEN_B, list(second.contents), announced=2)
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = [first, broken, third]
    coordinator = await start(reading_entry())
    await wait_for(lambda: numbers(strap).count(ABORT_HISTORY) == ATTEMPTS)
    await settle(hass)

    assert transfer_commands(strap) == [
        ASK_RANGE,
        ASK_RECORDS,
        acknowledgement(TOKEN_A),
        *GIVEN_UP,
    ]
    assert strap.acknowledged == [TOKEN_A]
    # The strap still has the batch that was incomplete and the one after.
    assert strap.batches == [broken, third]
    assert state_of(hass, "sensor", "steps") == "100"
    assert coordinator.state.counters == {
        "sessions": 1,
        "history_records": 1,
        "history_batches": 1,
        "history_incomplete_batches": ATTEMPTS,
    }
    assert coordinator.state.last_sync is None

    strap.batches = [second, third]
    clock.advance(HISTORY_INTERVAL + 1)
    await wait_for(lambda: coordinator.state.last_sync is not None)
    assert strap.acknowledged == [TOKEN_A, TOKEN_B, TOKEN_C]
    assert state_of(hass, "sensor", "steps") == "300"
    assert coordinator.state.counters["history_incomplete_batches"] == ATTEMPTS
    assert coordinator.state.counters["history_batches"] == 3


async def test_a_strap_that_is_back_shows_nothing_old_until_it_has_caught_up(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = [
        Batch(TOKEN_A, [record_content(now - 900, steps=43, skin_raw=3310)])
    ]
    coordinator = await start(reading_entry())
    await wait_for(lambda: coordinator.state.last_sync is not None)
    await settle(hass)
    assert state_of(hass, "sensor", "steps") == "43"
    assert state_of(hass, "sensor", "skin_temperature") == "33.1"

    # The strap goes away, and is back with the records of the time away,
    # which take a moment to arrive.
    changes = async_capture_events(hass, EVENT_STATE_CHANGED)
    strap.hold = True
    strap.batches = [
        Batch(TOKEN_B, [record_content(now - 600 + 60 * minute, steps=100 * minute)])
        for minute in range(1, 8)
    ]
    strap.drop()
    await wait_for(
        lambda: strap.connections == 2 and strap.commands[-1:] == [ASK_RECORDS]
    )
    await settle(hass)
    assert coordinator.state.connected
    # Not what it said before it left: that would stand in the history
    # after the values of the time away, a step count falling and rising.
    assert state_of(hass, "sensor", "steps") == "unknown"
    assert state_of(hass, "sensor", "skin_temperature") == "unknown"
    assert state_of(hass, "sensor", "activity") == "unknown"

    strap.release()
    await wait_for(lambda: coordinator.state.steps == 700)
    await settle(hass)
    assert taken(changes, hass, "steps") == ["unavailable", "unknown", "700"]
    assert coordinator._held == {}


async def test_a_strap_that_is_back_with_nothing_newer_shows_what_it_showed(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = [
        Batch(
            TOKEN_A,
            [record_content(now - 30, steps=43, skin_raw=3310, activity=1)],
        )
    ]
    coordinator = await start(reading_entry())
    await wait_for(lambda: coordinator.state.last_sync is not None)
    await settle(hass)
    synced = coordinator.state.last_sync

    # Off the wrist a strap stores no records: it is back with none.
    changes = async_capture_events(hass, EVENT_STATE_CHANGED)
    strap.batches = []
    strap.drop()
    await wait_for(lambda: coordinator.state.last_sync != synced)
    await settle(hass)

    assert strap.connections == 2
    assert taken(changes, hass, "steps") == ["unavailable", "unknown", "43"]
    assert state_of(hass, "sensor", "skin_temperature") == "33.1"
    assert state_of(hass, "sensor", "activity") == "walk"
    assert coordinator._held == {}


async def test_what_a_strap_showed_stays_aside_while_its_records_do_not_arrive(
    hass: HomeAssistant, network: SimNetwork, start: Start, clock: Clock
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = [Batch(TOKEN_A, [record_content(now - 900, steps=43)])]
    coordinator = await start(reading_entry())
    await wait_for(lambda: coordinator.state.last_sync is not None)
    await settle(hass)

    # Back, with a batch of which a frame is lost every time it is sent.
    newer = [record_content(now - 60 + index, index=index) for index in range(3)]
    strap.batches = [Batch(TOKEN_B, newer, lost=[{1} for _ in range(ATTEMPTS)])]
    strap.drop()
    await wait_for(lambda: numbers(strap).count(ABORT_HISTORY) == ATTEMPTS)
    await settle(hass)
    # The transfer was given up. The strap has more, so the old count is
    # still not shown.
    assert state_of(hass, "sensor", "steps") == "unknown"
    assert coordinator._held["steps"] == 43

    # The next transfer brings the batch whole.
    clock.advance(HISTORY_INTERVAL + 1)
    await wait_for(lambda: strap.acknowledged[-1:] == [TOKEN_B])
    await wait_for(lambda: coordinator.state.steps is not None)
    await settle(hass)
    assert state_of(hass, "sensor", "steps") == str(coordinator.state.steps)
    assert coordinator.state.last_record == moment(now - 58)
    assert coordinator._held == {}


async def test_a_transfer_that_stops_hours_short_of_now_shows_nothing(
    hass: HomeAssistant, network: SimNetwork, start: Start, clock: Clock
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    # Hours of records, of which the first quarter of an hour of reading
    # brings the oldest part.
    strap.batches = [
        Batch(TOKEN_A, [record_content(now - 30_000, steps=100, oxygen=95)]),
        Batch(TOKEN_B, [record_content(now - 20_000, steps=200)]),
        Batch(TOKEN_C, [record_content(now - 10, steps=300)]),
    ]

    def _take_long(batch_token: bytes) -> None:
        if batch_token == TOKEN_A:
            clock.advance(HISTORY_MAX_DURATION + 1)

    strap.on_acknowledge = _take_long
    changes = async_capture_events(hass, EVENT_STATE_CHANGED)
    coordinator = await start(reading_entry())
    await wait_for(lambda: ABORT in strap.commands)
    await settle(hass)
    assert strap.acknowledged == [TOKEN_A, TOKEN_B]
    assert state_of(hass, "sensor", "steps") == "unknown"
    assert state_of(hass, "sensor", "heart_rate") == "unknown"

    clock.advance(HISTORY_INTERVAL + 1)
    await wait_for(lambda: coordinator.state.last_sync is not None)
    await settle(hass)
    # No sensor went through a value that was hours old.
    assert taken(changes, hass, "steps")[-1] == "300"
    assert not {"100", "200"} & set(taken(changes, hass, "steps"))
    assert not {"95"} & set(taken(changes, hass, "blood_oxygen"))


async def test_what_a_stopped_transfer_brought_is_shown_if_there_is_nothing_newer(
    hass: HomeAssistant, network: SimNetwork, start: Start, clock: Clock
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = [Batch(TOKEN_A, [record_content(now - 20_000, steps=200)])]
    strap.hold_complete = True
    with patch("custom_components.whoop_ble.coordinator.HISTORY_IDLE_TIMEOUT", 0.05):
        coordinator = await start(reading_entry())
        await wait_for(lambda: ABORT in strap.commands)
        await settle(hass)
    assert state_of(hass, "sensor", "steps") == "unknown"

    strap.hold_complete = False
    clock.advance(HISTORY_INTERVAL + 1)
    await wait_for(lambda: coordinator.state.last_sync is not None)
    await settle(hass)
    assert state_of(hass, "sensor", "steps") == "200"


async def test_a_transfer_that_stops_hours_short_of_now_holds_the_stage_back(
    hass: HomeAssistant, network: SimNetwork, start: Start, clock: Clock
) -> None:
    now = int(time.time())
    first = now - 6 * 3600
    first -= first % 600
    # What arrives ends five hours ago, in the middle of deep sleep.
    records = night(first, [lying_still(15), light(30), deep(30)])
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = in_batches(contents(records))
    strap.hold_complete = True
    with patch("custom_components.whoop_ble.coordinator.HISTORY_IDLE_TIMEOUT", 0.05):
        coordinator = await start(reading_entry())
        await wait_for(lambda: ABORT in strap.commands, timeout=60)
        await settle(hass)
    assert strap.batches == []
    assert coordinator.sleep is not None
    assert coordinator.sleep.current_stage == "deep"
    assert state_of(hass, "sensor", "sleep_stage") == "unknown"

    # The next transfer catches up: the wearer walks about.
    strap.hold_complete = False
    strap.batches = [Batch(TOKEN_B, [record_content(now - 1)])]
    clock.advance(HISTORY_INTERVAL + 1)
    await wait_for(lambda: coordinator.state.last_sync is not None)
    await settle(hass)
    assert state_of(hass, "sensor", "sleep_stage") == "unknown"
    assert state_of(hass, "sensor", "rest_state") == "wake"


async def test_a_strap_that_is_back_does_not_show_the_stage_it_left_with(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    now = int(time.time())
    first = now - 76 * 60
    first -= first % 600
    records = night(first, [lying_still(15), light(30), deep(30)])
    records = [record for record in records if record.timestamp < now - 5]
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = in_batches(contents(records))
    coordinator = await start(reading_entry())
    await wait_for(lambda: coordinator.state.last_sync is not None, timeout=60)
    await settle(hass)
    assert state_of(hass, "sensor", "sleep_stage") == "deep"

    strap.hold = True
    strap.batches = [Batch(TOKEN_B, [record_content(now - 1)])]
    strap.drop()
    await wait_for(
        lambda: strap.connections == 2 and strap.commands[-1:] == [ASK_RECORDS]
    )
    await settle(hass)
    assert state_of(hass, "sensor", "sleep_stage") == "unknown"


def six_frames(now: int) -> list[bytes]:
    """Return the frames of a batch: two events and four records."""
    return [
        event_content(EventId.CHARGING_ON, now - 20),
        event_content(EventId.WRIST_ON, now - 18),
        *(
            record_content(now - 30 + index, index=index, steps=100 + index)
            for index in range(4)
        ),
    ]


async def test_a_batch_that_loses_other_frames_each_time_is_pieced_together(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    now = int(time.time())
    # As through a Bluetooth proxy: of six frames four arrive, then four
    # others. Together they are all six.
    batch = Batch(TOKEN_A, six_frames(now), lost=[{1, 4}, {0, 2}])
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = [batch]
    coordinator = await start(reading_entry())
    await wait_for(lambda: coordinator.state.last_sync is not None)
    await settle(hass)

    # Asked for once more, and acknowledged once every frame had been seen.
    assert transfer_commands(strap) == [
        ASK_RANGE,
        ASK_RECORDS,
        ABORT,
        ASK_RECORDS,
        acknowledgement(TOKEN_A),
    ]
    assert strap.acknowledged == [TOKEN_A]
    assert strap.batches == []
    assert coordinator.state.counters == {
        "sessions": 1,
        "history_incomplete_batches": 1,
        "history_pieced_batches": 1,
        "history_records": 4,
        "history_batches": 1,
    }
    # Every record and both events count, whichever sending brought them.
    assert state_of(hass, "sensor", "steps") == "103"
    assert coordinator.state.last_record == moment(now - 27)
    assert state_of(hass, "binary_sensor", "charging") == "on"


async def test_a_batch_takes_as_many_sendings_as_it_needs(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    now = int(time.time())
    # Each sending brings two frames of six, and the last the two that were
    # still missing.
    batch = Batch(
        TOKEN_A,
        six_frames(now),
        lost=[{2, 3, 4, 5}, {0, 1, 4, 5}, {0, 1, 4, 5}, {0, 1, 2, 3}],
    )
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = [batch]
    coordinator = await start(reading_entry())
    await wait_for(lambda: coordinator.state.last_sync is not None)

    assert transfer_commands(strap) == [
        ASK_RANGE,
        ASK_RECORDS,
        *([ABORT, ASK_RECORDS] * 3),
        acknowledgement(TOKEN_A),
    ]
    assert coordinator.state.counters["history_incomplete_batches"] == 3
    assert coordinator.state.counters["history_pieced_batches"] == 1
    assert coordinator.state.counters["history_records"] == 4


async def test_a_batch_is_asked_for_again_only_once_the_strap_has_stopped_repeating(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    # A strap that is not acknowledged repeats the end of the batch a few
    # times, and takes no request for the batch until it has stopped.
    strap.end_repeats = 4
    strap.batches = [Batch(TOKEN_A, six_frames(now), lost=[{3}, {5}])]
    coordinator = await start(reading_entry())
    await wait_for(lambda: coordinator.state.last_sync is not None)

    assert strap.ignored_requests == 0
    assert transfer_commands(strap) == [
        ASK_RANGE,
        ASK_RECORDS,
        ABORT,
        ASK_RECORDS,
        acknowledgement(TOKEN_A),
    ]
    # The repeated end markers ended nothing and were not counted.
    assert coordinator.state.counters["history_incomplete_batches"] == 1
    assert coordinator.state.counters["history_batches"] == 1
    assert state_of(hass, "sensor", "steps") == "103"


async def test_the_pieces_of_one_batch_are_not_counted_towards_another(
    hass: HomeAssistant, network: SimNetwork, start: Start, clock: Clock
) -> None:
    now = int(time.time())
    # The first batch loses the same frame every time, and is given up.
    stuck = Batch(TOKEN_A, six_frames(now), lost=[{0} for _ in range(ATTEMPTS)])
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = [stuck]
    coordinator = await start(reading_entry())
    await wait_for(lambda: numbers(strap).count(ABORT_HISTORY) == ATTEMPTS)
    await settle(hass)
    assert strap.acknowledged == []

    # The strap now has another batch of six, which comes up short once.
    # What is left of the first must not fill it up.
    other = [
        record_content(now - 10 + index, index=50 + index, steps=500 + index)
        for index in range(6)
    ]
    strap.batches = [Batch(TOKEN_B, other, lost=[{0, 1, 2, 3, 4}])]
    clock.advance(HISTORY_INTERVAL + 1)
    await wait_for(lambda: coordinator.state.last_sync is not None)

    assert strap.acknowledged == [TOKEN_B]
    assert coordinator.state.counters["history_records"] == 6
    assert coordinator.state.counters["history_pieced_batches"] == 1
    assert state_of(hass, "sensor", "steps") == "505"


async def test_a_whole_batch_with_two_frames_alike_is_acknowledged(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    now = int(time.time())
    record = record_content(now - 5, steps=77)
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = [Batch(TOKEN_A, [record, record, record_content(now - 4)])]
    coordinator = await start(reading_entry())
    await wait_for(lambda: coordinator.state.last_sync is not None)

    # As many frames arrived as the strap announced: nothing to ask again.
    assert transfer_commands(strap) == [
        ASK_RANGE,
        ASK_RECORDS,
        acknowledgement(TOKEN_A),
    ]
    assert "history_incomplete_batches" not in coordinator.state.counters


async def test_a_strap_whose_records_are_read_is_asked_for_a_slower_connection(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    coordinator = await start(reading_entry())
    await wait_for(lambda: coordinator.state.last_sync is not None)

    # 400 ms between connection events, a supervision timeout of 6 s.
    assert (HISTORY_CONNECTION_INTERVAL, HISTORY_CONNECTION_TIMEOUT) == (320, 600)
    assert strap.connection_params == [(320, 320, 0, 600)]


@pytest.mark.parametrize("mode", [Mode.BROADCAST, Mode.STANDALONE])
async def test_a_strap_whose_records_are_not_read_keeps_its_connection_as_it_is(
    hass: HomeAssistant, network: SimNetwork, start: Start, audit: Audit, mode: Mode
) -> None:
    audit.stored_records = False
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    await start(strap_entry(mode=mode))
    await settle(hass)

    assert strap.connection_params == []


async def test_a_connection_that_cannot_be_slowed_down_is_used_as_it_is(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.refuses_connection_params = True
    strap.batches = [Batch(TOKEN_A, [record_content(now - 5, steps=321)])]
    coordinator = await start(reading_entry())
    await wait_for(lambda: coordinator.state.last_sync is not None)

    assert len(strap.connection_params) == 1
    assert strap.acknowledged == [TOKEN_A]
    assert state_of(hass, "sensor", "steps") == "321"
    assert strap.connections == 1


async def test_a_batch_that_never_arrives_whole_is_never_acknowledged(
    hass: HomeAssistant, network: SimNetwork, start: Start, clock: Clock
) -> None:
    now = int(time.time())
    broken = Batch(TOKEN_A, [record_content(now - 5, steps=321)], announced=2)
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = [broken]
    coordinator = await start(reading_entry())
    counters = coordinator.state.counters
    await wait_for(lambda: numbers(strap).count(ABORT_HISTORY) == ATTEMPTS)

    for transfers in (2, 3):
        clock.advance(HISTORY_INTERVAL + 1)
        await wait_for(
            lambda transfers=transfers: (
                numbers(strap).count(ABORT_HISTORY) == transfers * ATTEMPTS
            )
        )
    await settle(hass)
    assert transfer_commands(strap) == [ASK_RANGE, ASK_RECORDS, *GIVEN_UP] * 3
    assert strap.acknowledged == []
    assert strap.batches == [broken]
    assert coordinator.state.steps is None
    assert counters == {"sessions": 1, "history_incomplete_batches": 3 * ATTEMPTS}
    assert strap.connections == 1


@pytest.mark.usefixtures("one_sending")
@pytest.mark.parametrize(
    ("announced", "acknowledged"),
    [(3, True), (5, False), (4, False)],
    ids=[
        "the frames of the batch",
        "the frames and the samples",
        "the frames and one of the samples",
    ],
)
async def test_live_samples_among_the_frames_of_a_batch_are_not_frames_of_it(
    hass: HomeAssistant,
    network: SimNetwork,
    start: Start,
    announced: int,
    acknowledged: bool,
) -> None:
    now = int(time.time())
    records = [
        record_content(now - 10 + index, steps=100 + index) for index in range(3)
    ]
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    # The live stream uses the characteristic the stored records come on. A
    # strap announces the frames of the batch, without the samples.
    strap.batches = [
        Batch(
            TOKEN_A,
            [
                records[0],
                live_heart_rate_content(71),
                records[1],
                live_heart_rate_content(73, (1000,)),
                records[2],
            ],
            announced=announced,
        )
    ]
    coordinator = await start(reading_entry(live_heart_rate=True))
    await wait_for(
        lambda: coordinator.state.last_sync is not None or ABORT in strap.commands
    )
    await settle(hass)

    # The samples were taken as they came, whatever became of the batch.
    assert state_of(hass, "sensor", "heart_rate") == "73"
    assert coordinator.state.rr_interval == 1000
    assert coordinator.state.counters["heart_rate_samples"] == 2
    if acknowledged:
        assert strap.acknowledged == [TOKEN_A]
        assert strap.batches == []
        assert state_of(hass, "sensor", "steps") == "102"
        assert coordinator.state.counters == {
            "sessions": 1,
            "heart_rate_samples": 2,
            "history_records": 3,
            "history_batches": 1,
        }
    else:
        assert strap.acknowledged == []
        assert len(strap.batches) == 1
        assert coordinator.state.steps is None
        assert coordinator.state.counters == {
            "sessions": 1,
            "heart_rate_samples": 2,
            "history_incomplete_batches": 1,
        }


@pytest.mark.usefixtures("one_sending")
async def test_a_live_sample_does_not_make_up_for_a_frame_that_did_not_arrive(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    now = int(time.time())
    records = [
        record_content(now - 10 + index, steps=100 + index) for index in range(3)
    ]
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    # The strap sent three records and says so. One of them arrived damaged,
    # and one sample of the live stream arrived among them.
    strap.batches = [
        Batch(
            TOKEN_A,
            [records[0], Lost(records[1]), live_heart_rate_content(71), records[2]],
            announced=3,
        )
    ]
    coordinator = await start(reading_entry(live_heart_rate=True))
    await wait_for(
        lambda: coordinator.state.last_sync is not None or ABORT in strap.commands
    )
    await settle(hass)

    assert coordinator.diagnostics()["link"]["rejected_frames"] == 1
    assert transfer_commands(strap) == [ASK_RANGE, ASK_RECORDS, ABORT]
    assert strap.acknowledged == []
    assert len(strap.batches) == 1
    assert coordinator.state.steps is None
    assert coordinator.state.counters == {
        "sessions": 1,
        "heart_rate_samples": 1,
        "history_incomplete_batches": 1,
    }


@pytest.mark.usefixtures("one_sending")
@pytest.mark.parametrize(
    ("announced", "acknowledged"),
    [(None, True), (1, False)],
    ids=["counted by the strap", "left out by the strap"],
)
async def test_console_and_powerpack_frames_of_a_batch_count_as_frames(
    hass: HomeAssistant,
    network: SimNetwork,
    start: Start,
    announced: int | None,
    acknowledged: bool,
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    # A batch as a strap sends it: console text and PowerPack events it
    # stored come with the records and count in the number of the end marker.
    strap.batches = [
        Batch(
            TOKEN_A,
            [
                console_content(),
                pack_event_content(),
                console_content(30),
                record_content(now - 5, steps=77),
                pack_event_content(),
            ],
            announced=announced,
        )
    ]
    coordinator = await start(reading_entry())
    await wait_for(
        lambda: coordinator.state.last_sync is not None or ABORT in strap.commands
    )
    await settle(hass)

    if acknowledged:
        assert strap.journal[-4:] == [
            ("start", b""),
            ("end", TOKEN_A),
            ("acknowledged", TOKEN_A),
            ("complete", b""),
        ]
        assert strap.acknowledged == [TOKEN_A]
        assert state_of(hass, "sensor", "steps") == "77"
        assert coordinator.state.counters == {
            "sessions": 1,
            "history_records": 1,
            "history_batches": 1,
        }
    else:
        assert transfer_commands(strap) == [ASK_RANGE, ASK_RECORDS, ABORT]
        assert strap.acknowledged == []
        assert coordinator.state.steps is None
        assert coordinator.state.counters == {
            "sessions": 1,
            "history_incomplete_batches": 1,
        }


# --- Transfers that go wrong -----------------------------------------------


@pytest.mark.usefixtures("frequent_transfers", "impatient_transfers")
async def test_a_silent_transfer_is_aborted_and_tried_again_in_the_same_session(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.stall = 0
    strap.batches = [Batch(TOKEN_A, [record_content(now - 5, steps=321)])]
    coordinator = await start(reading_entry())

    await wait_for(lambda: ABORT in strap.commands)
    assert transfer_commands(strap)[:3] == [ASK_RANGE, ASK_RECORDS, ABORT]
    assert strap.acknowledged == []
    # The frames of a batch that did not end are not applied.
    assert coordinator.state.steps is None
    assert coordinator.state.last_sync is None
    assert "history_records" not in coordinator.state.counters
    assert coordinator.state.connected

    strap.stall = None
    await wait_for(lambda: coordinator.state.last_sync is not None)
    assert strap.acknowledged == [TOKEN_A]
    assert transfer_commands(strap)[-3:] == [
        ASK_RANGE,
        ASK_RECORDS,
        acknowledgement(TOKEN_A),
    ]
    assert state_of(hass, "sensor", "steps") == "321"
    assert strap.connections == 1
    assert coordinator.state.counters["sessions"] == 1
    assert coordinator.state.counters["history_batches"] == 1
    assert coordinator.state.counters["history_records"] == 1


async def test_a_silent_transfer_is_aborted_while_live_heart_rate_keeps_arriving(
    hass: HomeAssistant, network: SimNetwork, start: Start, clock: Clock
) -> None:
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.stall = 0
    strap.batches = [Batch(TOKEN_A, [record_content(int(time.time()) - 5)])]
    coordinator = await start(reading_entry(live_heart_rate=True))

    # The samples come closer together than a transfer may stay silent.
    sent = 0
    while ABORT not in strap.commands and sent < 150:
        sent += 1
        clock.advance(HISTORY_IDLE_TIMEOUT / 5)
        strap.send_live_heart_rate(60 + sent % 5)
        await asyncio.sleep(0.02)
    assert ABORT in strap.commands
    # More than one sample arrived within the time a transfer may stay silent.
    assert sent >= 5
    assert coordinator.state.counters["heart_rate_samples"] == sent
    assert transfer_commands(strap) == [ASK_RANGE, ASK_RECORDS, ABORT]
    assert strap.acknowledged == []
    assert coordinator.state.connected
    assert strap.connections == 1


@pytest.mark.parametrize(
    ("frame", "stopped"),
    [("a live sample", True), ("a record", False)],
)
async def test_only_what_belongs_to_the_transfer_keeps_it_from_counting_as_silent(
    hass: HomeAssistant,
    network: SimNetwork,
    start: Start,
    clock: Clock,
    frame: str,
    stopped: bool,
) -> None:
    assert HISTORY_IDLE_TIMEOUT == 20.0
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.stall = 0
    strap.batches = [Batch(TOKEN_A, [record_content(now - 5)])]
    coordinator = await start(reading_entry(live_heart_rate=True))

    # A quarter of a minute into a batch that has not ended, one more frame
    # arrives. Six seconds later the transfer is looked at.
    clock.advance(15)
    if frame == "a live sample":
        strap.send_live_heart_rate(64)
    else:
        strap.send(UUID_GEN5_DATA, record_content(now - 4))
    clock.advance(6)
    # The transfer is looked at once a second.
    if stopped:
        await wait_for(lambda: ABORT in strap.commands)
    else:
        await asyncio.sleep(1.3)
        assert ABORT not in strap.commands
    assert strap.acknowledged == []
    assert coordinator.state.connected


async def test_a_heart_rate_that_is_not_repeated_is_dropped_while_a_transfer_runs(
    hass: HomeAssistant, network: SimNetwork, start: Start, clock: Clock
) -> None:
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.stall = 0
    strap.batches = [Batch(TOKEN_A, [record_content(int(time.time()) - 5)])]
    coordinator = await start(reading_entry(live_heart_rate=True))
    strap.send_live_heart_rate(71)
    assert state_of(hass, "sensor", "heart_rate") == "71"

    # The strap sends no more samples. The transfer is not given up yet.
    clock.advance(HEART_RATE_MAX_AGE + 2)
    # The transfer looks at it the next time it wakes, however long the
    # machine takes to get there.
    await wait_for(lambda: coordinator.state.heart_rate is None)
    assert ABORT not in strap.commands


async def test_a_disconnect_in_the_middle_of_a_batch_leaves_it_unacknowledged(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.stall = 0
    strap.batches = [
        Batch(
            TOKEN_A,
            [record_content(now - 6, steps=320), record_content(now - 5, steps=321)],
        )
    ]
    coordinator = await start(reading_entry())
    # The start of the batch and its records have arrived, its end has not.
    assert strap.journal[-1] == ("start", b"")

    strap.stall = None
    strap.refuse_connections = True
    strap.drop()
    await wait_for(lambda: not coordinator.state.connected)
    # Nothing of the batch was applied or acknowledged, and the strap was
    # not told to stop: there was no connection to tell it over.
    assert transfer_commands(strap) == [ASK_RANGE, ASK_RECORDS]
    assert strap.acknowledged == []
    assert coordinator.state.steps is None
    assert coordinator.state.counters == {"sessions": 1}

    # Once the strap is connected again it sends the batch from its start.
    strap.refuse_connections = False
    await wait_for(lambda: coordinator.state.last_sync is not None)
    assert strap.connections == 2
    assert transfer_commands(strap) == [
        ASK_RANGE,
        ASK_RECORDS,
        ASK_RANGE,
        ASK_RECORDS,
        acknowledgement(TOKEN_A),
    ]
    assert strap.acknowledged == [TOKEN_A]
    assert strap.batches == []
    assert state_of(hass, "sensor", "steps") == "321"
    assert coordinator.state.counters["sessions"] == 2
    assert coordinator.state.counters["history_batches"] == 1
    # Only the records of the batch that ended were counted.
    assert coordinator.state.counters["history_records"] == 2


@pytest.mark.parametrize("waiting_for", ["a batch to end", "the first batch"])
async def test_a_disconnect_during_a_transfer_is_noticed_at_once(
    hass: HomeAssistant,
    network: SimNetwork,
    start: Start,
    caplog: pytest.LogCaptureFixture,
    waiting_for: str,
) -> None:
    caplog.set_level(logging.DEBUG, logger="custom_components.whoop_ble.coordinator")
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    if waiting_for == "a batch to end":
        strap.stall = 0
    else:
        strap.hold = True
    strap.batches = [Batch(TOKEN_A, [record_content(int(time.time()) - 5)])]
    coordinator = await start(reading_entry())
    assert numbers(strap)[-1] == SEND_HISTORY

    strap.refuse_connections = True
    strap.drop()
    # Not after the 20 s a transfer may stay silent, and not at the next
    # look at the transfer, a second after it began.
    await wait_for(lambda: not coordinator.state.connected, timeout=0.7)
    await settle(hass)
    assert state_of(hass, "binary_sensor", "connected") == "off"
    assert state_of(hass, "sensor", "steps") == "unavailable"
    assert (
        f"Session with {STRAP_TITLE} ended: "
        "BleakError('The strap disconnected during a transfer')"
    ) in caplog.messages
    assert transfer_commands(strap) == [ASK_RANGE, ASK_RECORDS]
    assert strap.acknowledged == []


async def test_a_disconnect_while_an_acknowledgement_waits_for_its_answer_is_noticed(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = [Batch(TOKEN_A, [record_content(now - 5, steps=321)])]

    def _lose_the_connection(_batch_token: bytes) -> None:
        strap.on_acknowledge = None
        strap.refuse_connections = True
        strap.drop()

    # The strap takes the acknowledgement, but the connection breaks before
    # its answer is out.
    strap.on_acknowledge = _lose_the_connection
    # Without the fix this took as long as a command may wait for its answer.
    with patch("custom_components.whoop_ble.link.COMMAND_TIMEOUT", 30.0):
        # The session opens and breaks again within milliseconds: waiting to
        # see it open could miss it.
        coordinator = await start(reading_entry(), wait=False)
        await wait_for(lambda: strap.acknowledged == [TOKEN_A])
        assert not strap.connected
        assert strap.connections == 1
        await wait_for(lambda: not coordinator.state.connected, timeout=5.0)
        assert coordinator.state.counters["sessions"] == 1


async def test_a_disconnect_after_the_end_marker_gets_the_batch_offered_again(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.drop_after_end = True
    strap.batches = [Batch(TOKEN_A, [record_content(now - 5, steps=321)])]
    coordinator = await start(reading_entry(), wait=False)

    await wait_for(lambda: strap.acknowledged == [TOKEN_A])
    await wait_for(lambda: coordinator.state.last_sync is not None)
    # The first acknowledgement could not be written: the strap got one.
    assert transfer_commands(strap) == [
        ASK_RANGE,
        ASK_RECORDS,
        ASK_RANGE,
        ASK_RECORDS,
        acknowledgement(TOKEN_A),
    ]
    assert strap.connections == 2
    assert strap.batches == []
    assert state_of(hass, "sensor", "steps") == "321"
    assert coordinator.state.counters["sessions"] == 2
    assert coordinator.state.counters["history_batches"] == 1


@pytest.mark.usefixtures("short_command_timeout")
@pytest.mark.parametrize("fault", ["failing", "silent"])
async def test_an_acknowledgement_that_fails_ends_the_session_and_the_batch_returns(
    hass: HomeAssistant, network: SimNetwork, start: Start, fault: str
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    getattr(strap, fault).add(ACKNOWLEDGE_HISTORY)
    strap.batches = [Batch(TOKEN_A, [record_content(now - 5, steps=321)])]
    coordinator = await start(reading_entry(), wait=False)

    await wait_for(lambda: strap.connections >= 3)
    # Each session read the batch and tried to acknowledge it, with its token.
    assert transfer_commands(strap)[:6] == [
        ASK_RANGE,
        ASK_RECORDS,
        acknowledgement(TOKEN_A),
        ASK_RANGE,
        ASK_RECORDS,
        acknowledgement(TOKEN_A),
    ]
    assert ABORT not in strap.commands
    assert strap.acknowledged == []
    assert len(strap.batches) == 1
    # The batch had been taken in before, and is not lost. Its record was
    # counted each time, the batch never.
    assert last_said(coordinator, "steps") == 321
    assert coordinator.state.counters["history_records"] >= 2
    assert "history_batches" not in coordinator.state.counters
    assert coordinator.state.last_sync is None

    getattr(strap, fault).clear()
    await wait_for(lambda: strap.acknowledged == [TOKEN_A])
    await wait_for(lambda: coordinator.state.last_sync is not None)
    assert strap.batches == []
    assert coordinator.state.counters["history_batches"] == 1
    assert state_of(hass, "sensor", "steps") == "321"


@pytest.mark.usefixtures("short_command_timeout")
async def test_a_batch_whose_acknowledgement_got_no_answer_is_not_lost(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = [Batch(TOKEN_A, [record_content(now - 5, steps=321)])]

    def _lose_the_connection(_batch_token: bytes) -> None:
        strap.on_acknowledge = None
        strap.drop()

    # The strap takes the acknowledgement and discards the batch, but the
    # connection breaks before its answer is out.
    strap.on_acknowledge = _lose_the_connection
    coordinator = await start(reading_entry(), wait=False)

    await wait_for(lambda: strap.connections == 2)
    await wait_for(lambda: coordinator.state.last_sync is not None)
    assert strap.acknowledged == [TOKEN_A]
    assert strap.batches == []
    # The batch was taken in before it was acknowledged, so it is all there.
    assert state_of(hass, "sensor", "steps") == "321"
    assert coordinator.state.last_record == moment(now - 5)
    assert numbers(strap).count(ACKNOWLEDGE_HISTORY) == 1
    assert coordinator.state.counters["sessions"] == 2


async def test_a_batch_that_could_not_be_applied_is_not_acknowledged(
    hass: HomeAssistant,
    network: SimNetwork,
    start: Start,
    caplog: pytest.LogCaptureFixture,
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.hold = True
    strap.batches = [
        Batch(
            TOKEN_A,
            [
                event_content(EventId.DOUBLE_TAP, now - 20),
                record_content(now - 5, steps=321),
            ],
        )
    ]
    coordinator = await start(reading_entry())
    failures: list[dt.datetime] = []

    def _fail(when: dt.datetime) -> None:
        failures.append(when)
        raise RuntimeError("the listener failed")

    # Something goes wrong while the batch is applied.
    coordinator.async_add_double_tap_listener(_fail)
    strap.release()
    await wait_for(lambda: len(failures) == 1)

    # The session is opened anew, and the strap sends the batch again.
    await wait_for(lambda: strap.acknowledged == [TOKEN_A])
    await wait_for(lambda: coordinator.state.last_sync is not None)
    assert strap.connections == 2
    assert numbers(strap).count(ACKNOWLEDGE_HISTORY) == 1
    # The one acknowledgement belongs to the second session: in the first,
    # the batch ended and nothing followed.
    second_session = len(strap.journal) - strap.journal[::-1].index(("session", b""))
    assert strap.journal[second_session - 2 :] == [
        ("end", TOKEN_A),
        ("session", b""),
        ("transfer", b""),
        ("start", b""),
        ("end", TOKEN_A),
        ("acknowledged", TOKEN_A),
        ("complete", b""),
    ]
    assert state_of(hass, "sensor", "steps") == "321"
    assert len(failures) == 1
    errors = [
        record
        for record in caplog.records
        if record.levelno == logging.ERROR
        and record.name == "custom_components.whoop_ble.coordinator"
    ]
    assert len(errors) == 1
    assert errors[0].getMessage() == f"Session with {STRAP_TITLE} failed"
    assert errors[0].exc_info is not None
    assert isinstance(errors[0].exc_info[1], RuntimeError)


@pytest.mark.usefixtures("short_command_timeout")
@pytest.mark.parametrize("fault", ["failing", "silent"])
async def test_a_refused_request_for_records_starts_no_transfer(
    hass: HomeAssistant, network: SimNetwork, start: Start, fault: str
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    getattr(strap, fault).add(SEND_HISTORY)
    batch = Batch(TOKEN_A, [record_content(now - 5, steps=321)])
    strap.batches = [batch]
    coordinator = await start(reading_entry())
    await asyncio.sleep(0.15)

    assert transfer_commands(strap) == [ASK_RANGE, ASK_RECORDS]
    assert coordinator.state.last_sync is None

    # A batch that arrives all the same is neither applied nor acknowledged.
    send_batch(strap, batch)
    strap.send(UUID_GEN5_DATA, COMPLETE_MARKER)
    await asyncio.sleep(0.15)
    assert transfer_commands(strap) == [ASK_RANGE, ASK_RECORDS]
    assert strap.acknowledged == []
    assert coordinator.state.steps is None
    assert coordinator.state.last_sync is None
    # The session stays up.
    assert coordinator.state.connected
    assert strap.connections == 1
    assert coordinator.state.counters == {"sessions": 1}


@pytest.mark.usefixtures("frequent_transfers")
async def test_a_refused_request_for_records_is_made_again_at_the_next_interval(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.failing.add(SEND_HISTORY)
    strap.batches = [Batch(TOKEN_A, [record_content(int(time.time()) - 5, steps=321)])]
    coordinator = await start(reading_entry())
    assert transfer_commands(strap) == [ASK_RANGE, ASK_RECORDS]

    strap.failing.clear()
    await wait_for(lambda: strap.acknowledged == [TOKEN_A])
    assert transfer_commands(strap) == [
        ASK_RANGE,
        ASK_RECORDS,
        ASK_RANGE,
        ASK_RECORDS,
        acknowledgement(TOKEN_A),
    ]
    assert strap.connections == 1
    assert coordinator.state.counters["sessions"] == 1


@pytest.mark.usefixtures("short_command_timeout", "frequent_transfers")
async def test_a_strap_that_stops_answering_is_reconnected_and_then_read(
    hass: HomeAssistant, network: SimNetwork, start: Start
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = [Batch(TOKEN_A, [record_content(now - 5, steps=321)])]
    # The strap opens the session and then answers nothing any more.
    strap.silent.update([DATA_RANGE, SEND_HISTORY, ABORT_HISTORY, BATTERY_LEVEL])
    coordinator = await start(reading_entry())

    # Two commands without an answer are not yet a reason to give up.
    await wait_for(lambda: transfer_commands(strap) == [ASK_RANGE, ASK_RECORDS])
    await asyncio.sleep(0.1)
    assert coordinator.state.connected
    assert strap.connections == 1

    # The next read takes it past three in a row: the session is opened anew.
    await wait_for(lambda: strap.connections == 2)
    assert transfer_commands(strap)[:4] == [
        ASK_RANGE,
        ASK_RECORDS,
        ASK_RANGE,
        ASK_RECORDS,
    ]
    assert strap.acknowledged == []
    assert coordinator.state.steps is None

    strap.silent.clear()
    await wait_for(lambda: coordinator.state.last_sync is not None)
    assert strap.acknowledged == [TOKEN_A]
    assert state_of(hass, "sensor", "steps") == "321"
    assert coordinator.state.counters["sessions"] >= 2
    assert coordinator.state.counters["history_batches"] == 1


@pytest.mark.parametrize(
    ("spent", "stopped"),
    [(HISTORY_MAX_DURATION - 1, False), (HISTORY_MAX_DURATION + 1, True)],
    ids=["just short of the limit", "past the limit"],
)
async def test_a_transfer_is_stopped_once_it_has_run_for_a_quarter_of_an_hour(
    hass: HomeAssistant,
    network: SimNetwork,
    start: Start,
    clock: Clock,
    spent: float,
    stopped: bool,
) -> None:
    assert HISTORY_MAX_DURATION == 900.0
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = three_batches(now)

    def _take_long(batch_token: bytes) -> None:
        if batch_token == TOKEN_A:
            # Reading the second batch takes all this time.
            clock.advance(spent)

    strap.on_acknowledge = _take_long
    coordinator = await start(reading_entry())
    if not stopped:
        await wait_for(lambda: coordinator.state.last_sync is not None)
        assert transfer_commands(strap) == [
            ASK_RANGE,
            ASK_RECORDS,
            acknowledgement(TOKEN_A),
            acknowledgement(TOKEN_B),
            acknowledgement(TOKEN_C),
        ]
        assert state_of(hass, "sensor", "steps") == "300"
        return

    await wait_for(lambda: ABORT in strap.commands)
    await settle(hass)
    # The batch that had arrived was still taken in and acknowledged. Then
    # the strap was told to stop.
    assert transfer_commands(strap) == [
        ASK_RANGE,
        ASK_RECORDS,
        acknowledgement(TOKEN_A),
        acknowledgement(TOKEN_B),
        ABORT,
    ]
    assert strap.acknowledged == [TOKEN_A, TOKEN_B]
    assert [batch.token for batch in strap.batches] == [TOKEN_C]
    # What was read is shown.
    assert state_of(hass, "sensor", "steps") == "200"
    assert coordinator.state.last_record == moment(now - 20)
    assert coordinator.state.last_sync is None
    assert coordinator.state.counters == {
        "sessions": 1,
        "history_records": 2,
        "history_batches": 2,
    }
    assert coordinator.state.connected
    assert strap.connections == 1

    # The rest is picked up with the next transfer.
    clock.advance(HISTORY_INTERVAL + 1)
    await wait_for(lambda: coordinator.state.last_sync is not None)
    assert transfer_commands(strap)[5:] == [
        ASK_RANGE,
        ASK_RECORDS,
        acknowledgement(TOKEN_C),
    ]
    assert strap.batches == []
    assert state_of(hass, "sensor", "steps") == "300"
    assert coordinator.state.counters["history_batches"] == 3


# --- What must never be sent -----------------------------------------------


@pytest.mark.usefixtures("frequent_transfers", "frequent_battery_reads")
@pytest.mark.parametrize("stored_records", [StoredRecords.KEEP, None])
async def test_records_that_stay_on_the_strap_are_never_asked_for(
    hass: HomeAssistant,
    network: SimNetwork,
    start: Start,
    audit: Audit,
    stored_records: StoredRecords | None,
) -> None:
    audit.stored_records = False
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    batch = Batch(TOKEN_A, [record_content(now - 5, steps=321)])
    strap.batches = [batch]
    entry = strap_entry(
        mode=Mode.STANDALONE, stored_records=stored_records, live_heart_rate=False
    )
    assert entry.options.get(CONF_STORED_RECORDS) == (
        "keep" if stored_records else None
    )
    coordinator = await start(entry)
    assert coordinator.stored_records is StoredRecords.KEEP
    assert not coordinator.reads_stored_records

    # Until the session has come round to its periodic work at least once.
    await wait_for(lambda: BATTERY_LEVEL in numbers(strap))
    assert numbers(strap)[:OPENED] == OPENING
    assert set(numbers(strap)[OPENED:]) == {BATTERY_LEVEL}

    # A batch the strap sends by itself changes nothing about that.
    send_batch(strap, batch)
    strap.send(UUID_GEN5_DATA, COMPLETE_MARKER)
    await wait_for(lambda: numbers(strap).count(BATTERY_LEVEL) >= 3)
    assert set(numbers(strap)[OPENED:]) == {BATTERY_LEVEL}
    assert transfer_commands(strap) == []
    assert strap.acknowledged == []
    assert strap.batches == [batch]
    assert coordinator.state.steps is None
    assert coordinator.data_range is None


async def test_the_link_of_a_session_that_keeps_the_records_cannot_acknowledge(
    hass: HomeAssistant, network: SimNetwork, start: Start, audit: Audit
) -> None:
    audit.stored_records = False
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    batch = Batch(TOKEN_A, [record_content(int(time.time()) - 5)])
    strap.batches = [batch]
    coordinator = await start(
        strap_entry(mode=Mode.STANDALONE, stored_records=StoredRecords.KEEP)
    )
    opened = list(strap.commands)

    # The link the session itself uses, as its last line of defence.
    link = coordinator._link
    assert link is not None
    with pytest.raises(CommandNotAllowedError, match="read and cleared"):
        await link.request(
            Command.ACKNOWLEDGE_HISTORY, history_acknowledge_payload(TOKEN_A)
        )
    assert strap.commands == opened
    assert strap.batches == [batch]
    assert coordinator.state.connected


async def test_broadcast_mode_writes_nothing_whatever_the_other_options_say(
    hass: HomeAssistant, network: SimNetwork, start: Start, audit: Audit
) -> None:
    audit.stored_records = False
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    batch = Batch(TOKEN_A, [record_content(int(time.time()) - 5, steps=321)])
    strap.batches = [batch]
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=STRAP_TITLE,
        unique_id=STRAP_ADDRESS,
        data={CONF_KIND: "strap", CONF_GENERATION: 5, CONF_SERIAL_TAIL: "0001"},
        # Options as a standalone strap would have them, but for the mode.
        options={
            CONF_MODE: Mode.BROADCAST.value,
            CONF_STORED_RECORDS: StoredRecords.READ_AND_CLEAR.value,
            CONF_LIVE_HEART_RATE: True,
        },
    )
    coordinator = await start(entry)
    assert not coordinator.reads_stored_records
    assert coordinator._link is None

    strap.send_heart_rate_measurement(64)
    send_batch(strap, batch)
    await settle(hass)
    assert state_of(hass, "sensor", "heart_rate") == "64"
    # Not even the buzz is written in this mode.
    with pytest.raises(HomeAssistantError) as raised:
        await coordinator.async_buzz(2)
    assert raised.value.translation_key == "buzz_needs_standalone"
    assert strap.commands == []
    assert strap.batches == [batch]
    # The strap's own characteristics are not even listened to.
    assert UUID_GEN5_DATA not in strap.clients[0].subscriptions

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert strap.commands == []


async def test_a_generation_4_strap_is_never_asked_for_its_stored_records(
    hass: HomeAssistant, network: SimNetwork, start: Start, audit: Audit
) -> None:
    audit.stored_records = False
    strap = network.add(HistoryStrap(STRAP_ADDRESS, generation=G4))
    batch = Batch(TOKEN_A, [record_content(int(time.time()) - 5, steps=321)])
    strap.batches = [batch]
    coordinator = await start(reading_entry(generation=4))
    assert coordinator.stored_records is StoredRecords.READ_AND_CLEAR
    assert not coordinator.reads_stored_records
    assert coordinator.sleep is None
    assert coordinator.backfill is None

    # There is no link that a command could go out on.
    assert coordinator._link is None
    await asyncio.sleep(0.05)
    assert strap.raw_writes == []
    assert strap.batches == [batch]


async def test_a_generation_4_strap_behind_an_entry_for_generation_5_is_written_nothing(
    hass: HomeAssistant, network: SimNetwork, start: Start, audit: Audit
) -> None:
    audit.stored_records = False
    strap = network.add(HistoryStrap(STRAP_ADDRESS, generation=G4))
    batch = Batch(TOKEN_A, [record_content(int(time.time()) - 5, steps=321)])
    strap.batches = [batch]
    # The entry holds the generation of another strap.
    coordinator = await start(reading_entry(generation=5), wait=False)

    await wait_for(lambda: strap.connections >= 3)
    # The characteristics of a generation 5 strap are not there to listen
    # to, and each session ends before anything is written.
    assert strap.commands == []
    assert strap.batches == [batch]
    assert not coordinator.state.connected
    assert "sessions" not in coordinator.state.counters


async def test_a_link_refuses_to_acknowledge_unless_it_was_built_to(
    network: SimNetwork, audit: Audit
) -> None:
    audit.stored_records = False
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    batch = Batch(TOKEN_A, [record_content(1798065000)])
    strap.batches = [batch]
    link = StrapLink(strap.connect(None), G5, lambda channel, packet: None)
    await link.start()

    with pytest.raises(CommandNotAllowedError, match="read and cleared"):
        await link.request(
            Command.ACKNOWLEDGE_HISTORY, history_acknowledge_payload(TOKEN_A)
        )
    with pytest.raises(CommandNotAllowedError):
        await link.request(Command.ACKNOWLEDGE_HISTORY, b"")
    assert strap.commands == []
    assert strap.acknowledged == []
    assert strap.batches == [batch]
    # Other commands still go out on the same link.
    assert (await link.request(Command.GET_BATTERY_LEVEL, b"\x00")).ok


async def test_a_link_built_to_acknowledge_does(network: SimNetwork) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    strap.batches = [Batch(TOKEN_A, [record_content(1798065000)])]
    link = StrapLink(
        strap.connect(None),
        G5,
        lambda channel, packet: None,
        allow_history_acknowledge=True,
    )
    await link.start()

    reply = await link.request(
        Command.ACKNOWLEDGE_HISTORY, history_acknowledge_payload(TOKEN_A)
    )
    assert reply.ok
    assert strap.commands == [acknowledgement(TOKEN_A)]
    assert strap.acknowledged == [TOKEN_A]
    assert strap.batches == []


async def test_a_generation_4_link_never_asks_for_or_acknowledges_records(
    network: SimNetwork, audit: Audit
) -> None:
    audit.stored_records = False
    strap = network.add(SimStrap(STRAP_ADDRESS, generation=G4))
    link = StrapLink(
        strap.connect(None),
        G4,
        lambda channel, packet: None,
        allow_history_acknowledge=True,
    )
    await link.start()

    for command, payload in (
        (Command.SEND_HISTORY, b"\x00"),
        (Command.ACKNOWLEDGE_HISTORY, history_acknowledge_payload(TOKEN_A)),
        (Command.ABORT_HISTORY, b"\x00"),
        (Command.GET_DATA_RANGE, b"\x00"),
    ):
        with pytest.raises(CommandNotAllowedError, match="generation 4"):
            await link.request(command, payload)
    assert strap.commands == []


# --- Records of a version that is not known ---------------------------------


def _of_version(version: int, timestamp: int, length: int = 112) -> bytes:
    """Return a stored record of another version than the one that is decoded."""
    content = bytearray(record_content(timestamp, steps=777).ljust(length, b"\x00"))
    content[1] = version
    return bytes(content[:length])


@pytest.mark.usefixtures("frequent_transfers")
@pytest.mark.parametrize("before", [0, 2])
async def test_a_batch_of_unknown_records_stays_on_the_strap(
    hass: HomeAssistant,
    network: SimNetwork,
    start: Start,
    caplog: pytest.LogCaptureFixture,
    before: int,
) -> None:
    now = int(time.time())
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    known = [
        Batch(token(100 + n), [record_content(now - 60 + n, steps=300 + n)])
        for n in range(before)
    ]
    unknown = Batch(
        TOKEN_A,
        [
            event_content(EventId.WRIST_ON, now - 30),
            _of_version(19, now - 20),
            _of_version(18, now - 19, 116),
        ],
    )
    later = Batch(TOKEN_B, [record_content(now - 5, steps=555)])
    strap.batches = [*known, unknown, later]
    coordinator = await start(reading_entry())

    # It is asked for again at every read, and never acknowledged: the strap
    # would discard it. What comes after it stays with it.
    await wait_for(lambda: strap.journal.count(("abort", b"")) >= 3)
    assert strap.acknowledged == [batch.token for batch in known]
    assert strap.batches == [unknown, later]
    assert coordinator.state.counters["history_unknown_batches"] >= 3
    assert coordinator.state.connected
    assert strap.connections == 1
    assert coordinator.state.steps == (301 if before else None)
    # The log says so once.
    said = [record for record in caplog.records if "not known" in record.message]
    assert len(said) == 1
    assert "(version 18, 116 bytes, version 19, 112 bytes)" in said[0].message


@pytest.mark.parametrize(
    "contents",
    [
        pytest.param(lambda now: [_of_version(26, now, 76)], id="waveform_only"),
        pytest.param(
            lambda now: [event_content(EventId.WRIST_ON, now)], id="events_only"
        ),
        pytest.param(lambda now: [], id="empty"),
        pytest.param(
            lambda now: [_of_version(19, now), record_content(now, steps=42)],
            id="one_known_among_them",
        ),
        pytest.param(
            lambda now: [_of_version(19, now), _of_version(26, now, 76)],
            id="waveform_among_them",
        ),
    ],
)
async def test_any_other_batch_without_a_reading_is_acknowledged(
    hass: HomeAssistant,
    network: SimNetwork,
    start: Start,
    contents: Callable[[int], list[bytes]],
) -> None:
    now = int(time.time()) - 5
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = [
        Batch(TOKEN_A, contents(now)),
        Batch(TOKEN_B, [record_content(now + 1, steps=555)]),
    ]
    coordinator = await start(reading_entry())
    await wait_for(lambda: coordinator.state.last_sync is not None)

    assert strap.acknowledged == [TOKEN_A, TOKEN_B]
    assert coordinator.state.steps == 555
    assert "history_unknown_batches" not in coordinator.state.counters
