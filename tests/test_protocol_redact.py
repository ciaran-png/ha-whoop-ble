"""Tests for hiding what identifies a device in the bytes a strap sent.

The tests try to get a Bluetooth address, a serial number or the name of a
PowerPack through ``redact`` or past ``carries_identity``. Where one gets
through, the test says what should come out and is marked as an expected
failure with the reason.

The identifiers planted here are made up. They are put together at run time,
so that this file itself holds nothing that has the form of one. The
recordings hold placeholders only.
"""

from collections import Counter
from importlib import import_module
from itertools import permutations
import json

import pytest

from custom_components.whoop_ble import protocol
from custom_components.whoop_ble.protocol import (
    Command,
    Generation,
    PacketType,
    address_forms,
    carries_identity,
    packet_kind,
    parse_frame,
    redact,
)
from custom_components.whoop_ble.protocol.redact import (
    HIDDEN,
    IDENTITY_EVENTS,
    MIN_SECRET_LENGTH,
)

from . import POWERPACK_ADDRESS, POWERPACK_NAME, STRAP_ADDRESS
from .sim import FIXTURES, load_fixture

# The placeholders of the recordings.
STRAP_SERIAL = "5C00000001"
POWERPACK_SERIAL = "B5CP0000001"
# A second identifier a strap reports when a session opens.
STRAP_SECOND_IDENTIFIER = "0000000000000001"
PLACEHOLDER_SECRETS = [
    *address_forms(STRAP_ADDRESS),
    *address_forms(POWERPACK_ADDRESS),
    STRAP_SERIAL.encode(),
    POWERPACK_NAME.encode(),
    POWERPACK_SERIAL.encode(),
]

# Made-up identifiers of the forms a strap sends.
SERIAL_7 = "5C" + "1234567"
SERIAL_8 = "5C" + "12345678"
SERIAL_9 = "5C" + "123456789"
SERIAL_TWO_LETTERS = "5AB" + "1234567"
SERIAL_GEN4 = "4A" + "1234567"
PACK_SERIAL = "B5CP" + "1234567"
PACK_NAME = "WB" + PACK_SERIAL
ADDRESS = "D4:3A:2C" + ":11:22:33"
ADDRESS_BYTES = bytes.fromhex(ADDRESS.replace(":", ""))

# The recordings that hold frames, and how many of their frames are of a
# kind that is counted and not kept, by kind.
COUNTED = {
    "whoop5_app_session.json": {
        "48/109": 11,
        "48/112": 1,
        "48/61": 1,
        "48/62": 1,
        "50": 1191,
        "54": 151,
    },
    "whoop5_app_session_excerpt.json": {
        "48/109": 1,
        "48/112": 1,
        "48/61": 1,
        "48/62": 1,
    },
    "whoop5_beat_intervals.json": {},
    "whoop5_evening_actions.json": {
        "48/109": 2,
        "48/112": 1,
        "48/61": 1,
        "48/62": 1,
        "54": 11,
    },
    "whoop5_first_session.json": {"36/151": 1, "54": 1},
    "whoop5_night_records.json": {},
}
# The recordings of a session: a strap says who it is when one opens.
SESSIONS = sorted(
    set(COUNTED) - {"whoop5_beat_intervals.json", "whoop5_night_records.json"}
)


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations() -> None:
    """Replace the conftest fixture: these tests need no Home Assistant."""


@pytest.fixture(autouse=True)
def auto_enable_bluetooth() -> None:
    """Replace the conftest fixture: these tests need no Bluetooth stack."""


def _contents(name: str) -> list[bytes]:
    """Return the content of every frame of a recording."""
    contents = []
    for frame in load_fixture(name)["frames"]:
        packet = parse_frame(Generation.GEN5, bytes.fromhex(frame["hex"]))
        assert packet is not None
        contents.append(packet.content)
    return contents


def _shows(output: str, needle: bytes) -> bool:
    """Return whether redacted hex still shows some bytes, at a byte boundary."""
    wanted = needle.hex()
    return any(output.startswith(wanted, at) for at in range(0, len(output), 2))


def _every_order(address: str) -> set[bytes]:
    """Return the six bytes of an address in each of their 720 orders."""
    raw = bytes.fromhex(address.replace(":", ""))
    return {bytes(raw[index] for index in order) for order in permutations(range(6))}


def _addresses_shown(output: str, addresses: set[bytes]) -> set[bytes]:
    """Return the addresses that six bytes in a row of redacted hex still show."""
    return {
        bytes.fromhex(output[at : at + 12])
        for at in range(0, len(output) - 11, 2)
        if "*" not in output[at : at + 12]
    } & addresses


# The placeholder addresses of the recordings, in every order of their bytes.
PLACEHOLDER_ADDRESSES = _every_order(STRAP_ADDRESS) | _every_order(POWERPACK_ADDRESS)


def _stars(count: int) -> str:
    return "**" * count


# --- What the module offers --------------------------------------------------


def test_constants() -> None:
    assert HIDDEN == "**"
    assert MIN_SECRET_LENGTH == 4
    assert frozenset({61, 62, 109, 112}) == IDENTITY_EVENTS
    assert isinstance(IDENTITY_EVENTS, frozenset)


def test_functions_are_exported_by_the_package() -> None:
    module = import_module("custom_components.whoop_ble.protocol.redact")
    for name in ("address_forms", "carries_identity", "packet_kind", "redact"):
        assert name in protocol.__all__
        assert getattr(protocol, name) is getattr(module, name)
    # The package gives the function under the name of its module.
    assert protocol.redact is redact


# --- Plain bytes --------------------------------------------------------------


