"""Tests for recognising WHOOP devices from what they advertise.

The three raw advertisements are what a Bluetooth proxy received from a WHOOP
5.0 strap, with and without its heart rate broadcast, and from a Wireless
PowerPack. Everything else is built from the layout of advertisement data.
"""

from bluetooth_data_tools import parse_advertisement_data
import pytest

from custom_components.whoop_ble.protocol import (
    Classification,
    DeviceKind,
    Generation,
    RawAdvertisement,
    classify,
    parse_raw_advertisement,
)

from . import POWERPACK_ADDRESS, POWERPACK_NAME, STRAP_ADDRESS, STRAP_NAME
from .sim import load_fixture

GEN5_SERVICE = "fd4b0001-cce1-4033-93ce-002d5875f58a"
GEN4_SERVICE = "61080001-8d6d-82b8-614a-1c8cb0f8dcc6"
POWERPACK_SERVICE = "11500001-6215-11ee-8c99-0242ac120002"
HEART_RATE_SERVICE = "0000180d-0000-1000-8000-00805f9b34fb"
BATTERY_SERVICE = "0000180f-0000-1000-8000-00805f9b34fb"
DEVICE_INFORMATION_SERVICE = "0000180a-0000-1000-8000-00805f9b34fb"

# The services as an advertisement carries them: least significant byte first.
GEN5_SERVICE_BYTES = bytes.fromhex("8af575582d00ce933340e1cc01004bfd")
GEN4_SERVICE_BYTES = bytes.fromhex("c6dcf8b08c1c4a61b8826d8d01000861")
POWERPACK_SERVICE_BYTES = bytes.fromhex("020012ac4202998cee11156201005011")

STRAP_SERIAL = "5C00000001"
POWERPACK_SERIAL = "B5CP0000001"
# The name and serial number of a generation 4 strap, as a placeholder.
GEN4_STRAP_NAME = "WHOOP 4A0000001"
GEN4_STRAP_SERIAL = "4A0000001"

ADVERTISEMENTS = load_fixture("whoop5_esp32_advertisements.json")[
    "esp32_proxy_advertisements"
]
RAW = [bytes.fromhex(advertisement["raw_hex"]) for advertisement in ADVERTISEMENTS]
# What each of the three holds, and what kind of device that makes it.
EXPECTED = [
    (
        RawAdvertisement("WBB5CP0000001", (POWERPACK_SERVICE,)),
        Classification(DeviceKind.POWERPACK, None, "B5CP0000001"),
    ),
    (
        RawAdvertisement("WHOOP 5C00000001", (GEN5_SERVICE,)),
        Classification(DeviceKind.STRAP, Generation.GEN5, "5C00000001"),
    ),
    (
        RawAdvertisement("WHOOP 5C00000001", (HEART_RATE_SERVICE,)),
        Classification(DeviceKind.STRAP, None, "5C00000001"),
    ),
]
# What the fixture calls each of the three.
REAL_IDS = [advertisement["role"] for advertisement in ADVERTISEMENTS]
REAL = [
    pytest.param(raw, parsed, kind, id=name)
    for raw, (parsed, kind), name in zip(RAW, EXPECTED, REAL_IDS, strict=True)
]

# A well-formed name and service list that must not be read where they follow
# the end of the data.
LEFTOVERS = bytes([5, 0x09]) + b"XXXX" + bytes([3, 0x03, 0x0F, 0x18])

# Names that start with the same five letters and are not straps.
NOT_STRAP_NAMES = [
    "WHOOPINGS",
    "WHOOP CRANES",
    "WHOOP",
    "WHOOP ",
    "Whoop 5C00000001",
    "whoop 5c00000001",
    "WHOOP 5c00000001",
    "WHOOP  5C00000001",
    "WHOOP-5C00000001",
    "WHOOP5C00000001",
    "MY WHOOP 5C00000001",
    "WHOOP 5C00000001 2",
    "WHOOP 5C0000-0001",
    # Five characters are too few for a serial number.
    "WHOOP " + STRAP_SERIAL[:5],
    "WHOOP 4.0",
    # A serial number starts with a digit: these are other makers' devices.
    "WHOOP BASS200",
    "WHOOP ABCDE1",
    "WHOOP A" + STRAP_SERIAL[1:],
    "WHOOP SPEAKER",
    POWERPACK_NAME,
    "",
    "   ",
    None,
]


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations() -> None:
    """Replace the conftest fixture: these tests need no Home Assistant."""


