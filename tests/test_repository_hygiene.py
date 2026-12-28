"""The privacy audit must pass on the repository and must catch real leaks.

The identifiers that are planted here are made up. They are put together at
run time, so that this file itself stays clean, and they are only ever written
to a temporary directory outside the repository.
"""

import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from types import ModuleType

import pytest

from custom_components.whoop_ble.protocol import (
    Command,
    Generation,
    PacketType,
    parse_frame,
    parse_heart_rate_measurement,
    parse_hello,
    parse_powerpack_info,
    parse_reply,
    wrap_content,
)

from . import POWERPACK_ADDRESS, POWERPACK_NAME, STRAP_ADDRESS, STRAP_NAME

ROOT = Path(__file__).resolve().parent.parent
AUDIT = ROOT / "scripts" / "audit_no_secrets.py"
FIXTURES = ROOT / "tests" / "fixtures"
FIXTURE_NAMES = sorted(path.name for path in FIXTURES.glob("*.json"))
# The fixtures that hold the frames of a session: a strap that says who it
# is, and frames that name its PowerPack.
SESSION_FIXTURES = [
    "whoop5_app_session.json",
    "whoop5_app_session_excerpt.json",
    "whoop5_evening_actions.json",
    "whoop5_first_session.json",
]
# Every fixture that holds frames: the sessions, and live samples and stored
# records picked from one.
FRAME_FIXTURES = sorted(
    [*SESSION_FIXTURES, "whoop5_beat_intervals.json", "whoop5_night_records.json"]
)
# A second wearer's nights: the files do not give the date or the time of day.
FIXTURES_WITHOUT_TIMES = ["whoop5_night_3.json", "whoop5_night_4.json"]
# What each fixture holds besides its data. The PowerPack fixture is a list.
FIXTURE_FIELDS = {
    "whoop5_app_session.json": {"description", "captured_date", "blanked", "frames"},
    "whoop5_app_session_excerpt.json": {"description", "captured_date", "frames"},
    "whoop5_beat_intervals.json": {
        "description",
        "captured_date",
        "frames",
        "heart_rate_measurements",
    },
    "whoop5_coexistence_0x180d.json": {
        "description",
        "captured_date",
        "address",
        "battery_0x2a19_pct",
        "hr_samples",
    },
    "whoop5_esp32_advertisements.json": {
        "hardware",
        "captured_date",
        "note",
        "esp32_proxy_advertisements",
    },
    "whoop5_evening_actions.json": {"description", "captured_date", "frames"},
    "whoop5_night.json": {
        "description",
        "captured_date",
        "first_second",
        "columns",
        "records",
        "app",
    },
    "whoop5_night_2.json": {
        "description",
        "captured_date",
        "first_second",
        "columns",
        "records",
        "app",
    },
    "whoop5_night_3.json": {"description", "first_second", "columns", "records", "app"},
    "whoop5_night_4.json": {"description", "first_second", "columns", "records", "app"},
    "whoop5_night_records.json": {"description", "captured_date", "frames"},
    "whoop5_first_session.json": {
        "description",
        "captured_date",
        "dis_0x180a",
        "frames",
    },
    "whoop5_heart_rate_intervals.json": {"description", "captured_date", "sections"},
    "whoop5_workout.json": {
        "description",
        "captured_date",
        "first_second",
        "columns",
        "records",
        "app",
    },
}

# The placeholders the sanitized captures use.
STRAP_SERIAL = "5C00000001"
POWERPACK_SERIAL = "B5CP0000001"
POWERPACK_ADDRESS_HEX = POWERPACK_ADDRESS.replace(":", "").lower()
# A second identifier a strap reports when a session opens, replaced as well.
STRAP_SECOND_IDENTIFIER = "0000000000000001"
# The placeholder for the serial number of a generation 4 strap.
GEN4_STRAP_SERIAL = "4A0000001"

# Made-up identifiers of the kind a raw capture holds.
LEAKED_STRAP_SERIAL = "5C" + "12345678"
# The shortest a strap serial number gets: nine characters.
LEAKED_SHORT_STRAP_SERIAL = "5C" + "1234567"
LEAKED_GEN4_STRAP_SERIAL = "4A" + "1234567"
LEAKED_POWERPACK_SERIAL = "B5CP" + "1234567"
LEAKED_ADDRESS = "D4:3A:2C" + ":11:22:33"
LEAKED_ADDRESS_HEX = LEAKED_ADDRESS.replace(":", "").lower()
LEAKED_DEVICE_UUID = "1b2c3d4e-5f60" + "-4a7b-8c9d-" + "0e1f2a3b4c5d"
LEAKED_HOME = "/" + "Users" + "/someone"


def _in_strap_order(address: bytes) -> bytes:
    """Return an address as a strap stores its own when it starts.

    The first two bytes in order, the other four reversed.
    """
    return bytes(address[index] for index in (0, 1, 5, 4, 3, 2))


# The placeholder address of the strap in that order, and a made-up one.
STRAP_ADDRESS_IN_STRAP_ORDER_HEX = "aabb010050cc"
LEAKED_ADDRESS_IN_STRAP_ORDER_HEX = _in_strap_order(
    bytes.fromhex(LEAKED_ADDRESS_HEX)
).hex()


def _frames(name: str) -> list[bytes]:
    """Return the frames of a fixture."""
    fixture = json.loads((FIXTURES / name).read_text(encoding="utf-8"))
    return [bytes.fromhex(frame["hex"]) for frame in fixture["frames"]]


def _first(frames: list[bytes], packet_type: int, number: int) -> bytes:
    """Return the first frame of a packet type and an event or command number."""
    return next(
        frame for frame in frames if frame[8] == packet_type and frame[10] == number
    )


def _strap_frame(content: bytes, field: int = 0x0001) -> bytes:
    """Return a strap frame around content, with its checksums."""
    return wrap_content(Generation.GEN5, content, field=field)


def _reframed(frame: bytes, old: bytes, new: bytes) -> bytes:
    """Return a frame with a part of its content replaced, checksums redone."""
    content = frame[8:-4]
    assert content.count(old) == 1
    return _strap_frame(content.replace(old, new), int.from_bytes(frame[4:6], "little"))


# Recorded frames that carry an address, which the tests below plant another
# address in: the answer to the PowerPack information command, the event that
# tells what the strap read from an attached PowerPack, a PowerPack event
# frame, and the two events a strap stores when it starts.
EVENING_FRAMES = _frames("whoop5_evening_actions.json")
POWERPACK_REPLY = _first(_frames("whoop5_first_session.json"), 36, 151)
POWERPACK_READ_EVENT = _first(EVENING_FRAMES, 48, 109)
POWERPACK_EVENT = _first(EVENING_FRAMES, 54, 20)
BOOT_EVENTS = [_first(EVENING_FRAMES, 48, 62), _first(EVENING_FRAMES, 48, 61)]
# The same frames with a made-up address in place of the placeholder.
PLANTED_POWERPACK_REPLY = _reframed(
    POWERPACK_REPLY,
    bytes.fromhex(POWERPACK_ADDRESS_HEX),
    bytes.fromhex(LEAKED_ADDRESS_HEX),
)
PLANTED_POWERPACK_READ_EVENT = _reframed(
    POWERPACK_READ_EVENT,
    bytes.fromhex(POWERPACK_ADDRESS_HEX),
    bytes.fromhex(LEAKED_ADDRESS_HEX),
)
PLANTED_POWERPACK_EVENT = _reframed(
    POWERPACK_EVENT,
    bytes.fromhex(POWERPACK_ADDRESS_HEX),
    bytes.fromhex(LEAKED_ADDRESS_HEX),
)
PLANTED_BOOT_EVENTS = [
    _reframed(
        frame,
        bytes.fromhex(STRAP_ADDRESS_IN_STRAP_ORDER_HEX),
        bytes.fromhex(LEAKED_ADDRESS_IN_STRAP_ORDER_HEX),
    )
    for frame in BOOT_EVENTS
]
POWERPACK_ADDRESS_FINDING = (
    f"PowerPack address inside a frame -> '{LEAKED_ADDRESS.lower()}'"
)
STRAP_ADDRESS_FINDING = (
    f"Strap address inside a boot event -> '{LEAKED_ADDRESS.lower()}'"
)

