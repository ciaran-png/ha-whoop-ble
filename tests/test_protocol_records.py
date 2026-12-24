"""Tests for the decoders of what a strap sends.

The generation 5 vectors are frames a WHOOP 5.0 strap sent, with the values
they decode to written out. No generation 4 strap was captured: what differs
on that generation is tested with frames built from the documented layout.

The session with the phone app is complete: it holds the console and PowerPack
event frames too, with their bodies replaced by spaces, so that the number of
frames a batch end marker announces can be counted.

Two recordings are from the evening of the same day, after the strap had
updated itself from firmware 50.38.1.0 to 50.44.1.0: frames around things the
wearer did at noted times, and the beat intervals of the same seconds from the
live stream, the stored records and the standard heart rate service.
"""

from collections import Counter
from collections.abc import Callable
from itertools import pairwise
import math
import struct
from typing import Any

import pytest

from custom_components.whoop_ble.protocol import (
    Command,
    CommandReply,
    CommandResult,
    DataRange,
    EventId,
    Generation,
    Hello,
    HistoryMarker,
    HistoryRecord,
    LiveHeartRate,
    MetadataKind,
    Packet,
    PacketType,
    PowerPackInfo,
    StrapEvent,
    parse_battery_level,
    parse_body_status,
    parse_clock,
    parse_data_range,
    parse_event,
    parse_frame,
    parse_heart_rate_measurement,
    parse_hello,
    parse_history_marker,
    parse_history_record,
    parse_live_heart_rate,
    parse_powerpack_info,
    parse_reply,
    ticks_to_ms,
    wrap_content,
)

from .sim import (
    event_content,
    hello_body,
    live_heart_rate_content,
    load_fixture,
    marker_content,
    record_content,
    reply_content,
    token,
)

G5 = Generation.GEN5
G4 = Generation.GEN4

FIRST_FRAMES = load_fixture("whoop5_first_session.json")["frames"]
EXCERPT_FRAMES = load_fixture("whoop5_app_session_excerpt.json")["frames"]
APP_FRAMES = load_fixture("whoop5_app_session.json")["frames"]
HEART_RATE_SECTIONS = {
    section["name"]: section["samples"]
    for section in load_fixture("whoop5_heart_rate_intervals.json")["sections"]
}
EVENING_FRAMES = load_fixture("whoop5_evening_actions.json")["frames"]
BEAT_FIXTURE = load_fixture("whoop5_beat_intervals.json")
BEAT_FRAMES = BEAT_FIXTURE["frames"]
BEAT_MEASUREMENTS = BEAT_FIXTURE["heart_rate_measurements"]
# Stored records picked from a night: version 18 around each change of the
# rest state and during three blood oxygen measurements, and one burst of
# version 26.
NIGHT_PACKETS = [
    parse_frame(G5, bytes.fromhex(frame["hex"]))
    for frame in load_fixture("whoop5_night_records.json")["frames"]
]

# The beat intervals of seventeen seconds as the strap counts them, in
# 1/1024 s: six seconds at rest and eleven while the heart rate rose. 2400 is
# the largest value the strap sends.
BEAT_INTERVALS = [
    [], [2400], [569], [], [], [2400],
    [1381], [437, 464, 438], [454, 425, 431], [437, 448], [422, 431],
    [434, 450, 447], [444], [507, 841], [931], [462, 477], [884],
]  # fmt: skip
# The same in milliseconds.
BEAT_INTERVALS_MS = [
    (), (2344,), (556,), (), (), (2344,),
    (1349,), (427, 453, 428), (443, 415, 421), (427, 438), (412, 421),
    (424, 439, 437), (434,), (495, 821), (909,), (451, 466), (863,),
]  # fmt: skip
BEAT_SECONDS = [*range(1798070351, 1798070357), *range(1798070427, 1798070438)]
BEAT_HEART_RATES = [
    89, 89, 88, 86, 85, 85, 116, 117, 117, 117, 117, 118, 122, 124, 127, 128, 129,
]  # fmt: skip

# Where the first batch of the app session starts and ends, and the same
# batch sent again after the app had not acknowledged it.
FIRST_BATCH = slice(14, 112)
FIRST_BATCH_AGAIN = slice(129, 227)
# The app's first acknowledgement, of that batch.
FIRST_ACKNOWLEDGEMENT = 227
# What the 45 batch end markers of the app session announce, in order. The
# second to fifth repeat the end of the first batch, which the app had not
# acknowledged; the sixth ends that batch when the strap sent it again.
ANNOUNCED = [
    96, 96, 96, 96, 96, 96, 52, 74, 55, 51, 65, 64, 52, 64, 73, 54, 57, 61, 39, 58,
    36, 38, 40, 28, 25, 20, 41, 33, 35, 25, 14, 20, 69, 54, 52, 52, 56, 28, 67, 60,
    37, 60, 63, 45, 43,
]  # fmt: skip


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations() -> None:
    """Replace the conftest fixture: these tests need no Home Assistant."""


@pytest.fixture(autouse=True)
def auto_enable_bluetooth() -> None:
    """Replace the conftest fixture: these tests need no Bluetooth stack."""


def _packet(frame: dict[str, Any]) -> Packet:
    """Return the packet in a captured frame."""
    packet = parse_frame(G5, bytes.fromhex(frame["hex"]))
    assert packet is not None
    return packet


FIRST = [_packet(frame) for frame in FIRST_FRAMES]
EXCERPT = [_packet(frame) for frame in EXCERPT_FRAMES]
APP = [_packet(frame) for frame in APP_FRAMES]
EVENING = [_packet(frame) for frame in EVENING_FRAMES]
BEAT = [_packet(frame) for frame in BEAT_FRAMES]


def _framed(content: bytes, generation: Generation = G5) -> Packet:
    """Return content the way it arrives: out of a frame."""
    packet = parse_frame(generation, wrap_content(generation, content))
    assert packet is not None
    return packet


def _of_type(packets: list[Packet], packet_type: int) -> list[Packet]:
    return [packet for packet in packets if packet.packet_type == packet_type]


def _replies(
    packets: list[Packet], command: int, result: int = CommandResult.SUCCESS
) -> list[CommandReply]:
    """Return a capture's responses to one command."""
    replies = [parse_reply(packet) for packet in _of_type(packets, 36)]
    return [
        reply
        for reply in replies
        if reply is not None and reply.command == command and reply.result == result
    ]


def _reply(
    command: int, body: bytes, result: int = CommandResult.SUCCESS
) -> CommandReply:
    return CommandReply(command, 7, result, body)


def _battery_gen5(reply: CommandReply) -> float | None:
    return parse_battery_level(G5, reply)


def _battery_gen4(reply: CommandReply) -> float | None:
    return parse_battery_level(G4, reply)


# One captured response per command the integration reads an answer from.
HELLO_REPLY = _replies(FIRST, Command.GET_HELLO)[0]
BATTERY_REPLY = _replies(FIRST, Command.GET_BATTERY_LEVEL)[0]
BODY_STATUS_REPLY = _replies(FIRST, Command.GET_BODY_STATUS)[0]
CLOCK_REPLY = _replies(FIRST, Command.GET_CLOCK)[0]
POWERPACK_REPLY = _replies(FIRST, Command.GET_POWERPACK_INFO)[0]
DATA_RANGE_REPLY = _replies(FIRST, Command.GET_DATA_RANGE)[0]

type ReplyDecoder = Callable[[CommandReply], object]

# Each decoder of a response, the response it reads and the shortest body it
# accepts.
REPLY_DECODERS: list[tuple[str, ReplyDecoder, CommandReply, int]] = [
    ("hello", parse_hello, HELLO_REPLY, 98),
    ("battery_level", _battery_gen5, BATTERY_REPLY, 4),
    ("body_status", parse_body_status, BODY_STATUS_REPLY, 4),
    ("clock", parse_clock, CLOCK_REPLY, 5),
    ("powerpack_info", parse_powerpack_info, POWERPACK_REPLY, 26),
    ("data_range", parse_data_range, DATA_RANGE_REPLY, 61),
]
REPLY_IDS = [name for name, _, _, _ in REPLY_DECODERS]

type PacketDecoder = Callable[[Packet], object]

# One captured packet of each type, and the decoder that reads it.
START_MARKER = _of_type(APP, PacketType.METADATA)[0]
END_MARKER = _of_type(APP, PacketType.METADATA)[1]
COMPLETE_MARKER = next(
    packet
    for packet in _of_type(APP, PacketType.METADATA)
    if packet.content[2] == MetadataKind.COMPLETE
)
BATTERY_EVENT = next(
    packet
    for packet, frame in zip(EXCERPT, EXCERPT_FRAMES, strict=True)
    if frame.get("event") == EventId.BATTERY_LEVEL
)
LIVE_SAMPLE = _of_type(FIRST, PacketType.REALTIME_DATA)[0]
LAST_RECORD = EXCERPT[-1]
PACKET_DECODERS: list[tuple[str, PacketDecoder, Packet, int]] = [
    ("reply", parse_reply, FIRST[2], 5),
    ("live_heart_rate", parse_live_heart_rate, LIVE_SAMPLE, 10),
    ("event", parse_event, BATTERY_EVENT, 8),
    ("history_marker", parse_history_marker, START_MARKER, 7),
    ("history_end_marker", parse_history_marker, END_MARKER, 21),
    ("history_record", parse_history_record, LAST_RECORD, 112),
]
PACKET_IDS = [name for name, _, _, _ in PACKET_DECODERS]
# A command, and the two packet types no decoder reads: a PowerPack event
# frame and a console frame.
OTHER_PACKETS = [FIRST[0], FIRST[37], APP[15]]


# --- Captures ----------------------------------------------------------------


def test_captures_are_loaded() -> None:
    assert Counter(packet.packet_type for packet in FIRST) == {
        35: 13, 36: 17, 40: 19, 54: 1,
    }  # fmt: skip
    assert Counter(packet.packet_type for packet in EXCERPT) == {
        35: 65, 36: 73, 40: 10, 47: 30, 48: 238, 49: 6,
    }  # fmt: skip
    assert len(APP) == 2315
    assert Counter(packet.packet_type for packet in APP) == {
        35: 65, 36: 73, 40: 29, 47: 330, 48: 385, 49: 91, 50: 1191, 54: 151,
    }  # fmt: skip
    assert Counter(frame["ch"] for frame in APP_FRAMES) == {
        "command": 65, "replies": 73, "events": 5, "data": 2172,
    }  # fmt: skip
    assert [len(samples) for samples in HEART_RATE_SECTIONS.values()] == [40, 120, 26]
    assert Counter(packet.packet_type for packet in EVENING) == {
        35: 11, 36: 14, 47: 12, 48: 43, 49: 10, 54: 11,
    }  # fmt: skip
    assert Counter(frame["ch"] for frame in EVENING_FRAMES) == {
        "command": 11, "replies": 14, "events": 26, "data": 50,
    }  # fmt: skip
    assert Counter(packet.packet_type for packet in BEAT) == {40: 17, 47: 27}
    assert {frame["ch"] for frame in BEAT_FRAMES} == {"data"}
    assert len(BEAT_MEASUREMENTS) == 15


def test_frames_of_the_captures_carry_what_their_fixture_says() -> None:
    """The fields beside the bytes of a frame agree with the bytes."""
    assert {tuple(sorted(frame)) for frame in FIRST_FRAMES} == {("dir", "hex")}
    assert Counter(frame["dir"] for frame in FIRST_FRAMES) == {
        "TX": 13,
        "RX_FRAME": 37,
    }
    assert {tuple(sorted(frame)) for frame in APP_FRAMES} == {("ch", "hex")}
    for frame, packet in zip(FIRST_FRAMES, FIRST, strict=True):
        assert (frame["dir"] == "TX") == (packet.packet_type == PacketType.COMMAND)
    for frame, packet in zip(APP_FRAMES, APP, strict=True):
        assert (frame["ch"] == "command") == (packet.packet_type == PacketType.COMMAND)
        assert (frame["ch"] == "replies") == (
            packet.packet_type == PacketType.COMMAND_RESPONSE
        )
    for frame, packet in zip(EXCERPT_FRAMES, EXCERPT, strict=True):
        assert frame["ptype"] == packet.packet_type
        assert (frame["dir"] == "TX") == (packet.packet_type == PacketType.COMMAND)
        assert ("event" in frame) == (packet.packet_type == PacketType.EVENT)
        assert set(frame) <= {"dir", "ptype", "hex", "event", "phase"}
    # The evening recordings: a time, the characteristic and the bytes.
    for frames, packets in ((EVENING_FRAMES, EVENING), (BEAT_FRAMES, BEAT)):
        assert {tuple(sorted(frame)) for frame in frames} == {("ch", "hex", "t")}
        assert [frame["t"] for frame in frames] == sorted(
            frame["t"] for frame in frames
        )
        for frame, packet in zip(frames, packets, strict=True):
            assert (frame["ch"] == "command") == (
                packet.packet_type == PacketType.COMMAND
            )
            assert (frame["ch"] == "replies") == (
                packet.packet_type == PacketType.COMMAND_RESPONSE
            )
    assert {tuple(sorted(sample)) for sample in BEAT_MEASUREMENTS} == {("hex", "t")}


def test_excerpt_is_taken_from_the_app_session() -> None:
    """Every frame of the excerpt is a frame of the whole session."""
    session = Counter(frame["hex"] for frame in APP_FRAMES)
    excerpt = Counter(frame["hex"] for frame in EXCERPT_FRAMES)
    assert sum(excerpt.values()) == 422
    assert not excerpt - session