@pytest.fixture(autouse=True)
def auto_enable_bluetooth() -> None:
    """Replace the conftest fixture: these tests need no Bluetooth stack."""


def _structure(kind: int, value: bytes) -> bytes:
    """Return one advertisement structure: length, type, value."""
    return bytes([len(value) + 1, kind]) + value


def _reference(raw: bytes) -> RawAdvertisement:
    """Return what the parser Home Assistant itself uses reads from the data."""
    parsed = parse_advertisement_data((raw,))
    return RawAdvertisement(parsed.local_name, tuple(parsed.service_uuids))


# --- The captured advertisements ---------------------------------------------


def test_captured_advertisements() -> None:
    assert REAL_IDS == ["powerpack", "strap_unpaired", "strap_heart_rate_broadcast"]
    assert {tuple(sorted(advertisement)) for advertisement in ADVERTISEMENTS} == {
        ("address", "raw_hex", "role", "rssi")
    }
    assert [advertisement["address"] for advertisement in ADVERTISEMENTS] == [
        POWERPACK_ADDRESS,
        STRAP_ADDRESS,
        STRAP_ADDRESS,
    ]
    assert [len(raw) for raw in RAW] == [36, 39, 25]
    assert RAW[0].hex() == (
        "0201061107020012ac4202998cee111562010050110e0957424235435030303030303031"
    )
    assert RAW[2].hex() == "02010603030d18110957484f4f502035433030303030303031"


@pytest.mark.parametrize(("raw", "parsed", "kind"), REAL)
def test_real_advertisement(
    raw: bytes, parsed: RawAdvertisement, kind: Classification
) -> None:
    assert parse_raw_advertisement(raw) == parsed
    assert classify(parsed.local_name, parsed.service_uuids) == kind
    assert kind.serial_tail == "0001"


@pytest.mark.parametrize(("raw", "parsed", "kind"), REAL)
def test_real_advertisement_in_a_fixed_size_buffer(
    raw: bytes, parsed: RawAdvertisement, kind: Classification
) -> None:
    """A proxy hands over 62 bytes, with zeros after the data."""
    padded = raw.ljust(62, b"\x00")
    assert len(padded) == 62
    assert parse_raw_advertisement(padded) == parsed
    for length in range(len(raw), 63):
        assert parse_raw_advertisement(raw.ljust(length, b"\x00")) == parsed


@pytest.mark.parametrize(("raw", "parsed", "kind"), REAL)
@pytest.mark.parametrize("zeros", [1, 2, 7, 23])
def test_real_advertisement_followed_by_leftovers(
    raw: bytes, parsed: RawAdvertisement, kind: Classification, zeros: int
) -> None:
    """A structure of length 0 ends the data, whatever the buffer holds next."""
    # On their own the leftovers would be read.
    assert parse_raw_advertisement(LEFTOVERS) == RawAdvertisement(
        "XXXX", (BATTERY_SERVICE,)
    )
    assert parse_raw_advertisement(raw + bytes(zeros) + LEFTOVERS) == parsed
    assert parse_raw_advertisement(raw + bytes(zeros) + b"\xff" * 20) == parsed
    assert parse_raw_advertisement(raw + bytes(zeros) + raw[::-1]) == parsed


@pytest.mark.parametrize(("raw", "parsed", "kind"), REAL)
@pytest.mark.parametrize(
    "overrun",
    [
        pytest.param(bytes([0x1F, 0x09]) + b"WHO", id="name_cut_off"),
        pytest.param(bytes([0x11, 0x07]) + GEN4_SERVICE_BYTES[:15], id="uuid_cut_off"),
        pytest.param(bytes([0x03, 0x03, 0x0F]), id="one_byte_missing"),
        pytest.param(bytes([0x02]), id="length_only"),
        pytest.param(bytes([0xFF]), id="longest_length_only"),
        pytest.param(bytes([0xFF]) + b"\x09" + b"X" * 100, id="longest_length"),
    ],
)
def test_structure_that_runs_past_the_buffer_ends_the_data(
    raw: bytes, parsed: RawAdvertisement, kind: Classification, overrun: bytes
) -> None:
    assert parse_raw_advertisement(raw + overrun) == parsed
    # What it would have held is not read.
    assert parse_raw_advertisement(overrun) == RawAdvertisement(None, ())


