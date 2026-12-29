"""Tests for frame envelopes, checksums, command building and reassembly.

The generation 5 vectors are frames a WHOOP 5.0 strap and its phone app
exchanged. No generation 4 strap was captured: those vectors follow the frame
layout, with checksums worked out by a second implementation that shares no
code with the integration. The same holds for the frames that are damaged in
exactly one place.
"""

from collections import Counter
from dataclasses import FrozenInstanceError
import json
import struct

import pytest

from custom_components.whoop_ble.protocol import (
    BLOCKED_COMMANDS,
    GEN4_ALLOWED_COMMANDS,
    GEN5_ALLOWED_COMMANDS,
    HELLO_REVISIONS,
    Command,
    CommandNotAllowedError,
    FrameReassembler,
    Generation,
    Packet,
    PacketType,
    build_command,
    buzz_payload,
    crc8,
    crc16_modbus,
    crc32,
    hello_payload,
    history_acknowledge_payload,
    parse_frame,
    realtime_heart_rate_payload,
    set_clock_payload,
    wrap_content,
)
from custom_components.whoop_ble.protocol.const import MAX_FRAME

from .sim import FIXTURES, load_fixture, token

G5 = Generation.GEN5
G4 = Generation.GEN4
GENERATIONS = [G5, G4]

# The recordings that hold frames. The first three are from firmware
# 50.38.1.0, the last two from the evening the strap updated itself to
# 50.44.1.0.
CAPTURES = (
    "whoop5_first_session.json",
    "whoop5_app_session_excerpt.json",
    "whoop5_app_session.json",
    "whoop5_evening_actions.json",
    "whoop5_beat_intervals.json",
)
# Every frame of the captures, in their order.
FIXTURE_FRAMES = [
    bytes.fromhex(frame["hex"])
    for name in CAPTURES
    for frame in load_fixture(name)["frames"]
]
# Stored records picked from a night. They are checked apart from the others.
NIGHT = "whoop5_night_records.json"
FIRST_SESSION = load_fixture("whoop5_first_session.json")["frames"]
APP_SESSION = load_fixture("whoop5_app_session.json")["frames"]
EVENING = load_fixture("whoop5_evening_actions.json")["frames"]
# The last frame of the excerpt: a stored record, 124 bytes.
RECORD = bytes.fromhex(load_fixture(CAPTURES[1])["frames"][-1]["hex"])
# Where the app session holds the commands that are compared with below.
APP_SET_CLOCK = 5
APP_BUZZ = 114
APP_FIRST_ACKNOWLEDGEMENT = 227

# Command 145 with sequence 1 and payload 01: what opens a session.
HELLO = bytes.fromhex("aa0108000001e67123019101363e5c8d")
# A generation 4 frame: command 22 with sequence 14 and payload 00.
GEN4_HISTORY = bytes.fromhex("aa0800a8230e16001147c585")
# Generation 4 command frames, by (command, sequence, payload).
GEN4_COMMANDS = {
    (3, 1, b"\x01"): "aa0800a823010301aed62bce",
    (3, 2, b"\x00"): "aa0800a82302030061586abb",
    (26, 3, b"\x00"): "aa0800a823031a004e9ba821",
    (79, 4, bytes([1, 1, 0, 0, 0])): "aa0c00fc23044f0101000000a368469d",
    (26, 5, b""): "aa07006b23051a942c5f45",
}

# The commands that can be built at all. Changing an allow-list in the
# integration has to be a decision that changes these too.
GEN5_BUILDABLE = {3, 10, 19, 20, 22, 23, 26, 34, 48, 84, 145, 151}
# None has been confirmed on a WHOOP 4.0.
GEN4_BUILDABLE: set[int] = set()
# Reading the clock: the answer is decoded, the command is never built.
GET_CLOCK = 147
NEVER_SENT = {
    15, 25, 29, 32, 33, 36, 37, 38, 45, 51, 83, 85, 99, 101, 103, 140, 142, 143,
    144, 148, 155, 156, 157, 158, 159,
}  # fmt: skip
ACKNOWLEDGE = 23


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations() -> None:
    """Replace the conftest fixture: these tests need no Home Assistant."""


@pytest.fixture(autouse=True)
def auto_enable_bluetooth() -> None:
    """Replace the conftest fixture: these tests need no Bluetooth stack."""


def _changed(frame: bytes, index: int, value: int) -> bytes:
    """Return a frame with one byte replaced."""
    changed = bytearray(frame)
    assert changed[index] != value
    changed[index] = value
    return bytes(changed)


def _pieces(stream: bytes, size: int) -> list[bytes]:
    return [stream[start : start + size] for start in range(0, len(stream), size)]


def _feed(reassembler: FrameReassembler, pieces: list[bytes]) -> list[Packet]:
    return [packet for piece in pieces for packet in reassembler.feed(piece)]


def _buildable(generation: Generation, *, acknowledge: bool) -> set[int]:
    """Return the command numbers ``build_command`` accepts."""
    built = set()
    for command in range(256):
        try:
            build_command(
                generation, command, 1, b"\x00", allow_history_acknowledge=acknowledge
            )
        except CommandNotAllowedError:
            continue
        built.add(command)
    return built


# --- Checksums ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (b"", 0xFFFF),
        (b"123456789", 0x4B37),
        (b"\x00", 0x40BF),
        (b"\xff", 0x00FF),
        (bytes.fromhex("aa0108000001"), 0x71E6),
        (bytes(range(256)), 0xDE6C),
    ],
)
def test_crc16_modbus(data: bytes, expected: int) -> None:
    assert crc16_modbus(data) == expected


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (b"", 0x00),
        (b"123456789", 0xF4),
        (b"\x00", 0x00),
        (b"\xff", 0xF3),
        (bytes.fromhex("0800"), 0xA8),
        (bytes.fromhex("0c00"), 0xFC),
        (bytes(range(256)), 0x14),
    ],
)
def test_crc8(data: bytes, expected: int) -> None:
    assert crc8(data) == expected


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (b"", 0x00000000),
        (b"123456789", 0xCBF43926),
        (b"\x00", 0xD202EF8D),
        (b"The quick brown fox jumps over the lazy dog", 0x414FA339),
        (bytes.fromhex("230e1600"), 0x85C54711),
        (bytes(range(256)), 0x29058C73),
    ],
)
def test_crc32(data: bytes, expected: int) -> None:
    assert crc32(data) == expected


def test_checksums_accept_any_buffer() -> None:
    assert crc16_modbus(bytearray(b"123456789")) == 0x4B37
    assert crc8(bytearray(b"123456789")) == 0xF4
    assert crc32(memoryview(b"123456789")) == 0xCBF43926


# --- Envelopes ---------------------------------------------------------------