def test_blanked_frames_of_the_app_session() -> None:
    """Console and PowerPack event frames keep their size, not their bodies."""
    blanked = load_fixture("whoop5_app_session.json")["blanked"]
    assert blanked == {"console_text_frames": 1191, "powerpack_event_frames": 151}
    console = _of_type(APP, PacketType.CONSOLE_LOG)
    powerpack = _of_type(APP, PacketType.PACK_EVENT)
    assert (len(console), len(powerpack)) == (1191, 151)
    assert Counter(len(packet.content) for packet in console) == {64: 1191}
    assert Counter(len(packet.content) for packet in powerpack) == {16: 140, 44: 11}
    for packet in (*console, *powerpack):
        # The packet type and the sequence byte are kept.
        assert set(packet.content[2:]) == {0x20}
    # They all came with the stored records.
    assert {
        frame["ch"]
        for frame, packet in zip(APP_FRAMES, APP, strict=True)
        if packet.packet_type in (PacketType.CONSOLE_LOG, PacketType.PACK_EVENT)
    } == {"data"}


def test_no_decoder_reads_a_blanked_frame() -> None:
    decoders = (
        parse_reply,
        parse_live_heart_rate,
        parse_event,
        parse_history_marker,
        parse_history_record,
    )
    read = [
        packet
        for packet in APP
        if packet.packet_type in (PacketType.CONSOLE_LOG, PacketType.PACK_EVENT)
        and any(decoder(packet) is not None for decoder in decoders)
    ]
    assert not read


# --- Command responses -------------------------------------------------------


def test_reply() -> None:
    reply = parse_reply(FIRST[2])
    assert reply is not None
    assert reply.command == 145
    assert reply.origin_sequence == 1
    assert reply.result == 1
    assert len(reply.body) == 107
    assert reply.body[:6].hex() == "01c402000001"
    assert reply.ok
    assert not reply.pending


def test_reply_that_announces_another() -> None:
    reply = parse_reply(FIRST[1])
    assert reply is not None
    assert (reply.command, reply.origin_sequence, reply.result) == (145, 1, 2)
    assert reply.pending
    assert not reply.ok


def test_reply_to_a_rejected_command() -> None:
    # The app's first command of the session, which the strap rejected.
    reply = parse_reply(APP[1])
    assert reply is not None
    assert (reply.command, reply.origin_sequence, reply.result) == (145, 0, 0)
    assert not reply.ok
    assert not reply.pending


@pytest.mark.parametrize(
    ("result", "ok", "pending"),
    [
        (CommandResult.FAILURE, False, False),
        (CommandResult.SUCCESS, True, False),
        (CommandResult.PENDING, False, True),
        (CommandResult.UNSUPPORTED, False, False),
        (200, False, False),
    ],
)
def test_reply_result(result: int, ok: bool, pending: bool) -> None:
    reply = parse_reply(_framed(reply_content(Command.GET_CLOCK, 9, result, b"\x01")))
    assert reply is not None
    assert reply.result == result
    assert reply.ok is ok
    assert reply.pending is pending


def test_every_captured_reply_names_the_command_it_answers() -> None:
    """The app's own frames say which command and sequence an answer is for."""
    sent: tuple[int, int] | None = None
    answered = 0
    for frame, packet in zip(APP_FRAMES, APP, strict=True):
        if frame["ch"] == "command":
            sent = (packet.content[2], packet.content[1])
        elif frame["ch"] == "replies":
            reply = parse_reply(packet)
            assert reply is not None
            assert (reply.command, reply.origin_sequence) == sent
            answered += 1
    assert answered == 73


def test_reply_generation_4() -> None:
    packet = _framed(reply_content(Command.GET_BATTERY_LEVEL, 3, body=b"\x67\x03"), G4)
    # Not padded on generation 4.
    assert packet.content.hex() == "24001a03016703"
    assert parse_reply(packet) == CommandReply(26, 3, 1, b"\x67\x03")


def test_reply_without_a_body() -> None:
    assert parse_reply(Packet(G4, bytes([36, 0, 3, 5, 1]))) == CommandReply(
        3, 5, 1, b""
    )


# --- Hello -------------------------------------------------------------------


def test_hello_of_an_unpaired_strap() -> None:
    assert parse_hello(HELLO_REPLY) == Hello(
        battery_percent=70.8,
        strap_time=946684924,
        serial="5C00000001",
        firmware="50.38.1.0",
    )


def test_hello_of_the_app_session() -> None:
    (reply,) = _replies(APP, Command.GET_HELLO)
    assert parse_hello(reply) == Hello(
        battery_percent=87.1,
        strap_time=946686526,
        serial="5C00000001",
        firmware="50.38.1.0",
    )


def test_hello_of_the_newer_firmware() -> None:
    """Firmware 50.44.1.0 answers revision 3 of the command, four bytes longer."""
    (reply,) = _replies(EVENING, Command.GET_HELLO)
    assert len(reply.body) == 111
    assert reply.body[0] == 3
    assert parse_hello(reply) == Hello(
        battery_percent=87.1,
        strap_time=1798070909,
        serial="5C00000001",
        firmware="50.44.1.0",
    )
    # The fields are where the answer to revision 1 has them.
    assert len(HELLO_REPLY.body) == 107
    assert HELLO_REPLY.body[0] == 1
    assert reply.body[14:25] == HELLO_REPLY.body[14:25] == b"5C00000001\x00"
    assert reply.body[1:5].hex() == "67030000"
    assert reply.body[91:98].hex() == "322c0100000000"
    assert HELLO_REPLY.body[91:98].hex() == "32260100000000"
    # It was announced like the older one.
    (pending,) = _replies(EVENING, Command.GET_HELLO, CommandResult.PENDING)
    assert len(pending.body) == 111
    assert pending.body[0] == 3
    assert set(pending.body[1:]) == {0}
    assert parse_hello(pending) is None


@pytest.mark.parametrize(
    ("revision", "length", "firmware"),
    [(1, 107, "50.38.1.0"), (3, 111, "50.44.1.0"), (3, 111, "51.2.13.70000")],
)
def test_hello_of_either_revision(revision: int, length: int, firmware: str) -> None:
    body = hello_body(708, revision=revision, firmware=firmware)
    assert len(body) == length
    assert body[0] == revision
    expected = Hello(
        battery_percent=70.8,
        strap_time=946684924,
        serial="5C00000001",
        firmware=firmware,
    )
    assert parse_hello(_reply(Command.GET_HELLO, body)) == expected
    # Out of a frame, where the body is padded.
    reply = parse_reply(_framed(reply_content(Command.GET_HELLO, 1, body=body)))
    assert reply is not None
    assert parse_hello(reply) == expected
    # Nothing after the firmware's build number is read.
    assert parse_hello(_reply(Command.GET_HELLO, body[:98])) == expected
    assert parse_hello(_reply(Command.GET_HELLO, body[:97])) is None


def test_every_captured_hello() -> None:
    hellos = [parse_hello(reply) for reply in _replies(FIRST, Command.GET_HELLO)]
    assert [hello.battery_percent for hello in hellos if hello] == [70.8, 70.8, 71.3]
    assert [hello.strap_time for hello in hellos if hello] == [
        946684924,
        946684933,
        946684990,
    ]
    assert {hello.serial for hello in hellos if hello} == {"5C00000001"}
    assert {hello.firmware for hello in hellos if hello} == {"50.38.1.0"}


def test_hello_is_only_read_from_the_final_response() -> None:
    (pending,) = _replies(APP, Command.GET_HELLO, CommandResult.PENDING)
    (failed,) = _replies(APP, Command.GET_HELLO, CommandResult.FAILURE)
    assert len(pending.body) == len(failed.body) == 107
    assert parse_hello(pending) is None
    assert parse_hello(failed) is None


@pytest.mark.parametrize(
    ("tenths", "expected"),
    [(0, 0.0), (1, 0.1), (708, 70.8), (871, 87.1), (999, 99.9), (1000, 100.0)],
)
def test_hello_battery(tenths: int, expected: float) -> None:
    hello = parse_hello(_reply(Command.GET_HELLO, hello_body(tenths)))
    assert hello is not None
    assert hello.battery_percent == expected
    assert hello.strap_time == 946684924
    assert hello.serial == "5C00000001"
    assert hello.firmware == "50.38.1.0"


@pytest.mark.parametrize("tenths", [1001, 1010, 65536, 0x80000000, 0xFFFFFFFF])
def test_hello_with_an_impossible_battery_level_is_rejected(tenths: int) -> None:
    assert parse_hello(_reply(Command.GET_HELLO, hello_body(tenths))) is None


def test_hello_firmware_build_number() -> None:
    body = bytearray(hello_body())
    body[91:94] = bytes([51, 2, 13])
    struct.pack_into("<I", body, 94, 70000)
    hello = parse_hello(_reply(Command.GET_HELLO, bytes(body)))
    assert hello is not None
    assert hello.firmware == "51.2.13.70000"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (b"5C00000001\x00", "5C00000001"),
        # Eleven characters fill the field.
        (b"ABCDEFGHIJK", "ABCDEFGHIJK"),
        (b"ABCDEF\x00\x00\x00\x00\x00", "ABCDEF"),
        # What follows the terminator is not part of the serial number.
        (b"ABCDEF\x00XYZ\x00", "ABCDEF"),
        (b" ABCDEF \x00\x00\x00", "ABCDEF"),
        (bytes(11), ""),
    ],
)
def test_hello_serial_number(raw: bytes, expected: str) -> None:
    body = bytearray(hello_body())
    body[14:25] = raw
    body[25] = ord("Z")
    hello = parse_hello(_reply(Command.GET_HELLO, bytes(body)))
    assert hello is not None
    assert hello.serial == expected


def test_hello_serial_number_that_is_not_text_does_not_raise() -> None:
    body = bytearray(hello_body())
    body[14:25] = b"AB\xff\xfeCDEFGHI"
    hello = parse_hello(_reply(Command.GET_HELLO, bytes(body)))
    assert hello is not None
    assert hello.serial == "AB\ufffd\ufffdCDEFGHI"


# --- Battery level, body status, clock ---------------------------------------


def test_battery_level() -> None:
    assert BATTERY_REPLY.body.hex() == "46000000000000"
    level = parse_battery_level(G5, BATTERY_REPLY)
    assert level == 70.0
    assert isinstance(level, float)
    # The standard battery service said the same in that session.
    assert (
        load_fixture("whoop5_first_session.json")["dis_0x180a"]["std_battery_0x2a19"]
        == level
    )


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("00000000", 0.0),
        ("01000000", 1.0),
        ("57000000", 87.0),
        ("64000000", 100.0),
        ("65000000", None),
        ("67030000", None),
        ("00010000", None),
        ("000000ff", None),
    ],
)
def test_battery_level_generation_5_is_whole_percent(
    body: str, expected: float | None
) -> None:
    reply = _reply(Command.GET_BATTERY_LEVEL, bytes.fromhex(body))
    assert parse_battery_level(G5, reply) == expected


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("0000", 0.0),
        ("0100", 0.1),
        ("4600", 7.0),
        ("6703", 87.1),
        ("e803", 100.0),
        ("e903", None),
        ("ffff", None),
        # Only the first two bytes count.
        ("6703ffff", 87.1),
    ],
)
def test_battery_level_generation_4_is_tenths(
    body: str, expected: float | None
) -> None:
    reply = _reply(Command.GET_BATTERY_LEVEL, bytes.fromhex(body))
    assert parse_battery_level(G4, reply) == expected


def test_battery_level_generation_4_from_a_frame() -> None:
    packet = _framed(reply_content(Command.GET_BATTERY_LEVEL, 3, body=b"\x67\x03"), G4)
    reply = parse_reply(packet)
    assert reply is not None
    assert parse_battery_level(G4, reply) == 87.1
    # A generation 5 answer is four bytes: two are not enough.
    assert parse_battery_level(G5, reply) is None


def test_body_status() -> None:
    assert BODY_STATUS_REPLY.body.hex() == "0100ff01000000"
    assert parse_body_status(BODY_STATUS_REPLY) is True


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("0100ff00", False),
        ("0100ff01", True),
        ("0100ff02", True),
        ("00000000", False),
        ("ffffff00", False),
    ],
)
def test_body_status_is_the_fourth_byte(body: str, expected: bool) -> None:
    reply = _reply(Command.GET_BODY_STATUS, bytes.fromhex(body))
    assert parse_body_status(reply) is expected


def test_clock() -> None:
    assert CLOCK_REPLY.body.hex() == "01fd436d38cc6c"
    assert parse_clock(CLOCK_REPLY) == 946684925
    assert [parse_clock(reply) for reply in _replies(FIRST, Command.GET_CLOCK)] == [
        946684925,
        946684933,
    ]


def test_clock_agrees_with_the_hello_before_it() -> None:
    hello = parse_hello(HELLO_REPLY)
    clock = parse_clock(CLOCK_REPLY)
    assert hello is not None
    assert clock is not None
    assert clock - hello.strap_time == 1


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("0100000000", 0),
        ("01dd4a2c6b", 1798064861),
        ("00ffffffff", 0xFFFFFFFF),
        ("01dd4a2c6bffff", 1798064861),
    ],
)
def test_clock_is_four_bytes_after_the_first(body: str, expected: int) -> None:
    assert parse_clock(_reply(Command.GET_CLOCK, bytes.fromhex(body))) == expected


# --- PowerPack ---------------------------------------------------------------


