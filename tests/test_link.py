"""The link to a strap on its own: commands, responses, reassembly, pairing.

Nothing of Home Assistant is set up here. A ``StrapLink`` is put on a
simulated strap directly, so that each test decides what the strap answers
and when. When a test ends, every command each strap received is checked:
none may be blocked, and none may be outside the list of the strap's
generation.
"""

import asyncio
from collections.abc import Awaitable, Callable, Generator
from dataclasses import dataclass
import inspect
from itertools import zip_longest
import struct
import time
from typing import Any
from unittest.mock import patch

from bleak.exc import BleakError
import pytest

from custom_components.whoop_ble import link as link_module
from custom_components.whoop_ble.const import COMMAND_TIMEOUT
from custom_components.whoop_ble.link import (
    CommandError,
    CommandTimeoutError,
    PairingRefusedError,
    StrapLink,
)
from custom_components.whoop_ble.protocol import (
    BLOCKED_COMMANDS,
    GEN4_ALLOWED_COMMANDS,
    GEN5_ALLOWED_COMMANDS,
    HELLO_REVISIONS,
    Channel,
    Command,
    CommandNotAllowedError,
    CommandReply,
    CommandResult,
    Generation,
    Hello,
    Packet,
    hello_payload,
    parse_frame,
    parse_hello,
    wrap_content,
)
from custom_components.whoop_ble.protocol.const import (
    UUID_GEN4_DATA,
    UUID_GEN4_EVENTS,
    UUID_GEN4_REPLIES,
    UUID_GEN5_DATA,
    UUID_GEN5_EVENTS,
    UUID_GEN5_REPLIES,
)

from . import STRAP_ADDRESS
from .common import wait_for
from .sim import (
    EventId,
    FakeClient,
    SimStrap,
    event_content,
    hello_body,
    live_heart_rate_content,
    record_content,
    reply_content,
    token,
)

G5 = Generation.GEN5
G4 = Generation.GEN4

# Commands by their number on the wire.
LIVE_HEART_RATE = 3
SEND_HISTORY = 22
ACKNOWLEDGE_HISTORY = 23
BATTERY_LEVEL = 26
BODY_STATUS = 84
HELLO = 145
CLOCK = 147
POWERPACK_INFO = 151

# Bytes a notification carries with the default connection parameters.
NOTIFICATION_SIZE = 20


class SequencedStrap(SimStrap):
    """A strap that also notes the sequence number of each command."""

    def __init__(self, address: str, **kwargs: Any) -> None:
        super().__init__(address, **kwargs)
        self.sequences: list[int] = []

    async def written(self, client: FakeClient, uuid: str, data: bytes) -> None:
        packet = parse_frame(self.generation, data)
        assert packet is not None
        self.sequences.append(packet.content[1])
        await super().written(client, uuid, data)


class QuietStrap(SimStrap):
    """A strap that answers nothing by itself: the test sends each response."""

    def __init__(self, address: str, **kwargs: Any) -> None:
        super().__init__(address, **kwargs)
        self.sequences: list[int] = []

    async def written(self, client: FakeClient, uuid: str, data: bytes) -> None:
        packet = parse_frame(self.generation, data)
        assert packet is not None, "the link sent a frame that does not verify"
        self.sequences.append(packet.content[1])
        self.commands.append((packet.content[2], packet.content[3:]))

    def reply(
        self,
        sequence: int,
        command: int,
        result: int = CommandResult.SUCCESS,
        body: bytes = b"",
    ) -> None:
        """Send a response that names ``sequence``."""
        self.send(self._uuids[2], reply_content(command, sequence, result, body))


class LockedStrap(SimStrap):
    """A strap that refuses a write over an unencrypted link, in given words."""

    def __init__(self, address: str, refusal: str) -> None:
        super().__init__(address)
        self.refusal = refusal
        self.refusals: list[BleakError] = []

    async def written(self, client: FakeClient, uuid: str, data: bytes) -> None:
        if not client.paired:
            error = BleakError(self.refusal)
            self.refusals.append(error)
            raise error
        await super().written(client, uuid, data)


class CountingClient(FakeClient):
    """A connection that counts how often it is asked to pair."""

    def __init__(self, device: SimStrap) -> None:
        super().__init__(device, None)
        self.pair_calls = 0

    async def pair(self) -> None:
        self.pair_calls += 1
        await super().pair()


class UnpairedClient(CountingClient):
    """A connection on which pairing does not get the link encrypted."""

    async def pair(self) -> None:
        self.pair_calls += 1


class RefusedClient(CountingClient):
    """A connection to a strap that is not in pairing mode: it refuses to pair."""

    async def pair(self) -> None:
        self.pair_calls += 1
        raise BleakError("Pairing failed due to error: 82")


class DeclinedClient(CountingClient):
    """A connection of a Bluetooth stack that reports a failed pairing as False."""

    async def pair(self) -> bool:  # type: ignore[override]
        self.pair_calls += 1
        return False


class NoPairingClient(CountingClient):
    """A connection of a Bluetooth stack that cannot pair on request."""

    async def pair(self) -> None:
        self.pair_calls += 1
        raise NotImplementedError


@dataclass
class Rig:
    """A link on a simulated strap, and what the link handed on."""

    strap: Any
    client: Any
    link: StrapLink
    packets: list[tuple[Channel, Packet]]


type RigFactory = Callable[..., Awaitable[Rig]]


@pytest.fixture
def rig() -> Generator[RigFactory]:
    """Put links on simulated straps, and check what the straps were sent.

    Whatever a test does, no strap may have received a command that is
    blocked or that is not on the list of its generation.
    """
    rigs: list[Rig] = []

    async def _make(
        strap: SimStrap | None = None,
        *,
        client_class: type[CountingClient] = CountingClient,
        **link_options: Any,
    ) -> Rig:
        strap = strap or SimStrap(STRAP_ADDRESS)
        client = client_class(strap)
        strap.clients.append(client)
        packets: list[tuple[Channel, Packet]] = []
        link = StrapLink(
            client,
            strap.generation,
            lambda channel, packet: packets.append((channel, packet)),
            **link_options,
        )
        await link.start()
        made = Rig(strap, client, link, packets)
        rigs.append(made)
        return made

    yield _make

    for made in rigs:
        allowed = (
            GEN5_ALLOWED_COMMANDS
            if made.strap.generation is G5
            else GEN4_ALLOWED_COMMANDS
        )
        for command, _payload in made.strap.commands:
            assert command not in BLOCKED_COMMANDS
            assert command in allowed


def padded(content: bytes) -> bytes:
    """Return a content as a generation 5 frame carries it."""
    return content + bytes(-len(content) % 4)


def pieces(frame: bytes, size: int = NOTIFICATION_SIZE) -> list[bytes]:
    """Cut a frame into the notifications it arrives in."""
    return [frame[start : start + size] for start in range(0, len(frame), size)]


async def turns(count: int = 10) -> None:
    """Let the tasks that are ready run."""
    for _ in range(count):
        await asyncio.sleep(0)


# --- Subscriptions ---------------------------------------------------------


@pytest.mark.parametrize(
    ("generation", "characteristics"),
    [
        (G5, {UUID_GEN5_REPLIES, UUID_GEN5_EVENTS, UUID_GEN5_DATA}),
        (G4, {UUID_GEN4_REPLIES, UUID_GEN4_EVENTS, UUID_GEN4_DATA}),
    ],
)
async def test_start_subscribes_to_the_three_notify_characteristics(
    rig: RigFactory, generation: Generation, characteristics: set[str]
) -> None:
    made = await rig(SimStrap(STRAP_ADDRESS, generation=generation))
    assert set(made.client.subscriptions) == characteristics
    assert made.strap.commands == []