# Each leak: the fixture it is planted in, what it replaces, what replaces it,
# and how the audit names it.
LEAKS = [
    pytest.param(
        "whoop5_first_session.json",
        f'"serial_number": "{STRAP_SERIAL}"',
        f'"serial_number": "{LEAKED_STRAP_SERIAL}"',
        f"Serial number -> '{LEAKED_STRAP_SERIAL}'",
        id="strap_serial",
    ),
    pytest.param(
        "whoop5_first_session.json",
        STRAP_SERIAL.encode().hex(),
        LEAKED_STRAP_SERIAL.encode().hex(),
        f"Serial number inside a frame -> '{LEAKED_STRAP_SERIAL}'",
        id="strap_serial_inside_a_frame",
    ),
    pytest.param(
        "whoop5_app_session.json",
        STRAP_SERIAL.encode().hex(),
        LEAKED_STRAP_SERIAL.encode().hex(),
        f"Serial number inside a frame -> '{LEAKED_STRAP_SERIAL}'",
        id="strap_serial_inside_a_stored_frame",
    ),
    pytest.param(
        "whoop5_esp32_advertisements.json",
        STRAP_SERIAL.encode().hex(),
        LEAKED_STRAP_SERIAL.encode().hex(),
        f"Serial number inside a frame -> '{LEAKED_STRAP_SERIAL}'",
        id="strap_serial_inside_an_advertisement",
    ),
    pytest.param(
        "whoop5_powerpack_gatt.json",
        f'"val_txt": "{POWERPACK_SERIAL}"',
        f'"val_txt": "{LEAKED_POWERPACK_SERIAL}"',
        f"Serial number -> '{LEAKED_POWERPACK_SERIAL}'",
        id="powerpack_serial",
    ),
    pytest.param(
        "whoop5_powerpack_gatt.json",
        POWERPACK_SERIAL.encode().hex(),
        LEAKED_POWERPACK_SERIAL.encode().hex(),
        # The eleven bytes of the serial number characteristic.
        f"Serial number inside a frame -> '{LEAKED_POWERPACK_SERIAL}'",
        id="powerpack_serial_in_a_short_hex_value",
    ),
    pytest.param(
        "whoop5_esp32_advertisements.json",
        POWERPACK_SERIAL.encode().hex(),
        LEAKED_POWERPACK_SERIAL.encode().hex(),
        f"Serial number inside a frame -> 'WB{LEAKED_POWERPACK_SERIAL}'",
        id="powerpack_serial_inside_an_advertisement",
    ),
    pytest.param(
        "whoop5_first_session.json",
        POWERPACK_SERIAL.encode().hex(),
        LEAKED_POWERPACK_SERIAL.encode().hex(),
        f"Serial number inside a frame -> 'WB{LEAKED_POWERPACK_SERIAL}'",
        id="powerpack_serial_inside_a_frame",
    ),
    pytest.param(
        "whoop5_esp32_advertisements.json",
        f'"address": "{STRAP_ADDRESS}"',
        f'"address": "{LEAKED_ADDRESS}"',
        f"Hardware address -> '{LEAKED_ADDRESS}'",
        id="address",
    ),
    pytest.param(
        "whoop5_coexistence_0x180d.json",
        f'"address": "{STRAP_ADDRESS}"',
        f'"address": "{LEAKED_ADDRESS.lower().replace(":", "-")}"',
        "Hardware address -> ",
        id="address_with_hyphens",
    ),
    pytest.param(
        "whoop5_first_session.json",
        POWERPACK_ADDRESS_HEX,
        LEAKED_ADDRESS_HEX,
        f"PowerPack address inside a frame -> '{LEAKED_ADDRESS.lower()}'",
        id="powerpack_address_inside_a_frame",
    ),
    pytest.param(
        "whoop5_app_session.json",
        POWERPACK_ADDRESS_HEX,
        LEAKED_ADDRESS_HEX,
        # Stored event 109 names the PowerPack as the answer to command 151 does.
        f"PowerPack address inside a frame -> '{LEAKED_ADDRESS.lower()}'",
        id="powerpack_address_inside_a_stored_event",
    ),
    pytest.param(
        "whoop5_evening_actions.json",
        POWERPACK_ADDRESS_HEX + POWERPACK_NAME.encode().hex(),
        LEAKED_ADDRESS_HEX + POWERPACK_NAME.encode().hex(),
        POWERPACK_ADDRESS_FINDING,
        id="powerpack_address_inside_a_pushed_event",
    ),
    pytest.param(
        "whoop5_evening_actions.json",
        # In a PowerPack event frame the address follows the name.
        POWERPACK_NAME.encode().hex() + "000000" + POWERPACK_ADDRESS_HEX,
        POWERPACK_NAME.encode().hex() + "000000" + LEAKED_ADDRESS_HEX,
        POWERPACK_ADDRESS_FINDING,
        id="powerpack_address_inside_a_powerpack_event",
    ),
    pytest.param(
        "whoop5_evening_actions.json",
        # After the serial number in the events a strap stores when it starts.
        STRAP_SERIAL.encode().hex() + "0200" + STRAP_ADDRESS_IN_STRAP_ORDER_HEX,
        STRAP_SERIAL.encode().hex() + "0200" + LEAKED_ADDRESS_IN_STRAP_ORDER_HEX,
        STRAP_ADDRESS_FINDING,
        id="strap_address_inside_a_boot_event",
    ),
    pytest.param(
        "whoop5_app_session.json",
        STRAP_SERIAL.encode().hex() + "0200" + STRAP_ADDRESS_IN_STRAP_ORDER_HEX,
        STRAP_SERIAL.encode().hex() + "0200" + LEAKED_ADDRESS_IN_STRAP_ORDER_HEX,
        STRAP_ADDRESS_FINDING,
        id="strap_address_inside_a_stored_boot_event",
    ),
    pytest.param(
        "whoop5_app_session_excerpt.json",
        STRAP_SERIAL.encode().hex() + "0200" + STRAP_ADDRESS_IN_STRAP_ORDER_HEX,
        STRAP_SERIAL.encode().hex() + "0200" + LEAKED_ADDRESS_IN_STRAP_ORDER_HEX,
        STRAP_ADDRESS_FINDING,
        id="strap_address_inside_a_boot_event_of_the_excerpt",
    ),
    pytest.param(
        "whoop5_coexistence_0x180d.json",
        f'"address": "{STRAP_ADDRESS}"',
        f'"address": "{LEAKED_DEVICE_UUID}"',
        f"Device identifier (UUID) -> '{LEAKED_DEVICE_UUID}'",
        id="device_uuid",
    ),
    pytest.param(
        "whoop5_coexistence_0x180d.json",
        f'"address": "{STRAP_ADDRESS}"',
        f'"address": "{LEAKED_DEVICE_UUID.upper()}"',
        f"Device identifier (UUID) -> '{LEAKED_DEVICE_UUID.upper()}'",
        id="device_uuid_in_capitals",
    ),
    pytest.param(
        "whoop5_first_session.json",
        '"captured_date": "2026-12-23"',
        '"captured_date": "2026-12-23", '
        f'"source": "{LEAKED_HOME}/captures/first-session.txt"',
        f"Local user home path -> '{LEAKED_HOME}'",
        id="home_directory",
    ),
]


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations() -> None:
    """Replace the conftest fixture: these tests need no Home Assistant."""


@pytest.fixture(autouse=True)
def auto_enable_bluetooth() -> None:
    """Replace the conftest fixture: these tests need no Bluetooth stack."""


@pytest.fixture(autouse=True)
def temporary_directory_outside_the_repository(tmp_path: Path) -> None:
    """Refuse to plant anything where it could end up in the repository."""
    assert tmp_path.resolve() != ROOT
    assert ROOT not in tmp_path.resolve().parents