def test_powerpack_info() -> None:
    assert parse_powerpack_info(POWERPACK_REPLY) == PowerPackInfo(
        present=True,
        address="AA:BB:CC:50:00:02",
        serial="WBB5CP0000001",
        raw_charge=33,
    )


def test_powerpack_info_without_a_powerpack() -> None:
    body = bytes([1, 0]) + bytes(24)
    assert parse_powerpack_info(_reply(Command.GET_POWERPACK_INFO, body)) == (
        PowerPackInfo(
            present=False, address=":".join(["00"] * 6), serial="", raw_charge=0
        )
    )


def test_powerpack_info_fields() -> None:
    body = (
        bytes([1, 1])
        + bytes.fromhex("aabbcc500001")
        + b"WBB5CP0000001".ljust(16, b"\x00")
        + struct.pack("<H", 0x1234)
    )
    assert len(body) == 26
    assert parse_powerpack_info(_reply(Command.GET_POWERPACK_INFO, body)) == (
        PowerPackInfo(
            present=True,
            address="AA:BB:CC:50:00:01",
            serial="WBB5CP0000001",
            raw_charge=0x1234,
        )
    )


# --- Data range --------------------------------------------------------------


def test_data_range_of_an_unpaired_strap() -> None:
    assert parse_data_range(DATA_RANGE_REPLY) == DataRange(
        read_page=0,
        write_page=319,
        trim_page=313,
        capacity_pages=131072,
        estimated_records=6,
        last_written=1790998630,
    )


def test_pending_pages_where_read_and_trim_page_differ() -> None:
    """What waits to be read starts at the trim page.

    The unpaired strap was never read: its read page is 0 and it keeps pages
    313 to 319. In the app session the strap sent a batch up to page 320 that
    the app did not acknowledge: the read page moved to 320, the trim page
    stayed at 313, and on the next request the strap sent the same 96 frames
    again, ending with the token for page 320.
    """
    unpaired = parse_data_range(DATA_RANGE_REPLY)
    assert unpaired is not None
    assert (unpaired.read_page, unpaired.trim_page, unpaired.write_page) == (
        0,
        313,
        319,
    )
    after_abort = parse_data_range(_replies(APP, Command.GET_DATA_RANGE)[1])
    assert after_abort is not None
    assert (after_abort.read_page, after_abort.trim_page, after_abort.write_page) == (
        320,
        313,
        398,
    )
    # The batch that was not acknowledged, and the same batch sent again:
    # a start marker, 96 frames and an end marker each time.
    first = [packet.content for packet in APP[FIRST_BATCH]]
    again = [packet.content for packet in APP[FIRST_BATCH_AGAIN]]
    assert len(first) == len(again) == 98
    assert [content[:3] for content in (first[0], again[0])] == [
        bytes([49, 1, 1]),
        bytes([49, 103, 1]),
    ]
    assert first[1:-1] == again[1:-1]
    assert first[-1][13:21] == again[-1][13:21] == token(320)
    assert (unpaired.pending_pages, after_abort.pending_pages) == (6, 85)
    # Counted from the read page it would have been 319 and 78.
    assert unpaired.write_page - unpaired.read_page == 319
    assert after_abort.write_page - after_abort.read_page == 78


def test_data_ranges_of_the_app_session() -> None:
    ranges = [
        parse_data_range(reply) for reply in _replies(APP, Command.GET_DATA_RANGE)
    ]
    assert ranges == [
        DataRange(313, 396, 313, 131072, 83, 1791000217),
        DataRange(320, 398, 313, 131072, 85, 1798064881),
        DataRange(394, 403, 394, 131072, 23, 1798065168),
        DataRange(404, 413, 404, 131072, 135, 1798065314),
        DataRange(414, 422, 414, 131072, 120, 1798065439),
        DataRange(423, 425, 423, 131072, 30, 1798065480),
    ]
    # What is between the trim page and the write page waits to be read. The
    # second range is the one where the read page is not the trim page.
    assert [found.pending_pages for found in ranges if found] == [83, 85, 9, 9, 8, 2]


def test_trim_page_follows_the_acknowledgements() -> None:
    """The strap trims up to the page of the last token it was sent back."""
    acknowledged: int | None = None
    seen = []
    for frame, packet in zip(APP_FRAMES, APP, strict=True):
        if (
            frame["ch"] == "command"
            and packet.content[2] == Command.ACKNOWLEDGE_HISTORY
        ):
            (acknowledged,) = struct.unpack_from("<I", packet.content, 4)
        elif (reply := parse_reply(packet)) is not None:
            data_range = parse_data_range(reply)
            if data_range is not None:
                seen.append((acknowledged, data_range.trim_page))
    assert seen == [
        # Nothing was acknowledged before the first two requests.
        (None, 313),
        (None, 313),
        (394, 394),
        (404, 404),
        (414, 414),
        (423, 423),
    ]


def test_data_range_is_only_read_from_the_final_response() -> None:
    pending = _replies(APP, Command.GET_DATA_RANGE, CommandResult.PENDING)
    assert len(pending) == 6
    assert {reply.body.hex() for reply in pending} == {"000000"}
    assert [parse_data_range(reply) for reply in pending] == [None] * 6
    # Not for want of bytes either.
    long_enough = _reply(Command.GET_DATA_RANGE, bytes(67), CommandResult.PENDING)
    assert parse_data_range(long_enough) is None


def test_data_range_fields() -> None:
    body = bytearray(61)
    struct.pack_into("<III", body, 5, 0x01020304, 0x05060708, 0x090A0B0C)
    struct.pack_into("<II", body, 21, 0x0D0E0F10, 0x11121314)
    struct.pack_into("<I", body, 57, 0x15161718)
    assert parse_data_range(_reply(Command.GET_DATA_RANGE, bytes(body))) == DataRange(
        read_page=0x01020304,
        write_page=0x05060708,
        trim_page=0x090A0B0C,
        capacity_pages=0x0D0E0F10,
        estimated_records=0x11121314,
        last_written=0x15161718,
    )


@pytest.mark.parametrize(
    ("trim_page", "write_page", "capacity", "expected"),
    [
        (313, 396, 131072, 83),
        (313, 319, 131072, 6),
        (313, 398, 131072, 85),
        (396, 396, 131072, 0),
        (0, 131071, 131072, 131071),
        # The write page has wrapped around; the trim page has not yet.
        (131070, 2, 131072, 4),
        (131071, 0, 131072, 1),
        (100, 99, 131072, 131071),
        # A strap that reports no capacity.
        (5, 9, 0, 4),
        (9, 9, 0, 0),
        (9, 5, 0, 0),
    ],
)
def test_pending_pages(
    trim_page: int, write_page: int, capacity: int, expected: int
) -> None:
    """The read page plays no part: the strap sends from the trim page."""
    for read_page in (trim_page, 0, write_page, write_page + 7, 131071):
        data_range = DataRange(read_page, write_page, trim_page, capacity, 0, 0)
        assert data_range.pending_pages == expected, read_page


# --- Live heart rate ---------------------------------------------------------


def test_live_heart_rate() -> None:
    assert LIVE_SAMPLE.content.hex() == "28023f446d381e65540000000000000000000100"
    assert parse_live_heart_rate(LIVE_SAMPLE) == LiveHeartRate(
        timestamp=946684991, heart_rate=84, rr_intervals_ms=()
    )


def test_live_heart_rate_of_an_unpaired_strap() -> None:
    samples = [
        parse_live_heart_rate(packet)
        for packet in _of_type(FIRST, PacketType.REALTIME_DATA)
    ]
    assert [sample.heart_rate for sample in samples if sample] == [
        84, 84, 82, 81, 80, 79, 79, 78, 79, 79, 80, 79, 80, 80, 80, 81, 81, 81, 81,
    ]  # fmt: skip
    assert [sample.timestamp for sample in samples if sample] == list(
        range(946684991, 946685010)
    )
    assert {sample.rr_intervals_ms for sample in samples if sample} == {()}


def test_live_heart_rate_of_the_app_session() -> None:
    samples = [
        parse_live_heart_rate(packet)
        for packet in _of_type(APP, PacketType.REALTIME_DATA)
    ]
    assert [sample.heart_rate for sample in samples if sample] == [
        77, 77, 77, 76, 76, 76, 76, 76, 76, 76, 77, 77, 77, 76, 77, 77, 77,
        74, 73, 73, 74, 73, 72, 72, 71, 71, 71, 71, 71,
    ]  # fmt: skip
    assert samples[0] == LiveHeartRate(1798065372, 77, ())
    assert samples[-1] == LiveHeartRate(1798065408, 71, ())


@pytest.mark.parametrize(
    ("ticks", "expected"),
    [
        ((1024,), (1000,)),
        ((512, 2048), (500, 2000)),
        ((870, 871, 872, 873), (850, 851, 852, 853)),
        # An empty slot is not an interval.
        ((0,), ()),
        ((1024, 0, 512), (1000, 500)),
    ],
)
def test_live_heart_rate_intervals_generation_5(
    ticks: tuple[int, ...], expected: tuple[int, ...]
) -> None:
    sample = parse_live_heart_rate(_framed(live_heart_rate_content(61, ticks)))
    assert sample == LiveHeartRate(1798065000, 61, expected)


def test_live_heart_rate_intervals_generation_4_are_milliseconds() -> None:
    content = live_heart_rate_content(61, (850, 1000))
    assert parse_live_heart_rate(_framed(content, G4)) == LiveHeartRate(
        1798065000, 61, (850, 1000)
    )
    # The same bytes from a generation 5 strap count in 1/1024 s.
    assert parse_live_heart_rate(_framed(content, G5)) == LiveHeartRate(
        1798065000, 61, (830, 977)
    )
    # Straight from a generation 4 frame.
    frame = bytes.fromhex("aa12007d2802684b2c6b00003d025203e80325c472b1")
    packet = parse_frame(G4, frame)
    assert packet is not None
    assert parse_live_heart_rate(packet) == LiveHeartRate(1798065000, 61, (850, 1000))


def test_live_heart_rate_stops_at_the_end_of_the_packet() -> None:
    """A count that promises more intervals than the packet holds."""
    content = bytearray(live_heart_rate_content(61, (1024, 512)))
    content[9] = 5
    assert parse_live_heart_rate(Packet(G5, bytes(content))) == LiveHeartRate(
        1798065000, 61, (1000, 500)
    )
    # Half an interval is no interval.
    assert parse_live_heart_rate(Packet(G5, bytes(content) + b"\x01")) == (
        LiveHeartRate(1798065000, 61, (1000, 500))
    )
    content[9] = 255
    assert parse_live_heart_rate(Packet(G4, bytes(content))) == LiveHeartRate(
        1798065000, 61, (1024, 512)
    )


@pytest.mark.parametrize("count", [4, 5, 6, 7, 200, 255])
def test_live_heart_rate_reads_at_most_four_intervals(count: int) -> None:
    """A sample has room for four, whatever the count and the length say."""
    content = bytearray(
        live_heart_rate_content(61, (1024, 512, 768, 256, 2048, 1536, 640))
    )
    assert len(content) == 24
    content[9] = count
    assert parse_live_heart_rate(Packet(G5, bytes(content))) == LiveHeartRate(
        1798065000, 61, (1000, 500, 750, 250)
    )
    assert parse_live_heart_rate(Packet(G4, bytes(content))) == LiveHeartRate(
        1798065000, 61, (1024, 512, 768, 256)
    )
    # Out of a frame, where the content is padded.
    assert parse_live_heart_rate(_framed(bytes(content))) == LiveHeartRate(
        1798065000, 61, (1000, 500, 750, 250)
    )


def test_live_heart_rate_empty_slot_among_the_four_is_not_made_up_for() -> None:
    """The fifth interval does not take the place of an empty slot."""
    content = live_heart_rate_content(61, (1024, 0, 768, 0, 2048))
    assert parse_live_heart_rate(Packet(G5, content)) == LiveHeartRate(
        1798065000, 61, (1000, 750)
    )
    assert parse_live_heart_rate(Packet(G4, content)) == LiveHeartRate(
        1798065000, 61, (1024, 768)
    )


def test_live_heart_rate_with_three_intervals_reads_three() -> None:
    content = live_heart_rate_content(61, (1024, 512, 768))
    assert parse_live_heart_rate(Packet(G5, content)) == LiveHeartRate(
        1798065000, 61, (1000, 500, 750)
    )


def test_live_heart_rate_reads_no_more_intervals_than_it_counts() -> None:
    content = bytearray(live_heart_rate_content(61, (1024, 512, 768)))
    content[9] = 1
    assert parse_live_heart_rate(Packet(G5, bytes(content))) == LiveHeartRate(
        1798065000, 61, (1000,)
    )
    content[9] = 0
    assert parse_live_heart_rate(Packet(G5, bytes(content))) == LiveHeartRate(
        1798065000, 61, ()
    )


def test_live_heart_rate_without_a_reading() -> None:
    sample = parse_live_heart_rate(_framed(live_heart_rate_content(0)))
    assert sample == LiveHeartRate(1798065000, 0, ())


# --- Events ------------------------------------------------------------------


def test_battery_event() -> None:
    assert BATTERY_EVENT.content.hex() == (
        "30bf03000c78c06aa310140002c00200001c10000001002d0100002c00000000"
    )
    assert parse_event(BATTERY_EVENT) == StrapEvent(
        event_id=3,
        timestamp=1790998540,
        battery_percent=70.4,
        battery_millivolts=4124,
        charging=None,
    )