@pytest.mark.parametrize(("raw", "parsed", "kind"), REAL)
def test_nothing_is_read_after_a_structure_that_runs_past_the_buffer(
    raw: bytes, parsed: RawAdvertisement, kind: Classification
) -> None:
    # A length of 255 with a whole advertisement inside what it claims.
    assert parse_raw_advertisement(bytes([0xFF, 0x16]) + raw) == RawAdvertisement(
        None, ()
    )
    assert parse_raw_advertisement(
        _structure(0x01, b"\x06") + bytes([0xFF, 0x16]) + raw
    ) == RawAdvertisement(None, ())


@pytest.mark.parametrize(
    ("raw", "full", "name_from", "services_from"),
    [
        # Flags, the service, then the name.
        pytest.param(RAW[0], EXPECTED[0][0], 36, 21, id="powerpack"),
        # Flags, the name, then the service.
        pytest.param(RAW[1], EXPECTED[1][0], 21, 39, id="strap_unpaired"),
        # Flags, the heart rate service, then the name.
        pytest.param(RAW[2], EXPECTED[2][0], 25, 7, id="strap_heart_rate_broadcast"),
    ],
)
def test_real_advertisement_cut_at_every_length(
    raw: bytes, full: RawAdvertisement, name_from: int, services_from: int
) -> None:
    for length in range(len(raw) + 1):
        assert parse_raw_advertisement(raw[:length]) == RawAdvertisement(
            full.local_name if length >= name_from else None,
            full.service_uuids if length >= services_from else (),
        ), length


@pytest.mark.parametrize(("raw", "parsed", "kind"), REAL)
def test_real_advertisement_reads_as_home_assistant_reads_it(
    raw: bytes, parsed: RawAdvertisement, kind: Classification
) -> None:
    assert _reference(raw) == parsed
    assert _reference(raw.ljust(62, b"\x00")) == parsed


def test_real_advertisements_are_classified_from_a_padded_buffer() -> None:
    kinds = []
    for raw in RAW:
        parsed = parse_raw_advertisement(raw.ljust(62, b"\x00"))
        kinds.append(classify(parsed.local_name, parsed.service_uuids))
    assert kinds == [kind for _, kind in EXPECTED]


# --- Raw advertisement data --------------------------------------------------


@pytest.mark.parametrize("raw", [b"", bytes(1), bytes(31), bytes(62)])
def test_empty_advertisement(raw: bytes) -> None:
    assert parse_raw_advertisement(raw) == RawAdvertisement(None, ())


def test_advertisement_in_a_bytearray() -> None:
    assert parse_raw_advertisement(bytearray(RAW[1])) == EXPECTED[1][0]
    assert (
        parse_raw_advertisement(bytearray(RAW[1].ljust(62, b"\x00")))
        == (EXPECTED[1][0])
    )


@pytest.mark.parametrize(
    ("kind", "value", "expected"),
    [
        pytest.param(0x03, "0d18", (HEART_RATE_SERVICE,), id="complete_one"),
        pytest.param(
            0x03,
            "0d180f180a18",
            (HEART_RATE_SERVICE, BATTERY_SERVICE, DEVICE_INFORMATION_SERVICE),
            id="complete_three",
        ),
        pytest.param(
            0x02, "0f180d18", (BATTERY_SERVICE, HEART_RATE_SERVICE), id="incomplete_two"
        ),
        pytest.param(
            0x03, "0d180f180a", (HEART_RATE_SERVICE, BATTERY_SERVICE), id="odd_byte"
        ),
        pytest.param(0x03, "0d", (), id="half_a_uuid"),
        pytest.param(0x03, "", (), id="empty_list"),
        pytest.param(
            0x03,
            "ffff0000",
            (
                "0000ffff-0000-1000-8000-00805f9b34fb",
                "00000000-0000-1000-8000-00805f9b34fb",
            ),
            id="highest_and_lowest",
        ),
    ],
)
def test_list_of_16_bit_services(
    kind: int, value: str, expected: tuple[str, ...]
) -> None:
    raw = _structure(0x01, b"\x06") + _structure(kind, bytes.fromhex(value))
    assert parse_raw_advertisement(raw) == RawAdvertisement(None, expected)
    assert _reference(raw) == RawAdvertisement(None, expected)