def test_bytes_without_an_identifier_come_out_as_hex() -> None:
    assert redact(b"") == ""
    assert redact(b"", [b"abcd"]) == ""
    assert redact(b"\x00") == "00"
    assert redact(bytes([0, 1, 0xAB, 0xFF])) == "0001abff"
    assert redact(bytes(range(0x80, 0x100))) == bytes(range(0x80, 0x100)).hex()
    assert redact(bytes(range(0x30))) == bytes(range(0x30)).hex()
    assert redact(b"WHOOP") == "57484f4f50"
    # In a raw packet text of eight characters is hidden whatever it says.
    # The model, the firmware and the hardware revision are in the download
    # as values of their own.
    assert redact(b"Wireless PowerPack") == _stars(8) + "20" + _stars(9)
    assert redact(b"50.44.1.0 WG50_r45") == _stars(9) + "20" + _stars(8)


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"\x00",
        bytes(5),
        SERIAL_8.encode(),
        b"\x01" + PACK_NAME.encode(),
        ADDRESS_BYTES + PACK_NAME.encode() + bytes(9),
        bytes(range(256)) * 3,
    ],
)
def test_output_has_two_characters_for_every_byte(data: bytes) -> None:
    for secrets in ((), [data[:4]], [data], list(address_forms(ADDRESS))):
        output = redact(data, secrets)
        assert len(output) == 2 * len(data)
        for at in range(0, len(output), 2):
            assert output[at : at + 2] in (HIDDEN, f"{data[at // 2]:02x}")


# --- Secrets -----------------------------------------------------------------


def test_secret_is_hidden_wherever_it_stands() -> None:
    secret = bytes([1, 2, 3, 4])
    assert redact(secret, [secret]) == "********"
    assert redact(b"\xff" + secret, [secret]) == "ff********"
    assert redact(secret + b"\xff", [secret]) == "********ff"
    assert redact(b"\xff" + secret + b"\xee", [secret]) == "ff********ee"
    # Every time it occurs.
    assert redact(b"\xff" + secret + b"\xee" + secret, [secret]) == (
        "ff********ee********"
    )
    assert redact(secret * 3, [secret]) == _stars(12)


def test_occurrences_of_a_secret_that_overlap() -> None:
    assert redact(b"ababab", [b"abab"]) == _stars(6)
    assert redact(b"aaaaa", [b"aaaa"]) == _stars(5)
    assert redact(b"\x01ababab\x02", [b"abab"]) == "01" + _stars(6) + "02"
    # The second occurrence starts inside the first and ends the data.
    assert redact(b"\x00abcabca", [b"abca"]) == "00" + _stars(7)


def test_several_secrets() -> None:
    data = bytes(range(1, 11))
    assert redact(data, [bytes([1, 2, 3, 4]), bytes([3, 4, 5, 6])]) == (
        _stars(6) + "0708090a"
    )
    assert redact(data, [bytes([7, 8, 9, 10]), bytes([1, 2, 3, 4])]) == (
        "********0506********"
    )
    # One inside the other, and the same one twice.
    assert redact(data, [data[2:8], data[3:7], data[2:8]]) == (
        "0102" + _stars(6) + "090a"
    )
    assert redact(data, [data]) == _stars(10)


def test_secret_that_is_not_there() -> None:
    data = bytes(range(1, 11))
    assert redact(data, [bytes([4, 3, 2, 1])]) == data.hex()
    # Longer than the data, and all but its last byte.
    assert redact(data, [data + b"\x0b"]) == data.hex()
    assert redact(data[:-1], [data]) == data[:-1].hex()


def test_secret_shorter_than_four_bytes_is_not_looked_for() -> None:
    """It would match by chance: three bytes of an address stay as they are."""
    data = b"\x10abc\x11"
    assert redact(data, [b"abc"]) == "1061626311"
    assert redact(data, [b"", b"a", b"ab", b"abc"]) == "1061626311"
    assert redact(b"\x10abcd\x11", [b"abcd"]) == "10********11"
    assert redact(ADDRESS_BYTES, [ADDRESS_BYTES[:3], ADDRESS_BYTES[3:]]) == (
        ADDRESS_BYTES.hex()
    )
    assert redact(ADDRESS_BYTES, [ADDRESS_BYTES[:4]]) == (
        _stars(4) + ADDRESS_BYTES[4:].hex()
    )


def test_secrets_come_from_any_iterable() -> None:
    # Seven characters: shorter than the text that is hidden untold.
    data = b"\x00" + SERIAL_8.encode()[3:] + b"\x00"
    secret = SERIAL_8.encode()[3:]
    expected = "00" + _stars(7) + "00"
    assert redact(data, [secret]) == expected
    assert redact(data, (secret,)) == expected
    assert redact(data, {secret}) == expected
    assert redact(data, iter([secret])) == expected
    assert redact(data, (value for value in (b"", secret))) == expected
    assert redact(data, secrets=[secret]) == expected
    assert redact(data, []) == data.hex()
    assert redact(data) == data.hex()


def test_data_in_a_bytearray() -> None:
    data = bytearray(b"\x00" + SERIAL_8.encode() + b"\x00")
    assert redact(data) == "00" + _stars(10) + "00"
    assert redact(data, [bytearray(b"\x00" + SERIAL_8.encode()[:3])]) == (
        _stars(11) + "00"
    )


# --- What has the form of a serial number ------------------------------------


@pytest.mark.parametrize(
    "serial",
    [
        SERIAL_7,
        SERIAL_8,
        SERIAL_9,
        SERIAL_TWO_LETTERS,
        "5AB" + "123456789",
        SERIAL_GEN4,
        "4AB" + "12345678",
        PACK_SERIAL,
        STRAP_SERIAL,
        "4A0000001",
        POWERPACK_SERIAL,
    ],
)
def test_serial_number_is_hidden_without_being_told(serial: str) -> None:
    raw = serial.encode()
    stars = _stars(len(raw))
    assert redact(raw) == stars
    assert redact(b"\x00" + raw) == "00" + stars
    assert redact(raw + b"\x00") == stars + "00"
    assert redact(b"\x02" + raw + b"\x02\x00") == "02" + stars + "0200"
    assert redact(b"\xff" * 3 + raw + b"\xff" * 3) == "ffffff" + stars + "ffffff"
    # After a name and a space, as a strap advertises it.
    assert redact(b"WHOOP " + raw) == "57484f4f5020" + stars
    # Twice, with a byte between.
    assert redact(raw + b"\x00" + raw) == stars + "00" + stars