def test_captures_are_loaded() -> None:
    assert [len(load_fixture(name)["frames"]) for name in CAPTURES] == [
        50,
        422,
        2315,
        101,
        44,
    ]
    assert len(FIXTURE_FRAMES) == 2932
    assert {len(frame) for frame in FIXTURE_FRAMES} == {
        16, 20, 24, 28, 32, 36, 40, 44, 48, 52, 56, 64, 76, 84, 88, 124, 128,
    }  # fmt: skip


def test_every_frame_of_every_fixture_verifies() -> None:
    """Whatever fixture holds frames: each of them is a frame that verifies."""
    with_frames = {}
    for path in sorted(FIXTURES.glob("*.json")):
        fixture = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(fixture, dict) and "frames" in fixture:
            with_frames[path.name] = fixture["frames"]
    assert sorted(with_frames) == sorted([*CAPTURES, NIGHT])
    assert len(with_frames) == 6
    verified = 0
    for name, frames in with_frames.items():
        for index, frame in enumerate(frames):
            raw = bytes.fromhex(frame["hex"])
            packet = parse_frame(G5, raw)
            assert packet is not None, (name, index)
            # Stored as lower-case hex, without separators.
            assert frame["hex"] == raw.hex(), (name, index)
            verified += 1
    assert verified == 2932 + 207


@pytest.mark.parametrize(
    ("name", "frames", "longest"),
    [
        # The longest frame is the answer that opens a session: 111 bytes of
        # body on firmware 50.44.1.0, four more than on 50.38.1.0.
        ("whoop5_evening_actions.json", 101, 128),
        # Stored records of version 18, as in the other recordings.
        ("whoop5_beat_intervals.json", 44, 124),
        # Stored records of versions 18 and 26, from a night.
        (NIGHT, 207, 124),
    ],
)
def test_every_frame_of_the_evening_recordings_verifies(
    name: str, frames: int, longest: int
) -> None:
    recorded = load_fixture(name)["frames"]
    assert len(recorded) == frames
    assert {tuple(sorted(frame)) for frame in recorded} == {("ch", "hex", "t")}
    times = [frame["t"] for frame in recorded]
    assert times == sorted(times)
    lengths = set()
    for frame in recorded:
        raw = bytes.fromhex(frame["hex"])
        packet = parse_frame(G5, raw)
        assert packet is not None, frame
        assert wrap_content(G5, packet.content, field=raw[4] | raw[5] << 8) == raw
        assert parse_frame(G4, raw) is None
        lengths.add(len(raw))
    assert max(lengths) == longest


def test_evening_recording_by_channel_and_type() -> None:
    packets = [parse_frame(G5, bytes.fromhex(frame["hex"])) for frame in EVENING]
    assert Counter(
        (frame["ch"], packet.packet_type)
        for frame, packet in zip(EVENING, packets, strict=True)
        if packet
    ) == {
        ("command", 35): 11,
        ("replies", 36): 14,
        # Pushed as they happen, and stored copies that come with the records.
        ("events", 48): 19,
        ("events", 54): 7,
        ("data", 48): 24,
        ("data", 54): 4,
        ("data", 49): 10,
        ("data", 47): 12,
    }
    # PowerPack event frames carry their own header field on both channels.
    assert Counter(
        (frame["ch"], int.from_bytes(bytes.fromhex(frame["hex"])[4:6], "little"))
        for frame in EVENING
    ) == {
        ("command", 0x0100): 11,
        ("replies", 0x0001): 14,
        ("events", 0x0001): 19,
        ("events", 0x0201): 7,
        ("data", 0x0001): 46,
        ("data", 0x0201): 4,
    }


def test_app_session_holds_every_frame_of_the_session() -> None:
    """Console and PowerPack event frames are there, with blanked bodies."""
    assert len(APP_SESSION) == 2315
    packets = [parse_frame(G5, bytes.fromhex(frame["hex"])) for frame in APP_SESSION]
    assert None not in packets
    types = Counter(packet.packet_type for packet in packets if packet)
    assert types[PacketType.CONSOLE_LOG] == 1191
    assert types[PacketType.PACK_EVENT] == 151
    assert sum(types.values()) - 1191 - 151 == 973
    blanked = [
        packet for packet in packets if packet and packet.packet_type in (50, 54)
    ]
    assert len(blanked) == 1342
    # Spaces in place of the body. The checksum is that of the spaces.
    assert all(
        packet.content[2:] == b" " * (len(packet.content) - 2) for packet in blanked
    )
    assert Counter(len(packet.content) for packet in blanked) == {
        64: 1191,
        16: 140,
        44: 11,
    }
    # Nothing else in the session is blanked.
    assert not [
        packet
        for packet in packets
        if packet
        and packet.packet_type not in (50, 54)
        and set(packet.content[2:]) == {0x20}
    ]


def test_header_field_of_captured_frames() -> None:
    """0x0100 to the strap; from it 0x0001, and 0x0201 on PowerPack events."""
    fields: Counter[tuple[str, int]] = Counter()
    other_types = set()
    for frame in APP_SESSION:
        raw = bytes.fromhex(frame["hex"])
        field = int.from_bytes(raw[4:6], "little")
        fields[frame["ch"], field] += 1
        if field == 0x0201:
            other_types.add(raw[8])
    assert fields == {
        ("command", 0x0100): 65,
        ("replies", 0x0001): 73,
        ("events", 0x0001): 5,
        ("data", 0x0001): 2021,
        ("data", 0x0201): 151,
    }
    assert other_types == {PacketType.PACK_EVENT}
    # The field is not checked on receipt: any value verifies.
    content = bytes.fromhex(APP_SESSION[1]["hex"])[8:-4]
    for field in (0x0000, 0x0001, 0x0100, 0x0201, 0xFFFF):
        assert parse_frame(G5, wrap_content(G5, content, field=field)) == Packet(
            G5, content
        )


def test_wrap_content_rebuilds_every_captured_frame() -> None:
    for frame in FIXTURE_FRAMES:
        field = int.from_bytes(frame[4:6], "little")
        assert wrap_content(G5, frame[8:-4], field=field) == frame, frame.hex()


def test_parse_frame_returns_the_content_of_every_captured_frame() -> None:
    for frame in FIXTURE_FRAMES:
        packet = parse_frame(G5, frame)
        assert packet is not None, frame.hex()
        assert packet.generation is G5
        assert packet.content == frame[8:-4]
        assert packet.packet_type == frame[8]
        assert packet.sequence == frame[9]


def test_captured_frames_do_not_verify_as_generation_4() -> None:
    assert not [frame for frame in FIXTURE_FRAMES if parse_frame(G4, frame)]