@pytest.mark.parametrize(
    ("kind", "value", "expected"),
    [
        pytest.param(0x07, GEN5_SERVICE_BYTES, (GEN5_SERVICE,), id="complete_one"),
        pytest.param(0x07, GEN4_SERVICE_BYTES, (GEN4_SERVICE,), id="generation_4"),
        pytest.param(
            0x07,
            GEN5_SERVICE_BYTES + GEN4_SERVICE_BYTES + POWERPACK_SERVICE_BYTES,
            (GEN5_SERVICE, GEN4_SERVICE, POWERPACK_SERVICE),
            id="complete_three",
        ),
        pytest.param(
            0x06,
            GEN4_SERVICE_BYTES + GEN5_SERVICE_BYTES,
            (GEN4_SERVICE, GEN5_SERVICE),
            id="incomplete_two",
        ),
        pytest.param(
            0x07,
            GEN5_SERVICE_BYTES + GEN4_SERVICE_BYTES[:15],
            (GEN5_SERVICE,),
            id="one_and_most_of_another",
        ),
        pytest.param(0x07, GEN5_SERVICE_BYTES[:15], (), id="most_of_one"),
        pytest.param(0x07, b"", (), id="empty_list"),
    ],
)
def test_list_of_128_bit_services(
    kind: int, value: bytes, expected: tuple[str, ...]
) -> None:
    raw = _structure(0x01, b"\x06") + _structure(kind, value)
    assert parse_raw_advertisement(raw) == RawAdvertisement(None, expected)
    assert _reference(raw) == RawAdvertisement(None, expected)


def test_service_lists_add_up_in_their_order() -> None:
    raw = (
        _structure(0x03, bytes.fromhex("0d18"))
        + _structure(0x07, GEN5_SERVICE_BYTES)
        + _structure(0x02, bytes.fromhex("0f180a18"))
        + _structure(0x06, POWERPACK_SERVICE_BYTES)
    )
    expected = RawAdvertisement(
        None,
        (
            HEART_RATE_SERVICE,
            GEN5_SERVICE,
            BATTERY_SERVICE,
            DEVICE_INFORMATION_SERVICE,
            POWERPACK_SERVICE,
        ),
    )
    assert parse_raw_advertisement(raw) == expected
    assert _reference(raw) == expected


@pytest.mark.parametrize(
    "structure",
    [
        pytest.param(_structure(0x01, b"\x06"), id="flags"),
        pytest.param(_structure(0x0A, b"\xf4"), id="tx_power"),
        pytest.param(_structure(0x16, bytes.fromhex("0d1848")), id="service_data"),
        pytest.param(_structure(0xFF, bytes.fromhex("75004204")), id="manufacturer"),
        pytest.param(_structure(0x05, bytes.fromhex("0d180000")), id="32_bit_services"),
        pytest.param(_structure(0x19, bytes.fromhex("4103")), id="appearance"),
        pytest.param(_structure(0x00, b"WHOOP"), id="type_0"),
    ],
)
def test_other_structures_are_stepped_over(structure: bytes) -> None:
    assert parse_raw_advertisement(structure) == RawAdvertisement(None, ())
    assert parse_raw_advertisement(structure + RAW[1] + structure) == EXPECTED[1][0]