def test_serial_number_next_to_a_byte_that_reads_as_text() -> None:
    """Text next to a serial number is hidden with it: the run is one piece."""
    raw = SERIAL_8.encode()
    for before in (b"1", b"9", b"z", b"Z", b"5"):
        assert redact(before + raw + b"\x00") == _stars(11) + "00"
    for after in (b"A", b"a"):
        assert redact(b"\x00" + raw + after) == "00" + _stars(11)
    assert redact(b"A" + raw + b"Z") == _stars(12)
    pack = PACK_SERIAL.encode()
    assert redact(b"X" + pack + b"X") == _stars(13)
    assert redact(b"W" + pack) == _stars(12)
    assert redact(b"7" + pack + b"y") == _stars(13)
    name = PACK_NAME.encode()
    assert redact(b"A" + name + b"Z") == _stars(15)
    # Next to bytes that are no text, only the serial number is hidden.
    assert redact(b"\x01" + raw + b"\x02") == "01" + _stars(10) + "02"


def test_digits_after_a_serial_number_are_hidden_with_it() -> None:
    """However many follow: they are text of the same run."""
    raw = SERIAL_8.encode()
    assert redact(b"\x00" + raw + b"9\x00") == "00" + _stars(11) + "00"
    assert redact(b"\x00" + raw + b"90\x00") == "00" + _stars(12) + "00"
    assert redact(SERIAL_9.encode() + b"0") == _stars(12)
    assert redact(SERIAL_7.encode() + b"89") == _stars(11)
    assert redact(SERIAL_7.encode() + b"890") == _stars(12)
    assert redact(PACK_SERIAL.encode() + b"8") == _stars(12)
    assert redact(PACK_NAME.encode() + b"8") == _stars(14)


def test_serial_number_as_a_secret_and_by_its_form() -> None:
    raw = SERIAL_8.encode()
    data = b"\x00" + raw + b"\x00"
    assert redact(data, [raw]) == redact(data) == "00" + _stars(10) + "00"
    # A secret that covers more than the form finds.
    assert redact(b"WHOOP " + raw, [b"WHOOP " + raw]) == _stars(16)


def test_two_serial_numbers_of_nine_digits_back_to_back() -> None:
    raw = SERIAL_9.encode()
    assert redact(raw + raw) == _stars(22)
    assert redact(PACK_SERIAL.encode() + PACK_SERIAL.encode()) == _stars(22)
    assert redact(PACK_NAME.encode() + PACK_NAME.encode()) == _stars(26)
    assert redact(PACK_SERIAL.encode() + SERIAL_8.encode()) == _stars(21)


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (SERIAL_8, SERIAL_8),
        (SERIAL_7, SERIAL_7),
        (SERIAL_GEN4, SERIAL_GEN4),
        (STRAP_SERIAL, SERIAL_8),
        (SERIAL_8, SERIAL_GEN4),
    ],
    ids=[
        "eight_digits",
        "seven_digits",
        "generation_4",
        "after_a_placeholder",
        "mixed",
    ],
)
def test_two_serial_numbers_back_to_back_are_both_hidden(
    first: str, second: str
) -> None:
    data = first.encode() + second.encode()
    assert redact(data) == _stars(len(data))


def test_two_serial_numbers_back_to_back_are_hidden_when_they_are_secrets() -> None:
    raw = SERIAL_8.encode()
    assert redact(raw + raw, [raw]) == _stars(20)


@pytest.mark.parametrize("digits", ["12345678", "123456789"])
def test_serial_number_with_two_letters_after_a_capital_letter(digits: str) -> None:
    raw = ("5AB" + digits).encode()
    output = redact(b"Z" + raw + b"\x00")
    assert output[2:-2] == _stars(len(raw))


@pytest.mark.parametrize(
    "text",
    [
        # Too few digits.
        "5C" + "123456",
        "B5CP" + "123456",
        # Small letters.
        "5c" + "12345678",
        "wbb5cp" + "1234567",
        # Three letters, or none.
        "5ABC" + "1234567",
        "5" + "123456789",
        # Another first digit.
        "6C" + "12345678",
        "3C" + "12345678",
        # Digits alone.
        "0000000000000001",
        "1234567890123456",
    ],
)
def test_text_without_the_form_of_a_serial_number_is_hidden_too(text: str) -> None:
    """Text of eight or more characters is hidden, whatever it says."""
    raw = text.encode()
    assert len(raw) >= 8
    assert redact(b"\x00" + raw + b"\x00") == "00" + _stars(len(raw)) + "00"
    assert redact(b"\x00" + raw + b"\x00", [raw]) == "00" + _stars(len(raw)) + "00"


@pytest.mark.parametrize("text", ["5C" + "12345", "B5CP" + "123", "a.b:c-d", "1234567"])
def test_text_of_fewer_than_eight_characters_is_left(text: str) -> None:
    """Short text is a reading as often as not; a secret of that length is hidden."""
    raw = text.encode()
    assert len(raw) < 8
    assert redact(b"\x00" + raw + b"\x00") == "00" + raw.hex() + "00"
    assert redact(b"\x00" + raw + b"\x00", [raw]) == "00" + _stars(len(raw)) + "00"