@pytest.mark.parametrize(
    ("content", "field", "expected"),
    [
        # One byte of content is padded to four.
        ("31", None, "aa0108000100262131000000d840d369"),
        # Five bytes are padded to eight.
        ("30010e0009", None, "aa010c000100271130010e00090000005aa99a01"),
        # Four bytes are not padded.
        ("30010e00", 0x1234, "aa0108003412b17c30010e0004602e4e"),
        # The field is 16 bits wide.
        ("30010e00", 0x11234, "aa0108003412b17c30010e0004602e4e"),
        ("23019101", 0x0100, HELLO.hex()),
    ],
)
def test_wrap_content_generation_5(
    content: str, field: int | None, expected: str
) -> None:
    raw = bytes.fromhex(content)
    frame = (
        wrap_content(G5, raw) if field is None else wrap_content(G5, raw, field=field)
    )
    assert frame.hex() == expected


def test_wrap_content_defaults_to_the_field_the_strap_sends() -> None:
    reply = bytes.fromhex(APP_SESSION[1]["hex"])
    assert APP_SESSION[1]["ch"] == "replies"
    assert reply[4:6] == b"\x01\x00"
    assert wrap_content(G5, reply[8:-4]) == reply


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("230e1600", GEN4_HISTORY.hex()),
        # Not padded: five bytes of content stay five.
        ("30010e0009", "aa0900bd30010e000950bdfdac"),
        ("23051a", "aa07006b23051a942c5f45"),
    ],
)
def test_wrap_content_generation_4(content: str, expected: str) -> None:
    raw = bytes.fromhex(content)
    assert wrap_content(G4, raw).hex() == expected
    # Generation 4 has no header field.
    assert wrap_content(G4, raw, field=0x1234).hex() == expected


def test_parse_frame_generation_5() -> None:
    packet = parse_frame(G5, HELLO)
    assert packet == Packet(G5, bytes.fromhex("23019101"))
    assert packet.packet_type == PacketType.COMMAND
    assert packet.sequence == 1


def test_parse_frame_generation_4() -> None:
    packet = parse_frame(G4, GEN4_HISTORY)
    assert packet == Packet(G4, bytes.fromhex("230e1600"))
    assert packet.packet_type == PacketType.COMMAND
    assert packet.sequence == 14


def test_parse_frame_accepts_any_buffer() -> None:
    assert parse_frame(G5, bytearray(HELLO)) == Packet(G5, bytes.fromhex("23019101"))
    assert parse_frame(G4, bytearray(GEN4_HISTORY)) == Packet(
        G4, bytes.fromhex("230e1600")
    )
    packet = parse_frame(G5, bytearray(HELLO))
    assert packet is not None
    assert type(packet.content) is bytes


def test_packet_is_immutable() -> None:
    packet = Packet(G5, bytes.fromhex("23019101"))
    with pytest.raises(FrozenInstanceError):
        packet.content = b""  # type: ignore[misc]


@pytest.mark.parametrize("length", range(1, 42))
def test_round_trip_generation_5(length: int) -> None:
    content = bytes((7 * index + length) % 256 for index in range(length))
    frame = wrap_content(G5, content)
    padding = -length % 4
    assert len(frame) == 12 + length + padding
    assert struct.unpack_from("<H", frame, 2)[0] == length + padding + 4
    packet = parse_frame(G5, frame)
    assert packet is not None
    assert packet.content == content + bytes(padding)


@pytest.mark.parametrize("length", range(3, 42))
def test_round_trip_generation_4(length: int) -> None:
    content = bytes((7 * index + length) % 256 for index in range(length))
    frame = wrap_content(G4, content)
    assert len(frame) == 8 + length
    assert struct.unpack_from("<H", frame, 1)[0] == length + 4
    packet = parse_frame(G4, frame)
    assert packet is not None
    assert packet.content == content


def test_frame_without_room_for_a_command_is_not_a_frame() -> None:
    # Both checksums are right; the content is missing.
    assert wrap_content(G5, b"").hex() == "aa0104000100257100000000"
    assert parse_frame(G5, wrap_content(G5, b"")) is None
    # Two bytes of content: a packet type and a sequence, no command.
    assert wrap_content(G4, bytes.fromhex("2301")).hex() == "aa06007e230108557788"
    assert parse_frame(G4, wrap_content(G4, bytes.fromhex("2301"))) is None


# Each of these is damaged in one place only: everything the other checks
# look at is right, so that every check is needed to reject them all.
@pytest.mark.parametrize(
    "frame",
    [
        pytest.param("ab0108000001e7a023019101363e5c8d", id="start_byte"),
        pytest.param("aa0208000001a27123019101363e5c8d", id="format_byte"),
        pytest.param("aa010c000001e74123019101363e5c8d", id="length_too_long"),
        pytest.param("aa0104000001e52123019101363e5c8d", id="length_too_short"),
        pytest.param("aa0109000001e78d2301910101bc16326a", id="length_unaligned_by_1"),
        pytest.param(
            "aa010a000001e7c92301910101003c22bf10", id="length_unaligned_by_2"
        ),
        pytest.param(_changed(HELLO, 6, 0xE7).hex(), id="header_checksum_low"),
        pytest.param(_changed(HELLO, 7, 0x70).hex(), id="header_checksum_high"),
        pytest.param(_changed(HELLO, 4, 0x01).hex(), id="header_field"),
        pytest.param(_changed(HELLO, 10, 0x93).hex(), id="content"),
        pytest.param(_changed(HELLO, 12, 0x37).hex(), id="body_checksum_first"),
        pytest.param(_changed(HELLO, 15, 0x8C).hex(), id="body_checksum_last"),
        pytest.param((HELLO + b"\x00").hex(), id="one_byte_too_many"),
        pytest.param((HELLO + bytes(4)).hex(), id="four_bytes_too_many"),
        pytest.param((HELLO + HELLO).hex(), id="two_frames"),
        pytest.param("", id="empty"),
    ],
)
def test_parse_frame_rejects_damaged_generation_5_frame(frame: str) -> None:
    assert parse_frame(G5, bytes.fromhex(frame)) is None


@pytest.mark.parametrize(
    "frame",
    [
        pytest.param("ab0800a823010301aed62bce", id="start_byte"),
        pytest.param("aa0c00fc23010301aed62bce", id="length_too_long"),
        pytest.param("aa06007e23010301aed62bce", id="length_too_short"),
        pytest.param(_changed(GEN4_HISTORY, 3, 0xA9).hex(), id="header_checksum"),
        pytest.param(_changed(GEN4_HISTORY, 6, 0x17).hex(), id="content"),
        pytest.param(_changed(GEN4_HISTORY, 8, 0x10).hex(), id="body_checksum_first"),
        pytest.param(_changed(GEN4_HISTORY, 11, 0x84).hex(), id="body_checksum_last"),
        pytest.param((GEN4_HISTORY + b"\x00").hex(), id="one_byte_too_many"),
        pytest.param((GEN4_HISTORY + GEN4_HISTORY).hex(), id="two_frames"),
        pytest.param("", id="empty"),
    ],
)
def test_parse_frame_rejects_damaged_generation_4_frame(frame: str) -> None:
    assert parse_frame(G4, bytes.fromhex(frame)) is None