@pytest.mark.parametrize("kind", [0x08, 0x09], ids=["shortened", "complete"])
def test_name(kind: int) -> None:
    raw = _structure(0x01, b"\x06") + _structure(kind, STRAP_NAME.encode())
    assert parse_raw_advertisement(raw) == RawAdvertisement("WHOOP 5C00000001", ())
    assert _reference(raw) == RawAdvertisement("WHOOP 5C00000001", ())


def test_shortened_name_is_what_fits() -> None:
    raw = _structure(0x08, STRAP_NAME.encode()[:9]) + _structure(
        0x07, GEN5_SERVICE_BYTES
    )
    parsed = parse_raw_advertisement(raw)
    assert parsed == RawAdvertisement("WHOOP 5C0", (GEN5_SERVICE,))
    # The service still says what it is; the serial number is not complete.
    assert classify(parsed.local_name, parsed.service_uuids) == Classification(
        DeviceKind.STRAP, Generation.GEN5, None
    )


def test_complete_name_replaces_the_shortened_one_before_it() -> None:
    """As when a scan response with the whole name follows the advertisement."""
    raw = _structure(0x08, STRAP_NAME.encode()[:9]) + _structure(
        0x09, STRAP_NAME.encode()
    )
    assert parse_raw_advertisement(raw) == RawAdvertisement("WHOOP 5C00000001", ())
    assert _reference(raw) == RawAdvertisement("WHOOP 5C00000001", ())


def test_complete_name_is_kept_when_a_shortened_one_follows() -> None:
    """The order of the two structures does not make the short one better."""
    raw = _structure(0x09, STRAP_NAME.encode()) + _structure(
        0x08, STRAP_NAME.encode()[:9]
    )
    assert _reference(raw) == RawAdvertisement("WHOOP 5C00000001", ())
    assert parse_raw_advertisement(raw) == RawAdvertisement("WHOOP 5C00000001", ())


@pytest.mark.parametrize(
    "between",
    [
        pytest.param(b"", id="next_to_each_other"),
        pytest.param(_structure(0x07, GEN5_SERVICE_BYTES), id="service_between"),
        pytest.param(_structure(0x0A, b"\xf4"), id="tx_power_between"),
    ],
)
@pytest.mark.parametrize("complete_first", [False, True], ids=["after", "before"])
def test_complete_name_wins_in_either_order(
    between: bytes, complete_first: bool
) -> None:
    """With both names the strap is known by its whole serial number."""
    complete = _structure(0x09, STRAP_NAME.encode())
    shortened = _structure(0x08, STRAP_NAME.encode()[:12])
    order = (complete, shortened) if complete_first else (shortened, complete)
    raw = _structure(0x01, b"\x06") + order[0] + between + order[1]
    parsed = parse_raw_advertisement(raw)
    assert parsed.local_name == "WHOOP 5C00000001"
    assert _reference(raw).local_name == "WHOOP 5C00000001"
    found = classify(parsed.local_name, parsed.service_uuids)
    assert found is not None
    assert found.serial == "5C00000001"
    # On its own the shortened name reads as a strap with another serial number.
    assert classify(
        parse_raw_advertisement(shortened).local_name, ()
    ) == Classification(DeviceKind.STRAP, None, "5C0000")


def test_complete_name_is_kept_between_two_shortened_ones() -> None:
    raw = (
        _structure(0x08, STRAP_NAME.encode()[:9])
        + _structure(0x09, STRAP_NAME.encode())
        + _structure(0x08, STRAP_NAME.encode()[:12])
    )
    assert parse_raw_advertisement(raw) == RawAdvertisement("WHOOP 5C00000001", ())
    assert _reference(raw) == RawAdvertisement("WHOOP 5C00000001", ())


def test_later_complete_name_replaces_an_earlier_one() -> None:
    raw = (
        _structure(0x09, STRAP_NAME.encode())
        + _structure(0x08, STRAP_NAME.encode()[:9])
        + _structure(0x09, GEN4_STRAP_NAME.encode())
    )
    assert parse_raw_advertisement(raw) == RawAdvertisement("WHOOP 4A0000001", ())
    assert _reference(raw) == RawAdvertisement("WHOOP 4A0000001", ())