async def test_start_fails_on_a_strap_of_the_other_generation() -> None:
    strap = SimStrap(STRAP_ADDRESS, generation=G4)
    client = CountingClient(strap)
    strap.clients.append(client)
    link = StrapLink(client, G5, lambda channel, packet: None)
    with pytest.raises(BleakError, match="was not found"):
        await link.start()
    assert strap.commands == []


async def test_statistics_start_at_zero(rig: RigFactory) -> None:
    made = await rig()
    assert made.link.statistics == {
        "dropped_bytes": 0,
        "rejected_frames": 0,
        "unmatched_replies": 0,
    }


def test_the_timeout_is_left_open_and_the_command_timeout_is_8_seconds() -> None:
    parameter = inspect.signature(StrapLink.request).parameters["timeout"]
    # Not the constant itself: as a default it would be fixed when the module
    # is loaded, whatever the constant is at the time of a request.
    assert parameter.default is None
    assert COMMAND_TIMEOUT == 8.0
    assert link_module.COMMAND_TIMEOUT == 8.0


async def test_without_a_timeout_the_command_timeout_of_the_moment_applies(
    rig: RigFactory,
) -> None:
    made = await rig(QuietStrap(STRAP_ADDRESS))
    for patched in (0.1, 0.3):
        with patch("custom_components.whoop_ble.link.COMMAND_TIMEOUT", patched):
            started = time.monotonic()
            with pytest.raises(
                CommandTimeoutError, match="No response to command GET_BATTERY_LEVEL"
            ):
                await made.link.request(Command.GET_BATTERY_LEVEL, b"\x00")
            waited = time.monotonic() - started
        assert patched - 0.01 <= waited < patched + 3
    assert made.strap.sequences == [1, 2]


async def test_a_timeout_given_with_the_request_wins_over_the_command_timeout(
    rig: RigFactory,
) -> None:
    made = await rig(QuietStrap(STRAP_ADDRESS))
    # Longer than the constant: the request is still waiting when a request
    # without a timeout of its own would have given up.
    with patch("custom_components.whoop_ble.link.COMMAND_TIMEOUT", 0.02):
        task = asyncio.create_task(
            made.link.request(Command.GET_BATTERY_LEVEL, b"\x00", timeout=2)
        )
        await wait_for(lambda: made.strap.sequences)
        await asyncio.sleep(0.15)
        assert not task.done()
        made.strap.reply(1, BATTERY_LEVEL, body=bytes(3))
        assert (await task).ok

    # Shorter than the constant, down to no time at all.
    with patch("custom_components.whoop_ble.link.COMMAND_TIMEOUT", 30.0):
        for timeout in (0.05, 0):
            started = time.monotonic()
            with pytest.raises(CommandTimeoutError):
                await made.link.request(
                    Command.GET_BATTERY_LEVEL, b"\x00", timeout=timeout
                )
            assert time.monotonic() - started < 3
    assert made.strap.sequences == [1, 2, 3]


# --- Sequence numbers ------------------------------------------------------


async def test_sequence_numbers_run_from_1_to_255_and_wrap_to_1(
    rig: RigFactory,
) -> None:
    made = await rig(SequencedStrap(STRAP_ADDRESS))
    for _ in range(600):
        await made.link.request(Command.GET_BATTERY_LEVEL, b"\x00")
    expected = [*range(1, 256), *range(1, 256), *range(1, 91)]
    assert made.strap.sequences == expected
    assert 0 not in made.strap.sequences
    assert made.link.statistics["unmatched_replies"] == 0


async def test_each_link_starts_at_sequence_1(rig: RigFactory) -> None:
    strap = SequencedStrap(STRAP_ADDRESS)
    first = await rig(strap)
    await first.link.request(Command.GET_BATTERY_LEVEL, b"\x00")
    await first.link.request(Command.GET_BATTERY_LEVEL, b"\x00")
    second = await rig(strap)
    await second.link.request(Command.GET_BATTERY_LEVEL, b"\x00")
    assert strap.sequences == [1, 2, 1]


async def test_the_frame_carries_command_sequence_and_payload(
    rig: RigFactory,
) -> None:
    made = await rig(QuietStrap(STRAP_ADDRESS))
    task = asyncio.create_task(
        made.link.request(Command.TOGGLE_REALTIME_HR, b"\x01", timeout=1)
    )
    await wait_for(lambda: made.strap.sequences)
    assert made.strap.sequences == [1]
    assert made.strap.commands == [(LIVE_HEART_RATE, b"\x01")]
    made.strap.reply(1, LIVE_HEART_RATE, body=bytes(3))
    assert await task == CommandReply(
        LIVE_HEART_RATE, 1, CommandResult.SUCCESS, bytes(3)
    )


# --- Responses -------------------------------------------------------------


async def test_the_response_is_returned_with_its_body(rig: RigFactory) -> None:
    made = await rig(SimStrap(STRAP_ADDRESS, battery=64))
    reply = await made.link.request(Command.GET_BATTERY_LEVEL, b"\x00")
    assert reply.command == BATTERY_LEVEL
    assert reply.origin_sequence == 1
    assert reply.result == CommandResult.SUCCESS
    assert reply.ok
    assert struct.unpack_from("<I", reply.body)[0] == 64
    # A response is consumed by the link, not handed on.
    assert made.packets == []


async def test_a_pending_response_is_skipped_and_the_final_one_returned(
    rig: RigFactory,
) -> None:
    # The simulated strap answers the hello twice: first that it is working
    # on it, with an empty body, then with the result.
    made = await rig(SimStrap(STRAP_ADDRESS, battery=64))
    reply = await made.link.request(Command.GET_HELLO, b"\x01")
    assert reply.result == CommandResult.SUCCESS
    assert reply.body == hello_body(641, "5C00000001")
    hello = parse_hello(reply)
    assert hello is not None
    assert hello.battery_percent == 64.1
    assert made.link.statistics["unmatched_replies"] == 0


async def test_firmware_50_38_rejects_the_opening_command_of_revision_3(
    rig: RigFactory,
) -> None:
    assert HELLO_REVISIONS == (3, 1)
    made = await rig(SimStrap(STRAP_ADDRESS, battery=64))
    # The newest revision is the one sent unless another is asked for.
    assert hello_payload() == b"\x03"
    with pytest.raises(CommandError, match="GET_HELLO") as raised:
        await made.link.request(Command.GET_HELLO, hello_payload())
    # The strap answered, with a rejection: that is not a strap that is silent.
    assert type(raised.value) is CommandError
    assert made.link.unanswered == 0
    assert made.link.statistics["unmatched_replies"] == 0

    reply = await made.link.request(Command.GET_HELLO, hello_payload(1))
    assert made.strap.commands == [(HELLO, b"\x03"), (HELLO, b"\x01")]
    assert len(reply.body) == 107
    assert parse_hello(reply) == Hello(
        battery_percent=64.1,
        strap_time=946684924,
        serial="5C00000001",
        firmware="50.38.1.0",
    )