@pytest.mark.parametrize(
    ("generation", "frame"), [(G5, HELLO), (G4, GEN4_HISTORY)], ids=["gen5", "gen4"]
)
def test_parse_frame_rejects_every_single_bit_error(
    generation: Generation, frame: bytes
) -> None:
    assert parse_frame(generation, frame) is not None
    for bit in range(8 * len(frame)):
        damaged = bytearray(frame)
        damaged[bit // 8] ^= 1 << (bit % 8)
        assert parse_frame(generation, bytes(damaged)) is None, bit


@pytest.mark.parametrize(
    ("generation", "frame"),
    [
        (G5, HELLO),
        (G5, RECORD),
        (G4, GEN4_HISTORY),
        (G4, bytes.fromhex("aa0c00fc23044f0101000000a368469d")),
    ],
    ids=["gen5_hello", "gen5_record", "gen4_history", "gen4_buzz"],
)
def test_parse_frame_rejects_every_truncation(
    generation: Generation, frame: bytes
) -> None:
    assert parse_frame(generation, frame) is not None
    for length in range(len(frame)):
        assert parse_frame(generation, frame[:length]) is None, length


def test_parse_frame_checks_the_envelope_of_its_generation() -> None:
    assert parse_frame(G4, HELLO) is None
    assert parse_frame(G5, GEN4_HISTORY) is None
    # Sixteen bytes, as the shortest generation 5 frame has.
    assert parse_frame(G5, bytes.fromhex("aa0c00fc23044f0101000000a368469d")) is None


# --- Commands ----------------------------------------------------------------


def test_build_command_hello() -> None:
    """Both revisions of the command, as the recordings hold them."""
    # Revision 1, which firmware 50.38.1.0 answered.
    frame = build_command(G5, Command.GET_HELLO, 1, hello_payload(1))
    assert frame.hex() == "aa0108000001e67123019101363e5c8d"
    assert frame == bytes.fromhex(FIRST_SESSION[0]["hex"])
    assert frame == bytes.fromhex(APP_SESSION[2]["hex"])
    # Revision 3, the default: the app's first command, which firmware
    # 50.38.1.0 rejected and firmware 50.44.1.0 answered.
    assert build_command(G5, Command.GET_HELLO, 0, hello_payload()).hex() == (
        "aa0108000001e671230091032d359062"
    )
    assert APP_SESSION[0] == {
        "ch": "command",
        "hex": "aa0108000001e671230091032d359062",
    }
    assert build_command(G5, Command.GET_HELLO, 236, hello_payload()).hex() == (
        "aa0108000001e67123ec9103e91c68c2"
    )
    assert (EVENING[0]["ch"], EVENING[0]["hex"]) == (
        "command",
        "aa0108000001e67123ec9103e91c68c2",
    )


def test_build_command_acknowledgement_matches_the_app() -> None:
    captured = APP_SESSION[APP_FIRST_ACKNOWLEDGEMENT]
    assert captured["ch"] == "command"
    assert captured["hex"] == "aa0110000001e0d1230a1701400100000000000068d036ab"
    frame = build_command(
        G5,
        Command.ACKNOWLEDGE_HISTORY,
        10,
        history_acknowledge_payload(token(0x140)),
        allow_history_acknowledge=True,
    )
    assert frame.hex() == captured["hex"]


def test_build_command_rebuilds_every_captured_command() -> None:
    """Every command the app sent that the integration may send too."""
    rebuilt = set()
    for frame in FIXTURE_FRAMES:
        if frame[8] != PacketType.COMMAND or frame[10] not in GEN5_BUILDABLE:
            continue
        # The payload as the frame holds it: with its padding.
        assert (
            build_command(
                G5, frame[10], frame[9], frame[11:-4], allow_history_acknowledge=True
            )
            == frame
        ), frame.hex()
        rebuilt.add(frame[10])
    assert rebuilt == GEN5_BUILDABLE


def test_build_command_refuses_what_only_the_app_sent() -> None:
    """The captures hold four commands that are on no allow-list here."""
    others = {
        frame[10]
        for frame in FIXTURE_FRAMES
        if frame[8] == PacketType.COMMAND and frame[10] not in GEN5_BUILDABLE
    }
    assert others == {14, 67, 141, 147}
    assert not others & set(BLOCKED_COMMANDS)
    for command in others:
        with pytest.raises(CommandNotAllowedError):
            build_command(G5, command, 1, b"\x01", allow_history_acknowledge=True)


@pytest.mark.parametrize(
    ("command", "sequence", "payload"),
    list(GEN4_COMMANDS),
    ids=[f"command_{command}_sequence_{seq}" for command, seq, _ in GEN4_COMMANDS],
)
def test_generation_4_frames_can_be_wrapped_and_are_not_built(
    command: int, sequence: int, payload: bytes
) -> None:
    """The envelope is known from research; no command is sent in it."""
    content = bytes([PacketType.COMMAND, sequence, command]) + payload
    frame = wrap_content(G4, content)
    assert frame.hex() == GEN4_COMMANDS[command, sequence, payload]
    with pytest.raises(CommandNotAllowedError, match="generation 4"):
        build_command(G4, command, sequence, payload)


def test_build_command_content() -> None:
    frame = build_command(G5, Command.GET_BATTERY_LEVEL, 200)
    packet = parse_frame(G5, frame)
    assert packet is not None
    # No payload: the three bytes of the command are padded to four.
    assert packet.content == bytes([35, 200, 26, 0])
    assert packet.packet_type == PacketType.COMMAND
    assert packet.sequence == 200
    # The header field of a frame sent to the strap.
    assert frame[4:6] == b"\x00\x01"


def test_build_command_takes_plain_numbers_and_members() -> None:
    assert build_command(G5, 145, 1, b"\x01") == HELLO
    assert build_command(G5, Command.GET_HELLO, 1, b"\x01") == HELLO


@pytest.mark.parametrize("sequence", [257, 513, -255])
def test_build_command_keeps_the_sequence_in_one_byte(sequence: int) -> None:
    assert build_command(G5, Command.GET_HELLO, sequence, b"\x01") == HELLO


# --- Safety gates ------------------------------------------------------------


def test_blocked_commands_are_listed() -> None:
    assert set(BLOCKED_COMMANDS) == NEVER_SENT
    assert all(
        isinstance(reason, str) and reason for reason in BLOCKED_COMMANDS.values()
    )


def test_allow_lists() -> None:
    assert set(GEN5_ALLOWED_COMMANDS) == GEN5_BUILDABLE
    assert set(GEN4_ALLOWED_COMMANDS) == GEN4_BUILDABLE
    # Every command the integration names can be sent to some strap, except
    # the one whose answer it only decodes.
    assert {int(command) for command in Command} == (
        GEN5_BUILDABLE | GEN4_BUILDABLE | {GET_CLOCK}
    )
    assert GET_CLOCK not in GEN5_BUILDABLE | GEN4_BUILDABLE


def test_reading_the_clock_is_named_and_on_no_list() -> None:
    assert Command.GET_CLOCK == 147
    assert Command.GET_CLOCK not in GEN5_ALLOWED_COMMANDS
    assert Command.GET_CLOCK not in GEN4_ALLOWED_COMMANDS
    assert Command.GET_CLOCK not in BLOCKED_COMMANDS
    assert len(GEN5_ALLOWED_COMMANDS) == 12
    assert len(GEN4_ALLOWED_COMMANDS) == 0


@pytest.mark.parametrize("generation", GENERATIONS, ids=["gen5", "gen4"])
@pytest.mark.parametrize("acknowledge", [False, True], ids=["plain", "acknowledging"])
@pytest.mark.parametrize("payload", [b"", b"\x01", bytes(9)], ids=["0", "1", "9"])
def test_reading_the_clock_is_never_built(
    generation: Generation, acknowledge: bool, payload: bytes
) -> None:
    for command in (Command.GET_CLOCK, 147, 147 + 256, 147 - 256):
        with pytest.raises(
            CommandNotAllowedError,
            match=(
                "Command 147 is not one this integration sends to a "
                f"generation {int(generation)} strap"
            ),
        ):
            build_command(
                generation, command, 3, payload, allow_history_acknowledge=acknowledge
            )


def test_captured_clock_requests_cannot_be_rebuilt() -> None:
    """The first session read the clock twice; those frames stay the capture's."""
    requests = [
        bytes.fromhex(frame["hex"])
        for frame in FIRST_SESSION
        if frame["dir"] == "TX" and bytes.fromhex(frame["hex"])[10] == GET_CLOCK
    ]
    assert [frame.hex() for frame in requests] == [
        "aa0108000001e67123039301da88eebc",
        "aa0108000001e67123069301314a25ba",
    ]
    for frame in requests:
        assert parse_frame(G5, frame) == Packet(G5, frame[8:-4])
        with pytest.raises(CommandNotAllowedError, match="Command 147"):
            build_command(G5, frame[10], frame[9], frame[11:-4])
    # The app session never asked for the clock.
    assert not [
        frame
        for frame in APP_SESSION
        if frame["ch"] == "command" and bytes.fromhex(frame["hex"])[10] == GET_CLOCK
    ]


def test_blocked_commands_and_allow_lists_are_disjoint() -> None:
    assert not set(BLOCKED_COMMANDS) & set(GEN5_ALLOWED_COMMANDS)
    assert not set(BLOCKED_COMMANDS) & set(GEN4_ALLOWED_COMMANDS)
    assert not set(BLOCKED_COMMANDS) & {int(command) for command in Command}
    assert not NEVER_SENT & (GEN5_BUILDABLE | GEN4_BUILDABLE)


@pytest.mark.parametrize("command", sorted(NEVER_SENT))
@pytest.mark.parametrize("generation", GENERATIONS, ids=["gen5", "gen4"])
@pytest.mark.parametrize("acknowledge", [False, True], ids=["plain", "acknowledging"])
@pytest.mark.parametrize("payload", [b"", b"\x01", bytes(9)], ids=["0", "1", "9"])
def test_blocked_command_is_never_built(
    command: int, generation: Generation, acknowledge: bool, payload: bytes
) -> None:
    with pytest.raises(
        CommandNotAllowedError, match=f"Command {command} is never sent"
    ):
        build_command(
            generation, command, 1, payload, allow_history_acknowledge=acknowledge
        )


@pytest.mark.parametrize("command", sorted(NEVER_SENT))
@pytest.mark.parametrize("generation", GENERATIONS, ids=["gen5", "gen4"])
def test_blocked_command_is_not_built_from_a_wider_number(
    command: int, generation: Generation
) -> None:
    """Only the low byte goes on the wire, so the low byte is what is judged."""
    for wide in (command + 256, command + 0x1200, command - 256):
        with pytest.raises(
            CommandNotAllowedError, match=f"Command {command} is never sent"
        ):
            build_command(generation, wide, 1, b"\x01", allow_history_acknowledge=True)


@pytest.mark.parametrize(
    ("generation", "allowed"),
    [(G5, GEN5_BUILDABLE), (G4, GEN4_BUILDABLE)],
    ids=["gen5", "gen4"],
)
def test_command_outside_the_allow_list_is_not_built(
    generation: Generation, allowed: set[int]
) -> None:
    refused = 0
    for command in sorted(set(range(256)) - allowed):
        for acknowledge in (False, True):
            with pytest.raises(CommandNotAllowedError):
                build_command(
                    generation, command, 1, b"", allow_history_acknowledge=acknowledge
                )
        refused += 1
    assert refused == 256 - len(allowed)


def test_only_the_allow_list_is_built() -> None:
    assert _buildable(G5, acknowledge=True) == GEN5_BUILDABLE
    assert _buildable(G5, acknowledge=False) == GEN5_BUILDABLE - {ACKNOWLEDGE}
    assert _buildable(G4, acknowledge=True) == GEN4_BUILDABLE
    assert _buildable(G4, acknowledge=False) == GEN4_BUILDABLE


def test_no_command_is_built_for_generation_4() -> None:
    for command in range(256):
        for acknowledge in (False, True):
            with pytest.raises(CommandNotAllowedError):
                build_command(
                    G4, command, 1, b"\x00", allow_history_acknowledge=acknowledge
                )
    # The buzz of generation 4, which protocol research names, is not a command
    # of this integration for either.
    with pytest.raises(CommandNotAllowedError, match="generation 5"):
        build_command(G5, 79, 1, bytes([1, 1, 0, 0, 0]))


def test_acknowledging_stored_records_needs_the_flag() -> None:
    payload = history_acknowledge_payload(token(0x140))
    with pytest.raises(CommandNotAllowedError, match="Stored records"):
        build_command(G5, Command.ACKNOWLEDGE_HISTORY, 10, payload)
    with pytest.raises(CommandNotAllowedError):
        build_command(
            G5,
            Command.ACKNOWLEDGE_HISTORY,
            10,
            payload,
            allow_history_acknowledge=False,
        )
    with pytest.raises(CommandNotAllowedError):
        build_command(G5, ACKNOWLEDGE + 256, 10, payload)
    assert build_command(
        G5, Command.ACKNOWLEDGE_HISTORY, 10, payload, allow_history_acknowledge=True
    )


def test_generation_4_never_acknowledges_stored_records() -> None:
    payload = history_acknowledge_payload(token(0x140))
    for acknowledge in (False, True):
        with pytest.raises(CommandNotAllowedError, match="generation 4"):
            build_command(
                G4,
                Command.ACKNOWLEDGE_HISTORY,
                10,
                payload,
                allow_history_acknowledge=acknowledge,
            )


def test_the_flag_allows_nothing_else() -> None:
    for generation in GENERATIONS:
        assert _buildable(generation, acknowledge=True) - _buildable(
            generation, acknowledge=False
        ) <= {ACKNOWLEDGE}


# --- Payloads ----------------------------------------------------------------


def test_hello_payload() -> None:
    """One byte: the revision of the command. The newest is asked for first."""
    assert HELLO_REVISIONS == (3, 1)
    assert hello_payload() == b"\x03"
    assert hello_payload(3) == b"\x03"
    assert hello_payload(revision=3) == b"\x03"
    assert hello_payload(1) == b"\x01"
    assert hello_payload(revision=1) == b"\x01"
    assert [hello_payload(revision) for revision in HELLO_REVISIONS] == [
        b"\x03",
        b"\x01",
    ]


def test_hello_revisions_are_exported_by_the_package() -> None:
    from custom_components.whoop_ble import protocol  # noqa: PLC0415
    from custom_components.whoop_ble.protocol import framing  # noqa: PLC0415

    assert protocol.HELLO_REVISIONS is framing.HELLO_REVISIONS
    assert "HELLO_REVISIONS" in protocol.__all__
    assert sorted(protocol.__all__) == sorted(set(protocol.__all__))
    assert all(hasattr(protocol, name) for name in protocol.__all__)


def test_hello_revisions_in_the_recordings() -> None:
    """Which revision the app asked for, and how the strap answered it.

    Result 0 is a rejection, 2 announces the answer, 1 is the answer.
    """

    def exchanges(frames: list[dict[str, str]], sent: str) -> list[tuple[int, ...]]:
        found: list[tuple[int, ...]] = []
        for frame in frames:
            raw = bytes.fromhex(frame["hex"])
            if raw[10] != Command.GET_HELLO:
                continue
            if frame.get("ch", frame.get("dir")) == sent:
                found.append((raw[11],))
            elif raw[8] == PacketType.COMMAND_RESPONSE:
                found[-1] += (raw[12],)
        return found

    # Firmware 50.38.1.0, never paired: revision 1 only.
    assert exchanges(FIRST_SESSION, "TX") == [(1, 2, 1), (1, 2, 1), (1, 2, 1)]
    # Firmware 50.38.1.0 and the app: revision 3 is rejected, 1 is answered.
    assert exchanges(APP_SESSION, "command") == [(3, 0), (1, 2, 1)]
    # Firmware 50.44.1.0 and the app: revision 3 is answered.
    assert exchanges(EVENING, "command") == [(3, 2, 1)]


def test_realtime_heart_rate_payload() -> None:
    assert realtime_heart_rate_payload(True) == b"\x01"
    assert realtime_heart_rate_payload(False) == b"\x00"
    # As the app starts and stops the stream in the captures.
    frames = [frame["hex"] for frame in load_fixture(CAPTURES[0])["frames"]]
    assert build_command(G5, Command.TOGGLE_REALTIME_HR, 4, b"\x01").hex() == frames[26]
    assert build_command(G5, Command.TOGGLE_REALTIME_HR, 5, b"\x00").hex() == frames[48]


def test_buzz_payload_matches_the_app() -> None:
    assert APP_SESSION[APP_BUZZ]["ch"] == "command"
    captured = bytes.fromhex(APP_SESSION[APP_BUZZ]["hex"])
    assert captured.hex() == "aa0114000001e1e1230713012f98000000000000000001002b2e629e"
    assert (captured[8], captured[9], captured[10]) == (35, 7, Command.RUN_HAPTICS_GEN5)
    payload = buzz_payload(2)
    assert payload.hex() == "012f98000000000000000001"
    # Twelve bytes; the frame pads its content with one more.
    assert captured[11:-4] == payload + b"\x00"
    assert build_command(G5, Command.RUN_HAPTICS_GEN5, 7, payload) == captured


@pytest.mark.parametrize(
    ("pulses", "repeats"),
    [
        (1, 0), (2, 1), (3, 2), (4, 3), (5, 4), (6, 5), (7, 6), (8, 7),
        # Clamped to 1..8.
        (0, 0), (-1, 0), (-300, 0), (9, 7), (10, 7), (255, 7), (256, 7), (100000, 7),
    ],
)  # fmt: skip
def test_buzz_payload_pulses(pulses: int, repeats: int) -> None:
    payload = buzz_payload(pulses)
    assert payload == bytes.fromhex("012f9800000000000000") + bytes([0, repeats])


def test_set_clock_payload_has_the_layout_the_app_uses() -> None:
    assert APP_SESSION[APP_SET_CLOCK]["ch"] == "command"
    captured = bytes.fromhex(APP_SESSION[APP_SET_CLOCK]["hex"])
    assert (captured[8], captured[10]) == (35, Command.SET_CLOCK)
    app_payload = captured[11:-4]
    assert app_payload.hex() == "dd4a2c6b9503000000"
    payload = set_clock_payload(1798064861)
    assert payload.hex() == "dd4a2c6b0000000000"
    # Seconds, a fraction the app fills in and this integration leaves at
    # zero, and three bytes that are zero in both.
    assert len(payload) == len(app_payload) == 9
    assert payload[:4] == app_payload[:4]
    assert payload[6:] == app_payload[6:] == bytes(3)
    # Nine bytes fill the frame without padding, like the app's.
    assert len(build_command(G5, Command.SET_CLOCK, 2, payload)) == len(captured)


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        (0, "000000000000000000"),
        (1, "010000000000000000"),
        (0x01020304, "040302010000000000"),
        (0xFFFFFFFF, "ffffffff0000000000"),
        # Only 32 bits fit.
        (0x100000005, "050000000000000000"),
    ],
)
def test_set_clock_payload(seconds: int, expected: str) -> None:
    assert set_clock_payload(seconds).hex() == expected