def test_later_shortened_name_replaces_an_earlier_one() -> None:
    """Without a complete name the last shortened one is what is kept."""
    raw = _structure(0x08, STRAP_NAME.encode()[:9]) + _structure(
        0x08, STRAP_NAME.encode()[:12]
    )
    assert parse_raw_advertisement(raw) == RawAdvertisement("WHOOP 5C0000", ())
    raw = _structure(0x08, STRAP_NAME.encode()[:12]) + _structure(
        0x08, STRAP_NAME.encode()[:9]
    )
    assert parse_raw_advertisement(raw) == RawAdvertisement("WHOOP 5C0", ())


def test_complete_name_without_characters_still_wins() -> None:
    """A complete name that is empty is the name: no strap is made of it."""
    shortened = _structure(0x08, STRAP_NAME.encode()[:12])
    for raw in (bytes([1, 0x09]) + shortened, shortened + bytes([1, 0x09])):
        parsed = parse_raw_advertisement(raw)
        assert parsed == RawAdvertisement("", ())
        assert classify(parsed.local_name, parsed.service_uuids) is None


def test_name_that_is_not_text_does_not_raise() -> None:
    raw = _structure(0x09, b"WHOOP \xff\xfe") + _structure(0x03, bytes.fromhex("0d18"))
    parsed = parse_raw_advertisement(raw)
    assert parsed == RawAdvertisement("WHOOP \ufffd\ufffd", (HEART_RATE_SERVICE,))
    assert classify(parsed.local_name, parsed.service_uuids) is None


def test_name_in_another_script() -> None:
    raw = _structure(0x09, "Größe 5".encode())
    assert len(raw) == 11
    assert parse_raw_advertisement(raw) == RawAdvertisement("Größe 5", ())


def test_name_without_characters_is_no_strap() -> None:
    parsed = parse_raw_advertisement(bytes([1, 0x09]) + _structure(0x03, b"\x0d\x18"))
    assert parsed.service_uuids == (HEART_RATE_SERVICE,)
    assert not parsed.local_name
    assert classify(parsed.local_name, parsed.service_uuids) is None


# --- Straps ------------------------------------------------------------------


def test_strap_generation_5() -> None:
    found = classify(STRAP_NAME, [GEN5_SERVICE])
    assert found == Classification(DeviceKind.STRAP, Generation.GEN5, "5C00000001")
    assert found.serial_tail == "0001"


def test_strap_generation_4() -> None:
    found = classify(STRAP_NAME, [GEN4_SERVICE])
    assert found == Classification(DeviceKind.STRAP, Generation.GEN4, "5C00000001")
    assert found.serial_tail == "0001"


def test_strap_that_only_broadcasts_its_heart_rate_has_no_generation() -> None:
    found = classify(STRAP_NAME, [HEART_RATE_SERVICE])
    assert found == Classification(DeviceKind.STRAP, None, "5C00000001")
    assert found.generation is None
    assert found.serial_tail == "0001"


@pytest.mark.parametrize(
    "services",
    [[], (), [HEART_RATE_SERVICE, BATTERY_SERVICE], [DEVICE_INFORMATION_SERVICE]],
    ids=["no_list", "no_tuple", "standard_services", "another_service"],
)
def test_strap_is_known_by_its_name_alone(
    services: list[str] | tuple[str, ...],
) -> None:
    assert classify(STRAP_NAME, services) == Classification(
        DeviceKind.STRAP, None, "5C00000001"
    )


@pytest.mark.parametrize(
    ("service", "generation"),
    [(GEN5_SERVICE, Generation.GEN5), (GEN4_SERVICE, Generation.GEN4)],
    ids=["gen5", "gen4"],
)
@pytest.mark.parametrize("name", NOT_STRAP_NAMES)
def test_strap_is_known_by_its_service_whatever_its_name(
    name: str | None, service: str, generation: Generation
) -> None:
    """The service decides; a name that is no strap's gives no serial number."""
    found = classify(name, [service])
    assert found == Classification(DeviceKind.STRAP, generation, None)
    assert found.serial_tail is None