async def test_firmware_50_44_answers_the_opening_command_of_revision_3(
    rig: RigFactory,
) -> None:
    made = await rig(SimStrap(STRAP_ADDRESS, battery=64, firmware="50.44.1.0"))
    reply = await made.link.request(Command.GET_HELLO, hello_payload())
    assert made.strap.commands == [(HELLO, b"\x03")]
    # The body of this revision is four bytes longer. What is read from it
    # sits where it sits in the older one.
    assert len(reply.body) == 111
    assert parse_hello(reply) == Hello(
        battery_percent=64.1,
        strap_time=946684924,
        serial="5C00000001",
        firmware="50.44.1.0",
    )
    assert made.link.statistics["unmatched_replies"] == 0


async def test_a_request_waits_while_the_strap_only_reports_pending(
    rig: RigFactory,
) -> None:
    made = await rig(QuietStrap(STRAP_ADDRESS))
    task = asyncio.create_task(made.link.request(Command.GET_HELLO, b"\x01", timeout=2))
    await wait_for(lambda: made.strap.sequences)
    made.strap.reply(1, HELLO, CommandResult.PENDING, b"one")
    made.strap.reply(1, HELLO, CommandResult.PENDING, b"two")
    await turns()
    assert not task.done()
    made.strap.reply(1, HELLO, CommandResult.SUCCESS, b"end")
    assert await task == CommandReply(HELLO, 1, CommandResult.SUCCESS, b"end")
    assert made.link.statistics["unmatched_replies"] == 0


async def test_a_pending_response_alone_ends_in_a_command_error(
    rig: RigFactory,
) -> None:
    made = await rig(QuietStrap(STRAP_ADDRESS))
    task = asyncio.create_task(
        made.link.request(Command.GET_HELLO, b"\x01", timeout=0.05)
    )
    await wait_for(lambda: made.strap.sequences)
    made.strap.reply(1, HELLO, CommandResult.PENDING)
    with pytest.raises(CommandTimeoutError, match="No response to command GET_HELLO"):
        await task


@pytest.mark.parametrize(
    "result", [CommandResult.FAILURE, CommandResult.UNSUPPORTED, 7]
)
async def test_a_response_that_is_not_success_raises_command_error(
    rig: RigFactory, result: int
) -> None:
    made = await rig(QuietStrap(STRAP_ADDRESS))
    task = asyncio.create_task(
        made.link.request(Command.GET_BATTERY_LEVEL, b"\x00", timeout=2)
    )
    await wait_for(lambda: made.strap.sequences)
    made.strap.reply(1, BATTERY_LEVEL, result, bytes(3))
    with pytest.raises(CommandError) as raised:
        await task
    # The strap did answer: this is not the error for a strap that is silent.
    assert not isinstance(raised.value, CommandTimeoutError)
    assert "GET_BATTERY_LEVEL" in str(raised.value)
    assert str(int(result)) in str(raised.value)
    # The link is free again, and the next command gets the next sequence.
    task = asyncio.create_task(
        made.link.request(Command.GET_BATTERY_LEVEL, b"\x00", timeout=2)
    )
    await wait_for(lambda: made.strap.sequences == [1, 2])
    made.strap.reply(2, BATTERY_LEVEL, body=bytes(3))
    assert (await task).ok


async def test_a_rejected_command_raises_command_error(rig: RigFactory) -> None:
    made = await rig()
    made.strap.failing.add(BODY_STATUS)
    with pytest.raises(CommandError, match="GET_BODY_STATUS") as raised:
        await made.link.request(Command.GET_BODY_STATUS, b"\x01")
    assert type(raised.value) is CommandError
    assert made.strap.commands == [(BODY_STATUS, b"\x01")]
    assert (await made.link.request(Command.GET_BATTERY_LEVEL, b"\x00")).ok


async def test_silence_raises_the_timeout_error_after_the_timeout(
    rig: RigFactory,
) -> None:
    made = await rig()
    made.strap.silent.add(BATTERY_LEVEL)
    started = time.monotonic()
    with pytest.raises(
        CommandTimeoutError, match="No response to command GET_BATTERY_LEVEL"
    ) as raised:
        await made.link.request(Command.GET_BATTERY_LEVEL, b"\x00", timeout=0.1)
    waited = time.monotonic() - started
    assert 0.09 <= waited < 3
    # Whoever only asks whether a command failed is told so as well.
    assert isinstance(raised.value, CommandError)
    assert isinstance(raised.value.__cause__, TimeoutError)
    assert made.strap.commands == [(BATTERY_LEVEL, b"\x00")]
    # The command was written once: the link does not repeat it by itself.
    made.strap.silent.clear()
    assert (await made.link.request(Command.GET_BATTERY_LEVEL, b"\x00")).ok
    assert len(made.strap.commands) == 2


def test_the_timeout_error_is_a_command_error_and_not_the_other_way_round() -> None:
    assert issubclass(CommandTimeoutError, CommandError)
    assert not issubclass(CommandError, CommandTimeoutError)
    assert not issubclass(CommandNotAllowedError, CommandError)


async def test_a_response_that_comes_after_the_timeout_is_counted(
    rig: RigFactory,
) -> None:
    made = await rig(QuietStrap(STRAP_ADDRESS))
    with pytest.raises(CommandTimeoutError):
        await made.link.request(Command.GET_BATTERY_LEVEL, b"\x00", timeout=0.02)
    made.strap.reply(1, BATTERY_LEVEL, body=bytes(3))
    assert made.link.statistics["unmatched_replies"] == 1
    # It does not answer the next command either.
    task = asyncio.create_task(
        made.link.request(Command.GET_BODY_STATUS, b"\x01", timeout=2)
    )
    await wait_for(lambda: made.strap.sequences == [1, 2])
    made.strap.reply(1, BATTERY_LEVEL, body=bytes(3))
    await turns()
    assert not task.done()
    assert made.link.statistics["unmatched_replies"] == 2
    made.strap.reply(2, BODY_STATUS, body=b"own")
    assert (await task).body == b"own"


async def test_responses_for_unknown_sequences_are_counted(rig: RigFactory) -> None:
    made = await rig(QuietStrap(STRAP_ADDRESS))
    made.strap.reply(9, BATTERY_LEVEL)
    made.strap.reply(200, HELLO, CommandResult.PENDING)
    assert made.link.statistics["unmatched_replies"] == 2
    task = asyncio.create_task(
        made.link.request(Command.GET_BATTERY_LEVEL, b"\x00", timeout=2)
    )
    await wait_for(lambda: made.strap.sequences)
    made.strap.reply(2, BATTERY_LEVEL)
    await turns()
    assert not task.done()
    assert made.link.statistics["unmatched_replies"] == 3
    made.strap.reply(1, BATTERY_LEVEL, body=bytes(3))
    # A second final response to the same command has nothing to answer.
    made.strap.reply(1, BATTERY_LEVEL, body=bytes(3))
    assert (await task).ok
    assert made.link.statistics == {
        "dropped_bytes": 0,
        "rejected_frames": 0,
        "unmatched_replies": 4,
    }
    assert made.packets == []


async def test_a_response_too_short_to_carry_a_result_is_ignored(
    rig: RigFactory,
) -> None:
    made = await rig(QuietStrap(STRAP_ADDRESS))
    task = asyncio.create_task(
        made.link.request(Command.GET_BATTERY_LEVEL, b"\x00", timeout=2)
    )
    await wait_for(lambda: made.strap.sequences)
    made.strap.send(UUID_GEN5_REPLIES, bytes([36, 0, BATTERY_LEVEL, 1]))
    await turns()
    assert not task.done()
    assert made.packets == []
    made.strap.reply(1, BATTERY_LEVEL, body=bytes(3))
    assert (await task).ok