def test_history_acknowledge_payload() -> None:
    assert history_acknowledge_payload(bytes.fromhex("4001000000000000")).hex() == (
        "014001000000000000"
    )
    assert history_acknowledge_payload(bytes(range(8))) == b"\x01" + bytes(range(8))


@pytest.mark.parametrize("length", [0, 1, 4, 7, 9, 16])
def test_history_acknowledge_payload_needs_eight_bytes(length: int) -> None:
    with pytest.raises(ValueError, match="8 bytes"):
        history_acknowledge_payload(bytes(length))


# --- Reassembly --------------------------------------------------------------


@pytest.mark.parametrize("size", range(1, 31))
def test_reassembler_rebuilds_captured_frames_from_pieces(size: int) -> None:
    reassembler = FrameReassembler(G5)
    packets = _feed(reassembler, _pieces(b"".join(FIXTURE_FRAMES), size))
    assert [packet.content for packet in packets] == [
        frame[8:-4] for frame in FIXTURE_FRAMES
    ]
    assert {packet.generation for packet in packets} == {G5}
    assert reassembler.dropped_bytes == 0
    assert reassembler.rejected_frames == 0


def test_reassembler_takes_whole_notifications() -> None:
    reassembler = FrameReassembler(G5)
    for frame in FIXTURE_FRAMES:
        assert reassembler.feed(frame) == [Packet(G5, frame[8:-4])]
    # Several frames in one notification.
    assert reassembler.feed(b"".join(FIXTURE_FRAMES[:7])) == [
        Packet(G5, frame[8:-4]) for frame in FIXTURE_FRAMES[:7]
    ]
    assert reassembler.feed(b"") == []
    assert reassembler.dropped_bytes == 0
    assert reassembler.rejected_frames == 0