def test_battery_event_the_strap_pushed() -> None:
    pushed = [
        parse_event(packet)
        for frame, packet in zip(APP_FRAMES, APP, strict=True)
        if frame["ch"] == "events"
    ]
    assert pushed == [
        StrapEvent(60, 1798064861),
        StrapEvent(100, 1798064863),
        StrapEvent(3, 1798064879, 87.1, 4284),
        StrapEvent(9, 1798065151),
        StrapEvent(29, 1798065449),
    ]


def test_captured_events_are_the_ones_their_capture_numbers() -> None:
    """The capture numbers each event; the decoder has to find the same."""
    found: Counter[int] = Counter()
    for frame, packet in zip(EXCERPT_FRAMES, EXCERPT, strict=True):
        if packet.packet_type != PacketType.EVENT:
            assert "event" not in frame
            continue
        event = parse_event(packet)
        assert event is not None
        assert event.event_id == frame["event"]
        found[event.event_id] += 1
    assert sum(found.values()) == 238
    assert {int(event_id): found[event_id] for event_id in EventId} == {
        3: 50,
        7: 5,
        8: 6,
        9: 1,
        10: 2,
        14: 146,
        21: 1,
        22: 1,
    }
    # The others came once each, and this integration does not act on them.
    others = sorted(set(found) - {int(event_id) for event_id in EventId})
    assert others == [
        11, 12, 13, 15, 16, 18, 23, 24, 27, 28, 29, 31, 33, 34, 60, 61, 62, 63, 100,
        109, 110, 112, 116, 117, 120, 123,
    ]  # fmt: skip
    assert {found[event_id] for event_id in others} == {1}


def test_event_numbers() -> None:
    assert {event_id.name: int(event_id) for event_id in EventId} == {
        "BATTERY_LEVEL": 3,
        "CHARGING_ON": 7,
        "CHARGING_OFF": 8,
        "WRIST_ON": 9,
        "WRIST_OFF": 10,
        "DOUBLE_TAP": 14,
        "POWERPACK_CONNECTED": 21,
        "POWERPACK_REMOVED": 22,
    }


def test_captured_event_times() -> None:
    events = [parse_event(packet) for packet in _of_type(EXCERPT, PacketType.EVENT)]
    times = {
        event_id: [event.timestamp for event in events if event.event_id == event_id]
        for event_id in (EventId.CHARGING_ON, EventId.WRIST_ON, EventId.WRIST_OFF)
    }
    assert times == {
        EventId.CHARGING_ON: [
            1790998919, 1790999013, 1790999191, 1790999540, 1790999761,
        ],
        EventId.WRIST_ON: [1798065151],
        EventId.WRIST_OFF: [1790999054, 1791001939],
    }  # fmt: skip
    taps = [event.timestamp for event in events if event.event_id == EventId.DOUBLE_TAP]
    assert (len(taps), taps[0], taps[-1]) == (146, 1790998859, 1791000217)


def test_every_captured_battery_event() -> None:
    events = [
        event
        for event in map(parse_event, _of_type(EXCERPT, PacketType.EVENT))
        if event is not None and event.event_id == EventId.BATTERY_LEVEL
    ]
    assert len(events) == 50
    assert [event.battery_percent for event in events][:8] == [
        70.4, 70.8, 87.1, 70.4, 70.8, 71.2, 71.4, 71.8,
    ]  # fmt: skip
    assert [event.battery_millivolts for event in events][:8] == [
        4124, 4143, 4284, 4124, 4143, 4152, 4155, 4159,
    ]  # fmt: skip
    assert min(event.battery_percent for event in events) == 70.4
    assert max(event.battery_percent for event in events) == 87.1
    assert min(event.battery_millivolts for event in events) == 4123
    assert max(event.battery_millivolts for event in events) == 4366
    # No charging flag is read from the battery event of a generation 5 strap.
    assert {event.charging for event in events} == {None}


def test_stored_events_of_the_app_session() -> None:
    stored = Counter(
        event.event_id
        for frame, packet in zip(APP_FRAMES, APP, strict=True)
        if frame["ch"] == "data" and (event := parse_event(packet)) is not None
    )
    assert sum(stored.values()) == 380
    assert {event_id: stored[event_id] for event_id in EventId} == {
        EventId.BATTERY_LEVEL: 49,
        EventId.CHARGING_ON: 5,
        EventId.CHARGING_OFF: 6,
        EventId.WRIST_ON: 2,
        EventId.WRIST_OFF: 2,
        EventId.DOUBLE_TAP: 146,
        EventId.POWERPACK_CONNECTED: 2,
        EventId.POWERPACK_REMOVED: 3,
    }


def test_pushed_events_of_the_evening() -> None:
    """What the strap pushed while the wearer did things at noted times.

    Double taps about ten seconds apart, the strap off the wrist for about a
    minute, off again and onto the PowerPack for about two minutes, then
    back on the wrist.
    """
    pushed = [
        parse_event(packet)
        for frame, packet in zip(EVENING_FRAMES, EVENING, strict=True)
        if frame["ch"] == "events" and packet.packet_type == PacketType.EVENT
    ]
    assert [(event.event_id, event.timestamp) for event in pushed if event] == [
        (14, 1798071586),
        (14, 1798071596),
        (14, 1798071610),
        (10, 1798071640),
        (14, 1798071687),
        (9, 1798071699),
        (10, 1798071754),
        (109, 1798071771),
        (7, 1798071772),
        (21, 1798071772),
        (3, 1798071801),
        (3, 1798071831),
        (3, 1798071861),
        (8, 1798071869),
        (22, 1798071874),
        (14, 1798071879),
        (14, 1798071880),
        (14, 1798071888),
        (9, 1798071896),
    ]
    assert len(pushed) == 19
    # Every number this integration acts on was pushed that evening.
    assert {event.event_id for event in pushed if event} == {*EventId, 109}


def test_pushed_double_taps() -> None:
    taps = [
        (frame["t"], packet)
        for frame, packet in zip(EVENING_FRAMES, EVENING, strict=True)
        if frame["ch"] == "events" and packet.content[2] == EventId.DOUBLE_TAP
    ]
    assert [parse_event(packet) for _, packet in taps] == [
        StrapEvent(14, 1798071586),
        StrapEvent(14, 1798071596),
        StrapEvent(14, 1798071610),
        StrapEvent(14, 1798071687),
        StrapEvent(14, 1798071879),
        StrapEvent(14, 1798071880),
        StrapEvent(14, 1798071888),
    ]
    # Twelve bytes: the event, its time and a value that differs each time.
    assert [packet.content.hex() for _, packet in taps] == [
        "303a0e0022652c6bd7230000",
        "30420e002c652c6b281c0000",
        "30520e003a652c6b1e450000",
        "30960e0087652c6bcc0c0000",
        "30350e0047662c6b33330000",
        "30360e0048662c6b66460000",
        "30460e0050662c6ba3100000",
    ]
    # When they arrived, on the clock of the recording.
    assert [received for received, _ in taps] == [
        6726.489,
        6736.386,
        6750.74,
        6827.461,
        7019.758,
        7020.75,
        7028.255,
    ]


def test_pushed_wrist_charging_and_powerpack_events() -> None:
    pushed = {
        index: parse_event(packet)
        for index, (frame, packet) in enumerate(
            zip(EVENING_FRAMES, EVENING, strict=True)
        )
        if frame["ch"] == "events" and packet.packet_type == PacketType.EVENT
    }
    assert {
        index: event
        for index, event in pushed.items()
        if event and event.event_id in (7, 8, 9, 10, 21, 22, 109)
    } == {
        35: StrapEvent(EventId.WRIST_OFF, 1798071640),
        37: StrapEvent(EventId.WRIST_ON, 1798071699),
        38: StrapEvent(EventId.WRIST_OFF, 1798071754),
        39: StrapEvent(109, 1798071771),
        41: StrapEvent(EventId.CHARGING_ON, 1798071772),
        42: StrapEvent(EventId.POWERPACK_CONNECTED, 1798071772),
        52: StrapEvent(EventId.CHARGING_OFF, 1798071869),
        53: StrapEvent(EventId.POWERPACK_REMOVED, 1798071874),
        88: StrapEvent(EventId.WRIST_ON, 1798071896),
    }
    # Event 109 tells what the strap read from the PowerPack: its address
    # and its name, as the answer to command 151 does.
    assert EVENING[39].content[13:32] == (
        bytes.fromhex("aabbcc500002") + b"WBB5CP0000001"
    )


def test_pushed_battery_events_while_the_powerpack_charged_the_strap() -> None:
    battery = [
        parse_event(packet)
        for frame, packet in zip(EVENING_FRAMES, EVENING, strict=True)
        if frame["ch"] == "events" and packet.content[2] == EventId.BATTERY_LEVEL
    ]
    assert battery == [
        StrapEvent(3, 1798071801, 87.3, 4377),
        StrapEvent(3, 1798071831, 87.6, 4388),
        StrapEvent(3, 1798071861, 88.0, 4394),
    ]


def test_stored_copies_of_pushed_events() -> None:
    """A frame the strap pushed comes again, byte for byte, with the records.

    The selection holds the stored copy of ten of the 26 pushed frames. Of
    the seven double taps it is the second one, which the app read back a
    second and a half later.
    """
    pushed = {
        frame["hex"]: index
        for index, frame in enumerate(EVENING_FRAMES)
        if frame["ch"] == "events"
    }
    assert len(pushed) == 26
    copies = [
        (pushed[frame["hex"]], index)
        for index, frame in enumerate(EVENING_FRAMES)
        if frame["ch"] == "data" and frame["hex"] in pushed
    ]
    assert copies == [
        (22, 29),
        (38, 58),
        (39, 61),
        (40, 62),
        (41, 64),
        (42, 65),
        (43, 70),
        (44, 71),
        (45, 83),
        (46, 85),
    ]
    # What they are: the packet type and the event number or kind.
    assert [
        (EVENING[first].packet_type, EVENING[first].content[2]) for first, _ in copies
    ] == [
        (48, 14),
        (48, 10),
        (48, 109),
        (54, 20),
        (48, 7),
        (48, 21),
        (54, 2),
        (54, 2),
        (48, 3),
        (54, 2),
    ]
    assert (
        EVENING_FRAMES[22]["hex"]
        == EVENING_FRAMES[29]["hex"]
        == ("aa0110000100208130420e002c652c6b281c0000792a7066")
    )
    assert round(EVENING_FRAMES[29]["t"] - EVENING_FRAMES[22]["t"], 3) == 1.487
    # A copy never comes before the frame it copies.
    assert all(first < second for first, second in copies)
    # The stored events that have no pushed frame here happened before the
    # recording, or were not pushed: the events of the strap's restart.
    alone = [
        packet.content[2]
        for frame, packet in zip(EVENING_FRAMES, EVENING, strict=True)
        if frame["ch"] == "data"
        and packet.packet_type == PacketType.EVENT
        and frame["hex"] not in pushed
    ]
    assert alone == [
        15, 112, 11, 123, 28, 62, 61, 123, 123, 116, 123, 9, 123, 123, 120, 123, 117,
        63,
    ]  # fmt: skip


def test_powerpack_event_frames_of_the_evening() -> None:
    """What the PowerPack told through the strap: read by no decoder here.

    One frame names the PowerPack when it is attached; the others carry its
    charge, which fell from 44 to 35 % while it charged the strap.
    """
    frames = [
        (frame["ch"], packet)
        for frame, packet in zip(EVENING_FRAMES, EVENING, strict=True)
        if packet.packet_type == PacketType.PACK_EVENT
    ]
    assert [
        (channel, packet.content[2], len(packet.content)) for channel, packet in frames
    ] == [
        ("events", 20, 44),
        ("events", 2, 16),
        ("events", 2, 16),
        ("events", 2, 16),
        ("events", 2, 16),
        ("events", 2, 16),
        ("events", 2, 16),
        ("data", 20, 44),
        ("data", 2, 16),
        ("data", 2, 16),
        ("data", 2, 16),
    ]
    assert [
        packet.content[13]
        for channel, packet in frames
        if channel == "events" and packet.content[2] == 2
    ] == [44, 44, 42, 40, 38, 35]
    for _, packet in frames:
        assert parse_reply(packet) is None
        assert parse_live_heart_rate(packet) is None
        assert parse_event(packet) is None
        assert parse_history_marker(packet) is None
        assert parse_history_record(packet) is None


@pytest.mark.parametrize("event_id", [*EventId, 0, 27, 63, 255])
def test_event_without_battery_fields(event_id: int) -> None:
    event = parse_event(_framed(event_content(event_id, 1798065000)))
    assert event == StrapEvent(event_id, 1798065000, None, None, None)


@pytest.mark.parametrize(
    ("tenths", "percent"),
    [(0, 0.0), (1, 0.1), (704, 70.4), (1000, 100.0), (1001, None), (65535, None)],
)
def test_battery_event_percent(tenths: int, percent: float | None) -> None:
    content = event_content(EventId.BATTERY_LEVEL, 1798065000, battery_tenths=tenths)
    assert parse_event(_framed(content)) == StrapEvent(
        3, 1798065000, percent, 4124, None
    )


@pytest.mark.parametrize(
    ("raw", "millivolts"),
    [
        (0, None),
        (2499, None),
        (2500, 2500),
        (3700, 3700),
        (4600, 4600),
        (4601, None),
        (65535, None),
    ],
)
def test_battery_event_voltage(raw: int, millivolts: int | None) -> None:
    content = event_content(
        EventId.BATTERY_LEVEL, 1798065000, battery_tenths=655, millivolts=raw
    )
    assert parse_event(_framed(content)) == StrapEvent(
        3, 1798065000, 65.5, millivolts, None
    )