async def test_concurrent_requests_are_serialised_and_each_gets_its_own_response(
    rig: RigFactory,
) -> None:
    made = await rig(QuietStrap(STRAP_ADDRESS))
    link, strap = made.link, made.strap
    first = asyncio.create_task(
        link.request(Command.GET_BATTERY_LEVEL, b"\x00", timeout=2)
    )
    second = asyncio.create_task(
        link.request(Command.GET_BODY_STATUS, b"\x01", timeout=2)
    )
    third = asyncio.create_task(
        link.request(Command.GET_POWERPACK_INFO, b"\x01", timeout=2)
    )
    await turns()
    # Only the first is on its way: the others wait for its response.
    assert strap.commands == [(BATTERY_LEVEL, b"\x00")]
    assert strap.sequences == [1]

    strap.reply(1, BATTERY_LEVEL, body=b"one")
    assert await first == CommandReply(BATTERY_LEVEL, 1, CommandResult.SUCCESS, b"one")
    await wait_for(lambda: len(strap.commands) == 2)
    assert strap.commands[1] == (BODY_STATUS, b"\x01")
    assert strap.sequences == [1, 2]
    assert not second.done()
    assert not third.done()

    strap.reply(2, BODY_STATUS, body=b"two")
    assert await second == CommandReply(BODY_STATUS, 2, CommandResult.SUCCESS, b"two")
    await wait_for(lambda: len(strap.commands) == 3)
    assert strap.commands[2] == (POWERPACK_INFO, b"\x01")
    assert strap.sequences == [1, 2, 3]

    strap.reply(3, POWERPACK_INFO, body=b"six")
    assert await third == CommandReply(POWERPACK_INFO, 3, CommandResult.SUCCESS, b"six")
    assert link.statistics["unmatched_replies"] == 0


async def test_many_concurrent_requests_all_complete(rig: RigFactory) -> None:
    made = await rig(SequencedStrap(STRAP_ADDRESS))
    replies = await asyncio.gather(
        *(made.link.request(Command.GET_BATTERY_LEVEL, b"\x00") for _ in range(40))
    )
    assert [reply.origin_sequence for reply in replies] == list(range(1, 41))
    assert made.strap.sequences == list(range(1, 41))


async def test_a_failed_request_does_not_hold_up_the_one_behind_it(
    rig: RigFactory,
) -> None:
    made = await rig(QuietStrap(STRAP_ADDRESS))
    first = asyncio.create_task(
        made.link.request(Command.GET_BATTERY_LEVEL, b"\x00", timeout=0.05)
    )
    second = asyncio.create_task(
        made.link.request(Command.GET_BODY_STATUS, b"\x01", timeout=2)
    )
    with pytest.raises(CommandTimeoutError):
        await first
    await wait_for(lambda: made.strap.sequences == [1, 2])
    made.strap.reply(2, BODY_STATUS, body=b"two")
    assert (await second).body == b"two"


async def test_a_cancelled_request_frees_the_link(rig: RigFactory) -> None:
    made = await rig(QuietStrap(STRAP_ADDRESS))
    first = asyncio.create_task(
        made.link.request(Command.GET_BATTERY_LEVEL, b"\x00", timeout=2)
    )
    await wait_for(lambda: made.strap.sequences)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    # Its response has nothing to answer any more.
    made.strap.reply(1, BATTERY_LEVEL, body=bytes(3))
    assert made.link.statistics["unmatched_replies"] == 1
    second = asyncio.create_task(
        made.link.request(Command.GET_BODY_STATUS, b"\x01", timeout=2)
    )
    await wait_for(lambda: made.strap.sequences == [1, 2])
    made.strap.reply(2, BODY_STATUS, body=b"two")
    assert (await second).body == b"two"


async def test_a_response_with_the_right_sequence_and_another_command_is_not_taken(
    rig: RigFactory,
) -> None:
    made = await rig(QuietStrap(STRAP_ADDRESS))
    task = asyncio.create_task(
        made.link.request(Command.GET_BATTERY_LEVEL, b"\x00", timeout=2)
    )
    await wait_for(lambda: made.strap.sequences)
    # Responses that name the sequence of the command on its way, but answer
    # another command: a result, a rejection and a notice that more follows.
    made.strap.reply(1, BODY_STATUS, body=b"not")
    made.strap.reply(1, BODY_STATUS, CommandResult.FAILURE)
    made.strap.reply(1, HELLO, CommandResult.PENDING)
    await turns()
    # The rejection of the other command has not failed this one.
    assert not task.done()
    assert made.link.statistics["unmatched_replies"] == 3
    assert made.packets == []

    made.strap.reply(1, BATTERY_LEVEL, body=b"own")
    assert await task == CommandReply(BATTERY_LEVEL, 1, CommandResult.SUCCESS, b"own")
    assert made.link.statistics["unmatched_replies"] == 3


async def test_a_request_can_be_bounded_while_another_one_holds_the_link(
    rig: RigFactory,
) -> None:
    made = await rig(QuietStrap(STRAP_ADDRESS))
    first = asyncio.create_task(
        made.link.request(Command.GET_BATTERY_LEVEL, b"\x00", timeout=2)
    )
    await wait_for(lambda: made.strap.sequences == [1])

    # The second request waits for the link, for longer than it is given.
    started = time.monotonic()
    with pytest.raises(TimeoutError) as raised:
        async with asyncio.timeout(0.05):
            await made.link.request(Command.TOGGLE_REALTIME_HR, b"\x00", timeout=1)
    assert time.monotonic() - started < 1
    # It was the bound that ended it, not a strap that stayed silent.
    assert type(raised.value) is TimeoutError
    assert made.link.unanswered == 0
    # Nothing of it was written, and it took no sequence number.
    assert made.strap.commands == [(BATTERY_LEVEL, b"\x00")]

    made.strap.reply(1, BATTERY_LEVEL, body=b"one")
    assert (await first).body == b"one"
    second = asyncio.create_task(
        made.link.request(Command.GET_BODY_STATUS, b"\x01", timeout=2)
    )
    await wait_for(lambda: made.strap.sequences == [1, 2])
    made.strap.reply(2, BODY_STATUS, body=b"two")
    assert (await second).body == b"two"
    assert made.link.statistics["unmatched_replies"] == 0


async def test_a_bound_that_ends_a_request_on_its_way_frees_the_link(
    rig: RigFactory,
) -> None:
    made = await rig(QuietStrap(STRAP_ADDRESS))
    with pytest.raises(TimeoutError) as raised:
        async with asyncio.timeout(0.05):
            await made.link.request(Command.TOGGLE_REALTIME_HR, b"\x00", timeout=3)
    assert type(raised.value) is TimeoutError
    assert made.strap.commands == [(LIVE_HEART_RATE, b"\x00")]
    # The strap was not given the time the request allowed it, so its silence
    # is not held against it.
    assert made.link.unanswered == 0

    task = asyncio.create_task(
        made.link.request(Command.GET_BATTERY_LEVEL, b"\x00", timeout=2)
    )
    await wait_for(lambda: made.strap.sequences == [1, 2])
    made.strap.reply(2, BATTERY_LEVEL, body=bytes(3))
    assert (await task).ok


# --- A strap that is gone ---------------------------------------------------