def test_text_is_letters_digits_and_what_joins_them() -> None:
    """A run ends at a space or any other byte; an address written out is one run."""
    assert redact(b"abcd efgh") == b"abcd efgh".hex()
    assert redact(b"abcdefgh") == _stars(8)
    assert redact(b"ab_cd.ef-gh") == _stars(11)
    assert redact(b"\xffAA:BB:CC:DD:EE:FF\xff") == "ff" + _stars(17) + "ff"
    assert redact(b"1234567\x001234567") == b"1234567\x001234567".hex()


# --- The address next to the name of a PowerPack -----------------------------


def test_bytes_next_to_the_name_of_a_powerpack() -> None:
    """Six before the name, and six after the sixteen the name is padded to."""
    name = PACK_NAME.encode()
    before = bytes(range(0x10, 0x1A))
    after = bytes(range(0x20, 0x2D))
    assert redact(before + name + after) == (
        "10111213" + _stars(6) + _stars(13) + "202122" + _stars(6) + "292a2b2c"
    )
    # The same with the placeholder name, and with nothing told about it.
    assert redact(before + POWERPACK_NAME.encode() + after) == (
        "10111213" + _stars(6) + _stars(13) + "202122" + _stars(6) + "292a2b2c"
    )


def test_address_on_either_side_of_the_name_of_a_powerpack() -> None:
    name = PACK_NAME.encode()
    # Before the name, as in the answer about a PowerPack and in event 109.
    data = b"\x01\x01" + ADDRESS_BYTES + name + bytes(3) + b"\x21\x00"
    assert redact(data) == "0101" + _stars(6) + _stars(13) + "000000" + _stars(2)
    # After the sixteen bytes of the name, as in a PowerPack event frame.
    data = b"\x01\x0c" + name + bytes(3) + ADDRESS_BYTES + b"\x10\x03"
    assert redact(data) == _stars(2) + _stars(13) + "000000" + _stars(6) + "1003"
    # On both sides at once.
    data = ADDRESS_BYTES + name + bytes(3) + ADDRESS_BYTES
    assert redact(data) == _stars(19) + "000000" + _stars(6)
    # Nothing is said about the address: it is hidden by where it stands.
    assert redact(data, address_forms(ADDRESS)) == redact(data)


@pytest.mark.parametrize("before", range(9))
def test_name_of_a_powerpack_near_the_start(before: int) -> None:
    """Fewer than six bytes before the name: those there are, are hidden."""
    data = bytes(range(1, before + 1)) + PACK_NAME.encode() + bytes(3)
    shown = bytes(range(1, before + 1))[: max(0, before - 6)].hex()
    assert redact(data) == shown + _stars(min(before, 6)) + _stars(13) + "000000"
    assert len(shown) == 2 * (0, 0, 0, 0, 0, 0, 0, 1, 2)[before]


@pytest.mark.parametrize("after", range(13))
def test_name_of_a_powerpack_near_the_end(after: int) -> None:
    """The six bytes after its field: as many as the data still holds."""
    # Not text: text after the name would be hidden with it.
    tail = bytes(range(0x01, 0x01 + after))
    data = b"\x00" * 6 + PACK_NAME.encode() + tail
    padding, address, rest = tail[:3], tail[3:9], tail[9:]
    assert redact(data) == (
        _stars(6) + _stars(13) + padding.hex() + _stars(len(address)) + rest.hex()
    )
    assert (len(padding), len(address), len(rest)) == (
        (0, 0, 0),
        (1, 0, 0),
        (2, 0, 0),
        (3, 0, 0),
        (3, 1, 0),
        (3, 2, 0),
        (3, 3, 0),
        (3, 4, 0),
        (3, 5, 0),
        (3, 6, 0),
        (3, 6, 1),
        (3, 6, 2),
        (3, 6, 3),
    )[after]


def test_name_of_a_powerpack_alone() -> None:
    assert redact(PACK_NAME.encode()) == _stars(13)
    assert redact(POWERPACK_NAME.encode()) == _stars(13)


def test_two_names_of_a_powerpack() -> None:
    name = PACK_NAME.encode()
    # The six bytes before the second name are the last of the sixteen of the
    # first and three of the six after them.
    data = bytes(8) + name + bytes(6) + name + bytes(24)
    assert redact(data) == (
        "0000" + _stars(6) + _stars(13) + _stars(6) + _stars(13) + "000000"
        + _stars(6) + "00" * 15
    )  # fmt: skip
    # Far enough apart for each to have its own.
    data = bytes(8) + name + bytes(30) + name + bytes(24)
    assert redact(data) == (
        "0000" + _stars(6) + _stars(13) + "000000" + _stars(6) + "00" * 15
        + _stars(6) + _stars(13) + "000000" + _stars(6) + "00" * 15
    )  # fmt: skip


def test_serial_number_of_a_powerpack_without_its_prefix_has_no_neighbours() -> None:
    """Only the name, which starts with WB, tells where an address stands."""
    data = ADDRESS_BYTES + PACK_SERIAL.encode() + bytes(5) + ADDRESS_BYTES
    # The last byte of this address reads as a digit and is hidden with the
    # text after it; the rest of the address is not known to be one.
    assert ADDRESS_BYTES[-1:] == b"3"
    assert redact(data) == (
        ADDRESS_BYTES[:5].hex() + _stars(12) + "0000000000" + ADDRESS_BYTES.hex()
    )
    assert redact(data, address_forms(ADDRESS)) == (
        _stars(6) + _stars(11) + "0000000000" + _stars(6)
    )