def test_battery_fields_are_only_read_from_a_battery_event() -> None:
    content = bytearray(BATTERY_EVENT.content)
    content[2] = EventId.CHARGING_ON
    assert parse_event(Packet(G5, bytes(content))) == StrapEvent(7, 1790998540)


@pytest.mark.parametrize(
    ("flags", "charging"), [(0, False), (1, True), (2, False), (3, True), (255, True)]
)
def test_battery_event_generation_4_says_whether_it_charges(
    flags: int, charging: bool
) -> None:
    content = bytearray(
        event_content(EventId.BATTERY_LEVEL, 1798065000, battery_tenths=655)
    )
    assert len(content) == 24
    content[22] = flags
    assert parse_event(_framed(bytes(content), G4)) == StrapEvent(
        3, 1798065000, 65.5, 4124, charging
    )
    # From a generation 5 strap the flag is not read.
    assert parse_event(_framed(bytes(content), G5)) == StrapEvent(
        3, 1798065000, 65.5, 4124, None
    )


def test_battery_event_generation_4_cut_before_the_charging_flag() -> None:
    content = bytearray(
        event_content(EventId.BATTERY_LEVEL, 1798065000, battery_tenths=655)
    )
    content[22] = 1
    assert parse_event(Packet(G4, bytes(content[:23]))) == StrapEvent(
        3, 1798065000, 65.5, 4124, True
    )
    assert parse_event(Packet(G4, bytes(content[:22]))) == StrapEvent(
        3, 1798065000, 65.5, 4124, None
    )


def test_other_event_generation_4_has_no_charging_flag() -> None:
    content = bytearray(event_content(EventId.DOUBLE_TAP, 1798065000) + bytes(16))
    content[22] = 1
    assert parse_event(_framed(bytes(content), G4)) == StrapEvent(14, 1798065000)


@pytest.mark.parametrize("length", range(8, 32))
def test_battery_event_cut_short(length: int) -> None:
    """The fields that are complete are read; the others are left out."""
    event = parse_event(Packet(G5, BATTERY_EVENT.content[:length]))
    if length < 19:
        assert event == StrapEvent(3, 1790998540, None, None, None)
    else:
        assert event == StrapEvent(3, 1790998540, 70.4, 4124, None)


# --- History markers ---------------------------------------------------------


def test_history_start_marker() -> None:
    assert START_MARKER.content.hex() == (
        "310101dd4a2c6be13a0d000000450000000000000032000000"
        "2600000001000000000000000b0100"
    )
    assert parse_history_marker(START_MARKER) == HistoryMarker(
        kind=1, timestamp=1798064861, token=b"", count=0
    )


def test_history_end_marker() -> None:
    assert END_MARKER.content.hex() == (
        "316202dd4a2c6ba350600000004001000000000000000000"
    )
    marker = parse_history_marker(END_MARKER)
    assert marker == HistoryMarker(
        kind=2,
        timestamp=1798064861,
        token=bytes.fromhex("4001000000000000"),
        count=96,
    )
    assert marker.token == END_MARKER.content[13:21] == token(0x140)
    # The count is the four bytes before the token.
    assert END_MARKER.content[9:13].hex() == "60000000"


def test_history_complete_marker() -> None:
    assert COMPLETE_MARKER.content.hex() == "319303034b2c6b707d000000"
    assert parse_history_marker(COMPLETE_MARKER) == HistoryMarker(
        kind=3, timestamp=1798064899, token=b"", count=0
    )


def test_history_marker_defaults() -> None:
    marker = HistoryMarker(1, 1798064861)
    assert (marker.token, marker.count) == (b"", 0)
    assert HistoryMarker(2, 1798064861, token(320)).count == 0


def test_history_markers_of_the_app_session() -> None:
    markers = [
        parse_history_marker(packet) for packet in _of_type(APP, PacketType.METADATA)
    ]
    assert Counter(marker.kind for marker in markers if marker) == {1: 41, 2: 45, 3: 5}
    assert all(len(marker.token) == 8 for marker in markers if marker.kind == 2)
    assert all(marker.token == b"" for marker in markers if marker.kind != 2)
    completes = [marker.timestamp for marker in markers if marker.kind == 3]
    assert completes == [1798064899, 1798065182, 1798065321, 1798065453, 1798065486]
    # Only the end of a batch says how many frames the batch held.
    assert [marker.count for marker in markers if marker.kind == 2] == ANNOUNCED
    assert {marker.count for marker in markers if marker.kind != 2} == {0}


def test_end_marker_counts_the_frames_of_its_batch() -> None:
    """Between a start and its end marker the strap sent as many as it says.

    Counted are the frames on the data characteristic: stored events, stored
    records, console frames and PowerPack event frames. In this session no
    live heart rate sample falls between a start and an end marker: all 29
    arrived after a transfer was complete and before the next one started.
    So the session does not tell whether the strap would count one.
    """
    inside: Counter[int] | None = None
    batches = []
    live_inside = live_outside = 0
    without_a_start = []
    for index, (frame, packet) in enumerate(zip(APP_FRAMES, APP, strict=True)):
        if frame["ch"] != "data":
            continue
        marker = parse_history_marker(packet)
        if marker is None:
            if packet.packet_type == PacketType.REALTIME_DATA:
                live_inside += inside is not None
                live_outside += inside is None
            else:
                # Outside a batch the strap sent nothing but live samples.
                assert inside is not None, index
                inside[packet.packet_type] += 1
        elif marker.kind == MetadataKind.BATCH_START:
            assert inside is None, index
            inside = Counter()
        elif marker.kind == MetadataKind.BATCH_END:
            if inside is None:
                without_a_start.append(index)
            else:
                batches.append((marker.count, sum(inside.values())))
                if len(batches) == 1:
                    assert inside == {50: 67, 48: 16, 54: 13}
            inside = None
        else:
            assert marker.kind == MetadataKind.COMPLETE
            assert inside is None, index
    assert inside is None
    assert len(batches) == 41
    assert [announced for announced, _ in batches] == ANNOUNCED[:1] + ANNOUNCED[5:]
    assert [sent for _, sent in batches] == ANNOUNCED[:1] + ANNOUNCED[5:]
    # Every frame of the data characteristic that is no marker and no live
    # sample belongs to one of the batches.
    assert sum(sent for _, sent in batches) == 2052 == 2172 - 91 - 29
    assert (live_inside, live_outside) == (0, 29)
    # The four end markers that follow no start, see below.
    assert without_a_start == [119, 120, 121, 122]


def test_end_marker_of_a_batch_that_was_not_acknowledged_is_repeated() -> None:
    """The strap sent the end of the first batch again until it was asked anew.

    The app stopped the transfer instead of acknowledging the batch. The
    strap repeated the end marker four times, every two to three seconds,
    with the same count and token and no frames before it.
    """
    repeats = [parse_history_marker(packet) for packet in APP[119:123]]
    assert repeats == [
        HistoryMarker(2, 1798064864, token(320), 96),
        HistoryMarker(2, 1798064866, token(320), 96),
        HistoryMarker(2, 1798064869, token(320), 96),
        HistoryMarker(2, 1798064871, token(320), 96),
    ]
    assert parse_history_marker(APP[FIRST_BATCH][-1]) == HistoryMarker(
        2, 1798064861, token(320), 96
    )
    assert parse_history_marker(APP[FIRST_BATCH_AGAIN][-1]) == HistoryMarker(
        2, 1798064893, token(320), 96
    )
    # The command between the first end marker and its repeats stops the
    # transfer.
    assert APP_FRAMES[112]["ch"] == "command"
    assert APP[112].content[2] == Command.ABORT_HISTORY


def test_evening_end_markers_and_acknowledgements() -> None:
    """Count and token of each batch end, and what the app sent back."""
    markers = {
        index: marker
        for index, packet in enumerate(EVENING)
        if (marker := parse_history_marker(packet)) is not None
    }
    assert [marker.kind for marker in markers.values()] == [
        1,
        2,
        3,
        1,
        2,
        1,
        2,
        3,
        1,
        2,
    ]
    ends = {
        index: marker
        for index, marker in markers.items()
        if marker.kind == MetadataKind.BATCH_END
    }
    assert ends == {
        30: HistoryMarker(2, 1798071598, token(862), 26),
        66: HistoryMarker(2, 1798071881, token(873), 41),
        72: HistoryMarker(2, 1798071882, token(874), 35),
        86: HistoryMarker(2, 1798071888, token(875), 15),
    }
    # The app's next frame acknowledges the batch with the token of its end.
    acknowledgements = []
    for index, marker in ends.items():
        assert EVENING_FRAMES[index + 1]["ch"] == "command"
        command = EVENING[index + 1].content
        assert command[2] == Command.ACKNOWLEDGE_HISTORY
        assert command[3:12] == b"\x01" + marker.token
        acknowledgements.append(command[3:12].hex())
    assert acknowledgements == [
        "015e03000000000000",
        "016903000000000000",
        "016a03000000000000",
        "016b03000000000000",
    ]
    assert [
        packet.content[3:12].hex()
        for frame, packet in zip(EVENING_FRAMES, EVENING, strict=True)
        if frame["ch"] == "command" and packet.content[2] == Command.ACKNOWLEDGE_HISTORY
    ] == acknowledgements


def test_evening_selection_holds_fewer_frames_than_its_markers_count() -> None:
    """Frames were left out of this recording, so its batches are not whole."""
    between = []
    inside: int | None = None
    for frame, packet in zip(EVENING_FRAMES, EVENING, strict=True):
        if frame["ch"] != "data":
            continue
        marker = parse_history_marker(packet)
        if marker is None:
            if inside is not None:
                inside += 1
        elif marker.kind == MetadataKind.BATCH_START:
            inside = 0
        elif marker.kind == MetadataKind.BATCH_END:
            between.append((marker.count, inside))
            inside = None
    assert between == [(26, 1), (41, 8), (35, 2), (15, 3)]


def test_every_acknowledgement_of_the_app_carries_the_token_before_it() -> None:
    """What the app sent back tells where the token is in an end marker."""
    token_before: bytes | None = None
    pages = []
    for frame, packet in zip(APP_FRAMES, APP, strict=True):
        raw = bytes.fromhex(frame["hex"])
        if frame["ch"] == "data" and packet.packet_type == PacketType.METADATA:
            marker = parse_history_marker(packet)
            assert marker is not None
            if marker.kind == MetadataKind.BATCH_END:
                token_before = marker.token
        elif frame["ch"] == "command" and raw[10] == Command.ACKNOWLEDGE_HISTORY:
            assert token_before is not None
            # The payload: nine bytes after the packet type, sequence and command.
            assert raw[11:20] == b"\x01" + token_before
            pages.append(struct.unpack("<II", token_before))
    assert len(pages) == 40
    assert {high for _, high in pages} == {0}
    assert [page for page, _ in pages] == [
        320, 322, 324, 331, 335, 339, 341, 344, 348, 351, 355, 360, 361, 362, 364,
        366, 370, 371, 376, 379, 381, 382, 387, 390, 392, 393, 394, 397, 398, 399,
        400, 402, 404, 407, 411, 414, 417, 420, 423, 425,
    ]  # fmt: skip


def test_token_is_the_only_place_the_acknowledged_bytes_are() -> None:
    """Eight bytes at any other offset of the end marker are another value."""
    assert APP_FRAMES[FIRST_ACKNOWLEDGEMENT] == {
        "ch": "command",
        "hex": "aa0110000001e0d1230a1701400100000000000068d036ab",
    }
    acknowledged = bytes.fromhex(APP_FRAMES[FIRST_ACKNOWLEDGEMENT]["hex"])[12:20]
    content = END_MARKER.content
    assert [
        offset
        for offset in range(len(content) - 7)
        if content[offset : offset + 8] == acknowledged
    ] == [13]


@pytest.mark.parametrize(
    ("kind", "expected", "count"),
    [
        (MetadataKind.BATCH_START, b"", 0),
        (MetadataKind.BATCH_END, bytes.fromhex("a901000000000000"), 43),
        (MetadataKind.COMPLETE, b"", 0),
        # A kind this integration does not know keeps its number.
        (9, b"", 0),
    ],
)
def test_history_marker_kinds(kind: int, expected: bytes, count: int) -> None:
    """Token and count are read from the end of a batch and nowhere else."""
    content = bytearray(
        marker_content(MetadataKind.BATCH_END, 1798065485, token(425), 43)
    )
    content[2] = kind
    assert parse_history_marker(_framed(bytes(content))) == HistoryMarker(
        kind, 1798065485, expected, count
    )


@pytest.mark.parametrize(
    ("raw", "count", "one_byte_early"),
    [
        ("00000000", 0, 0),
        ("01000000", 1, 0),
        ("60000000", 96, 0),
        ("00010000", 256, 1),
        ("04030201", 0x01020304, 0x00010203),
        ("ffffffff", 0xFFFFFFFF, 0x00FFFFFF),
    ],
)
def test_history_end_marker_count(raw: str, count: int, one_byte_early: int) -> None:
    """Four bytes, least significant first, at offset 9 of the content."""
    content = bytes.fromhex("316202dd4a2c6ba350" + raw + "4001000000000000")
    assert len(content) == 21
    assert parse_history_marker(Packet(G5, content)) == HistoryMarker(
        2, 1798064861, token(320), count
    )
    # The same four bytes from offset 8, with a zero byte after them.
    early = bytes.fromhex("316202dd4a2c6ba3" + raw + "004001000000000000")
    assert parse_history_marker(Packet(G5, early)) == HistoryMarker(
        2, 1798064861, token(320), one_byte_early
    )