async def test_a_command_on_its_way_fails_at_once_when_the_link_is_given_up(
    rig: RigFactory,
) -> None:
    made = await rig(QuietStrap(STRAP_ADDRESS))
    task = asyncio.create_task(
        made.link.request(Command.GET_BATTERY_LEVEL, b"\x00", timeout=30)
    )
    await wait_for(lambda: made.strap.sequences == [1])

    started = time.monotonic()
    made.link.fail_pending("The strap disconnected")
    with pytest.raises(CommandError, match="The strap disconnected") as raised:
        await task
    assert time.monotonic() - started < 3
    # Not the error for a strap that stays silent, and not counted as one.
    assert type(raised.value) is CommandError
    assert made.link.unanswered == 0
    # A response that still comes has nothing to answer.
    made.strap.reply(1, BATTERY_LEVEL, body=bytes(3))
    assert made.link.statistics["unmatched_replies"] == 1

    # The link is free: the next command goes out and is answered.
    task = asyncio.create_task(
        made.link.request(Command.GET_BODY_STATUS, b"\x01", timeout=2)
    )
    await wait_for(lambda: made.strap.sequences == [1, 2])
    made.strap.reply(2, BODY_STATUS, body=b"own")
    assert (await task).body == b"own"
    assert made.link.unanswered == 0


async def test_giving_up_the_link_fails_the_command_on_its_way_and_no_other(
    rig: RigFactory,
) -> None:
    made = await rig(QuietStrap(STRAP_ADDRESS))
    # Nothing is on its way: nothing happens.
    made.link.fail_pending("The strap disconnected")

    # A command whose response has arrived, but which has not come round to
    # taking it yet, keeps its response.
    answered = asyncio.create_task(
        made.link.request(Command.GET_BATTERY_LEVEL, b"\x00", timeout=2)
    )
    await wait_for(lambda: made.strap.sequences == [1])
    made.strap.reply(1, BATTERY_LEVEL, body=b"one")
    made.link.fail_pending("The strap disconnected")
    assert (await answered).body == b"one"

    # Of two commands, the one that is on its way fails. The one that still
    # waits for the link is written after it.
    first = asyncio.create_task(
        made.link.request(Command.GET_BODY_STATUS, b"\x01", timeout=2)
    )
    second = asyncio.create_task(
        made.link.request(Command.GET_POWERPACK_INFO, b"\x01", timeout=2)
    )
    await wait_for(lambda: made.strap.sequences == [1, 2])
    made.link.fail_pending("The strap disconnected")
    with pytest.raises(CommandError, match="The strap disconnected"):
        await first
    await wait_for(lambda: made.strap.sequences == [1, 2, 3])
    assert not second.done()
    made.strap.reply(3, POWERPACK_INFO, body=b"two")
    assert (await second).body == b"two"
    assert made.link.unanswered == 0
    assert made.link.statistics["unmatched_replies"] == 0


async def test_two_unanswered_commands_stay_counted_when_the_link_is_given_up(
    rig: RigFactory,
) -> None:
    made = await rig(QuietStrap(STRAP_ADDRESS))
    for _ in range(2):
        with pytest.raises(CommandTimeoutError):
            await made.link.request(Command.GET_BATTERY_LEVEL, b"\x00", timeout=0.01)
    task = asyncio.create_task(
        made.link.request(Command.GET_BATTERY_LEVEL, b"\x00", timeout=2)
    )
    await wait_for(lambda: made.strap.sequences == [1, 2, 3])
    made.link.fail_pending("The strap disconnected")
    with pytest.raises(CommandError):
        await task
    # Neither counted up nor set back: the strap did not answer, and it was
    # not given the time to.
    assert made.link.unanswered == 2


# --- Commands the strap leaves unanswered ----------------------------------


async def test_a_link_starts_without_unanswered_commands(rig: RigFactory) -> None:
    made = await rig()
    assert made.link.unanswered == 0
    for _ in range(3):
        assert (await made.link.request(Command.GET_BATTERY_LEVEL, b"\x00")).ok
    assert made.link.unanswered == 0


async def test_each_command_without_any_response_is_counted(rig: RigFactory) -> None:
    made = await rig(QuietStrap(STRAP_ADDRESS))
    for expected in (1, 2, 3, 4, 5):
        with pytest.raises(CommandTimeoutError):
            await made.link.request(Command.GET_BATTERY_LEVEL, b"\x00", timeout=0.01)
        assert made.link.unanswered == expected
    assert made.strap.sequences == [1, 2, 3, 4, 5]
    # The count is not part of the statistics the diagnostics show.
    assert made.link.statistics == {
        "dropped_bytes": 0,
        "rejected_frames": 0,
        "unmatched_replies": 0,
    }


@pytest.mark.parametrize(
    "result",
    [
        CommandResult.SUCCESS,
        CommandResult.FAILURE,
        CommandResult.UNSUPPORTED,
        CommandResult.PENDING,
    ],
)
async def test_any_response_to_the_command_on_its_way_resets_the_count(
    rig: RigFactory, result: CommandResult
) -> None:
    made = await rig(QuietStrap(STRAP_ADDRESS))
    for _ in range(2):
        with pytest.raises(CommandTimeoutError):
            await made.link.request(Command.GET_BATTERY_LEVEL, b"\x00", timeout=0.01)
    assert made.link.unanswered == 2

    task = asyncio.create_task(
        made.link.request(Command.GET_BODY_STATUS, b"\x01", timeout=2)
    )
    await wait_for(lambda: made.strap.sequences == [1, 2, 3])
    # Writing a command resets nothing.
    assert made.link.unanswered == 2
    made.strap.reply(3, BODY_STATUS, result, b"any")
    # The response does, the moment it arrives.
    assert made.link.unanswered == 0

    if result == CommandResult.PENDING:
        await turns()
        assert not task.done()
        made.strap.reply(3, BODY_STATUS, body=b"end")
        assert (await task).body == b"end"
    elif result == CommandResult.SUCCESS:
        assert (await task).body == b"any"
    else:
        with pytest.raises(CommandError) as raised:
            await task
        assert type(raised.value) is CommandError
    assert made.link.unanswered == 0


async def test_a_command_that_got_no_more_than_a_pending_response_is_counted(
    rig: RigFactory,
) -> None:
    made = await rig(QuietStrap(STRAP_ADDRESS))
    for _ in range(2):
        with pytest.raises(CommandTimeoutError):
            await made.link.request(Command.GET_BATTERY_LEVEL, b"\x00", timeout=0.01)
    task = asyncio.create_task(
        made.link.request(Command.GET_HELLO, b"\x01", timeout=0.05)
    )
    await wait_for(lambda: made.strap.sequences == [1, 2, 3])
    made.strap.reply(3, HELLO, CommandResult.PENDING)
    assert made.link.unanswered == 0
    with pytest.raises(CommandTimeoutError):
        await task
    # The count started anew with the pending response.
    assert made.link.unanswered == 1


async def test_what_does_not_answer_the_command_on_its_way_leaves_the_count(
    rig: RigFactory,
) -> None:
    made = await rig(QuietStrap(STRAP_ADDRESS))
    for _ in range(2):
        with pytest.raises(CommandTimeoutError):
            await made.link.request(Command.GET_BATTERY_LEVEL, b"\x00", timeout=0.01)
    assert made.link.unanswered == 2

    # The response to a command that was given up, too late.
    made.strap.reply(1, BATTERY_LEVEL, body=bytes(3))
    assert made.link.unanswered == 2

    task = asyncio.create_task(
        made.link.request(Command.GET_BODY_STATUS, b"\x01", timeout=2)
    )
    await wait_for(lambda: made.strap.sequences == [1, 2, 3])
    # A response for a sequence nothing waits for, one for the right sequence
    # and another command, and one too short to carry a result.
    made.strap.reply(9, BODY_STATUS, body=b"not")
    made.strap.reply(3, BATTERY_LEVEL, body=b"not")
    made.strap.reply(3, HELLO, CommandResult.PENDING)
    made.strap.send(UUID_GEN5_REPLIES, bytes([36, 0, BODY_STATUS, 3]))
    # What the strap sends by itself.
    made.strap.send_live_heart_rate(71)
    made.strap.send_event(EventId.DOUBLE_TAP, 1798065000)
    await turns()
    assert not task.done()
    assert made.link.unanswered == 2
    assert made.link.statistics["unmatched_replies"] == 4
    assert len(made.packets) == 2

    made.strap.reply(3, BODY_STATUS, body=b"own")
    assert (await task).body == b"own"
    assert made.link.unanswered == 0