@pytest.mark.parametrize(
    ("kind", "number", "fixture", "expected"),
    [
        pytest.param(
            36,
            151,
            "whoop5_first_session.json",
            "24079704010101" + _stars(6) + _stars(13) + "000000" + _stars(6) + "00",
            id="answer_about_the_powerpack",
        ),
        pytest.param(
            48,
            109,
            "whoop5_evening_actions.json",
            "30c96d00db652c6bb81e1c0001"
            + _stars(6)
            + _stars(13)
            + "000000"
            + _stars(5),
            id="event_109",
        ),
        pytest.param(
            54,
            20,
            "whoop5_evening_actions.json",
            "36ca1400db652c6b"
            + _stars(6)
            + _stars(13)
            + "000000"
            + _stars(6)
            + "10031e0700012e00",
            id="powerpack_event",
        ),
    ],
)
def test_recorded_packets_that_name_a_powerpack(
    kind: int, number: int, fixture: str, expected: str
) -> None:
    """Were one of them kept, name and address would be hidden by their place."""
    content = next(
        content
        for content in _contents(fixture)
        if content[0] == kind and content[2] == number
    )
    assert POWERPACK_NAME.encode() in content
    assert bytes.fromhex(POWERPACK_ADDRESS.replace(":", "")) in content
    assert redact(content) == expected
    assert redact(content, PLACEHOLDER_SECRETS) == expected
    # They are not kept in the first place.
    assert carries_identity(content)


# --- The forms of an address -------------------------------------------------


def test_address_forms() -> None:
    assert address_forms(STRAP_ADDRESS) == (
        # In order, reversed, and the way a strap stores its own.
        bytes.fromhex("aabbcc500001"),
        bytes.fromhex("010050ccbbaa"),
        bytes.fromhex("aabb010050cc"),
        # As text: without separators, with colons and with hyphens.
        b"AABBCC500001",
        b"AA:BB:CC:50:00:01",
        b"AA-BB-CC-50-00-01",
        b"aabbcc500001",
        b"aa:bb:cc:50:00:01",
        b"aa-bb-cc-50-00-01",
    )
    forms = address_forms(ADDRESS)
    assert [len(form) for form in forms] == [6, 6, 6, 12, 17, 17, 12, 17, 17]
    assert forms[0] == ADDRESS_BYTES
    assert forms[1] == ADDRESS_BYTES[::-1]
    assert forms[2] == bytes(ADDRESS_BYTES[index] for index in (0, 1, 5, 4, 3, 2))
    assert forms[4] == ADDRESS.encode()
    assert forms[7] == ADDRESS.lower().encode()
    assert forms[5] == ADDRESS.replace(":", "-").encode()
    assert all(len(form) >= MIN_SECRET_LENGTH for form in forms)


@pytest.mark.parametrize(
    "written",
    [
        "AA:BB:CC:50:00:01",
        "aa:bb:cc:50:00:01",
        "Aa:bB:Cc:50:00:01",
        "AA-BB-CC-50-00-01",
        "aa-bb-cc-50-00-01",
        "AABBCC500001",
        "aabbcc500001",
        "AABB.CC50.0001",
        " AA BB CC 50 00 01 ",
        "AA:BB:CC:50:00:01\n",
    ],
)
def test_address_forms_of_an_address_in_any_notation(written: str) -> None:
    assert address_forms(written) == address_forms(STRAP_ADDRESS)


@pytest.mark.parametrize(
    "written",
    [
        "",
        "   ",
        ":",
        "AA",
        "AA:BB:CC:50:00",
        "AA:BB:CC:50:00:0",
        "AA:BB:CC:50:00:01:02",
        "AA:BB:CC:50:00:01:0",
        "ZZ:ZZ:ZZ:ZZ:ZZ:ZZ",
        "GG:BB:CC:50:00:01",
        "no address",
        # What macOS gives in place of an address: 32 hex digits in groups.
        "00000000-0000-0000-" + "0000-000000000001",
        # A stray digit before it.
        "0xAABBCC500001",
    ],
)
def test_address_forms_of_what_is_no_address(written: str) -> None:
    assert address_forms(written) == ()
    # Nothing is hidden for it, and nothing fails.
    assert redact(b"\x00\x01\x02\x03\x04", address_forms(written)) == "0001020304"


def test_address_forms_drop_what_is_no_hex_digit() -> None:
    """Letters that are no hex digits fall out; those that are, count."""
    assert address_forms("xx AA:BB:CC:50:00:01 yy") == address_forms(STRAP_ADDRESS)
    assert address_forms("strap AA:BB:CC:50:00:01") == ()


@pytest.mark.parametrize("index", range(9))
def test_each_form_of_an_address_is_hidden(index: int) -> None:
    forms = address_forms(ADDRESS)
    form = forms[index]
    data = b"\x00\x01" + form + b"\x02\x03"
    hidden = "0001" + _stars(len(form)) + "0203"
    assert redact(data, forms) == hidden
    assert redact(form, forms) == _stars(len(form))
    if index < 3:
        # Without being told, nothing tells an address from other bytes, and
        # the forms of another address do not hide it.
        assert redact(data) == data.hex()
        assert redact(data, address_forms(STRAP_ADDRESS)) == data.hex()
    else:
        # Written out it is text, and hidden as any text is.
        assert redact(data) == hidden


def test_address_in_the_three_byte_orders_at_once() -> None:
    forms = address_forms(ADDRESS)
    data = forms[0] + forms[1] + forms[2]
    assert redact(data, forms) == _stars(18)
    # Back to back and overlapping: the reversed one starts with the last byte
    # of the one in order.
    assert redact(forms[0] + forms[1][1:], forms) == _stars(11)


def test_address_in_a_boot_event() -> None:
    """A strap stores its own address with the last four bytes reversed."""
    content = next(
        content
        for content in _contents("whoop5_evening_actions.json")
        if content[:3:2] == bytes([48, 62])
    )
    assert content.hex() == (
        "30053e0056622c6b33731c0002354330303030303030310200aabb010050cc"
        "010400000031030000"
    )
    # The serial number is hidden by its form, the address only when told.
    assert redact(content) == (
        "30053e0056622c6b33731c0002" + _stars(10) + "0200aabb010050cc010400000031030000"
    )
    assert redact(content, address_forms(STRAP_ADDRESS)) == (
        "30053e0056622c6b33731c0002" + _stars(10) + "0200" + _stars(6)
        + "010400000031030000"
    )  # fmt: skip
    # Home Assistant may not know the address: on macOS it is given another
    # identifier. That is why such an event is counted and not kept.
    assert carries_identity(content)