def test_history_end_marker_fields_do_not_overlap() -> None:
    content = bytes([49, 7, 2, *range(3, 21)])
    assert parse_history_marker(Packet(G5, content)) == HistoryMarker(
        kind=2,
        timestamp=0x06050403,
        token=bytes(range(13, 21)),
        count=0x0C0B0A09,
    )


def test_history_marker_generation_4() -> None:
    content = marker_content(MetadataKind.BATCH_END, 1798065485, token(425), 43)
    assert len(content) == 21
    assert content.hex() == "3100024d4d2c6b00002b000000a901000000000000"
    assert parse_history_marker(_framed(content, G4)) == HistoryMarker(
        2, 1798065485, bytes.fromhex("a901000000000000"), 43
    )


@pytest.mark.parametrize("length", range(7, 21))
def test_history_end_marker_without_a_whole_token_is_rejected(length: int) -> None:
    content = marker_content(MetadataKind.BATCH_END, 1798065485, token(425))
    assert parse_history_marker(Packet(G5, content[:length])) is None
    # The start of a batch has no token to wait for.
    start = bytes([49, 0, MetadataKind.BATCH_START]) + content[3:length]
    assert parse_history_marker(Packet(G5, start)) == HistoryMarker(1, 1798065485)


# --- History records ---------------------------------------------------------


def test_last_history_record() -> None:
    assert EXCERPT_FRAMES[-1]["phase"] == "active_on_wrist"
    assert parse_history_record(LAST_RECORD) == HistoryRecord(
        index=5661,
        timestamp=1798065480,
        heart_rate=71,
        rr_intervals_ms=(),
        movement_g=0.1206,
        gravity_g=(
            0.0383,
            0.8609,
            0.4834,
        ),
        steps=89,
        activity="still",
        skin_temperature_c=27.63,
        rest_state="wake",
        raw_flags={"activity": 0, "state": 1, "quality": 4, "oxygen": 0},
    )


def test_first_history_record() -> None:
    first = next(
        packet
        for frame, packet in zip(EXCERPT_FRAMES, EXCERPT, strict=True)
        if frame.get("phase") == "warmup_no_hr"
    )
    assert parse_history_record(first) == HistoryRecord(
        index=5332,
        timestamp=1798065151,
        heart_rate=0,
        rr_intervals_ms=(),
        movement_g=0.3853,
        gravity_g=(
            -0.3587,
            0.2605,
            0.8824,
        ),
        steps=27,
        activity="still",
        skin_temperature_c=27.21,
        rest_state="wake",
        raw_flags={"activity": 0, "state": 0, "quality": 0, "oxygen": 0},
    )


def test_every_history_record_of_the_excerpt() -> None:
    phases = [
        frame["phase"]
        for frame in EXCERPT_FRAMES
        if frame["ptype"] == PacketType.HISTORICAL_DATA
    ]
    assert phases == ["warmup_no_hr"] * 10 + ["active_on_wrist"] * 20
    records = [
        parse_history_record(packet)
        for packet in _of_type(EXCERPT, PacketType.HISTORICAL_DATA)
    ]
    assert len(records) == 30
    assert all(record is not None for record in records)
    assert [record.index for record in records] == [
        *range(5332, 5342),
        *range(5642, 5662),
    ]
    assert [record.timestamp for record in records] == [
        *range(1798065151, 1798065161),
        *range(1798065461, 1798065481),
    ]
    assert [record.heart_rate for record in records] == [
        0, 0, 0, 0, 0, 0, 0, 0, 0, 0,
        86, 85, 83, 82, 81, 81, 80, 78, 76, 74, 74, 73, 73, 72, 71, 70, 70, 69, 70, 71,
    ]  # fmt: skip
    assert [record.steps for record in records] == [27] * 10 + [89] * 20
    assert [record.skin_temperature_c for record in records] == [
        27.21, 27.24, 27.28, 27.27, 27.32, 27.34, 27.36, 27.38, 27.38, 27.39,
        27.69, 27.68, 27.66, 27.66, 27.66, 27.68, 27.66, 27.66, 27.67, 27.65,
        27.66, 27.65, 27.66, 27.66, 27.63, 27.66, 27.63, 27.62, 27.63, 27.63,
    ]  # fmt: skip
    assert [record.movement_g for record in records][-5:] == [
        0.1961,
        0.4713,
        0.2316,
        0.2099,
        0.1206,
    ]
    assert {record.activity for record in records} == {"still"}
    assert {record.rest_state for record in records} == {"wake"}
    assert {record.rr_intervals_ms for record in records} == {()}
    assert {record.raw_flags["quality"] for record in records} == {0, 2, 3, 4, 10, 11}


def test_gravity_of_a_worn_strap_is_one_g() -> None:
    worn = [
        parse_history_record(packet)
        for frame, packet in zip(EXCERPT_FRAMES, EXCERPT, strict=True)
        if frame.get("phase") == "active_on_wrist"
    ]
    assert len(worn) == 20
    for record in worn:
        assert record is not None
        assert 0.9 <= math.hypot(*record.gravity_g) <= 1.1
        assert 0 <= record.movement_g <= 0.5


def test_history_records_of_the_app_session() -> None:
    records = [
        parse_history_record(packet)
        for packet in _of_type(APP, PacketType.HISTORICAL_DATA)
    ]
    assert len(records) == 330
    assert all(record is not None for record in records)
    # One record a second, without a gap.
    assert [record.index for record in records] == list(range(5332, 5662))
    assert [record.timestamp for record in records] == list(
        range(1798065151, 1798065481)
    )
    assert sum(record.heart_rate > 0 for record in records) == 318
    assert max(record.heart_rate for record in records) == 103
    assert min(record.heart_rate for record in records if record.heart_rate) == 66
    steps = [record.steps for record in records]
    assert steps == sorted(steps)
    assert (steps[0], steps[-1]) == (27, 89)
    assert Counter(record.activity for record in records) == {"still": 297, "walk": 33}
    assert {record.rest_state for record in records} == {"wake"}
    temperatures = [record.skin_temperature_c for record in records]
    assert (min(temperatures), max(temperatures)) == (27.21, 27.98)
    assert all(record.movement_g is not None for record in records)
    # The excerpt holds thirty of these.
    excerpt = [
        parse_history_record(packet)
        for packet in _of_type(EXCERPT, PacketType.HISTORICAL_DATA)
    ]
    assert all(record in records for record in excerpt)


def test_history_records_of_two_walks() -> None:
    """Every twentieth record of two walks of 100 counted steps.

    The step count had started over when the strap was put back on the
    wrist. The strap counted 138 steps on the first walk and had counted 163
    more by the end of the second, part of which it called running.
    """
    records = [
        parse_history_record(packet)
        for packet in _of_type(EVENING, PacketType.HISTORICAL_DATA)
    ]
    assert len(records) == 12
    assert all(record is not None for record in records)
    assert [record.index for record in records] == [
        *range(11901, 12022, 20),
        *range(12341, 12422, 20),
    ]
    assert [record.timestamp for record in records] == [
        *range(1798071940, 1798072061, 20),
        *range(1798072380, 1798072461, 20),
    ]
    steps = [record.steps for record in records]
    assert steps == [
        0, 27, 61, 96, 130, 138, 138,
        151, 193, 247, 295, 301,
    ]  # fmt: skip
    assert (steps[6] - steps[0], steps[-1] - steps[6]) == (138, 163)
    assert [record.activity for record in records] == [
        "still", "walk", "walk", "walk", "walk", "still", "still",
        "walk", "walk", "run", "walk", "still",
    ]  # fmt: skip
    assert [record.heart_rate for record in records] == [
        79, 104, 131, 127, 122, 115, 90,
        102, 117, 130, 123, 125,
    ]  # fmt: skip
    assert [record.skin_temperature_c for record in records] == [
        27.76, 27.7, 27.63, 27.56, 27.52, 27.46, 27.49,
        28.45, 28.45, 28.44, 28.42, 28.4,
    ]  # fmt: skip
    assert {record.rest_state for record in records} == {"wake"}
    assert {record.rr_intervals_ms for record in records} == {()}
    assert [record.raw_flags["activity"] for record in records] == [
        0, 1, 1, 1, 1, 0, 0, 1, 1, 2, 1, 0,
    ]  # fmt: skip
    # The first of them is 44 seconds after the strap came back on the wrist.
    worn_again = parse_event(EVENING[88])
    assert worn_again == StrapEvent(EventId.WRIST_ON, 1798071896)
    assert records[0].timestamp - worn_again.timestamp == 44


def test_history_record_fields() -> None:
    content = record_content(
        1798065000,
        index=77,
        heart_rate=141,
        steps=1234,
        skin_raw=3310,
        activity=2,
        rest_state=2,
        movement=1.5,
        intervals=(1024, 512),
    )
    assert len(content) == 112
    assert parse_history_record(_framed(content)) == HistoryRecord(
        index=77,
        timestamp=1798065000,
        heart_rate=141,
        rr_intervals_ms=(1000, 500),
        movement_g=1.5,
        gravity_g=(0.0, 0.0, 1.0),
        steps=1234,
        activity="run",
        skin_temperature_c=33.1,
        rest_state="sleep",
        raw_flags={"activity": 2, "state": 0x20, "quality": 0, "oxygen": 0},
    )


@pytest.mark.parametrize(
    ("count", "slots", "expected"),
    [
        (0, (1024, 512, 768, 256), ()),
        (1, (1024, 512, 768, 256), (1000,)),
        (3, (1024, 512, 768, 256), (1000, 500, 750)),
        (4, (1024, 512, 768, 256), (1000, 500, 750, 250)),
        # There are four slots, whatever the count says.
        (5, (1024, 512, 768, 256), (1000, 500, 750, 250)),
        (255, (1024, 512, 768, 256), (1000, 500, 750, 250)),
        # An empty slot is not an interval.
        (4, (1024, 0, 768, 0), (1000, 750)),
        (2, (0, 0, 768, 256), ()),
    ],
)
def test_history_record_intervals(
    count: int, slots: tuple[int, ...], expected: tuple[int, ...]
) -> None:
    content = bytearray(record_content(1798065000, intervals=slots))
    content[15] = count
    record = parse_history_record(Packet(G5, bytes(content)))
    assert record is not None
    assert record.rr_intervals_ms == expected


@pytest.mark.parametrize(
    ("code", "label"), [(0, "still"), (1, "walk"), (2, "run"), (3, None), (255, None)]
)
def test_history_record_activity(code: int, label: str | None) -> None:
    record = parse_history_record(Packet(G5, record_content(1798065000, activity=code)))
    assert record is not None
    assert record.activity == label
    assert record.raw_flags["activity"] == code


@pytest.mark.parametrize(
    ("flags", "label"),
    [
        (0x00, "wake"),
        (0x10, "still"),
        (0x20, "sleep"),
        (0x30, "up"),
        # Only bits 4 and 5 say how the wearer rests.
        (0x01, "wake"),
        (0x0F, "wake"),
        (0x40, "wake"),
        (0x80, "wake"),
        (0xDF, "still"),
        (0xFF, "up"),
    ],
)
def test_history_record_rest_state(flags: int, label: str) -> None:
    content = bytearray(record_content(1798065000))
    content[73] = flags
    record = parse_history_record(Packet(G5, bytes(content)))
    assert record is not None
    assert record.rest_state == label
    assert record.raw_flags["state"] == flags


@pytest.mark.parametrize(
    ("raw", "percent"),
    [
        # Most records have none.
        (0, None),
        # Status codes seen in place of a reading while the strap measures.
        (4, None),
        (8, None),
        (16, None),
        (20, None),
        (40, None),
        (132, None),
        (168, None),
        # The readings seen were 92 to 98.
        (69, None),
        (70, 70),
        (92, 92),
        (98, 98),
        (100, 100),
        (101, None),
        (255, None),
    ],
)
def test_history_record_blood_oxygen(raw: int, percent: int | None) -> None:
    record = parse_history_record(
        Packet(G5, record_content(1798065000, rest_state=2, oxygen=raw))
    )
    assert record is not None
    assert record.blood_oxygen == percent
    assert record.raw_flags["oxygen"] == raw


def test_night_records_show_every_rest_state() -> None:
    """The strap's rest state through a night, in the order it changed."""
    assert all(packet is not None for packet in NIGHT_PACKETS)
    records = [
        record
        for packet in NIGHT_PACKETS
        if (record := parse_history_record(packet)) is not None
    ]
    assert len(records) == 167
    assert [record.timestamp for record in records] == sorted(
        record.timestamp for record in records
    )
    changes = [records[0].rest_state]
    for record in records:
        if record.rest_state != changes[-1]:
            changes.append(record.rest_state)
    assert changes == ["wake", "still", "sleep", "up", "sleep", "up", "wake", "sleep"]
    # A change is one record to the next: the seconds on either side of
    # each are in the recording.
    assert Counter(record.rest_state for record in records) == {
        "sleep": 130,
        "still": 11,
        "up": 14,
        "wake": 12,
    }