async def test_a_command_that_was_not_given_its_time_is_not_counted(
    rig: RigFactory,
) -> None:
    made = await rig(QuietStrap(STRAP_ADDRESS))
    with pytest.raises(CommandTimeoutError):
        await made.link.request(Command.GET_BATTERY_LEVEL, b"\x00", timeout=0.01)
    assert made.link.unanswered == 1

    # A command that must not be sent is not written at all.
    with pytest.raises(CommandNotAllowedError):
        await made.link.request(Command.GET_CLOCK, b"\x00")
    assert made.link.unanswered == 1

    # A request that is cancelled while it waits for its response.
    task = asyncio.create_task(
        made.link.request(Command.GET_BATTERY_LEVEL, b"\x00", timeout=2)
    )
    await wait_for(lambda: len(made.strap.commands) == 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert made.link.unanswered == 1

    # A write that fails because the connection is gone.
    made.strap.drop()
    with pytest.raises(BleakError, match="Not connected"):
        await made.link.request(Command.GET_BATTERY_LEVEL, b"\x00")
    assert made.link.unanswered == 1
    assert made.strap.commands == [(BATTERY_LEVEL, b"\x00")] * 2


# --- What the strap sends by itself ----------------------------------------


async def test_other_frames_are_handed_on_with_their_characteristic(
    rig: RigFactory,
) -> None:
    made = await rig()
    sample = live_heart_rate_content(71, (1024,))
    event = event_content(EventId.DOUBLE_TAP, 1798065000)
    made.strap.send(UUID_GEN5_DATA, sample)
    made.strap.send(UUID_GEN5_EVENTS, event)
    made.strap.send(UUID_GEN5_DATA, event)
    assert made.packets == [
        (Channel.DATA, Packet(G5, sample)),
        (Channel.EVENTS, Packet(G5, event)),
        (Channel.DATA, Packet(G5, event)),
    ]
    assert made.link.statistics["unmatched_replies"] == 0


async def test_generation_4_frames_are_handed_on(rig: RigFactory) -> None:
    made = await rig(SimStrap(STRAP_ADDRESS, generation=G4))
    sample = live_heart_rate_content(71, (850,))
    made.strap.send(UUID_GEN4_DATA, sample)
    assert made.packets == [(Channel.DATA, Packet(G4, sample))]
    reply = await made.link.request(Command.GET_BATTERY_LEVEL, b"\x00")
    assert struct.unpack_from("<H", reply.body)[0] == 871


async def test_two_frames_in_one_notification_are_both_handed_on(
    rig: RigFactory,
) -> None:
    made = await rig()
    first = event_content(EventId.WRIST_OFF, 1798065000)
    second = event_content(EventId.WRIST_ON, 1798065004)
    made.strap.notify(
        UUID_GEN5_EVENTS, wrap_content(G5, first) + wrap_content(G5, second)
    )
    assert made.packets == [
        (Channel.EVENTS, Packet(G5, first)),
        (Channel.EVENTS, Packet(G5, second)),
    ]


async def test_a_long_frame_is_reassembled_from_its_notifications(
    rig: RigFactory,
) -> None:
    made = await rig()
    record = record_content(1798065000, steps=77)
    frame = wrap_content(G5, record)
    assert len(frame) == 124
    parts = pieces(frame)
    assert len(parts) == 7
    for part in parts[:-1]:
        made.strap.notify(UUID_GEN5_DATA, part)
        assert made.packets == []
    made.strap.notify(UUID_GEN5_DATA, parts[-1])
    assert made.packets == [(Channel.DATA, Packet(G5, record))]
    assert made.link.statistics["dropped_bytes"] == 0
    assert made.link.statistics["rejected_frames"] == 0


async def test_frames_are_reassembled_per_characteristic_when_they_interleave(
    rig: RigFactory,
) -> None:
    made = await rig(QuietStrap(STRAP_ADDRESS))
    task = asyncio.create_task(made.link.request(Command.GET_HELLO, b"\x01", timeout=2))
    await wait_for(lambda: made.strap.sequences)

    record = record_content(1798065000, steps=77)
    event = event_content(EventId.BATTERY_LEVEL, 1798065000, battery_tenths=655)
    body = hello_body(871, "5C00000001")
    streams = {
        UUID_GEN5_DATA: pieces(wrap_content(G5, record)),
        UUID_GEN5_EVENTS: pieces(wrap_content(G5, event)),
        UUID_GEN5_REPLIES: pieces(wrap_content(G5, reply_content(HELLO, 1, body=body))),
    }
    assert [len(parts) for parts in streams.values()] == [7, 2, 7]
    # One piece of each characteristic in turn, as long as there are any.
    for round_ in zip_longest(*streams.values()):
        for uuid, part in zip(streams, round_, strict=True):
            if part is not None:
                made.strap.notify(uuid, part)

    assert sorted(made.packets) == sorted(
        [(Channel.EVENTS, Packet(G5, event)), (Channel.DATA, Packet(G5, record))]
    )
    reply = await task
    assert reply == CommandReply(HELLO, 1, CommandResult.SUCCESS, body)
    assert made.link.statistics == {
        "dropped_bytes": 0,
        "rejected_frames": 0,
        "unmatched_replies": 0,
    }


async def test_bytes_that_are_no_frame_are_counted_and_skipped(
    rig: RigFactory,
) -> None:
    made = await rig()
    event = event_content(EventId.DOUBLE_TAP, 1798065000)
    made.strap.notify(UUID_GEN5_EVENTS, b"\x00\x01\x02" + wrap_content(G5, event))
    assert made.packets == [(Channel.EVENTS, Packet(G5, event))]
    assert made.link.statistics["dropped_bytes"] == 3

    damaged = bytearray(wrap_content(G5, event))
    damaged[10] ^= 0xFF
    made.strap.notify(UUID_GEN5_DATA, bytes(damaged))
    assert len(made.packets) == 1
    assert made.link.statistics["rejected_frames"] == 1
    # The counters add up what every characteristic saw.
    assert made.link.statistics["dropped_bytes"] >= 3


async def test_the_statistics_are_three_counters_and_nothing_of_what_was_refused(
    rig: RigFactory,
) -> None:
    strap = SimStrap(STRAP_ADDRESS)
    made = await rig(strap)
    event = event_content(EventId.DOUBLE_TAP, 1798065000)
    frame = wrap_content(G5, event)
    # The answer that names the PowerPack the strap last met, by its address
    # and its serial number, damaged on its way.
    body = strap._answer(POWERPACK_INFO, b"\x01")
    assert body[2:8] == bytes.fromhex("aabbcc500002")
    damaged = bytearray(wrap_content(G5, reply_content(POWERPACK_INFO, 1, body=body)))
    damaged[-1] ^= 0xFF

    made.strap.notify(UUID_GEN5_REPLIES, bytes(damaged))
    # A start byte with no frame behind it, and bytes that begin like nothing.
    made.strap.notify(UUID_GEN5_DATA, bytes.fromhex("aa050607") + frame)
    made.strap.notify(UUID_GEN5_EVENTS, b"\x00\x01\x02" + frame)

    statistics = made.link.statistics
    # Counters, and nothing else: any part of what was refused can be part
    # of an address.
    assert set(statistics) == {"dropped_bytes", "rejected_frames", "unmatched_replies"}
    assert all(type(value) is int for value in statistics.values())
    assert statistics["rejected_frames"] == 1
    assert statistics["unmatched_replies"] == 0
    # The damaged frame, less the byte its rejection counts for, the four
    # bytes of the stray start, and the three bytes of nothing.
    assert statistics["dropped_bytes"] == len(damaged) - 1 + 4 + 3
    for reassembler in made.link._reassemblers.values():
        kept = {
            name: value
            for name, value in vars(reassembler).items()
            if isinstance(value, bytes | bytearray) and value
        }
        assert kept == {}
    # The frames around all of this were handed on.
    assert made.packets == [
        (Channel.DATA, Packet(G5, event)),
        (Channel.EVENTS, Packet(G5, event)),
    ]


# --- A tap on everything the strap sends ------------------------------------


async def test_the_tap_gets_every_packet_as_it_arrives_before_a_response_is_matched(
    rig: RigFactory,
) -> None:
    seen: list[tuple[Channel, Packet, int, int]] = []

    def _tap(channel: Channel, packet: Packet) -> None:
        link = made.link
        seen.append((channel, packet, link.unanswered, link.unmatched_replies))

    made = await rig(QuietStrap(STRAP_ADDRESS), on_any_packet=_tap)
    for _ in range(2):
        with pytest.raises(CommandTimeoutError):
            await made.link.request(Command.GET_BATTERY_LEVEL, b"\x00", timeout=0.01)
    assert seen == []
    task = asyncio.create_task(
        made.link.request(Command.GET_BODY_STATUS, b"\x01", timeout=2)
    )
    await wait_for(lambda: made.strap.sequences == [1, 2, 3])

    sample = live_heart_rate_content(71, (1024,))
    event = event_content(EventId.DOUBLE_TAP, 1798065000)
    stray = reply_content(HELLO, 9, body=b"not")
    pending = reply_content(BODY_STATUS, 3, CommandResult.PENDING)
    final = reply_content(BODY_STATUS, 3, body=b"own")
    made.strap.send(UUID_GEN5_DATA, sample)
    made.strap.send(UUID_GEN5_REPLIES, stray)
    made.strap.send(UUID_GEN5_EVENTS, event)
    made.strap.send(UUID_GEN5_REPLIES, pending)
    made.strap.send(UUID_GEN5_REPLIES, final)

    # Everything, in the order it arrived, responses too. Each response was
    # shown before the link did anything with it: the response nothing
    # waited for was not counted yet, and the one that was waited for had
    # not yet set the count of unanswered commands back.
    assert seen == [
        (Channel.DATA, Packet(G5, sample), 2, 0),
        (Channel.REPLIES, Packet(G5, padded(stray)), 2, 0),
        (Channel.EVENTS, Packet(G5, event), 2, 1),
        (Channel.REPLIES, Packet(G5, padded(pending)), 2, 1),
        (Channel.REPLIES, Packet(G5, padded(final)), 0, 1),
    ]
    assert (await task).body.rstrip(b"\x00") == b"own"
    # What is not a response still goes where it went before, and only that.
    assert made.packets == [
        (Channel.DATA, Packet(G5, sample)),
        (Channel.EVENTS, Packet(G5, event)),
    ]
    assert made.link.unanswered == 0
    assert made.link.statistics["unmatched_replies"] == 1


async def test_the_tap_gets_nothing_of_a_frame_that_does_not_verify(
    rig: RigFactory,
) -> None:
    seen: list[tuple[Channel, Packet]] = []
    made = await rig(
        on_any_packet=lambda channel, packet: seen.append((channel, packet))
    )
    event = event_content(EventId.DOUBLE_TAP, 1798065000)
    damaged = bytearray(wrap_content(G5, event))
    damaged[-1] ^= 0xFF

    made.strap.notify(UUID_GEN5_EVENTS, bytes(damaged))
    made.strap.notify(UUID_GEN5_EVENTS, b"\x00\x01\x02")
    assert seen == []
    assert made.packets == []
    made.strap.notify(UUID_GEN5_EVENTS, wrap_content(G5, event))
    assert seen == [(Channel.EVENTS, Packet(G5, event))]
    assert made.packets == seen


@pytest.mark.parametrize("generation", [G5, G4])
async def test_a_link_without_a_tap_works_as_one_with_a_tap(
    rig: RigFactory, generation: Generation
) -> None:
    seen: list[tuple[Channel, Packet]] = []
    tapped = await rig(
        SimStrap(STRAP_ADDRESS, generation=generation, battery=64),
        on_any_packet=lambda channel, packet: seen.append((channel, packet)),
    )
    plain = await rig(
        SimStrap(STRAP_ADDRESS, generation=generation, battery=64),
        on_any_packet=None,
    )
    default = await rig(SimStrap(STRAP_ADDRESS, generation=generation, battery=64))
    sample = live_heart_rate_content(71, (1024,))

    replies = []
    for made in (tapped, plain, default):
        made.strap.send(made.strap._uuids[4], sample)
        replies.append(await made.link.request(Command.GET_BATTERY_LEVEL, b"\x00"))
        with pytest.raises(CommandNotAllowedError):
            await made.link.request(Command.GET_CLOCK, b"\x00")
    # The same answers, the same packets handed on, the same counters.
    assert replies[0] == replies[1] == replies[2]
    assert replies[0].ok
    assert tapped.packets == plain.packets == default.packets
    assert tapped.packets == [(Channel.DATA, Packet(generation, sample))]
    assert tapped.link.statistics == plain.link.statistics == default.link.statistics
    assert tapped.strap.commands == plain.strap.commands == default.strap.commands
    # Only the tap saw the response as well.
    assert [channel for channel, _packet in seen] == [Channel.DATA, Channel.REPLIES]
    assert seen[1][1].content[2] == BATTERY_LEVEL


# --- Commands that must not be sent ----------------------------------------


@pytest.mark.parametrize("generation", [G5, G4])
async def test_a_blocked_command_is_never_written(
    rig: RigFactory, generation: Generation
) -> None:
    made = await rig(
        SimStrap(STRAP_ADDRESS, generation=generation), allow_history_acknowledge=True
    )
    assert len(BLOCKED_COMMANDS) == 25
    for command in BLOCKED_COMMANDS:
        with pytest.raises(CommandNotAllowedError, match="is never sent"):
            await made.link.request(command, b"\x00")  # type: ignore[arg-type]
    assert made.strap.commands == []
    assert (await made.link.request(Command.GET_BATTERY_LEVEL, b"\x00")).ok


@pytest.mark.parametrize(
    ("generation", "allowed"),
    [
        (G5, {3, 10, 19, 20, 22, 23, 26, 34, 48, 84, 145, 151}),
        (G4, {3, 26, 79}),
    ],
)
async def test_nothing_outside_the_list_of_the_generation_is_written(
    rig: RigFactory, generation: Generation, allowed: set[int]
) -> None:
    made = await rig(
        SimStrap(STRAP_ADDRESS, generation=generation), allow_history_acknowledge=True
    )
    refused = []
    for command in range(256):
        if command in allowed:
            continue
        with pytest.raises(CommandNotAllowedError):
            await made.link.request(command, b"\x00")  # type: ignore[arg-type]
        refused.append(command)
    assert len(refused) == 256 - len(allowed)
    assert made.strap.commands == []
    # What is on the list does go out.
    for command in sorted(allowed):
        made.strap.silent.add(command)
        with pytest.raises(CommandTimeoutError):
            await made.link.request(Command(command), bytes(9), timeout=0.001)
    assert [command for command, _payload in made.strap.commands] == sorted(allowed)


def test_the_lists_of_allowed_and_blocked_commands_do_not_overlap() -> None:
    assert not GEN5_ALLOWED_COMMANDS & set(BLOCKED_COMMANDS)
    assert not GEN4_ALLOWED_COMMANDS & set(BLOCKED_COMMANDS)
    assert SEND_HISTORY not in GEN4_ALLOWED_COMMANDS
    assert ACKNOWLEDGE_HISTORY not in GEN4_ALLOWED_COMMANDS
    # Every command that can be sent is one the integration knows, and it
    # knows none of the blocked ones.
    known = {command.value for command in Command}
    assert known >= GEN5_ALLOWED_COMMANDS | GEN4_ALLOWED_COMMANDS
    assert not known & set(BLOCKED_COMMANDS)


async def test_reading_the_clock_is_known_but_never_sent(rig: RigFactory) -> None:
    assert Command.GET_CLOCK == CLOCK
    for generation in (G5, G4):
        made = await rig(SimStrap(STRAP_ADDRESS, generation=generation))
        with pytest.raises(CommandNotAllowedError, match="147"):
            await made.link.request(Command.GET_CLOCK, b"\x00")
        assert made.strap.commands == []


async def test_a_refused_command_leaves_the_link_usable(rig: RigFactory) -> None:
    made = await rig(SequencedStrap(STRAP_ADDRESS))
    with pytest.raises(CommandNotAllowedError):
        await made.link.request(
            Command.ACKNOWLEDGE_HISTORY, b"\x01" + token(314), timeout=1
        )
    assert made.strap.commands == []
    assert (await made.link.request(Command.GET_BATTERY_LEVEL, b"\x00")).ok
    assert made.strap.commands == [(BATTERY_LEVEL, b"\x00")]


# --- Pairing ---------------------------------------------------------------


async def test_a_strap_that_wants_pairing_is_paired_and_the_write_repeated(
    rig: RigFactory,
) -> None:
    strap = SimStrap(STRAP_ADDRESS)
    strap.wants_pairing = True
    made = await rig(strap)
    reply = await made.link.request(Command.GET_BATTERY_LEVEL, b"\x00")
    assert reply.ok
    assert made.client.pair_calls == 1
    assert made.client.paired
    # The strap took the command once: the refused write does not count.
    assert strap.commands == [(BATTERY_LEVEL, b"\x00")]
    assert (await made.link.request(Command.GET_BODY_STATUS, b"\x01")).ok
    assert made.client.pair_calls == 1


@pytest.mark.parametrize(
    "refusal",
    [
        "Insufficient authentication",
        "Insufficient Encryption",
        "ATT error: 0x05 (Insufficient Authentication)",
        "ATT error: 0x0f (Insufficient Encryption)",
        "Authentication required",
        "The link needs ENCRYPTION",
    ],
)
async def test_every_wording_of_the_refusal_leads_to_pairing(
    rig: RigFactory, refusal: str
) -> None:
    made = await rig(LockedStrap(STRAP_ADDRESS, refusal))
    assert (await made.link.request(Command.GET_BATTERY_LEVEL, b"\x00")).ok
    assert made.client.pair_calls == 1
    assert len(made.strap.refusals) == 1


@pytest.mark.parametrize(
    ("client_class", "message"),
    [
        (RefusedClient, "Pairing failed due to error: 82"),
        (DeclinedClient, "The strap did not pair"),
    ],
    ids=["refused", "declined"],
)
async def test_a_strap_that_refuses_to_pair_is_told_apart(
    rig: RigFactory, client_class: type[CountingClient], message: str
) -> None:
    """As a WHOOP 5.0 that is paired with a phone and not in pairing mode."""
    strap = LockedStrap(STRAP_ADDRESS, "Insufficient authentication")
    made = await rig(strap, client_class=client_class)
    with pytest.raises(PairingRefusedError, match=message):
        await made.link.request(Command.GET_BATTERY_LEVEL, b"\x00")
    assert made.client.pair_calls == 1
    # The refused write was not repeated, and no command reached the strap.
    assert len(strap.refusals) == 1
    assert strap.commands == []
    # It is a command error, so a session ends on it as on any other.
    assert issubclass(PairingRefusedError, CommandError)


async def test_pairing_is_attempted_once_only(rig: RigFactory) -> None:
    strap = LockedStrap(STRAP_ADDRESS, "Insufficient authentication")
    made = await rig(strap, client_class=UnpairedClient)
    with pytest.raises(BleakError, match="Insufficient authentication"):
        await made.link.request(Command.GET_BATTERY_LEVEL, b"\x00")
    assert made.client.pair_calls == 1
    # The first write and its one repetition.
    assert len(strap.refusals) == 2

    with pytest.raises(BleakError, match="Insufficient authentication"):
        await made.link.request(Command.GET_BATTERY_LEVEL, b"\x00")
    assert made.client.pair_calls == 1
    assert len(strap.refusals) == 3
    assert strap.commands == []


async def test_pairing_that_is_not_implemented_raises_the_original_error(
    rig: RigFactory,
) -> None:
    strap = LockedStrap(STRAP_ADDRESS, "Insufficient authentication")
    made = await rig(strap, client_class=NoPairingClient)
    with pytest.raises(BleakError) as raised:
        await made.link.request(Command.GET_BATTERY_LEVEL, b"\x00")
    assert raised.value is strap.refusals[0]
    assert raised.value.__cause__ is None
    assert raised.value.__suppress_context__
    assert made.client.pair_calls == 1
    assert len(strap.refusals) == 1
    assert strap.commands == []
    # It is not tried again on this link.
    with pytest.raises(BleakError):
        await made.link.request(Command.GET_BATTERY_LEVEL, b"\x00")
    assert made.client.pair_calls == 1


@pytest.mark.parametrize("refusal", ["Write not permitted", "Not connected"])
async def test_another_write_error_is_raised_without_pairing(
    rig: RigFactory, refusal: str
) -> None:
    strap = LockedStrap(STRAP_ADDRESS, refusal)
    made = await rig(strap)
    with pytest.raises(BleakError) as raised:
        await made.link.request(Command.GET_BATTERY_LEVEL, b"\x00")
    assert raised.value is strap.refusals[0]
    assert made.client.pair_calls == 0
    assert not made.client.paired


async def test_a_write_on_a_closed_connection_raises_and_frees_the_link(
    rig: RigFactory,
) -> None:
    made = await rig()
    made.strap.drop()
    with pytest.raises(BleakError, match="Not connected"):
        await made.link.request(Command.GET_BATTERY_LEVEL, b"\x00")
    with pytest.raises(BleakError, match="Not connected"):
        await made.link.request(Command.GET_BATTERY_LEVEL, b"\x00")
    assert made.client.pair_calls == 0
    assert made.strap.commands == []