@pytest.mark.parametrize("name", NOT_STRAP_NAMES)
@pytest.mark.parametrize(
    "services",
    [(), (HEART_RATE_SERVICE,), (HEART_RATE_SERVICE, BATTERY_SERVICE)],
    ids=["no_service", "heart_rate", "heart_rate_and_battery"],
)
def test_other_device_is_not_a_strap(
    name: str | None, services: tuple[str, ...]
) -> None:
    assert classify(name, services) is None


@pytest.mark.parametrize(
    ("name", "serial"),
    [
        (STRAP_NAME, STRAP_SERIAL),
        (f" {STRAP_NAME}", STRAP_SERIAL),
        (f"{STRAP_NAME} ", STRAP_SERIAL),
        (f"\t{STRAP_NAME}\r\n", STRAP_SERIAL),
        # Six characters are enough.
        ("WHOOP " + STRAP_SERIAL[:6], STRAP_SERIAL[:6]),
        ("WHOOP " + STRAP_SERIAL + STRAP_SERIAL, STRAP_SERIAL + STRAP_SERIAL),
        # Digits alone, and a digit with letters after it.
        ("WHOOP 000001", "000001"),
        ("WHOOP 1ABCDE", "1ABCDE"),
        ("WHOOP 9ZZZZZ", "9ZZZZZ"),
        # A generation 4 strap's serial number starts with a 4.
        (GEN4_STRAP_NAME, GEN4_STRAP_SERIAL),
    ],
)
def test_strap_name_gives_the_serial_number(name: str, serial: str) -> None:
    for services in ([], [HEART_RATE_SERVICE]):
        assert classify(name, services) == Classification(
            DeviceKind.STRAP, None, serial
        )
    assert classify(name, [GEN5_SERVICE]) == Classification(
        DeviceKind.STRAP, Generation.GEN5, serial
    )


@pytest.mark.parametrize(
    ("name", "serial"),
    [
        # "WHOOP ", a digit, and at least five more capitals or digits.
        ("WHOOP 5C00000001", "5C00000001"),
        ("WHOOP 4A0000001", "4A0000001"),
        ("WHOOP 5C0000", "5C0000"),
        ("WHOOP 012345", "012345"),
        # A loudspeaker, and whatever else is called WHOOP something.
        ("WHOOP BASS200", None),
        ("WHOOP BASS2000", None),
        ("WHOOP B5C0000001", None),
        # A digit first, then too few characters.
        ("WHOOP 5C000", None),
        ("WHOOP 5", None),
        # A digit first, then something that is no capital or digit.
        ("WHOOP 5c0000", None),
        ("WHOOP 5C00_0", None),
        ("WHOOP 5C00 01", None),
    ],
)
def test_strap_name_rule(name: str, serial: str | None) -> None:
    """Only a name that holds a serial number makes a strap of a device."""
    found = classify(name, [HEART_RATE_SERVICE])
    if serial is None:
        assert found is None
        assert classify(name, []) is None
    else:
        assert found == Classification(DeviceKind.STRAP, None, serial)
    # With the strap's own service the device is a strap either way; the
    # name only says which.
    assert classify(name, [GEN5_SERVICE]) == Classification(
        DeviceKind.STRAP, Generation.GEN5, serial
    )


def test_generation_4_strap_by_name_and_service() -> None:
    found = classify(GEN4_STRAP_NAME, [GEN4_SERVICE])
    assert found == Classification(DeviceKind.STRAP, Generation.GEN4, "4A0000001")
    assert found.serial_tail == "0001"
    # The name alone does not tell the generation.
    assert classify(GEN4_STRAP_NAME, [HEART_RATE_SERVICE]) == Classification(
        DeviceKind.STRAP, None, "4A0000001"
    )


def test_device_named_like_a_strap_is_no_powerpack() -> None:
    """A PowerPack is known by its service; a strap's name gives it no serial."""
    for name in (STRAP_NAME, GEN4_STRAP_NAME, "WHOOP BASS200"):
        assert classify(name, [POWERPACK_SERVICE]) == Classification(
            DeviceKind.POWERPACK, None, None
        )