@pytest.mark.parametrize(
    "order",
    [
        (1, 0, 3, 2, 5, 4),
        (5, 4, 1, 0, 3, 2),
        (2, 3, 4, 5, 0, 1),
        (0, 1, 2, 5, 4, 3),
    ],
)
def test_address_in_an_order_that_was_never_seen_is_not_hidden(
    order: tuple[int, ...],
) -> None:
    """Three orders have been seen in packets. No other one is looked for."""
    forms = address_forms(ADDRESS)
    written = bytes(ADDRESS_BYTES[index] for index in order)
    assert written not in forms
    data = b"\x00" + written + b"\x00"
    assert redact(data, forms) == data.hex()


def test_part_of_an_address_is_not_hidden() -> None:
    """Five of its six bytes are no form of it; nor is its text in mixed case."""
    forms = address_forms(ADDRESS)
    assert redact(ADDRESS_BYTES[:5], forms) == ADDRESS_BYTES[:5].hex()
    assert redact(ADDRESS_BYTES[1:], forms) == ADDRESS_BYTES[1:].hex()
    mixed = ("d4" + ADDRESS[2:]).encode()
    assert mixed.lower() == forms[7]
    assert mixed not in forms
    # Written out it is hidden all the same, as text.
    assert redact(mixed, forms) == _stars(17)


@pytest.mark.parametrize("upper", [True, False], ids=["capitals", "small_letters"])
def test_address_as_text_with_hyphens_is_hidden(upper: bool) -> None:
    text = ADDRESS.replace(":", "-")
    written = (text.upper() if upper else text.lower()).encode()
    data = b"\x00" + written + b"\x00"
    assert redact(data, address_forms(text)) == "00" + _stars(17) + "00"


# --- Which packets are counted and not kept ----------------------------------


def test_empty_content_carries_nothing() -> None:
    assert carries_identity(b"") is False
    assert carries_identity(bytearray()) is False


def test_which_packets_are_counted_and_not_kept() -> None:
    """Every packet type with every number at the place of the event number."""
    counted = {
        (packet_type, number)
        for packet_type in range(256)
        for number in range(256)
        if carries_identity(bytes([packet_type, 0, number]))
    }
    assert counted == {
        # Console text and PowerPack event frames, whatever they hold.
        *((50, number) for number in range(256)),
        *((54, number) for number in range(256)),
        # The events a strap stores when it starts, and what it reads from a
        # PowerPack.
        (48, 61),
        (48, 62),
        (48, 109),
        (48, 112),
        # The answer about its PowerPack.
        (36, 151),
    }
    assert len(counted) == 517
    assert (PacketType.CONSOLE_LOG, PacketType.PACK_EVENT) == (50, 54)
    assert (PacketType.EVENT, PacketType.COMMAND_RESPONSE) == (48, 36)
    assert Command.GET_POWERPACK_INFO == 151


@pytest.mark.parametrize("length", [1, 2])
def test_content_of_one_and_two_bytes(length: int) -> None:
    """Too short to say which event or command: only the packet type counts."""
    counted = {
        packet_type
        for packet_type in range(256)
        if carries_identity(bytes([packet_type, 61, 61])[:length])
    }
    assert counted == {50, 54}
    counted = {
        packet_type
        for packet_type in range(256)
        if carries_identity(bytes([packet_type, 151, 151])[:length])
    }
    assert counted == {50, 54}


def test_number_that_decides_is_the_third_byte() -> None:
    for number in (61, 62, 109):
        assert carries_identity(bytes([48, 0, number])) is True
        assert carries_identity(bytes([48, 0, number, 0, 1, 2, 3, 4])) is True
        # Not the sequence byte, and not the byte after the number.
        assert carries_identity(bytes([48, number, 0])) is False
        assert carries_identity(bytes([48, 0, 0, number])) is False
    assert carries_identity(bytes([36, 0, 151])) is True
    assert carries_identity(bytes([36, 0, 151, 4, 1, 1, 1])) is True
    # Whatever the result of the command.
    for result in (0, 1, 2, 3):
        assert carries_identity(bytes([36, 0, 151, 4, result])) is True
    assert carries_identity(bytes([36, 151, 0])) is False
    assert carries_identity(bytes([36, 0, 0, 151])) is False
    # An event with the number of the command, a response with that of an event.
    assert carries_identity(bytes([48, 0, 151])) is False
    assert carries_identity(bytes([36, 0, 61])) is False


@pytest.mark.parametrize("packet_type", [50, 54])
def test_console_text_and_powerpack_events_of_any_length(packet_type: int) -> None:
    for length in (1, 2, 3, 16, 44, 64):
        assert carries_identity(bytes([packet_type]) + b" " * (length - 1)) is True


@pytest.mark.parametrize(
    "content",
    [
        bytes([35, 1, 145, 3]),
        bytes([36, 0, 145, 1, 1]),
        bytes([36, 0, 26, 3, 1, 70]),
        bytes([40, 2, 0, 0, 0, 0, 0, 0, 61, 0]),
        bytes([47, 18]) + bytes(110),
        bytes([47, 26]) + bytes(74),
        bytes([48, 0, 3, 0]),
        bytes([48, 0, 14, 0]),
        bytes([48, 0, 113, 0]),
        bytes([49, 0, 2]) + bytes(18),
        bytes([0, 0, 0]),
        bytes([255, 255, 255]),
    ],
)
def test_packets_that_are_kept(content: bytes) -> None:
    assert carries_identity(content) is False