def test_reassembler_delivers_a_frame_with_its_last_byte() -> None:
    reassembler = FrameReassembler(G5)
    for index in range(len(RECORD) - 1):
        assert reassembler.feed(RECORD[index : index + 1]) == []
    assert reassembler.feed(RECORD[-1:]) == [Packet(G5, RECORD[8:-4])]


@pytest.mark.parametrize("size", range(1, 31))
def test_reassembler_generation_4(size: int) -> None:
    frames = [bytes.fromhex(frame) for frame in GEN4_COMMANDS.values()]
    frames.append(GEN4_HISTORY)
    # A live heart rate sample with two intervals.
    frames.append(bytes.fromhex("aa12007d2802684b2c6b00003d025203e80325c472b1"))
    # Content that holds the value of the start byte is not a start.
    frames.append(wrap_content(G4, bytes([48, 9, 14, 0xAA, 0xAA, 0xAA, 0xAA, 0xAA])))
    reassembler = FrameReassembler(G4)
    packets = _feed(reassembler, _pieces(b"".join(frames) * 3, size))
    assert [packet.content for packet in packets] == [
        frame[4:-4] for frame in frames
    ] * 3
    assert {packet.generation for packet in packets} == {G4}
    assert reassembler.dropped_bytes == 0
    assert reassembler.rejected_frames == 0