def test_night_records_blood_oxygen() -> None:
    """Three half-minute measurements: status codes, then readings."""
    records = [
        record
        for packet in NIGHT_PACKETS
        if (record := parse_history_record(packet)) is not None
    ]
    readings = [record for record in records if record.blood_oxygen is not None]
    assert Counter(record.blood_oxygen for record in readings) == {
        92: 1,
        94: 1,
        95: 8,
        96: 19,
        97: 1,
        98: 2,
    }
    # The strap measures only while its rest state is "sleep".
    assert {record.rest_state for record in readings} == {"sleep"}
    # What else the byte held, in the same half minutes and outside them.
    assert Counter(
        record.raw_flags["oxygen"] for record in records if record.blood_oxygen is None
    ) == {0: 77, 4: 2, 8: 39, 16: 1, 20: 5, 40: 7, 132: 4}
    # The three measurements, by the minute of the hour they fall in.
    by_window: dict[int, list[int]] = {}
    for record in readings:
        by_window.setdefault(record.timestamp // 600, []).append(record.blood_oxygen)
    assert [values[-1] for values in by_window.values()] == [96, 96, 98]


def test_night_records_of_version_26_are_a_pulse_waveform() -> None:
    """Forty records a second apart, each with 25 samples that join up."""
    burst = [
        packet.content
        for packet in NIGHT_PACKETS
        if parse_history_record(packet) is None
    ]
    assert len(burst) == 40
    assert {len(content) for content in burst} == {76}
    assert {content[0] for content in burst} == {PacketType.HISTORICAL_DATA}
    assert {content[1] for content in burst} == {26}
    times = [struct.unpack_from("<I", content, 7)[0] for content in burst]
    assert times == list(range(times[0], times[0] + 40))
    # One number for the whole burst.
    assert {struct.unpack_from("<H", content, 13)[0] for content in burst} == {11}

    def samples(content: bytes) -> list[int]:
        values = [struct.unpack_from("<I", content, 15)[0]]
        for step in struct.unpack_from("<24h", content, 19):
            values.append(values[-1] + step)
        return values

    waveform = [value for content in burst for value in samples(content)]
    assert len(waveform) == 1000
    assert (min(waveform), max(waveform)) == (122373, 175660)
    # A record takes up where the one before it stopped: the step across
    # the join is no larger than the steps inside a record.
    inside = [
        abs(after - before)
        for content in burst
        for before, after in pairwise(samples(content))
    ]
    across = [
        abs(samples(after)[0] - samples(before)[-1])
        for before, after in pairwise(burst)
    ]
    assert max(across) < max(inside)
    assert sum(across) / len(across) < 1.1 * sum(inside) / len(inside)
    # It rises through its own running mean 36 times in 40 seconds: a pulse
    # of 54 a minute, where the records of the same seconds said 53.
    centred = [
        value - sum(window) / len(window)
        for index, value in enumerate(waveform)
        for window in [waveform[max(0, index - 12) : index + 13]]
    ]
    rises = [
        index
        for index in range(1, len(centred))
        if centred[index - 1] < 0 <= centred[index]
    ]
    assert len(rises) == 36
    pulse = 60 * (len(rises) - 1) / ((rises[-1] - rises[0]) / 25)
    assert pulse == pytest.approx(53.6, abs=0.1)


@pytest.mark.parametrize(
    ("raw", "celsius"),
    [
        (0, None),
        (499, None),
        (500, 5.0),
        (2763, 27.63),
        (3310, 33.1),
        (4500, 45.0),
        (4501, None),
        (65535, None),
    ],
)
def test_history_record_skin_temperature(raw: int, celsius: float | None) -> None:
    record = parse_history_record(Packet(G5, record_content(1798065000, skin_raw=raw)))
    assert record is not None
    assert record.skin_temperature_c == celsius


@pytest.mark.parametrize(
    ("movement", "expected"),
    [
        (0.0, 0.0),
        (0.05, 0.05),
        (
            0.123456,
            0.1235,
        ),
        (8.0, 8.0),
        (8.001, None),
        (100.0, None),
        (-0.001, None),
        (math.nan, None),
        (math.inf, None),
        (-math.inf, None),
    ],
)
def test_history_record_movement(movement: float, expected: float | None) -> None:
    record = parse_history_record(
        Packet(G5, record_content(1798065000, movement=movement))
    )
    assert record is not None
    assert record.movement_g == expected


@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf])
@pytest.mark.parametrize("axis", [0, 1, 2])
def test_history_record_gravity_that_is_not_a_number(value: float, axis: int) -> None:
    content = bytearray(record_content(1798065000))
    struct.pack_into("<fff", content, 37, 0.25, -0.5, 0.75)
    struct.pack_into("<f", content, 37 + 4 * axis, value)
    record = parse_history_record(Packet(G5, bytes(content)))
    assert record is not None
    expected = [0.25, -0.5, 0.75]
    expected[axis] = 0.0
    assert record.gravity_g == tuple(expected)
    assert all(math.isfinite(component) for component in record.gravity_g)


def test_history_record_quality() -> None:
    content = bytearray(record_content(1798065000))
    content[28] = 11
    record = parse_history_record(Packet(G5, bytes(content)))
    assert record is not None
    assert record.raw_flags == {
        "activity": 0,
        "state": 0,
        "quality": 11,
        "oxygen": 0,
    }


def test_history_record_of_generation_4_is_not_decoded() -> None:
    content = LAST_RECORD.content
    assert parse_history_record(Packet(G5, content)) is not None
    assert parse_history_record(Packet(G4, content)) is None
    assert parse_history_record(_framed(record_content(1798065000), G4)) is None


@pytest.mark.parametrize("version", [0, 1, 12, 17, 19, 24, 26, 255])
def test_history_record_of_another_version_is_not_decoded(version: int) -> None:
    content = bytearray(LAST_RECORD.content)
    assert content[1] == 18
    content[1] = version
    assert parse_history_record(Packet(G5, bytes(content))) is None


@pytest.mark.parametrize("length", [4, 108, 111, 113, 116, 124])
def test_history_record_of_another_length_is_not_decoded(length: int) -> None:
    content = LAST_RECORD.content.ljust(length, b"\x00")[:length]
    assert parse_history_record(Packet(G5, content)) is None


# --- The same seconds from three sources -------------------------------------


def test_beat_intervals_of_the_live_samples() -> None:
    packets = _of_type(BEAT, PacketType.REALTIME_DATA)
    assert len(packets) == 17
    # As the frames hold them: a count and that many 16-bit values.
    assert [
        list(struct.unpack_from(f"<{packet.content[9]}H", packet.content, 10))
        for packet in packets
    ] == BEAT_INTERVALS
    samples = [parse_live_heart_rate(packet) for packet in packets]
    assert samples == [
        LiveHeartRate(second, heart_rate, intervals)
        for second, heart_rate, intervals in zip(
            BEAT_SECONDS, BEAT_HEART_RATES, BEAT_INTERVALS_MS, strict=True
        )
    ]
    assert samples[7] == LiveHeartRate(1798070428, 117, (427, 453, 428))


def test_beat_intervals_of_the_stored_records() -> None:
    """The records of those seconds hold what the live samples held."""
    packets = [
        packet
        for packet in _of_type(BEAT, PacketType.HISTORICAL_DATA)
        if packet.content[1] == 18
    ]
    assert len(packets) == 17
    # A count and four slots; the slots that are not used are zero.
    assert [
        list(struct.unpack_from("<4H", packet.content, 16)) for packet in packets
    ] == [intervals + [0] * (4 - len(intervals)) for intervals in BEAT_INTERVALS]
    assert [packet.content[15] for packet in packets] == [
        len(intervals) for intervals in BEAT_INTERVALS
    ]
    records = [parse_history_record(packet) for packet in packets]
    assert all(record is not None for record in records)
    assert [record.rr_intervals_ms for record in records] == BEAT_INTERVALS_MS
    assert [record.timestamp for record in records] == BEAT_SECONDS
    assert [record.heart_rate for record in records] == BEAT_HEART_RATES
    assert [record.index for record in records] == [
        *range(10532, 10538),
        *range(10608, 10619),
    ]
    assert records[7] is not None
    assert records[7].rr_intervals_ms == (427, 453, 428)
    assert {record.steps for record in records} == {4135}
    assert {record.activity for record in records} == {"still"}


def test_beat_intervals_of_the_heart_rate_measurements() -> None:
    """The standard heart rate service sent the same numbers two seconds later."""
    measurements = [
        parse_heart_rate_measurement(bytes.fromhex(sample["hex"]))
        for sample in BEAT_MEASUREMENTS
    ]
    assert None not in measurements
    raw = [
        [
            value
            for (value,) in struct.iter_unpack("<H", bytes.fromhex(sample["hex"])[2:])
        ]
        for sample in BEAT_MEASUREMENTS
    ]
    assert raw == [
        [2400], [], [2400], [569], [],
        [], [1381], [437, 464, 438], [454, 425, 431], [437, 448], [422, 431],
        [434, 450, 447], [444], [507, 841], [931],
    ]  # fmt: skip
    assert [heart_rate for heart_rate, _ in measurements] == [
        89, 89, 89, 88, 86, 116, 116, 117, 117, 117, 117, 118, 122, 124, 127,
    ]  # fmt: skip
    # Each notification, and the live sample that arrived two seconds before it.
    live = [
        frame["t"]
        for frame, packet in zip(BEAT_FRAMES, BEAT, strict=True)
        if packet.packet_type == PacketType.REALTIME_DATA
    ]
    pairs = {
        index: [
            position
            for position, received in enumerate(live)
            if 1.9 < sample["t"] - received < 2.2
        ]
        for index, sample in enumerate(BEAT_MEASUREMENTS)
    }
    assert pairs == {
        # The seconds before the first live sample of each run are not here.
        0: [],
        1: [0],
        2: [1],
        3: [2],
        4: [3],
        5: [],
        6: [6],
        7: [7],
        8: [8],
        9: [9],
        10: [10],
        11: [11],
        12: [12],
        13: [13],
        14: [14],
    }
    for index, positions in pairs.items():
        for position in positions:
            assert raw[index] == BEAT_INTERVALS[position]
            assert measurements[index] == (
                BEAT_HEART_RATES[position],
                BEAT_INTERVALS_MS[position],
            )


def test_largest_beat_interval_is_2400() -> None:
    """No source sends a larger value: longer intervals are cut off there."""
    live = [value for intervals in BEAT_INTERVALS for value in intervals]
    assert max(live) == 2400
    assert live.count(2400) == 2
    measured = [
        value
        for sample in BEAT_MEASUREMENTS
        for (value,) in struct.iter_unpack("<H", bytes.fromhex(sample["hex"])[2:])
    ]
    assert max(measured) == 2400
    assert measured.count(2400) == 2
    stored = [
        value
        for packet in _of_type(BEAT, PacketType.HISTORICAL_DATA)
        if packet.content[1] == 18
        for value in struct.unpack_from("<4H", packet.content, 16)
    ]
    assert max(stored) == 2400
    assert stored.count(2400) == 2
    # 2400 / 1024 s: 2344 ms, longer than a heartbeat this integration uses.
    assert ticks_to_ms(2400) == 2344


def test_records_of_version_26_are_not_decoded() -> None:
    """A second kind of stored record, 88 bytes on the wire."""
    packets = [
        packet
        for packet in _of_type(BEAT, PacketType.HISTORICAL_DATA)
        if packet.content[1] != 18
    ]
    assert len(packets) == 10
    assert {packet.content[1] for packet in packets} == {26}
    assert {len(packet.content) for packet in packets} == {76}
    assert {
        len(bytes.fromhex(frame["hex"]))
        for frame, packet in zip(BEAT_FRAMES, BEAT, strict=True)
        if packet.content[:2] == bytes([47, 26])
    } == {88}
    # A record number and a time, one second apart, where version 18 has them.
    assert [struct.unpack_from("<II", packet.content, 3) for packet in packets] == [
        (6494 + second, 1798066313 + second) for second in range(10)
    ]
    assert [parse_history_record(packet) for packet in packets] == [None] * 10
    # Neither under the version this integration decodes: the length differs.
    for packet in packets:
        relabelled = bytes([47, 18]) + packet.content[2:]
        assert parse_history_record(Packet(G5, relabelled)) is None
        assert (
            parse_history_record(Packet(G5, relabelled.ljust(112, b"\x00"))) is not None
        )


# --- Every decoder: other packets, cut packets -------------------------------


@pytest.mark.parametrize(
    ("decoder", "own"),
    [(decoder, own) for _, decoder, own, _ in PACKET_DECODERS],
    ids=PACKET_IDS,
)
def test_decoder_reads_its_own_packet_type_only(
    decoder: PacketDecoder, own: Packet
) -> None:
    assert decoder(own) is not None
    samples = [sample for _, _, sample, _ in PACKET_DECODERS] + OTHER_PACKETS
    assert {sample.packet_type for sample in samples} == {
        35,
        36,
        40,
        47,
        48,
        49,
        50,
        54,
    }
    for sample in samples:
        if sample.packet_type != own.packet_type:
            assert decoder(sample) is None, sample.packet_type
    # The same bytes under every other packet type.
    for packet_type in range(256):
        if packet_type != own.packet_type:
            relabelled = bytes([packet_type]) + own.content[1:]
            assert decoder(Packet(own.generation, relabelled)) is None, packet_type


@pytest.mark.parametrize(
    ("decoder", "own", "shortest"),
    [(decoder, own, shortest) for _, decoder, own, shortest in PACKET_DECODERS],
    ids=PACKET_IDS,
)
def test_decoder_rejects_a_packet_that_is_cut_short(
    decoder: PacketDecoder, own: Packet, shortest: int
) -> None:
    for length in range(1, shortest):
        assert decoder(Packet(own.generation, own.content[:length])) is None, length
    assert decoder(Packet(own.generation, own.content[:shortest])) is not None
    # Nor does any length make a decoder raise.
    for length in range(shortest, len(own.content) + 1):
        decoder(Packet(own.generation, own.content[:length]))