def _load_audit(root: Path) -> ModuleType:
    """Import the audit script and point it at a directory."""
    spec = importlib.util.spec_from_file_location("audit_no_secrets", AUDIT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.ROOT = root
    return module


def _copy_of_fixture(directory: Path, name: str, old: str = "", new: str = "") -> Path:
    """Write a fixture to a directory, with one text replaced by another."""
    text = (FIXTURES / name).read_text(encoding="utf-8")
    if old:
        assert old in text
        assert new not in text
        text = text.replace(old, new)
    copy = directory / "tests" / "fixtures" / name
    copy.parent.mkdir(parents=True, exist_ok=True)
    copy.write_text(text, encoding="utf-8")
    return copy


def _copy_of_script(directory: Path) -> Path:
    """Put the audit script in a directory: it audits the tree it lives in."""
    script = directory / "scripts" / AUDIT.name
    script.parent.mkdir(parents=True)
    shutil.copy(AUDIT, script)
    return script


def _run(script: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    """Run a copy of the audit script, with the private list it is given only."""
    environment = {
        name: value
        for name, value in os.environ.items()
        if name != "AUDIT_PRIVATE_VALUES"
    }
    return subprocess.run(
        [sys.executable, str(script), *arguments],
        capture_output=True,
        text=True,
        check=False,
        env=environment,
    )


# --- The repository ----------------------------------------------------------


def test_repository_passes_the_audit() -> None:
    """Nothing in the repository identifies a real device, person or network."""
    result = subprocess.run(
        [sys.executable, str(AUDIT)], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    assert "AUDIT PASSED" in result.stdout


@pytest.mark.parametrize("name", FIXTURE_NAMES)
def test_fixture_passes_the_audit(name: str, tmp_path: Path) -> None:
    audit = _load_audit(tmp_path)
    assert audit.check_text_file(_copy_of_fixture(tmp_path, name)) == []


def test_fixtures_are_the_sanitized_captures() -> None:
    assert FIXTURE_NAMES == [
        "whoop5_app_session.json",
        "whoop5_app_session_excerpt.json",
        "whoop5_beat_intervals.json",
        "whoop5_coexistence_0x180d.json",
        "whoop5_esp32_advertisements.json",
        "whoop5_evening_actions.json",
        "whoop5_first_session.json",
        "whoop5_heart_rate_intervals.json",
        "whoop5_night.json",
        "whoop5_night_2.json",
        "whoop5_night_3.json",
        "whoop5_night_4.json",
        "whoop5_night_records.json",
        "whoop5_powerpack_gatt.json",
        "whoop5_workout.json",
    ]
    assert sorted(path.name for path in FIXTURES.iterdir()) == FIXTURE_NAMES
    # The ones that hold frames.
    assert set(SESSION_FIXTURES) < set(FRAME_FIXTURES) < set(FIXTURE_NAMES)
    assert [
        name
        for name in FIXTURE_NAMES
        if "frames" in json.loads((FIXTURES / name).read_text(encoding="utf-8"))
    ] == FRAME_FIXTURES
    assert len(FRAME_FIXTURES) == 6


@pytest.mark.parametrize("name", sorted(FIXTURE_FIELDS))
def test_fixture_fields(name: str) -> None:
    """A fixture says what it is, not where it was kept.

    It says when it was recorded too, but for the files that do not give it.
    """
    fixture = json.loads((FIXTURES / name).read_text(encoding="utf-8"))
    assert set(fixture) == FIXTURE_FIELDS[name]
    # The night's records were written after midnight, the workout's at noon.
    second_day = name in {
        "whoop5_night.json",
        "whoop5_night_records.json",
        "whoop5_workout.json",
    }
    # The second night's were written a day later.
    expected = "2026-12-24" if second_day else "2026-12-23"
    if name == "whoop5_night_2.json":
        expected = "2026-12-25"
    if name in FIXTURES_WITHOUT_TIMES:
        expected = None
    assert fixture.get("captured_date") == expected
    # No name of a source file, no path, no count of what was left out.
    assert not {"source", "file", "path", "left_out"} & set(fixture)
    for frame in fixture.get("frames", []):
        assert set(frame) <= {"ch", "dir", "hex", "ptype", "event", "phase", "t"}
        # A time is seconds from the start of a recording, not a time of day.
        assert 0 <= frame.get("t", 0) < 86400


@pytest.mark.parametrize("name", FIXTURES_WITHOUT_TIMES)
def test_fixture_without_times(name: str) -> None:
    """Nothing in it says on which day, or at what time of day, it was recorded."""
    text = (FIXTURES / name).read_text(encoding="utf-8")
    # No second of these years, no date and no time of day.
    assert not re.search(r"\b1[678]\d{8}", text)
    fixture = json.loads(text)
    told = json.dumps({key: fixture[key] for key in fixture if key != "records"})
    assert not re.search(r"\d-\d\d|\d:\d\d|20[12]\d", told)
    # The strap and its firmware, how many records there are, how long a letter
    # of the app's timeline stands for, and the made-up year.
    numbers = re.findall(r"(?<![A-Za-z0-9])\d(?:[\d.,:/-]*\d)?", fixture["description"])
    count = f"{len(fixture['records']):,}"
    assert set(numbers) <= {"5.0", "50.44.1.0", count, "30", "2000"}
    # And with a capital these words only: no weekday, no month and no name.
    known = "A|Another|D|Each|L|R|REM|The|UTC|Unix|WG50_r45|WHOOP"
    assert not re.findall(rf"\b(?!(?:{known})\b)[A-Z]\w*", fixture["description"])
    # Its seconds are Unix times on the first day of the year 2000.
    for second in (
        fixture["first_second"],
        fixture["app"]["sleep_start"],
        fixture["app"]["sleep_end"],
    ):
        assert 0 <= second - 946684800 < 86400
    # And the records are those of one night, counted from the first.
    assert fixture["records"][0][0] == 0
    assert fixture["records"][-1][0] < 12 * 3600


def test_fixture_fields_are_listed_for_every_fixture_but_the_service_table() -> None:
    assert set(FIXTURE_FIELDS) == set(FIXTURE_NAMES) - {"whoop5_powerpack_gatt.json"}
    # The PowerPack fixture is a list of services with their characteristics.
    table = json.loads((FIXTURES / "whoop5_powerpack_gatt.json").read_text())
    assert {tuple(sorted(service)) for service in table} == {("chars", "service")}
    assert {
        tuple(sorted(characteristic))
        for service in table
        for characteristic in service["chars"]
    } == {("handle", "props", "uuid", "val_hex", "val_txt")}


def test_repository_images_carry_no_metadata() -> None:
    """Screenshots and brand images have no text, time or EXIF chunks."""
    audit = _load_audit(ROOT)
    for folder in ("custom_components", "docs"):
        for image in sorted((ROOT / folder).rglob("*.png")):
            assert audit.check_png_clean(image) == [], image.name
        for image in sorted((ROOT / folder).rglob("*.jp*g")):
            assert audit.check_jpeg_clean(image) == [], image.name


# --- Fixtures hold placeholders only -----------------------------------------


@pytest.mark.parametrize("name", FIXTURE_NAMES)
def test_fixture_addresses_are_placeholders(name: str) -> None:
    text = (FIXTURES / name).read_text(encoding="utf-8")
    addresses = set(re.findall(r"(?i)\b(?:[0-9a-f]{2}[:-]){5}[0-9a-f]{2}\b", text))
    assert addresses <= {STRAP_ADDRESS, POWERPACK_ADDRESS}


@pytest.mark.parametrize("name", FIXTURE_NAMES)
def test_fixture_serial_numbers_are_placeholders(name: str) -> None:
    """In the text, and in the characters every run of hex stands for."""
    text = (FIXTURES / name).read_text(encoding="utf-8")
    decoded = [
        bytes.fromhex(run).decode("latin-1")
        for run in re.findall(r"(?i)(?<![0-9a-f])(?:[0-9a-f]{2}){5,}(?![0-9a-f])", text)
    ]
    found: set[str] = set()
    for part in (text, *decoded):
        # Whatever looks like a serial number once the placeholders are gone.
        rest = part.replace(POWERPACK_SERIAL, " ").replace(STRAP_SERIAL, " ")
        found.update(re.findall(r"5[A-Z]{1,2}[0-9]{7,9}", rest))
        found.update(re.findall(r"[A-Z][0-9][A-Z]{2}[0-9]{7}", rest))
    assert not found


@pytest.mark.parametrize("name", FIXTURE_NAMES)
def test_fixture_has_no_other_identifier(name: str) -> None:
    text = (FIXTURES / name).read_text(encoding="utf-8")
    uuids = re.findall(
        r"(?i)\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", text
    )
    # Bluetooth's own services and characteristics, and those of the PowerPack.
    assert all(
        uuid.endswith(("-0000-1000-8000-00805f9b34fb", "-6215-11ee-8c99-0242ac120002"))
        for uuid in uuids
    )
    assert "/" + "Users" not in text
    assert "/" + "home/" not in text
    assert "@" not in text


@pytest.mark.parametrize("name", SESSION_FIXTURES)
def test_strap_identifies_itself_with_the_placeholder(name: str) -> None:
    """What a strap says about itself when a session opens."""
    frames = json.loads((FIXTURES / name).read_text(encoding="utf-8"))["frames"]
    hellos = 0
    for frame in frames:
        packet = parse_frame(Generation.GEN5, bytes.fromhex(frame["hex"]))
        assert packet is not None
        reply = parse_reply(packet)
        if reply is None or reply.command != Command.GET_HELLO or not reply.ok:
            continue
        hello = parse_hello(reply)
        assert hello is not None
        assert hello.serial == STRAP_SERIAL
        # A second identifier of sixteen characters, replaced as well.
        assert reply.body[49:65] == b"0000000000000001"
        hellos += 1
    assert hellos


@pytest.mark.parametrize(
    ("name", "before", "after"),
    [
        ("whoop5_app_session.json", 11, 0),
        ("whoop5_app_session_excerpt.json", 1, 0),
        ("whoop5_evening_actions.json", 2, 2),
        ("whoop5_first_session.json", 1, 0),
    ],
)
def test_powerpack_is_named_by_its_placeholders(
    name: str, before: int, after: int
) -> None:
    """Wherever a frame names the PowerPack, its address is next to the name.

    Right before it, except in a PowerPack event frame: there the name is
    padded to sixteen bytes and the address follows.
    """
    frames = json.loads((FIXTURES / name).read_text(encoding="utf-8"))["frames"]
    found = {"before": 0, "after": 0}
    for frame in frames:
        raw = bytes.fromhex(frame["hex"])
        packet = parse_frame(Generation.GEN5, raw)
        assert packet is not None
        reply = parse_reply(packet)
        if reply is not None and reply.command == Command.GET_POWERPACK_INFO:
            info = parse_powerpack_info(reply)
            assert info is not None
            assert info.address == POWERPACK_ADDRESS
            assert info.serial == POWERPACK_NAME
        if POWERPACK_SERIAL.encode()[:4] not in raw:
            continue
        assert raw.count(POWERPACK_SERIAL.encode()[:4]) == 1
        at = raw.index(POWERPACK_SERIAL.encode()[:4]) - 2
        assert raw[at : at + 13] == POWERPACK_NAME.encode()
        if packet.packet_type == PacketType.PACK_EVENT:
            assert raw[at + 13 : at + 16] == bytes(3)
            assert raw[at + 16 : at + 22].hex() == POWERPACK_ADDRESS_HEX
            found["after"] += 1
        else:
            assert raw[at - 6 : at].hex() == POWERPACK_ADDRESS_HEX
            found["before"] += 1
    assert found == {"before": before, "after": after}


@pytest.mark.parametrize(
    ("name", "boot_events"),
    [
        ("whoop5_app_session.json", [62, 61]),
        ("whoop5_app_session_excerpt.json", [62, 61]),
        ("whoop5_evening_actions.json", [62, 61]),
        ("whoop5_first_session.json", []),
        ("whoop5_beat_intervals.json", []),
        ("whoop5_night_records.json", []),
    ],
)
def test_boot_events_hold_the_placeholder_address(
    name: str, boot_events: list[int]
) -> None:
    """The two events a strap stores when it starts carry its own address.

    It follows the serial number, with its last four bytes in reverse order.
    """
    frames = [
        frame for frame in _frames(name) if frame[8] == 48 and frame[10] in (61, 62)
    ]
    assert [frame[10] for frame in frames] == boot_events
    for frame in frames:
        assert frame[21:31] == STRAP_SERIAL.encode()
        assert frame[33:39].hex() == STRAP_ADDRESS_IN_STRAP_ORDER_HEX
        assert _in_strap_order(frame[33:39]).hex(":").upper() == STRAP_ADDRESS
        # The address is nowhere in the frame in its usual order.
        assert bytes.fromhex(STRAP_ADDRESS.replace(":", "")) not in frame
    # No other frame of the fixture holds the address in that order.
    assert sum(
        bytes.fromhex(STRAP_ADDRESS_IN_STRAP_ORDER_HEX) in frame
        for frame in _frames(name)
    ) == len(boot_events)


def test_strap_order_of_an_address() -> None:
    address = bytes.fromhex(STRAP_ADDRESS.replace(":", ""))
    assert _in_strap_order(address).hex() == "aabb010050cc"
    assert _in_strap_order(bytes(range(6))) == bytes([0, 1, 5, 4, 3, 2])
    # Put in that order twice, an address is itself again.
    assert _in_strap_order(_in_strap_order(address)) == address


@pytest.mark.parametrize(
    "name",
    [
        "whoop5_app_session.json",
        "whoop5_app_session_excerpt.json",
        "whoop5_evening_actions.json",
    ],
)
def test_event_112_is_emptied(name: str) -> None:
    """One more event of a strap that starts: its body is replaced by zeros."""
    frames = [frame for frame in _frames(name) if frame[8] == 48 and frame[10] == 112]
    assert len(frames) == 1
    (frame,) = frames
    assert len(frame) == 44
    assert parse_frame(Generation.GEN5, frame) is not None
    # The packet type, sequence, event number and time are kept.
    assert frame[8:12].hex() == "30017000"
    assert set(frame[21:-4]) == {0}


@pytest.mark.parametrize(
    ("name", "strap", "second", "powerpack"),
    [
        ("whoop5_app_session.json", 3, 1, 11),
        ("whoop5_app_session_excerpt.json", 3, 1, 1),
        ("whoop5_evening_actions.json", 3, 1, 4),
        ("whoop5_first_session.json", 3, 3, 1),
        # Live samples and stored records: no text at all.
        ("whoop5_beat_intervals.json", 0, 0, 0),
        ("whoop5_night_records.json", 0, 0, 0),
    ],
)
def test_frames_hold_no_text_but_the_placeholders(
    name: str, strap: int, second: int, powerpack: int
) -> None:
    """Seven letters or digits in a row, anywhere in a frame, are a placeholder."""
    found: dict[str, int] = {}
    for frame in _frames(name):
        for run in re.findall(rb"[0-9A-Za-z]{7,}", frame[8:-4]):
            found[run.decode()] = found.get(run.decode(), 0) + 1
    expected = {
        STRAP_SERIAL: strap,
        STRAP_SECOND_IDENTIFIER: second,
        POWERPACK_NAME: powerpack,
    }
    assert found == {text: count for text, count in expected.items() if count}


def test_blanked_frames_hold_spaces_only() -> None:
    """Console text and PowerPack events of the app session are blanked out."""
    session = json.loads((FIXTURES / "whoop5_app_session.json").read_text())
    assert session["blanked"] == {
        "console_text_frames": 1191,
        "powerpack_event_frames": 151,
    }
    blanked = {PacketType.CONSOLE_LOG: 0, PacketType.PACK_EVENT: 0}
    for frame in session["frames"]:
        packet = parse_frame(Generation.GEN5, bytes.fromhex(frame["hex"]))
        assert packet is not None
        if packet.packet_type in blanked:
            assert set(packet.content[2:]) == {0x20}
            blanked[packet.packet_type] += 1
    assert blanked == {PacketType.CONSOLE_LOG: 1191, PacketType.PACK_EVENT: 151}
    # The excerpt of the session has none of these frames.
    excerpt = json.loads((FIXTURES / "whoop5_app_session_excerpt.json").read_text())
    assert not [frame for frame in excerpt["frames"] if frame["ptype"] in (50, 54)]


def test_heart_rate_fixture_holds_measurements_only() -> None:
    """Times and notifications: nothing that names a device."""
    fixture = json.loads((FIXTURES / "whoop5_heart_rate_intervals.json").read_text())
    assert [section["name"] for section in fixture["sections"]] == [
        "consecutive_intervals",
        "at_rest",
        "no_reading",
    ]
    samples = 0
    for section in fixture["sections"]:
        assert set(section) == {"name", "what", "samples"}
        for sample in section["samples"]:
            assert set(sample) == {"t", "hex"}
            # Seconds from the start of the section, not a time of day.
            assert 0 <= sample["t"] < 120
            data = bytes.fromhex(sample["hex"])
            assert 2 <= len(data) <= 10
            assert parse_heart_rate_measurement(data) is not None
            samples += 1
    assert samples == 186


def test_other_fixtures_name_the_placeholders() -> None:
    first = json.loads((FIXTURES / "whoop5_first_session.json").read_text())
    assert first["dis_0x180a"]["serial_number"] == STRAP_SERIAL
    coexistence = json.loads((FIXTURES / "whoop5_coexistence_0x180d.json").read_text())
    assert coexistence["address"] == STRAP_ADDRESS
    advertisements = json.loads(
        (FIXTURES / "whoop5_esp32_advertisements.json").read_text()
    )["esp32_proxy_advertisements"]
    assert [advertisement["address"] for advertisement in advertisements] == [
        POWERPACK_ADDRESS,
        STRAP_ADDRESS,
        STRAP_ADDRESS,
    ]
    names = [
        POWERPACK_NAME.encode().hex(),
        STRAP_NAME.encode().hex(),
        STRAP_NAME.encode().hex(),
    ]
    for advertisement, name in zip(advertisements, names, strict=True):
        assert name in advertisement["raw_hex"]
    gatt = json.loads((FIXTURES / "whoop5_powerpack_gatt.json").read_text())
    serials = [
        characteristic["val_txt"]
        for service in gatt
        for characteristic in service["chars"]
        if characteristic["uuid"].startswith("00002a25")
    ]
    assert serials == [POWERPACK_SERIAL]


# --- The audit catches leaks -------------------------------------------------


@pytest.mark.parametrize(("name", "placeholder", "leak", "finding"), LEAKS)
def test_audit_fails_on_a_fixture_with_a_leak(
    name: str, placeholder: str, leak: str, finding: str, tmp_path: Path
) -> None:
    """A copy of a fixture with one identifier that is not a placeholder."""
    audit = _load_audit(tmp_path)
    leaked = _copy_of_fixture(tmp_path, name, placeholder, leak)
    issues = audit.check_text_file(leaked)
    assert any(finding in issue for issue in issues), issues
    # The audit as a whole fails on that tree.
    failures, checked = audit.audit()
    assert checked == 1
    assert any(finding in failure for failure in failures)


@pytest.mark.parametrize(
    ("name", "placeholder", "leak", "finding"),
    [
        leak
        for leak in LEAKS
        if leak.id
        in {
            "strap_serial",
            "strap_serial_inside_a_frame",
            "powerpack_serial_inside_an_advertisement",
            "address",
            "powerpack_address_inside_a_frame",
            "powerpack_address_inside_a_powerpack_event",
            "strap_address_inside_a_boot_event",
            "device_uuid",
            "home_directory",
        }
    ],
)
def test_audit_script_exits_with_an_error_on_a_leak(
    name: str, placeholder: str, leak: str, finding: str, tmp_path: Path
) -> None:
    """The script itself, run on a tree that holds the leaking fixture."""
    script = _copy_of_script(tmp_path)
    _copy_of_fixture(tmp_path, name, placeholder, leak)
    result = _run(script)
    assert result.returncode == 1
    assert "AUDIT FAILED" in result.stderr
    assert finding in result.stderr
    assert "AUDIT PASSED" not in result.stdout


def test_audit_script_passes_on_the_fixtures_as_they_are(tmp_path: Path) -> None:
    script = _copy_of_script(tmp_path)
    for name in FIXTURE_NAMES:
        _copy_of_fixture(tmp_path, name)
    result = _run(script)
    assert result.returncode == 0, result.stderr
    # The fixtures and the script itself.
    assert f"AUDIT PASSED: {len(FIXTURE_NAMES) + 1} files" in result.stdout


@pytest.mark.parametrize(
    ("line", "finding"),
    [
        pytest.param(LEAKED_ADDRESS, "Hardware address", id="address"),
        pytest.param(LEAKED_ADDRESS.lower(), "Hardware address", id="address_lower"),
        pytest.param(
            LEAKED_ADDRESS.replace(":", "-"), "Hardware address", id="address_hyphens"
        ),
        pytest.param(f"WHOOP {LEAKED_STRAP_SERIAL}", "Serial number", id="strap_name"),
        pytest.param(
            f"WB{LEAKED_POWERPACK_SERIAL}", "Serial number", id="powerpack_name"
        ),
        pytest.param(LEAKED_POWERPACK_SERIAL, "Serial number", id="powerpack_serial"),
        pytest.param(
            "aa0174000100" + f"WHOOP {LEAKED_STRAP_SERIAL}".encode().hex(),
            "Serial number inside a frame",
            id="serial_in_hex",
        ),
        pytest.param(
            " ".join(
                f"{byte:02x}" for byte in b"\xaa\x01\x00" + LEAKED_STRAP_SERIAL.encode()
            ),
            "Serial number inside a frame",
            id="serial_in_spaced_hex",
        ),
        pytest.param(
            ":".join(
                f"{byte:02X}" for byte in b"\xaa\x01\x00" + LEAKED_STRAP_SERIAL.encode()
            ),
            "Serial number inside a frame",
            id="serial_in_colon_separated_hex",
        ),
        pytest.param(
            LEAKED_SHORT_STRAP_SERIAL.encode().hex(),
            "Serial number inside a frame",
            id="serial_in_nine_bytes_of_hex",
        ),
        pytest.param(
            f'"val_hex": "{LEAKED_POWERPACK_SERIAL.encode().hex()}"',
            "Serial number inside a frame",
            id="powerpack_serial_in_eleven_bytes_of_hex",
        ),
        pytest.param(
            PLANTED_POWERPACK_REPLY.hex(),
            POWERPACK_ADDRESS_FINDING,
            id="powerpack_address_in_a_reply",
        ),
        pytest.param(
            " ".join(f"{byte:02X}" for byte in PLANTED_POWERPACK_REPLY),
            POWERPACK_ADDRESS_FINDING,
            id="powerpack_address_in_a_reply_of_spaced_hex",
        ),
        pytest.param(
            PLANTED_POWERPACK_READ_EVENT.hex(),
            POWERPACK_ADDRESS_FINDING,
            id="powerpack_address_in_an_event",
        ),
        pytest.param(
            PLANTED_POWERPACK_EVENT.hex(),
            POWERPACK_ADDRESS_FINDING,
            id="powerpack_address_in_a_powerpack_event",
        ),
        pytest.param(
            PLANTED_BOOT_EVENTS[0].hex(),
            STRAP_ADDRESS_FINDING,
            id="strap_address_in_boot_event_62",
        ),
        pytest.param(
            PLANTED_BOOT_EVENTS[1].hex(),
            STRAP_ADDRESS_FINDING,
            id="strap_address_in_boot_event_61",
        ),
        pytest.param(
            " ".join(f"{byte:02x}" for byte in PLANTED_BOOT_EVENTS[0]),
            STRAP_ADDRESS_FINDING,
            id="strap_address_in_a_boot_event_of_spaced_hex",
        ),
        pytest.param(
            f"peripheral {LEAKED_DEVICE_UUID}", "Device identifier", id="device_uuid"
        ),
        pytest.param(f"{LEAKED_HOME}/captures", "Local user home path", id="mac_home"),
        pytest.param(
            "/" + "home" + "/someone/captures", "Local user home path", id="linux_home"
        ),
        pytest.param(
            "C:" + "\\Users\\someone", "Local user home path", id="windows_home"
        ),
        pytest.param("host 192." + "168.1.20", "Private LAN", id="lan_address"),
        pytest.param("host 10." + "0.0.7", "Private LAN", id="lan_address_10"),
        pytest.param("host 100." + "101.102.103", "Tailscale", id="tailscale_address"),
        pytest.param("proxy at strap-proxy." + "local", "Local mDNS", id="mdns_name"),
        pytest.param("at 40.7128" + ", -74.0060", "Latitude/longitude", id="location"),
        pytest.param("-----BEGIN " + "PRIVATE KEY-----", "PEM", id="private_key"),
    ],
)
def test_audit_flags_a_line_with_a_leak(line: str, finding: str) -> None:
    audit = _load_audit(ROOT)
    issues = audit._check_line(f"seen: {line} ;")
    assert any(finding in issue for issue in issues), issues


@pytest.mark.parametrize(
    "line",
    [
        pytest.param(f"{STRAP_ADDRESS} {POWERPACK_ADDRESS}", id="addresses"),
        pytest.param(STRAP_ADDRESS.lower().replace(":", "-"), id="address_hyphens"),
        pytest.param(f"{STRAP_NAME} {STRAP_SERIAL}", id="strap_serial"),
        pytest.param(f"WHOOP {GEN4_STRAP_SERIAL}", id="generation_4_strap_serial"),
        pytest.param(f"{POWERPACK_NAME} {POWERPACK_SERIAL}", id="powerpack_serial"),
        pytest.param(POWERPACK_REPLY.hex(), id="powerpack_in_a_reply"),
        pytest.param(POWERPACK_READ_EVENT.hex(), id="powerpack_in_an_event"),
        pytest.param(POWERPACK_EVENT.hex(), id="powerpack_in_a_powerpack_event"),
        pytest.param(BOOT_EVENTS[0].hex(), id="boot_event_62"),
        pytest.param(BOOT_EVENTS[1].hex(), id="boot_event_61"),
        pytest.param(STRAP_SERIAL.encode()[:9].hex(), id="nine_bytes_of_hex"),
        pytest.param(POWERPACK_SERIAL.encode().hex(), id="eleven_bytes_of_hex"),
        pytest.param(
            "aa0174000100" + STRAP_NAME.encode().hex(), id="strap_serial_in_hex"
        ),
        pytest.param(
            "0201061107020012ac4202998cee111562010050110e09"
            + POWERPACK_NAME.encode().hex(),
            id="powerpack_advertisement",
        ),
        pytest.param("fd4b0001-cce1-4033-93ce-002d5875f58a", id="strap_service"),
        pytest.param("61080005-8d6d-82b8-614a-1c8cb0f8dcc6", id="generation_4_service"),
        pytest.param("11500007-6215-11ee-8c99-0242ac120002", id="powerpack_service"),
        pytest.param("0000180d-0000-1000-8000-00805f9b34fb", id="standard_service"),
        pytest.param("Home Assistant 2026.10.4, firmware 50.38.1.0", id="versions"),
        pytest.param("WHOOP (0001), WHOOP PowerPack (0001)", id="device_titles"),
        pytest.param("27.63 C, 70.8 %, 4124 mV, 1798065480", id="measurements"),
        pytest.param("aa0108000001e67123019101363e5c8d", id="command_frame"),
    ],
)
def test_audit_allows_placeholders(line: str) -> None:
    audit = _load_audit(ROOT)
    assert audit._check_line(line) == []
    assert audit._check_line(f"seen: {line} ;") == []


# --- Addresses inside strap frames -------------------------------------------


def test_frames_the_address_tests_start_from() -> None:
    """Recorded frames, each with a placeholder where a device put its address."""
    for frame in (POWERPACK_REPLY, POWERPACK_READ_EVENT, POWERPACK_EVENT, *BOOT_EVENTS):
        assert parse_frame(Generation.GEN5, frame) is not None
    assert [
        (frame[8], frame[10], len(frame))
        for frame in (
            POWERPACK_REPLY,
            POWERPACK_READ_EVENT,
            POWERPACK_EVENT,
            *BOOT_EVENTS,
        )
    ] == [(36, 151, 48), (48, 109, 52), (54, 20, 56), (48, 62, 52), (48, 61, 64)]
    name = POWERPACK_NAME.encode()
    placeholder = bytes.fromhex(POWERPACK_ADDRESS_HEX)
    # Where the name is, and on which side of it the address.
    assert POWERPACK_REPLY.index(name) == 21
    assert POWERPACK_REPLY[15:21] == placeholder
    assert POWERPACK_READ_EVENT.index(name) == 27
    assert POWERPACK_READ_EVENT[21:27] == placeholder
    assert POWERPACK_EVENT.index(name) == 22
    assert POWERPACK_EVENT[38:44] == placeholder
    # The planted copies verify too, and differ in the address only.
    for frame, planted in (
        (POWERPACK_REPLY, PLANTED_POWERPACK_REPLY),
        (POWERPACK_READ_EVENT, PLANTED_POWERPACK_READ_EVENT),
        (POWERPACK_EVENT, PLANTED_POWERPACK_EVENT),
        *zip(BOOT_EVENTS, PLANTED_BOOT_EVENTS, strict=True),
    ):
        assert parse_frame(Generation.GEN5, planted) is not None
        assert len(planted) == len(frame)
        assert planted[:8] == frame[:8]
        changed = [
            index
            for index in range(8, len(frame) - 4)
            if planted[index] != frame[index]
        ]
        assert len(changed) == 6
        assert changed == list(range(changed[0], changed[0] + 6))


@pytest.mark.parametrize(
    ("frame", "planted"),
    [
        (POWERPACK_REPLY, PLANTED_POWERPACK_REPLY),
        (POWERPACK_READ_EVENT, PLANTED_POWERPACK_READ_EVENT),
    ],
    ids=["reply_to_command_151", "event_109"],
)
def test_audit_checks_the_address_before_a_powerpack_name(
    frame: bytes, planted: bytes
) -> None:
    """In a reply and in an event the six bytes before the name are the address."""
    audit = _load_audit(ROOT)
    assert audit._check_frame(frame) == []
    assert audit._check_frame(planted) == [POWERPACK_ADDRESS_FINDING]
    assert audit._check_line(planted.hex()) == [POWERPACK_ADDRESS_FINDING]
    assert audit._check_line(f'{{"ch": "data", "hex": "{planted.hex()}"}}') == [
        POWERPACK_ADDRESS_FINDING
    ]
    # What follows the name is not read as an address in these frames.
    name = POWERPACK_NAME.encode()
    after = bytearray(frame)
    at = frame.index(name) + 16
    after[at : at + 6] = bytes.fromhex(LEAKED_ADDRESS_HEX)
    assert audit._check_frame(bytes(after)) == []


def test_audit_checks_the_address_after_the_name_in_a_powerpack_event() -> None:
    """A PowerPack event frame pads the name to 16 bytes; the address follows."""
    audit = _load_audit(ROOT)
    name = POWERPACK_NAME.encode()
    at = POWERPACK_EVENT.index(name)
    assert POWERPACK_EVENT[8] == PacketType.PACK_EVENT
    assert POWERPACK_EVENT[at + 13 : at + 16] == bytes(3)
    assert POWERPACK_EVENT[at + 16 : at + 22].hex() == POWERPACK_ADDRESS_HEX
    assert audit._check_frame(POWERPACK_EVENT) == []
    assert audit._check_frame(PLANTED_POWERPACK_EVENT) == [POWERPACK_ADDRESS_FINDING]
    assert audit._check_line(PLANTED_POWERPACK_EVENT.hex()) == [
        POWERPACK_ADDRESS_FINDING
    ]
    # The six bytes before the name are other fields here. They are no
    # placeholder, and they are not read as an address.
    before = ":".join(f"{byte:02x}" for byte in POWERPACK_EVENT[at - 6 : at])
    assert not audit._is_placeholder(before)
    planted_before = bytearray(POWERPACK_EVENT)
    planted_before[at - 6 : at] = bytes.fromhex(LEAKED_ADDRESS_HEX)
    assert audit._check_frame(bytes(planted_before)) == []


def test_audit_tells_a_powerpack_event_frame_by_its_packet_type() -> None:
    """The same bytes under another packet type: the address is looked for before."""
    audit = _load_audit(ROOT)
    relabelled = bytearray(PLANTED_POWERPACK_EVENT)
    relabelled[8] = PacketType.EVENT
    at = relabelled.index(POWERPACK_NAME.encode())
    before = ":".join(f"{byte:02x}" for byte in relabelled[at - 6 : at])
    assert audit._check_frame(bytes(relabelled)) == [
        f"PowerPack address inside a frame -> '{before}'"
    ]
    # And a reply relabelled as a PowerPack event: what follows the name there.
    relabelled = bytearray(PLANTED_POWERPACK_REPLY)
    relabelled[8] = PacketType.PACK_EVENT
    at = relabelled.index(POWERPACK_NAME.encode())
    after = ":".join(f"{byte:02x}" for byte in relabelled[at + 16 : at + 22])
    assert after != LEAKED_ADDRESS.lower()
    assert audit._check_frame(bytes(relabelled)) == [
        f"PowerPack address inside a frame -> '{after}'"
    ]


@pytest.mark.parametrize(
    "address",
    [
        STRAP_ADDRESS,
        POWERPACK_ADDRESS,
        "AA:BB:CC:50:00:09",
        # What a strap reports that has not met a PowerPack.
        ":".join(["00"] * 6),
    ],
    ids=["strap", "powerpack", "another_placeholder", "zeros"],
)
def test_audit_allows_a_placeholder_address_next_to_a_powerpack_name(
    address: str,
) -> None:
    audit = _load_audit(ROOT)
    for planted in (PLANTED_POWERPACK_REPLY, PLANTED_POWERPACK_EVENT):
        frame = _reframed(
            planted,
            bytes.fromhex(LEAKED_ADDRESS_HEX),
            bytes.fromhex(address.replace(":", "")),
        )
        assert audit._check_frame(frame) == []
        assert audit._check_line(frame.hex()) == []


@pytest.mark.parametrize("position", [0, 1, 2])
def test_audit_flags_an_address_that_is_almost_a_placeholder(position: int) -> None:
    """One bit in the first three bytes makes it the address of something else."""
    audit = _load_audit(ROOT)
    address = bytearray.fromhex(POWERPACK_ADDRESS_HEX)
    address[position] ^= 1
    changed = ":".join(f"{byte:02x}" for byte in address)
    assert changed[3 * position : 3 * position + 2] == ("ab", "ba", "cd")[position]
    for planted in (PLANTED_POWERPACK_REPLY, PLANTED_POWERPACK_EVENT):
        frame = _reframed(planted, bytes.fromhex(LEAKED_ADDRESS_HEX), bytes(address))
        assert audit._check_frame(frame) == [
            f"PowerPack address inside a frame -> '{changed}'"
        ]


def test_audit_reads_addresses_from_generation_5_strap_frames_only() -> None:
    """A frame starts with AA 01. Other data names a PowerPack next to other bytes."""
    audit = _load_audit(ROOT)
    for planted in (
        PLANTED_POWERPACK_REPLY,
        PLANTED_POWERPACK_EVENT,
        *PLANTED_BOOT_EVENTS,
    ):
        found = audit._check_frame(planted)
        assert found
        assert audit._check_frame(b"\x02" + planted[1:]) == []
        assert audit._check_frame(b"\xaa\x02" + planted[2:]) == []
        # With bytes before the frame, as in a dump of whole notifications,
        # and with a stray byte after them: the frame is found where it starts.
        assert audit._check_frame(b"\x1b\x0e\x00" + planted) == found
        assert audit._check_frame(b"\xaa\x1b\x0e\x00" + planted) == found
        # Two frames in one run: each finding is reported once.
        assert audit._check_frame(planted + planted) == found
    advertisement = bytes.fromhex("0201061107020012ac4202998cee111562010050110e09")
    assert audit._check_frame(advertisement + POWERPACK_NAME.encode()) == []
    assert audit._check_frame(b"") == []
    assert audit._check_frame(b"\xaa\x01") == []


def test_audit_skips_an_address_that_would_lie_outside_the_frame() -> None:
    audit = _load_audit(ROOT)
    name = POWERPACK_NAME.encode()
    leaked = bytes.fromhex(LEAKED_ADDRESS_HEX)
    # Fewer than six bytes before the name: there is no address before it.
    assert audit._check_frame(b"\xaa\x01" + leaked[:3] + name + bytes(8)) == []
    # With six bytes before it, they are read: the two that start a frame and
    # the first four of the planted address.
    read = f"aa:01:{LEAKED_ADDRESS.lower()[:11]}"
    assert audit._check_frame(b"\xaa\x01" + leaked[:4] + name + bytes(8)) == [
        f"PowerPack address inside a frame -> '{read}'"
    ]
    # A PowerPack event frame that ends before the address after its name.
    whole = PLANTED_POWERPACK_EVENT
    at = whole.index(name)
    assert audit._check_frame(whole[: at + 22]) == [POWERPACK_ADDRESS_FINDING]
    assert audit._check_frame(whole[: at + 21]) == []
    # Fewer than sixteen bytes are no frame.
    assert audit._check_frame(b"\xaa\x01" + name) == []


def test_audit_knows_a_powerpack_name_by_its_form() -> None:
    """WB, a letter, a digit, two letters and seven digits."""
    audit = _load_audit(ROOT)
    name = POWERPACK_NAME.encode()
    assert audit._check_frame(PLANTED_POWERPACK_REPLY) == [POWERPACK_ADDRESS_FINDING]
    for other in (
        b"WBB5CP000000\x00",
        b"WBB5C00000001",
        b"WB55CP0000001",
        b"XBB5CP0000001",
        b"wbb5cp0000001",
    ):
        assert len(other) == len(name)
        frame = _reframed(PLANTED_POWERPACK_REPLY, name, other)
        assert audit._check_frame(frame) == [], other


@pytest.mark.parametrize("number", [0, 1], ids=["event_62", "event_61"])
def test_audit_checks_the_strap_address_in_a_boot_event(number: int) -> None:
    """Frame bytes 33 to 38, put back in order, have to be a placeholder."""
    audit = _load_audit(ROOT)
    frame = BOOT_EVENTS[number]
    planted = PLANTED_BOOT_EVENTS[number]
    assert frame[33:39].hex() == STRAP_ADDRESS_IN_STRAP_ORDER_HEX
    assert planted[33:39].hex() == LEAKED_ADDRESS_IN_STRAP_ORDER_HEX
    assert audit._check_frame(frame) == []
    assert audit._check_line(frame.hex()) == []
    assert audit._check_frame(planted) == [STRAP_ADDRESS_FINDING]
    assert audit._check_line(planted.hex()) == [STRAP_ADDRESS_FINDING]
    assert audit._check_line(
        f'{{"t": 1.5, "ch": "data", "hex": "{planted.hex()}"}}'
    ) == [STRAP_ADDRESS_FINDING]


def test_audit_reads_a_boot_event_address_in_the_order_of_the_strap() -> None:
    """Written in its usual order there, an address reads as another one."""
    audit = _load_audit(ROOT)
    usual = _reframed(
        BOOT_EVENTS[0],
        bytes.fromhex(STRAP_ADDRESS_IN_STRAP_ORDER_HEX),
        bytes.fromhex(LEAKED_ADDRESS_HEX),
    )
    read = _in_strap_order(bytes.fromhex(LEAKED_ADDRESS_HEX)).hex(":")
    assert read != LEAKED_ADDRESS.lower()
    assert audit._check_frame(usual) == [
        f"Strap address inside a boot event -> '{read}'"
    ]
    # The placeholder in its usual order is no placeholder there either.
    usual = _reframed(
        BOOT_EVENTS[0],
        bytes.fromhex(STRAP_ADDRESS_IN_STRAP_ORDER_HEX),
        bytes.fromhex(STRAP_ADDRESS.replace(":", "")),
    )
    read = bytes.fromhex(STRAP_ADDRESS_IN_STRAP_ORDER_HEX).hex(":")
    assert audit._check_frame(usual) == [
        f"Strap address inside a boot event -> '{read}'"
    ]


@pytest.mark.parametrize(
    "address",
    [STRAP_ADDRESS, POWERPACK_ADDRESS, "AA:BB:CC:50:00:09", ":".join(["00"] * 6)],
    ids=["strap", "powerpack", "another_placeholder", "zeros"],
)
def test_audit_allows_a_placeholder_address_in_a_boot_event(address: str) -> None:
    audit = _load_audit(ROOT)
    for planted in PLANTED_BOOT_EVENTS:
        frame = _reframed(
            planted,
            bytes.fromhex(LEAKED_ADDRESS_IN_STRAP_ORDER_HEX),
            _in_strap_order(bytes.fromhex(address.replace(":", ""))),
        )
        assert audit._check_frame(frame) == []


def test_audit_looks_for_a_strap_address_in_boot_events_only() -> None:
    audit = _load_audit(ROOT)
    planted = PLANTED_BOOT_EVENTS[0]
    assert audit._check_frame(planted) == [STRAP_ADDRESS_FINDING]
    # The same bytes under another event number, and under another packet type.
    for number in (14, 60, 63, 109, 112):
        other = bytearray(planted)
        other[10] = number
        assert audit._check_frame(bytes(other)) == [], number
    for packet_type in (36, 47, 49, 54):
        other = bytearray(planted)
        other[8] = packet_type
        assert audit._check_frame(bytes(other)) == [], packet_type
    # A frame that ends before the address does is not read there.
    assert audit._check_frame(planted[:39]) == [STRAP_ADDRESS_FINDING]
    assert audit._check_frame(planted[:38]) == []


# --- Hex that stands for characters ------------------------------------------


def test_audit_decodes_hex_of_nine_bytes_and_more() -> None:
    """Nine bytes are the shortest serial number: a 5, a letter, seven digits."""
    audit = _load_audit(ROOT)
    assert len(LEAKED_SHORT_STRAP_SERIAL) == 9
    finding = f"Serial number inside a frame -> '{LEAKED_SHORT_STRAP_SERIAL}'"
    run = LEAKED_SHORT_STRAP_SERIAL.encode().hex()
    assert audit._check_line(run) == [finding]
    assert audit._check_line(f'"val_hex": "{run}"') == [finding]
    assert audit._check_line(run.upper()) == [finding]
    # As bytes with spaces or colons between them.
    spaced = " ".join(run[index : index + 2] for index in range(0, len(run), 2))
    assert audit._check_line(spaced) == [finding]
    # Ten, eleven and twelve bytes: one, two and three more before it.
    for extra in (1, 2, 3):
        assert audit._check_line("00" * extra + run) == [finding], extra


def test_audit_hex_run_starts_at_nine_bytes() -> None:
    audit = _load_audit(ROOT)
    assert audit.HEX_RUN_RE.fullmatch("5a" * 9)
    assert audit.HEX_RUN_RE.fullmatch("5A" * 40)
    assert not audit.HEX_RUN_RE.search("5a" * 8)
    assert audit.HEX_RUN_RE.findall(f"x {'5a' * 8} y {'6b' * 9} z") == ["6b" * 9]


def test_audit_finds_the_serial_number_characteristic_of_a_powerpack() -> None:
    """Eleven bytes, as the PowerPack fixture holds them."""
    audit = _load_audit(ROOT)
    placeholder = POWERPACK_SERIAL.encode().hex()
    assert len(placeholder) == 22
    assert f'"val_hex": "{placeholder}"' in (
        FIXTURES / "whoop5_powerpack_gatt.json"
    ).read_text(encoding="utf-8")
    assert audit._check_line(f'"val_hex": "{placeholder}"') == []
    leaked = LEAKED_POWERPACK_SERIAL.encode().hex()
    assert audit._check_line(f'"val_hex": "{leaked}"') == [
        f"Serial number inside a frame -> '{LEAKED_POWERPACK_SERIAL}'"
    ]


# --- Gaps the audit once had ---------------------------------------------------


@pytest.mark.parametrize("notation", ["text", "hex"])
def test_audit_flags_the_serial_number_of_a_generation_4_strap(notation: str) -> None:
    audit = _load_audit(ROOT)
    name = f"WHOOP {LEAKED_GEN4_STRAP_SERIAL}"
    frame = _strap_frame(bytes([48, 5, 15, 0]) + name.encode())
    line = name if notation == "text" else frame.hex()
    issues = audit._check_line(line)
    assert any("Serial number" in issue for issue in issues), issues


@pytest.mark.parametrize(
    ("before", "after"),
    [(b"1", b"\x00"), (b"\x00", b"A"), (b"z", b"\x00")],
    ids=["digit_before", "letter_after", "small_letter_before"],
)
def test_audit_finds_a_serial_number_next_to_a_byte_that_reads_as_text(
    before: bytes, after: bytes
) -> None:
    audit = _load_audit(ROOT)
    start = bytes([48, 5, 15, 0])
    serial = LEAKED_STRAP_SERIAL.encode()
    # Between two zero bytes the same serial number is found.
    assert audit._check_frame(_strap_frame(start + b"\x00" + serial + b"\x00")) == [
        f"Serial number inside a frame -> '{LEAKED_STRAP_SERIAL}'"
    ]
    assert audit._check_frame(_strap_frame(start + before + serial + after)) == [
        f"Serial number inside a frame -> '{LEAKED_STRAP_SERIAL}'"
    ]


def test_audit_reads_a_hex_run_with_a_stray_digit() -> None:
    """An odd number of digits: the frame is read with either end left off."""
    audit = _load_audit(ROOT)
    leaked = LEAKED_STRAP_SERIAL.encode().hex()
    finding = [f"Serial number inside a frame -> '{LEAKED_STRAP_SERIAL}'"]
    assert audit._check_line(f'"hex": "{leaked}"') == finding
    assert audit._check_line(f'"hex": "a{leaked}"') == finding
    assert audit._check_line(f'"hex": "{leaked}a"') == finding
    placeholder = b"5C00000001".hex()
    assert audit._check_line(f'"hex": "a{placeholder}"') == []


def test_audit_accepts_the_placeholder_serial_of_a_generation_4_strap() -> None:
    audit = _load_audit(ROOT)
    assert audit._check_line("WHOOP 4A0000001") == []
    assert audit._check_line(b"WHOOP 4A0000001".hex()) == []


def test_audit_reports_where_a_leak_is(tmp_path: Path) -> None:
    audit = _load_audit(tmp_path)
    notes = tmp_path / "docs" / "notes.md"
    notes.parent.mkdir()
    notes.write_text(f"harmless\n\nseen at {LEAKED_ADDRESS}\n")
    assert audit.check_text_file(notes) == [
        f"docs/notes.md:3: Hardware address -> '{LEAKED_ADDRESS}'"
    ]


def test_audit_reports_every_leak_of_a_line(tmp_path: Path) -> None:
    audit = _load_audit(tmp_path)
    notes = tmp_path / "notes.md"
    notes.write_text(f"{LEAKED_ADDRESS} WHOOP {LEAKED_STRAP_SERIAL} {LEAKED_HOME}\n")
    issues = audit.check_text_file(notes)
    assert len(issues) == 3
    assert {issue.split(" -> ")[0] for issue in issues} == {
        "notes.md:1: Hardware address",
        "notes.md:1: Serial number",
        "notes.md:1: Local user home path",
    }


# --- Values from a private list ----------------------------------------------


@pytest.mark.parametrize(
    "value",
    [
        pytest.param(LEAKED_ADDRESS, id="colons"),
        pytest.param(LEAKED_ADDRESS_HEX, id="hex_run"),
        pytest.param(LEAKED_ADDRESS.lower().replace(":", " "), id="spaced"),
        pytest.param(LEAKED_ADDRESS.replace(":", "-"), id="hyphens"),
        pytest.param("Someone Surname", id="name"),
        pytest.param("someone surname", id="name_lower"),
    ],
)
def test_audit_matches_private_values(tmp_path: Path, value: str) -> None:
    """A value from the private list is found in any common notation."""
    audit = _load_audit(tmp_path)
    audit.PRIVATE_VALUES.update({LEAKED_ADDRESS_HEX, "someone surname"})
    leaked = tmp_path / "notes.md"
    leaked.write_text(f"payload {value} end\n")
    issues = audit.check_text_file(leaked, check_generic=False)
    assert issues == ["notes.md:1: matched a private value"]


def test_audit_script_reads_the_private_list(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    script = _copy_of_script(tmp_path)
    (tmp_path / "notes.md").write_text("made by Someone Surname\n")
    assert _run(script).returncode == 0

    private = tmp_path_factory.mktemp("private") / "values.txt"
    private.write_text("someone surname\nabc\n\n")
    result = _run(script, "--private-values", str(private))
    assert result.returncode == 1
    assert "notes.md:1: matched a private value" in result.stderr


def test_audit_script_refuses_a_private_list_inside_the_repository(
    tmp_path: Path,
) -> None:
    script = _copy_of_script(tmp_path)
    private = tmp_path / "values.txt"
    private.write_text("someone surname\n")
    result = _run(script, "--private-values", str(private))
    assert result.returncode == 2
    assert "outside the repository" in result.stderr


# --- Files that may not be committed -----------------------------------------


@pytest.mark.parametrize(
    "name",
    [
        "capture.jsonl",
        "dump.pcap",
        "dump.pcapng",
        "trace.pklg",
        "trace.btsnoop",
        "firmware.bin",
        "strap.key",
        "x.pem",
        "CAPTURE.JSONL",
    ],
)
def test_audit_rejects_capture_and_key_files(tmp_path: Path, name: str) -> None:
    """Raw captures, firmware and key material may not be committed."""
    audit = _load_audit(tmp_path)
    (tmp_path / name).write_text("{}\n")
    failures, checked = audit.audit()
    assert checked == 1
    assert any("forbidden file extension" in failure for failure in failures)


def test_audit_rejects_local_scratch_files(tmp_path: Path) -> None:
    """Local notes are kept out by their name, whatever they hold."""
    audit = _load_audit(tmp_path)
    (tmp_path / ".local-notes.md").write_text("harmless\n")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / ".local-capture.txt").write_text("harmless\n")
    failures, checked = audit.audit()
    assert checked == 2
    assert sorted(failures) == [
        ".local-notes.md: local scratch file",
        "docs/.local-capture.txt: local scratch file",
    ]


def test_audit_rejects_a_file_named_as_a_secret(tmp_path: Path) -> None:
    audit = _load_audit(tmp_path)
    (tmp_path / "my_secrets.yaml").write_text("harmless: true\n")
    failures, _ = audit.audit()
    assert failures == ["my_secrets.yaml: file name contains 'secret'"]


@pytest.mark.parametrize("name", ["photo.webp", "photo.gif", "photo.heic"])
def test_audit_rejects_images_it_cannot_inspect(tmp_path: Path, name: str) -> None:
    audit = _load_audit(tmp_path)
    (tmp_path / name).write_bytes(b"\x00")
    failures, _ = audit.audit()
    assert failures == [f"{name}: use a metadata-free PNG or JPEG instead"]


@pytest.mark.parametrize("folder", [".venv", ".venv-min", "venv", "env", "__pycache__"])
def test_audit_skips_environments_and_caches(tmp_path: Path, folder: str) -> None:
    """Virtual environments and caches hold local paths and are not audited."""
    audit = _load_audit(tmp_path)
    (tmp_path / folder / "bin").mkdir(parents=True)
    (tmp_path / folder / "bin" / "activate").write_text(
        f"VIRTUAL_ENV={LEAKED_HOME}/project\n"
    )
    (tmp_path / "notes.md").write_text("harmless\n")
    failures, checked = audit.audit()
    assert failures == []
    assert checked == 1


def test_audit_checks_other_hidden_folders(tmp_path: Path) -> None:
    """A folder is not skipped merely because its name starts with a dot."""
    audit = _load_audit(tmp_path)
    (tmp_path / ".notes").mkdir()
    (tmp_path / ".notes" / "todo.md").write_text(f"{LEAKED_HOME}/x\n")
    failures, checked = audit.audit()
    assert checked == 1
    assert any("Local user home path" in failure for failure in failures)


def test_audit_flags_png_metadata(tmp_path: Path) -> None:
    """An image with text metadata is reported; one without is not."""
    pytest.importorskip("PIL")
    from PIL import Image  # noqa: PLC0415
    from PIL.PngImagePlugin import PngInfo  # noqa: PLC0415

    audit = _load_audit(tmp_path)
    info = PngInfo()
    info.add_text("Author", "someone")
    tagged = tmp_path / "tagged.png"
    Image.new("RGBA", (4, 4)).save(tagged, pnginfo=info)
    clean = tmp_path / "clean.png"
    Image.new("RGBA", (4, 4)).save(clean)

    assert any("tEXt" in issue for issue in audit.check_png_clean(tagged))
    assert audit.check_png_clean(clean) == []
    failures, checked = audit.audit()
    assert checked == 2
    assert failures == ["tagged.png: contains PNG tEXt metadata chunk"]


def test_audit_flags_a_file_that_is_no_image(tmp_path: Path) -> None:
    audit = _load_audit(tmp_path)
    (tmp_path / "icon.png").write_text("not an image\n")
    (tmp_path / "photo.jpg").write_text("not an image\n")
    failures, _ = audit.audit()
    assert sorted(failures) == [
        "icon.png: invalid PNG header",
        "photo.jpg: invalid JPEG header",
    ]