@pytest.mark.parametrize(
    "garbage",
    [
        pytest.param("00", id="one_byte"),
        pytest.param("0102030405060708090a", id="no_start_byte"),
        pytest.param("aa", id="start_byte"),
        pytest.param("aaaa00ff", id="start_bytes"),
        pytest.param("aa01", id="start_and_format"),
        pytest.param("aa010800", id="half_a_header"),
        pytest.param("ff" * 300, id="long"),
    ],
)
@pytest.mark.parametrize("size", [1, 3, 20, 4096])
def test_reassembler_skips_and_counts_garbage(garbage: str, size: int) -> None:
    noise = bytes.fromhex(garbage)
    frames = FIXTURE_FRAMES[:12]
    stream = b"".join(noise + frame for frame in frames)
    reassembler = FrameReassembler(G5)
    packets = _feed(reassembler, _pieces(stream, size))
    assert [packet.content for packet in packets] == [frame[8:-4] for frame in frames]
    assert reassembler.dropped_bytes == len(noise) * len(frames)
    assert reassembler.rejected_frames == 0


def test_reassembler_counts_garbage_that_holds_no_start_byte() -> None:
    reassembler = FrameReassembler(G5)
    assert reassembler.feed(bytes(range(100))) == []
    assert reassembler.dropped_bytes == 100
    assert reassembler.feed(HELLO) == [Packet(G5, HELLO[8:-4])]
    assert reassembler.dropped_bytes == 100


def test_reassembler_keeps_a_start_byte_until_the_header_is_complete() -> None:
    reassembler = FrameReassembler(G5)
    assert reassembler.feed(b"\x00\x00" + HELLO[:7]) == []
    assert reassembler.dropped_bytes == 2
    assert reassembler.feed(HELLO[7:]) == [Packet(G5, HELLO[8:-4])]
    assert reassembler.dropped_bytes == 2


def test_stray_start_with_a_bad_header_checksum_does_not_stall() -> None:
    """A length of 4096 that no header checksum backs is not waited for."""
    stray = bytes.fromhex("aa01001000000000")
    reassembler = FrameReassembler(G5)
    assert reassembler.feed(stray + HELLO) == [Packet(G5, HELLO[8:-4])]
    assert reassembler.dropped_bytes == len(stray)
    assert reassembler.rejected_frames == 0
    # The same, with the stray start and the frame in separate notifications.
    reassembler = FrameReassembler(G5)
    assert reassembler.feed(stray) == []
    assert reassembler.feed(HELLO) == [Packet(G5, HELLO[8:-4])]
    assert reassembler.dropped_bytes == len(stray)


@pytest.mark.parametrize(
    "header",
    [
        # The header checksums are right; the lengths are not usable.
        pytest.param("aa01fc1f010025d7", id="longer_than_the_maximum"),
        pytest.param("aa0104000100257100000000", id="shorter_than_the_minimum"),
        pytest.param("aa0109000001e78d", id="unaligned"),
        pytest.param("aa0208000001a271", id="format_byte"),
    ],
)
def test_reassembler_skips_a_header_it_cannot_use(header: str) -> None:
    noise = bytes.fromhex(header)
    reassembler = FrameReassembler(G5)
    assert reassembler.feed(noise + HELLO) == [Packet(G5, HELLO[8:-4])]
    assert reassembler.dropped_bytes == len(noise)
    assert reassembler.rejected_frames == 0