def test_identity_events() -> None:
    for number in range(256):
        assert carries_identity(bytes([48, 0, number])) is (number in IDENTITY_EVENTS)


# --- The name of a kind of packet --------------------------------------------


def test_kind_of_empty_content() -> None:
    assert packet_kind(b"") == "empty"
    assert packet_kind(bytearray()) == "empty"


@pytest.mark.parametrize(
    ("content", "kind"),
    [
        # A command, a live sample, console text, a PowerPack event: the type.
        (bytes([35, 1, 145, 3]), "35"),
        (bytes([40, 2, 0, 0]), "40"),
        (bytes([50, 9, 32, 32]), "50"),
        (bytes([54, 9, 20, 0]), "54"),
        # A response: the command it answers.
        (bytes([36, 0, 145, 1, 1]), "36/145"),
        (bytes([36, 7, 151, 4, 1]), "36/151"),
        (bytes([36, 0, 0]), "36/0"),
        # An event: its number.
        (bytes([48, 0, 14, 0]), "48/14"),
        (bytes([48, 5, 62, 0]), "48/62"),
        (bytes([48, 0, 255]), "48/255"),
        # A marker: its kind.
        (bytes([49, 0, 1]), "49/1"),
        (bytes([49, 98, 2, 0]), "49/2"),
        (bytes([49, 0, 3]), "49/3"),
        # A stored record: its version, which is the second byte.
        (bytes([47, 18, 0]), "47/18"),
        (bytes([47, 26, 0]), "47/26"),
        (bytes([47, 18]), "47/18"),
        (bytes([47, 0]), "47/0"),
        # A type nobody has seen.
        (bytes([0, 1, 2]), "0"),
        (bytes([37, 1, 2]), "37"),
        (bytes([255, 1, 2]), "255"),
    ],
)
def test_kind_of_a_packet(content: bytes, kind: str) -> None:
    assert packet_kind(content) == kind
    # What follows the bytes that decide does not change the kind.
    assert packet_kind(content + bytes([7, 8, 9])) == kind
    assert packet_kind(bytearray(content)) == kind


@pytest.mark.parametrize(
    ("content", "kind"),
    [
        (bytes([35]), "35"),
        (bytes([36]), "36"),
        (bytes([36, 9]), "36"),
        (bytes([47]), "47"),
        (bytes([48]), "48"),
        (bytes([48, 9]), "48"),
        (bytes([49]), "49"),
        (bytes([49, 9]), "49"),
        (bytes([50]), "50"),
        (bytes([54, 9]), "54"),
        (bytes([0]), "0"),
    ],
)
def test_kind_of_a_packet_that_is_cut_short(content: bytes, kind: str) -> None:
    assert packet_kind(content) == kind


def test_kind_of_every_packet_type() -> None:
    """A type, or a type and one number: nothing of the packet's own bytes."""
    for packet_type in range(256):
        content = bytes([packet_type, 201, 202, 203])
        kind = packet_kind(content)
        if packet_type == 47:
            assert kind == "47/201"
        elif packet_type in (36, 48, 49):
            assert kind == f"{packet_type}/202"
        else:
            assert kind == str(packet_type)


def test_kinds_of_the_recorded_packets() -> None:
    kinds = {
        packet_kind(content) for fixture in COUNTED for content in _contents(fixture)
    }
    assert sorted(kinds, key=lambda kind: [int(part) for part in kind.split("/")]) == [
        "35",
        *(
            f"36/{command}"
            for command in (
                3, 10, 14, 19, 20, 22, 23, 26, 34, 48, 67, 84, 141, 145, 147, 151,
            )
        ),
        "40",
        "47/18",
        "47/26",
        *(
            f"48/{event}"
            for event in (
                3, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 18, 21, 22, 23, 24, 27, 28,
                29, 31, 33, 34, 60, 61, 62, 63, 100, 109, 110, 112, 116, 117, 120,
                123,
            )
        ),
        "49/1",
        "49/2",
        "49/3",
        "50",
        "54",
    ]  # fmt: skip


# --- The recordings ----------------------------------------------------------


def test_recordings_with_frames_are_all_here() -> None:
    with_frames = []
    for path in sorted(FIXTURES.glob("*.json")):
        fixture = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(fixture, dict) and "frames" in fixture:
            with_frames.append(path.name)
    assert with_frames == sorted(COUNTED)


@pytest.mark.parametrize("fixture", sorted(COUNTED))
def test_packets_that_held_an_identifier_are_counted_and_not_kept(
    fixture: str,
) -> None:
    """Boot events, event 109, PowerPack events, console text, the answer to 151.

    These held an address, a serial number or free text before the recordings
    were sanitized.
    """
    contents = _contents(fixture)
    assert (
        Counter(
            packet_kind(content) for content in contents if carries_identity(content)
        )
        == COUNTED[fixture]
    )
    for content in contents:
        of_such_a_kind = (
            content[0] in (50, 54)
            or (content[0] == 48 and content[2] in (61, 62, 109, 112))
            or (content[0] == 36 and content[2] == 151)
        )
        assert carries_identity(content) is of_such_a_kind
        # Whatever shows an address, in any byte order, or names the
        # PowerPack, is of such a kind.
        if POWERPACK_NAME.encode() in content or _addresses_shown(
            content.hex(), PLACEHOLDER_ADDRESSES
        ):
            assert carries_identity(content), content.hex()