@pytest.mark.parametrize(
    "services",
    [
        [GEN5_SERVICE.upper()],
        (GEN5_SERVICE.upper(),),
        [HEART_RATE_SERVICE.upper(), GEN5_SERVICE.upper()],
        [GEN5_SERVICE, GEN5_SERVICE],
        # Both strap services: the newer one decides.
        [GEN4_SERVICE, GEN5_SERVICE],
        [GEN5_SERVICE, GEN4_SERVICE],
    ],
)
def test_strap_services_in_any_notation(services: list[str] | tuple[str, ...]) -> None:
    assert classify(STRAP_NAME, services) == Classification(
        DeviceKind.STRAP, Generation.GEN5, "5C00000001"
    )


# --- PowerPack ---------------------------------------------------------------


def test_powerpack() -> None:
    found = classify(POWERPACK_NAME, [POWERPACK_SERVICE])
    assert found == Classification(DeviceKind.POWERPACK, None, "B5CP0000001")
    assert found.serial == POWERPACK_SERIAL
    assert found.serial_tail == "0001"
    assert found.generation is None


@pytest.mark.parametrize(
    "name",
    [
        None,
        "",
        "   ",
        "WB",
        "WBABCDEFG",
        "Wireless PowerPack",
        "wb" + POWERPACK_SERIAL.lower(),
        "WB " + POWERPACK_SERIAL,
        "XB" + POWERPACK_SERIAL,
        # Five characters after the prefix are too few.
        "WB" + POWERPACK_SERIAL[:5],
        STRAP_NAME,
        "\ufffd\ufffd",
    ],
)
def test_powerpack_without_a_readable_name(name: str | None) -> None:
    found = classify(name, [POWERPACK_SERVICE])
    assert found == Classification(DeviceKind.POWERPACK, None, None)
    assert found.serial_tail is None


@pytest.mark.parametrize(
    ("name", "serial"),
    [
        (POWERPACK_NAME, POWERPACK_SERIAL),
        (f" {POWERPACK_NAME}\n", POWERPACK_SERIAL),
        ("WB" + POWERPACK_SERIAL[:6], POWERPACK_SERIAL[:6]),
        ("WB000001", "000001"),
    ],
)
def test_powerpack_name_gives_the_serial_number(name: str, serial: str) -> None:
    assert classify(name, [POWERPACK_SERVICE]) == Classification(
        DeviceKind.POWERPACK, None, serial
    )


@pytest.mark.parametrize(
    "services",
    [
        [],
        [HEART_RATE_SERVICE],
        [BATTERY_SERVICE, DEVICE_INFORMATION_SERVICE],
        # Another service of the same family.
        ["11500002-6215-11ee-8c99-0242ac120002"],
    ],
)
def test_powerpack_is_known_by_its_service_only(services: list[str]) -> None:
    assert classify(POWERPACK_NAME, services) is None


@pytest.mark.parametrize(
    "services",
    [
        [POWERPACK_SERVICE.upper()],
        (POWERPACK_SERVICE,),
        [BATTERY_SERVICE, POWERPACK_SERVICE],
        # The PowerPack service decides, whatever else is advertised.
        [GEN5_SERVICE, POWERPACK_SERVICE],
        [POWERPACK_SERVICE, GEN4_SERVICE],
    ],
)
def test_powerpack_services_in_any_notation(
    services: list[str] | tuple[str, ...],
) -> None:
    assert classify(POWERPACK_NAME, services) == Classification(
        DeviceKind.POWERPACK, None, "B5CP0000001"
    )


# --- Serial number tail ------------------------------------------------------


@pytest.mark.parametrize(
    ("serial", "tail"),
    [
        ("5C00000001", "0001"),
        ("B5CP0000001", "0001"),
        (STRAP_SERIAL[:6], "0000"),
        (STRAP_SERIAL[-4:], "0001"),
        ("01", "01"),
        ("", None),
        (None, None),
    ],
)
def test_serial_tail(serial: str | None, tail: str | None) -> None:
    for kind in DeviceKind:
        assert Classification(kind, None, serial).serial_tail == tail


def test_classification_values() -> None:
    assert [kind.value for kind in DeviceKind] == ["strap", "powerpack"]
    assert [int(generation) for generation in Generation] == [4, 5]