def test_reassembler_maximum_frame_length() -> None:
    content = bytes([47, 18]) + bytes(range(256)) * 31 + bytes(range(242))
    largest = wrap_content(G5, content)
    assert len(largest) == MAX_FRAME == 8192
    assert largest[:8].hex() == "aa01f81f010024e7"
    assert largest[-4:].hex() == "413a3a8f"
    reassembler = FrameReassembler(G5)
    assert _feed(reassembler, _pieces(largest + HELLO, 20)) == [
        Packet(G5, content),
        Packet(G5, HELLO[8:-4]),
    ]
    assert reassembler.dropped_bytes == 0

    # Four bytes more, and the frame is not waited for.
    too_long = wrap_content(G5, content + bytes([1, 2, 3, 4]))
    assert len(too_long) == 8196
    assert parse_frame(G5, too_long) is not None
    reassembler = FrameReassembler(G5)
    assert reassembler.feed(too_long[:8] + HELLO) == [Packet(G5, HELLO[8:-4])]


def test_reassembler_with_a_smaller_maximum() -> None:
    assert len(RECORD) == 124
    reassembler = FrameReassembler(G5, max_frame=64)
    assert _feed(reassembler, _pieces(RECORD + HELLO, 20)) == [Packet(G5, HELLO[8:-4])]
    assert reassembler.dropped_bytes == len(RECORD)
    reassembler = FrameReassembler(G5, max_frame=124)
    assert reassembler.feed(RECORD) == [Packet(G5, RECORD[8:-4])]


def test_reassembler_rejects_a_frame_with_a_bad_body_checksum() -> None:
    damaged = _changed(RECORD, 40, 0x55)
    reassembler = FrameReassembler(G5)
    packets = reassembler.feed(FIXTURE_FRAMES[0] + damaged + FIXTURE_FRAMES[2])
    assert packets == [
        Packet(G5, FIXTURE_FRAMES[0][8:-4]),
        Packet(G5, FIXTURE_FRAMES[2][8:-4]),
    ]
    assert reassembler.rejected_frames == 1


def test_reassembler_recovers_the_frames_after_a_lost_piece() -> None:
    """A frame that lost its end costs that frame, not the ones behind it."""
    followers = FIXTURE_FRAMES[3:9]
    assert sum(len(frame) for frame in followers) >= 64
    reassembler = FrameReassembler(G5)
    packets = _feed(reassembler, [RECORD[:60], *followers])
    assert packets == [Packet(G5, frame[8:-4]) for frame in followers]
    assert reassembler.rejected_frames == 1


def test_reassembler_reset_forgets_a_partial_frame() -> None:
    reassembler = FrameReassembler(G5)
    assert reassembler.feed(b"\x00\x00\x00" + RECORD[:60]) == []
    assert reassembler.dropped_bytes == 3
    reassembler.reset()
    assert reassembler.feed(HELLO) == [Packet(G5, HELLO[8:-4])]
    # Nothing was left to reject, and the counters are kept.
    assert reassembler.rejected_frames == 0
    assert reassembler.dropped_bytes == 3


def test_reassembler_without_reset_waits_for_the_partial_frame() -> None:
    reassembler = FrameReassembler(G5)
    assert reassembler.feed(RECORD[:60]) == []
    # Still short of the 124 bytes the first header announced.
    assert reassembler.feed(HELLO) == []


@pytest.mark.parametrize(
    "noise",
    [
        pytest.param("00ff00", id="no_start_byte"),
        pytest.param("aa", id="start_byte"),
        pytest.param("aa0800", id="start_and_length"),
        # The checksum of the length is right; the length is not usable.
        pytest.param("aa0020e0", id="longer_than_the_maximum"),
        pytest.param("aa06007e230108557788", id="shorter_than_the_minimum"),
        # A length of 4096 with the wrong checksum.
        pytest.param("aa001000", id="bad_header_checksum"),
    ],
)
@pytest.mark.parametrize("size", [1, 5, 4096])
def test_reassembler_generation_4_skips_and_counts_garbage(
    noise: str, size: int
) -> None:
    garbage = bytes.fromhex(noise)
    frames = [bytes.fromhex(frame) for frame in GEN4_COMMANDS.values()]
    stream = b"".join(garbage + frame for frame in frames)
    reassembler = FrameReassembler(G4)
    packets = _feed(reassembler, _pieces(stream, size))
    assert [packet.content for packet in packets] == [frame[4:-4] for frame in frames]
    assert reassembler.dropped_bytes == len(garbage) * len(frames)
    assert reassembler.rejected_frames == 0


def test_reassembler_generation_4_rejects_a_bad_body_checksum() -> None:
    damaged = _changed(GEN4_HISTORY, 6, 0x17)
    reassembler = FrameReassembler(G4)
    assert reassembler.feed(damaged + GEN4_HISTORY) == [Packet(G4, GEN4_HISTORY[4:-4])]
    assert reassembler.rejected_frames == 1


def test_reassembler_generation_4_waits_for_the_header() -> None:
    reassembler = FrameReassembler(G4)
    assert reassembler.feed(GEN4_HISTORY[:3]) == []
    assert reassembler.dropped_bytes == 0
    assert reassembler.feed(GEN4_HISTORY[3:]) == [Packet(G4, GEN4_HISTORY[4:-4])]


@pytest.mark.parametrize("generation", GENERATIONS, ids=["gen5", "gen4"])
def test_reassembler_keeps_counters_and_nothing_of_what_it_refused(
    generation: Generation,
) -> None:
    """What is refused as a frame is counted. None of its bytes is kept.

    Any part of it can be part of an address or a serial number, and the
    counters go into the diagnostics download.
    """
    reassembler = FrameReassembler(generation)
    assert {name for name in vars(reassembler) if not name.startswith("_")} == {
        "dropped_bytes",
        "rejected_frames",
    }
    good = HELLO if generation is G5 else GEN4_HISTORY
    damaged = _changed(good, len(good) - 5, 0x55)
    # Bytes that start like a frame and are none, a frame with a wrong
    # checksum, and bytes without a start, each followed by a good frame.
    stray = bytes.fromhex("aa02080000010000") + b"5C" + b"00000001"
    for refused in (stray, damaged, b"WHOOP \xbb\xcc\x50\x00\x01"):
        assert reassembler.feed(refused + good) == [
            Packet(generation, good[8:-4] if generation is G5 else good[4:-4])
        ]
        kept = [
            value
            for value in vars(reassembler).values()
            if isinstance(value, (bytes, bytearray, str, list, tuple))
        ]
        assert kept == [bytearray()]
    assert reassembler.rejected_frames >= 1
    assert reassembler.dropped_bytes >= len(stray)
    assert all(
        isinstance(value, int)
        for name, value in vars(reassembler).items()
        if not name.startswith("_")
    )


def test_reassemblers_do_not_share_a_buffer() -> None:
    first = FrameReassembler(G5)
    second = FrameReassembler(G5)
    assert first.feed(HELLO[:9]) == []
    assert second.feed(HELLO[9:]) == []
    assert first.feed(HELLO[9:]) == [Packet(G5, HELLO[8:-4])]
    assert second.dropped_bytes == len(HELLO) - 9