@pytest.mark.parametrize(
    ("fixture", "with_a_serial_number"),
    [
        ("whoop5_app_session.json", 1),
        ("whoop5_app_session_excerpt.json", 1),
        ("whoop5_beat_intervals.json", 0),
        ("whoop5_evening_actions.json", 1),
        ("whoop5_first_session.json", 3),
        ("whoop5_night_records.json", 0),
    ],
)
def test_kept_packets_show_no_address_and_no_serial_number(
    fixture: str, with_a_serial_number: int
) -> None:
    """Every packet that is kept, redacted as the download redacts it."""
    serials = [STRAP_SERIAL, POWERPACK_NAME, POWERPACK_SERIAL]
    changed = []
    for content in _contents(fixture):
        if carries_identity(content):
            continue
        output = redact(content, PLACEHOLDER_SECRETS)
        assert len(output) == 2 * len(content)
        assert not _addresses_shown(output, PLACEHOLDER_ADDRESSES)
        assert not [serial for serial in serials if _shows(output, serial.encode())]
        if output != content.hex():
            changed.append((content, output))
    # Only the answer that opens a session holds something to hide: text,
    # among it the serial number of the strap, ten bytes from the fourteenth
    # of its body, and its second identifier.
    assert len(changed) == with_a_serial_number
    text = b"0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz_.:-"
    for content, output in changed:
        assert packet_kind(content) == "36/145"
        assert content[19:29] == STRAP_SERIAL.encode()
        assert output[38:58] == _stars(10)
        assert not _shows(output, STRAP_SECOND_IDENTIFIER.encode())
        # Nothing but text is hidden, and all of it without being told.
        shown = [output[at : at + 2] for at in range(0, len(output), 2)]
        for byte, pair in zip(content, shown, strict=True):
            assert pair in (f"{byte:02x}", "**")
            if pair == "**":
                assert byte in text
        assert redact(content) == output


@pytest.mark.parametrize("fixture", SESSIONS)
def test_second_identifier_of_a_strap_is_hidden(fixture: str) -> None:
    openings = [
        content
        for content in _contents(fixture)
        if content[0] == 36
        and content[2] == Command.GET_HELLO
        and STRAP_SECOND_IDENTIFIER.encode() in content
    ]
    assert openings
    for content in openings:
        assert content[54:70] == STRAP_SECOND_IDENTIFIER.encode()
        output = redact(content, PLACEHOLDER_SECRETS)
        assert not _shows(output, STRAP_SECOND_IDENTIFIER.encode()), output


@pytest.mark.parametrize("fixture", sorted(COUNTED))
def test_counted_packets_would_show_nothing_either(fixture: str) -> None:
    """Redacted as well, the packets that are not kept show no placeholder."""
    serials = [STRAP_SERIAL, POWERPACK_NAME, POWERPACK_SERIAL]
    for content in _contents(fixture):
        if not carries_identity(content):
            continue
        output = redact(content, PLACEHOLDER_SECRETS)
        assert not _addresses_shown(output, PLACEHOLDER_ADDRESSES)
        assert not [serial for serial in serials if _shows(output, serial.encode())]


@pytest.mark.parametrize(
    ("fixture", "boot_events"),
    [
        ("whoop5_app_session.json", 2),
        ("whoop5_app_session_excerpt.json", 2),
        ("whoop5_evening_actions.json", 2),
        ("whoop5_first_session.json", 0),
    ],
)
def test_why_boot_events_are_not_kept(fixture: str, boot_events: int) -> None:
    """Without the address as a secret, a boot event would show it."""
    in_strap_order = address_forms(STRAP_ADDRESS)[2]
    showing = [
        content
        for content in _contents(fixture)
        if carries_identity(content) and _shows(redact(content), in_strap_order)
    ]
    assert len(showing) == boot_events
    assert {packet_kind(content) for content in showing} <= {"48/61", "48/62"}
    # A PowerPack's address is hidden by its place next to the name.
    pack = _every_order(POWERPACK_ADDRESS)
    for content in _contents(fixture):
        assert not _addresses_shown(redact(content), pack)


def test_heart_rate_measurements_are_left_as_they_are() -> None:
    """What the standard heart rate service sends holds nothing to hide."""
    samples = [
        sample["hex"]
        for section in load_fixture("whoop5_heart_rate_intervals.json")["sections"]
        for sample in section["samples"]
    ]
    samples += [
        sample["hex"]
        for sample in load_fixture("whoop5_coexistence_0x180d.json")["hr_samples"]
    ]
    samples += [
        sample["hex"]
        for sample in load_fixture("whoop5_beat_intervals.json")[
            "heart_rate_measurements"
        ]
    ]
    assert len(samples) == 186 + 10 + 15
    for sample in samples:
        assert redact(bytes.fromhex(sample), PLACEHOLDER_SECRETS) == sample


def test_values_of_the_standard_services_of_a_powerpack() -> None:
    """Its serial number is hidden, and so is any text of eight characters."""
    values = {
        characteristic["uuid"][4:8]: characteristic["val_hex"]
        for service in load_fixture("whoop5_powerpack_gatt.json")
        for characteristic in service["chars"]
        if characteristic["val_hex"] is not None
    }
    assert {uuid: redact(bytes.fromhex(value)) for uuid, value in values.items()} == {
        "2a19": "03",
        # "Wireless PowerPack": two words of eight and nine letters.
        "2a24": _stars(8) + "20" + _stars(9),
        "2a29": "57484f4f50",
        "2a25": _stars(11),
        # "3.30.7.0" is eight characters too.
        "2a26": _stars(8),
        "2a27": "3136",
    }


def test_advertisements_hold_a_name_that_is_hidden() -> None:
    advertisements = load_fixture("whoop5_esp32_advertisements.json")[
        "esp32_proxy_advertisements"
    ]
    assert [
        redact(bytes.fromhex(advertisement["raw_hex"]))
        for advertisement in advertisements
    ] == [
        # The service of a PowerPack and its name. The six bytes before the
        # name are hidden as well: in a strap packet they would be an address.
        "0201061107020012ac4202998cee111562" + _stars(6) + _stars(13),
        # A strap: its name is left, its serial number is not.
        "020106110957484f4f5020" + _stars(10) + "11078af575582d00ce933340e1cc01004bfd",
        "02010603030d18110957484f4f5020" + _stars(10),
    ]