@pytest.mark.parametrize("generation", [G5, G4], ids=["gen5", "gen4"])
def test_no_decoder_raises_on_noise(generation: Generation) -> None:
    for packet_type in (36, 40, 47, 48, 49):
        for length in range(1, 130):
            content = bytes([packet_type]) + bytes([0xFF]) * (length - 1)
            packet = Packet(generation, content)
            reply = parse_reply(packet)
            parse_live_heart_rate(packet)
            parse_event(packet)
            parse_history_marker(packet)
            parse_history_record(packet)
            if reply is not None:
                for command in Command:
                    answer = CommandReply(command, 0, 1, reply.body)
                    parse_hello(answer)
                    parse_battery_level(generation, answer)
                    parse_body_status(answer)
                    parse_clock(answer)
                    parse_powerpack_info(answer)
                    parse_data_range(answer)


@pytest.mark.parametrize(
    ("decoder", "own"),
    [(decoder, own) for _, decoder, own, _ in REPLY_DECODERS],
    ids=REPLY_IDS,
)
def test_reply_decoder_reads_the_answer_to_its_own_command_only(
    decoder: ReplyDecoder, own: CommandReply
) -> None:
    assert decoder(own) is not None
    for _, _, other, _ in REPLY_DECODERS:
        if other.command != own.command:
            assert decoder(other) is None, other.command
    # A body that is long enough for every decoder, under every other command.
    for command in range(256):
        if command != own.command:
            assert decoder(_reply(command, HELLO_REPLY.body)) is None, command


@pytest.mark.parametrize(
    ("decoder", "own"),
    [(decoder, own) for _, decoder, own, _ in REPLY_DECODERS],
    ids=REPLY_IDS,
)
@pytest.mark.parametrize(
    "result",
    [CommandResult.FAILURE, CommandResult.PENDING, CommandResult.UNSUPPORTED, 4, 255],
)
def test_reply_decoder_reads_a_successful_answer_only(
    decoder: ReplyDecoder, own: CommandReply, result: int
) -> None:
    assert decoder(_reply(own.command, own.body, result)) is None
    assert decoder(_reply(own.command, own.body, CommandResult.SUCCESS)) is not None


@pytest.mark.parametrize(
    ("decoder", "own", "shortest"),
    [(decoder, own, shortest) for _, decoder, own, shortest in REPLY_DECODERS],
    ids=REPLY_IDS,
)
def test_reply_decoder_rejects_a_body_that_is_cut_short(
    decoder: ReplyDecoder, own: CommandReply, shortest: int
) -> None:
    for length in range(shortest):
        assert decoder(_reply(own.command, own.body[:length])) is None, length
    for length in range(shortest, len(own.body) + 1):
        assert decoder(_reply(own.command, own.body[:length])) == decoder(own), length


def test_battery_level_generation_4_rejects_a_body_that_is_cut_short() -> None:
    assert _battery_gen4(_reply(Command.GET_BATTERY_LEVEL, b"")) is None
    assert _battery_gen4(_reply(Command.GET_BATTERY_LEVEL, b"\x67")) is None
    assert _battery_gen4(_reply(Command.GET_BATTERY_LEVEL, b"\x67\x03")) == 87.1
    assert _battery_gen4(_reply(Command.GET_CLOCK, b"\x67\x03")) is None
    assert _battery_gen4(_reply(Command.GET_BATTERY_LEVEL, b"\x67\x03", 0)) is None


# --- Heart Rate Measurement --------------------------------------------------


def test_heart_rate_measurements_next_to_the_app() -> None:
    capture = load_fixture("whoop5_coexistence_0x180d.json")
    samples = capture["hr_samples"]
    assert len(samples) == 10
    assert [
        parse_heart_rate_measurement(bytes.fromhex(sample["hex"])) for sample in samples
    ] == [(sample["bpm"], ()) for sample in samples]
    assert [sample["bpm"] for sample in samples] == [
        97, 97, 97, 98, 99, 100, 102, 104, 104, 106,
    ]  # fmt: skip
    assert all(sample["rr_ms"] == [] for sample in samples)


def _measurements(section: str) -> list[tuple[int, tuple[int, ...]]]:
    """Return what the notifications of a recorded section decode to."""
    measurements = []
    for sample in HEART_RATE_SECTIONS[section]:
        measurement = parse_heart_rate_measurement(bytes.fromhex(sample["hex"]))
        assert measurement is not None, sample
        measurements.append(measurement)
    return measurements


def _raw_intervals(sample: dict[str, Any]) -> list[int]:
    """Return the 16-bit values after the rate, as the notification holds them."""
    data = bytes.fromhex(sample["hex"])
    return [value for (value,) in struct.iter_unpack("<H", data[2:])]


def test_recorded_heart_rate_sections() -> None:
    assert list(HEART_RATE_SECTIONS) == [
        "consecutive_intervals",
        "at_rest",
        "no_reading",
    ]
    for samples in HEART_RATE_SECTIONS.values():
        assert {tuple(sorted(sample)) for sample in samples} == {("hex", "t")}
        times = [sample["t"] for sample in samples]
        assert times[0] == 0.0
        assert times == sorted(set(times))
    assert [samples[-1]["t"] for samples in HEART_RATE_SECTIONS.values()] == [
        39.03,
        119.0,
        40.08,
    ]


@pytest.mark.parametrize(
    ("section", "flags", "interval_counts"),
    [
        ("consecutive_intervals", {0x10: 40}, {1: 6, 2: 32, 3: 1, 4: 1}),
        ("at_rest", {0x00: 20, 0x10: 100}, {0: 20, 1: 58, 2: 37, 3: 4, 4: 1}),
        ("no_reading", {0x00: 22, 0x10: 4}, {0: 22, 1: 4}),
    ],
)
def test_every_recorded_heart_rate_measurement_is_read(
    section: str, flags: dict[int, int], interval_counts: dict[int, int]
) -> None:
    samples = HEART_RATE_SECTIONS[section]
    measurements = _measurements(section)
    assert len(measurements) == len(samples)
    assert Counter(bytes.fromhex(sample["hex"])[0] for sample in samples) == flags
    assert Counter(len(intervals) for _, intervals in measurements) == interval_counts
    for sample, (heart_rate, intervals) in zip(samples, measurements, strict=True):
        data = bytes.fromhex(sample["hex"])
        # The rate is one byte; whatever follows it is beat intervals.
        assert heart_rate == data[1]
        assert len(intervals) == (len(data) - 2) // 2
        assert len(data) % 2 == 0
        assert intervals == tuple(
            ticks_to_ms(value) for value in _raw_intervals(sample)
        )
        assert (data[0] == 0x10) == bool(intervals)


def test_first_recorded_heart_rate_measurements() -> None:
    assert HEART_RATE_SECTIONS["consecutive_intervals"][:3] == [
        {"t": 0.0, "hex": "103e0602"},
        {"t": 1.02, "hex": "10431902130266022002"},
        {"t": 2.04, "hex": "105435022a02"},
    ]
    assert _measurements("consecutive_intervals")[:3] == [
        (62, (506,)),
        (67, (524, 519, 600, 531)),
        (84, (552, 541)),
    ]


def test_consecutive_beat_intervals_add_up_to_the_clock() -> None:
    """Back-to-back beat intervals cover the time that passed.

    Forty notifications in a row carry intervals. The beats of the first one
    ended before the clock of the section started, so its interval is left
    out. Read as 1/1024 s the rest add up to 1.2 % more than the 39.03 s that
    passed; read as milliseconds they would be 3.7 % more.
    """
    samples = HEART_RATE_SECTIONS["consecutive_intervals"]
    measurements = _measurements("consecutive_intervals")
    assert all(intervals for _, intervals in measurements)
    elapsed = samples[-1]["t"] - samples[0]["t"]
    assert elapsed == 39.03

    raw = [value for sample in samples[1:] for value in _raw_intervals(sample)]
    assert len(raw) == 76
    assert sum(raw) == 40462
    as_1024ths = sum(raw) / 1024 / elapsed
    assert round(as_1024ths, 4) == 1.0124
    as_milliseconds = sum(raw) / 1000 / elapsed
    assert round(as_milliseconds, 4) == 1.0367
    assert abs(as_1024ths - 1) < 0.02 < abs(as_milliseconds - 1)

    # What the decoder returns: milliseconds, each interval rounded.
    decoded = sum(
        interval for _, intervals in measurements[1:] for interval in intervals
    )
    assert decoded == 39511
    assert round(decoded / 1000 / elapsed, 4) == 1.0123


def test_recorded_heart_rates() -> None:
    assert [heart_rate for heart_rate, _ in _measurements("consecutive_intervals")] == [
        62, 67, 84, 101, 111, 110, 110, 110, 110, 110, 110, 110, 110, 109, 108, 108,
        108, 109, 110, 112, 114, 114, 116, 116, 116, 117, 117, 119, 121, 122, 122, 121,
        119, 119, 118, 119, 121, 121, 123, 124,
    ]  # fmt: skip
    at_rest = [heart_rate for heart_rate, _ in _measurements("at_rest")]
    assert (at_rest[0], min(at_rest), max(at_rest), at_rest[-1]) == (97, 80, 98, 96)


def test_recorded_beat_intervals_at_rest() -> None:
    intervals = [
        interval for _, intervals in _measurements("at_rest") for interval in intervals
    ]
    assert len(intervals) == 148
    assert intervals[:8] == [390, 1013, 648, 685, 629, 723, 706, 650]
    assert (min(intervals), max(intervals)) == (325, 2344)
    # The strap sends no value above 2400: 2344 ms.
    raw = [
        value
        for sample in HEART_RATE_SECTIONS["at_rest"]
        for value in _raw_intervals(sample)
    ]
    assert max(raw) == 2400
    assert (raw.count(2400), intervals.count(2344)) == (4, 4)


def test_strap_without_a_reading_reports_zero() -> None:
    samples = HEART_RATE_SECTIONS["no_reading"]
    measurements = _measurements("no_reading")
    assert [heart_rate for heart_rate, _ in measurements] == [
        118, 120, 120, 120, 120, 120,
        0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0,
        67, 66, 63, 61, 60, 59, 53, 54, 54,
    ]  # fmt: skip
    without = [
        sample
        for sample, measurement in zip(samples, measurements, strict=True)
        if measurement == (0, ())
    ]
    assert len(without) == 11
    assert {sample["hex"] for sample in without} == {"0000"}
    # Sixteen seconds without a notification came before the zeros.
    assert (samples[5]["t"], without[0]["t"], without[-1]["t"]) == (5.03, 21.1, 31.07)


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        pytest.param("0061", (97, ()), id="8_bit_rate"),
        pytest.param("0000", (0, ()), id="no_reading"),
        pytest.param("00ff", (255, ()), id="8_bit_maximum"),
        pytest.param("012c01", (300, ()), id="16_bit_rate"),
        pytest.param("014800", (72, ()), id="16_bit_small_rate"),
        pytest.param("0648", (72, ()), id="sensor_contact_bits"),
        pytest.param("10480004", (72, (1000,)), id="one_interval"),
        pytest.param("104800040002", (72, (1000, 500)), id="two_intervals"),
        pytest.param("10486603", (72, (850,)), id="rounded_interval"),
        pytest.param("10480000", (72, ()), id="empty_interval"),
        pytest.param("1048000400000002", (72, (1000, 500)), id="empty_between"),
        pytest.param("1048", (72, ()), id="flag_without_intervals"),
        pytest.param("10480004ff", (72, (1000,)), id="half_an_interval"),
        pytest.param("00480004", (72, ()), id="intervals_without_the_flag"),
        pytest.param("0848e803", (72, ()), id="energy"),
        pytest.param("1848e80300040002", (72, (1000, 500)), id="energy_and_intervals"),
        pytest.param("0848", (72, ()), id="energy_flag_without_energy"),
        pytest.param("112c010004", (300, (1000,)), id="16_bit_rate_and_interval"),
        pytest.param(
            "192c01e8030004", (300, (1000,)), id="16_bit_rate_energy_and_interval"
        ),
        pytest.param("1f4800e80300040002", (72, (1000, 500)), id="every_flag"),
    ],
)
def test_heart_rate_measurement(
    data: str, expected: tuple[int, tuple[int, ...]]
) -> None:
    assert parse_heart_rate_measurement(bytes.fromhex(data)) == expected


@pytest.mark.parametrize("data", ["", "00", "10", "01", "0148", "1148"])
def test_heart_rate_measurement_that_is_cut_short(data: str) -> None:
    assert parse_heart_rate_measurement(bytes.fromhex(data)) is None


def test_heart_rate_measurement_accepts_any_buffer() -> None:
    assert parse_heart_rate_measurement(bytearray.fromhex("104800040002")) == (
        72,
        (1000, 500),
    )


@pytest.mark.parametrize(
    ("ticks", "milliseconds"),
    [
        (0, 0),
        (1, 1),
        (2, 2),
        # Halves are rounded up.
        (64, 63),
        (512, 500),
        (870, 850),
        (1023, 999),
        (1024, 1000),
        (1025, 1001),
        (2048, 2000),
        (65535, 63999),
    ],
)
def test_ticks_to_ms(ticks: int, milliseconds: int) -> None:
    assert ticks_to_ms(ticks) == milliseconds
    assert round(ticks * 1000 / 1024 + 1e-9) == milliseconds
