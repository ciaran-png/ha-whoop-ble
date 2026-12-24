"""Diagnostics: what they tell about a device, and what they must not tell.

The diagnostics are fetched the way Home Assistant serves them for download.
The Bluetooth address and the serial number identify one device, and the
name and the title carry the end of the serial number: none of them may be
found anywhere in the text of a download. Nor may the address of the adapter
or proxy that hears the device, which an advertisement names as its source.

The download also holds the last packet of each kind a device sent, and a
strap sends its address, its serial number and those of its PowerPack in
several of them. The tests that look for what gets through use identifiers
that occur nowhere by chance. The tests of what the download holds use the
placeholders of the fixtures.
"""

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from http import HTTPStatus
import json
import re
import struct
from typing import Any

from bleak.exc import BleakError
import pytest

from custom_components.whoop_ble.const import (
    CONF_GENERATION,
    CONF_KIND,
    CONF_LIVE_HEART_RATE,
    CONF_MODE,
    CONF_SERIAL_TAIL,
    CONF_STORED_RECORDS,
    DOMAIN,
    Mode,
    StoredRecords,
)
from custom_components.whoop_ble.models import MAX_PACKET_KINDS, OTHER_PACKETS
from custom_components.whoop_ble.protocol import (
    Command,
    CommandResult,
    EventId,
    MetadataKind,
    PacketType,
    parse_frame,
    wrap_content,
)
from custom_components.whoop_ble.protocol.const import (
    UUID_BATTERY_SERVICE,
    UUID_DEVICE_INFORMATION_SERVICE,
    UUID_GEN5_DATA,
    UUID_GEN5_EVENTS,
    UUID_GEN5_REPLIES,
    UUID_GEN5_SERVICE,
    UUID_HEART_RATE_MEASUREMENT,
    UUID_HEART_RATE_SERVICE,
    UUID_POWERPACK_SERVICE,
    UUID_SERIAL_NUMBER,
)
from custom_components.whoop_ble.sleep import SleepSummary
from homeassistant.components import bluetooth
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from . import (
    POWERPACK_ADDRESS,
    POWERPACK_NAME,
    POWERPACK_TITLE,
    STRAP_ADDRESS,
    STRAP_NAME,
    STRAP_TITLE,
)
from .common import (
    POWERPACK_SERVICE_INFO,
    STRAP_BROADCAST_SERVICE_INFO,
    STRAP_SERVICE_INFO,
    inject_service_info,
    make_service_info,
    powerpack_entry,
    setup_entry,
    strap_entry,
    wait_for,
)
from .helpers import (
    ClientSessionGenerator,
    MockConfigEntry,
    get_diagnostics_for_config_entry,
)
from .sim import (
    G5,
    Batch,
    FakeClient,
    SimDevice,
    SimNetwork,
    SimPowerPack,
    SimStrap,
    event_content,
    hello_body,
    live_heart_rate_content,
    load_fixture,
    marker_content,
    record_content,
    reply_content,
    token,
)

REDACTED = "**REDACTED**"
# What a byte that was taken out of a packet reads as.
HIDDEN = "**"

STRAP_SERIAL = "5C00000001"
# The serial number a PowerPack reports is its name without the first two
# characters.
POWERPACK_SERIAL = "B5CP0000001"
SERIAL_TAIL = "0001"
# A Bluetooth proxy, by the address it reports as the source of what it hears.
PROXY_ADDRESS = "AA:BB:CC:50:00:08"

# When the stored record of the standalone strap was written.
RECORDED = 1798065000
# An event number no meaning is known for.
UNKNOWN_EVENT = 200
# Bytes between two identifiers that are part of none.
GAP = bytes.fromhex("eeee")

_TIME_STAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?\+00:00")


@dataclass(frozen=True)
class Identity:
    """What identifies one device."""

    address: str
    # As the device itself tells it, and the name it advertises.
    serial: str
    name: str
    title: str
    tail: str

    @property
    def raw_address(self) -> bytes:
        """Return the address as the six bytes it is."""
        return bytes.fromhex(self.address.replace(":", ""))


def strap_order(address: bytes) -> bytes:
    """Return an address the way a strap stores its own.

    The first two bytes in order, the other four reversed.
    """
    return address[:2] + address[:1:-1]


PLACEHOLDER_STRAP = Identity(
    STRAP_ADDRESS, STRAP_SERIAL, STRAP_NAME, STRAP_TITLE, SERIAL_TAIL
)
PLACEHOLDER_POWERPACK = Identity(
    POWERPACK_ADDRESS, POWERPACK_SERIAL, POWERPACK_NAME, POWERPACK_TITLE, SERIAL_TAIL
)
# Identifiers of the form real ones have, for the tests that look for what
# gets into a download. Each is written in two parts: the audit of this
# repository looks for values of this form in every file.
LEAKY_STRAP = Identity(
    address="D4:3A:2C" + ":11:22:33",
    serial="5C" + "12345678",
    name="WHOOP 5C" + "12345678",
    title="WHOOP (5678)",
    tail="5678",
)
LEAKY_POWERPACK = Identity(
    address="D4:3A:2C" + ":44:55:66",
    serial="B5CP" + "1234567",
    name="WBB5CP" + "1234567",
    title="WHOOP PowerPack (4567)",
    tail="4567",
)
LEAKY_PROXY = "D4:3A:2C" + ":77:88:99"
# Sixteen characters of text, as every recorded opening reply holds after
# the serial number.
SECOND_TEXT = b"9081726354453627"


def traces_of(identity: Identity) -> dict[str, str]:
    """Return every form a device has been seen in, each in lower case.

    Its address as bytes in the three orders a packet holds it in, and its
    address, serial number, name and title as text and as the bytes of their
    characters. The end of the serial number is looked for where it stands
    by the name, and as bytes.
    """
    raw = identity.raw_address
    texts = {
        "address": identity.address,
        "address in lower case": identity.address.lower(),
        "serial number": identity.serial,
        "name": identity.name,
        "title": identity.title,
    }
    traces = {
        "address with hyphens": identity.address.replace(":", "-"),
        "address bytes in order": raw.hex(),
        "address bytes reversed": raw[::-1].hex(),
        "address bytes in strap order": strap_order(raw).hex(),
        "end of the serial number by the name": f"({identity.tail})",
        "end of the serial number as bytes": identity.tail.encode().hex(),
    }
    for what, text in texts.items():
        traces[what] = text
        traces[f"{what} as bytes"] = text.encode().hex()
    return {what: trace.lower() for what, trace in traces.items()}


def _texts(node: Any) -> Iterator[str]:
    """Yield every key and every text value of a JSON document."""
    if isinstance(node, dict):
        for key, value in node.items():
            yield key
            yield from _texts(value)
    elif isinstance(node, list):
        for item in node:
            yield from _texts(item)
    elif isinstance(node, str):
        yield node


def leaks(
    document: Any, *identities: Identity, sources: tuple[str, ...] = ()
) -> set[str]:
    """Return what in a JSON document tells one of the devices from another.

    Each identifier is looked for in the whole text in every form it has,
    whatever the case. The bare end of a serial number is four characters
    that occur by chance, in the hex of a packet or in a time stamp: it is
    looked for as a value of its own.
    """
    text = json.dumps(document).lower()
    found = {
        f"{what} of {identity.title}"
        for identity in identities
        for what, trace in traces_of(identity).items()
        if trace in text
    }
    values = set(_texts(document))
    found |= {
        f"end of the serial number of {identity.title}"
        for identity in identities
        if identity.tail in values
    }
    for source in sources:
        raw = bytes.fromhex(source.replace(":", ""))
        forms = (source, source.replace(":", "-"), raw.hex(), raw[::-1].hex())
        if any(form.lower() in text for form in forms):
            found.add(f"address of the scanner {source}")
    return found


def services_of(device: SimDevice) -> list[dict[str, Any]]:
    """Return the service table of a simulated device as a download lists it."""
    return [
        {
            "uuid": service,
            "characteristics": [
                {"uuid": characteristic, "properties": ["read"]}
                for characteristic in characteristics
            ],
        }
        for service, characteristics in device.service_table().items()
    ]


def as_received(content: bytes) -> bytes:
    """Return the content of a packet as it arrives: padded to four bytes."""
    packet = parse_frame(G5, wrap_content(G5, content))
    assert packet is not None
    return packet.content


def with_hidden(data: bytes, *hidden: bytes) -> str:
    """Return bytes as a download shows them when ``hidden`` is taken out."""
    blanked = bytearray(len(data))
    for value in hidden:
        start = data.find(value)
        assert start >= 0, value
        while start >= 0:
            blanked[start : start + len(value)] = b"\x01" * len(value)
            start = data.find(value, start + 1)
    return "".join(
        HIDDEN if blanked[index] else f"{byte:02x}" for index, byte in enumerate(data)
    )


def shown(content: bytes, *hidden: bytes) -> str:
    """Return a packet as a download shows it, with the given values hidden."""
    return with_hidden(as_received(content), *hidden)


def unredacted(entry: MockConfigEntry) -> Any:
    """Return what the diagnostics are made from, as JSON."""
    source = {"entry": entry.as_dict(), "device": entry.runtime_data.diagnostics()}
    return json.loads(json.dumps(source, default=str))


def assert_entry_redacted(diagnostics: dict[str, Any], kind: str) -> None:
    """Check the entry: there, with everything that identifies it blanked."""
    entry = diagnostics["entry"]
    assert entry["domain"] == DOMAIN
    assert entry["title"] == REDACTED
    assert entry["unique_id"] == REDACTED
    assert entry["data"]["kind"] == kind
    assert entry["data"]["serial_tail"] == REDACTED
    state = diagnostics["device"]["state"]
    assert state["address"] == REDACTED
    assert state["name"] == REDACTED
    assert state["serial"] == REDACTED
    assert json.loads(json.dumps(diagnostics)) == diagnostics


async def download(
    hass: HomeAssistant, hass_client: ClientSessionGenerator, entry: MockConfigEntry
) -> dict[str, Any]:
    """Return the whole file Home Assistant hands out for an entry."""
    assert await async_setup_component(hass, "diagnostics", {})
    client = await hass_client()
    response = await client.get(f"/api/diagnostics/config_entry/{entry.entry_id}")
    assert response.status == HTTPStatus.OK
    return await response.json()


# --- What a download holds ----------------------------------------------------


async def test_broadcast_strap(
    hass: HomeAssistant, network: SimNetwork, hass_client: ClientSessionGenerator
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    inject_service_info(hass, STRAP_BROADCAST_SERVICE_INFO)
    entry = strap_entry()
    await setup_entry(hass, entry)
    await wait_for(lambda: entry.runtime_data.state.connected)
    for heart_rate in (95, 96, 97):
        strap.send_heart_rate_measurement(heart_rate, (1024,))
    strap.send_battery_level(86)

    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    services = diagnostics["device"].pop("services")
    assert [service["uuid"] for service in services] == [
        UUID_GEN5_SERVICE,
        UUID_BATTERY_SERVICE,
        UUID_DEVICE_INFORMATION_SERVICE,
        UUID_HEART_RATE_SERVICE,
    ]
    assert services == services_of(strap)
    assert services[3] == {
        "uuid": UUID_HEART_RATE_SERVICE,
        "characteristics": [
            {"uuid": UUID_HEART_RATE_MEASUREMENT, "properties": ["read"]}
        ],
    }
    assert diagnostics["device"] == {
        "state": {
            "address": REDACTED,
            "kind": "strap",
            "name": REDACTED,
            "generation": 5,
            "model": "5.0",
            "serial": REDACTED,
            "hardware_version": "WG50_r45",
            "firmware_version": "50.38.1.0",
            "rssi": -60,
            "in_range": True,
            "connected": True,
            "heart_rate_service": True,
            "heart_rate": 97,
            "hrv_rmssd": None,
            "rr_interval": 1000,
            "battery": 86.0,
            "battery_voltage": None,
            "worn": None,
            "charging": None,
            "powerpack_attached": None,
            "skin_temperature": None,
            "steps": None,
            "activity": None,
            "movement": None,
            "rest_state": None,
            "blood_oxygen": None,
            "blood_oxygen_at": None,
            "sleep_stage": None,
            "last_sleep": False,
            "last_record": None,
            "last_sync": None,
            "counters": {"sessions": 1, "heart_rate_samples": 3},
        },
        "mode": "broadcast",
        "stored_records": "keep",
        "live_heart_rate": True,
        "link": None,
        "data_range": None,
        "powerpack": None,
        # The last Heart Rate Measurement as it was notified: the flag that
        # says intervals follow, 97 beats a minute, one interval of 1024
        # 1/1024 s.
        "packets": {"heart_rate_measurement": {"count": 3, "hex": "10610004"}},
    }
    assert diagnostics["advertisement"] == {
        "rssi": -60,
        "source": REDACTED,
        "connectable": True,
        "service_uuids": [UUID_HEART_RATE_SERVICE],
        "manufacturer_ids": [],
        "service_data_uuids": [],
        "has_name": True,
    }
    assert diagnostics["entry"]["options"] == {"mode": "broadcast"}
    assert diagnostics["entry"]["data"]["generation"] == 5
    assert_entry_redacted(diagnostics, "strap")

    assert leaks(diagnostics, PLACEHOLDER_STRAP) == set()
    # The same search finds the strap in what the diagnostics are made from.
    assert leaks(unredacted(entry), PLACEHOLDER_STRAP) == {
        f"address of {STRAP_TITLE}",
        f"address in lower case of {STRAP_TITLE}",
        f"serial number of {STRAP_TITLE}",
        f"title of {STRAP_TITLE}",
        f"end of the serial number by the name of {STRAP_TITLE}",
        f"end of the serial number of {STRAP_TITLE}",
    }

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert strap.commands == []


async def test_standalone_strap(
    hass: HomeAssistant, network: SimNetwork, hass_client: ClientSessionGenerator
) -> None:
    strap = SimStrap(STRAP_ADDRESS)
    record = record_content(
        RECORDED, steps=1234, skin_raw=3310, activity=1, movement=0.25
    )
    strap.batches.append(Batch(token(314), [record]))
    network.add(strap)
    inject_service_info(hass, STRAP_SERVICE_INFO)
    entry = strap_entry(
        mode=Mode.STANDALONE, stored_records=StoredRecords.READ_AND_CLEAR
    )
    await setup_entry(hass, entry)
    await wait_for(lambda: entry.runtime_data.state.last_sync is not None)
    strap.send_live_heart_rate(64)
    strap.send_event(EventId.BATTERY_LEVEL, RECORDED + 60, battery_tenths=655)
    # What the strap answered when it was asked where its stored records
    # start and end, while it still held one batch.
    data_range = bytearray(65)
    data_range[0] = 1
    struct.pack_into("<III", data_range, 5, 313, 314, 313)
    struct.pack_into("<II", data_range, 21, 131072, 1)

    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    last_sync = diagnostics["device"]["state"].pop("last_sync")
    assert _TIME_STAMP.fullmatch(last_sync)
    assert diagnostics["device"].pop("services") == services_of(strap)
    # The last packet of each kind, by the characteristic it arrived on, its
    # type and what tells kinds of that type apart. The session sent ten
    # commands, numbered from 1: the response to each names its number.
    success = CommandResult.SUCCESS
    assert diagnostics["device"].pop("packets") == {
        # Revision 3 rejected, revision 1 pending and then answered: of the
        # answer, everything but the ten characters of the serial number.
        "replies/36/145": {
            "count": 3,
            "hex": shown(
                reply_content(145, 2, success, hello_body(871, STRAP_SERIAL)),
                STRAP_SERIAL.encode(),
            ),
        },
        "replies/36/10": {
            "count": 1,
            "hex": shown(reply_content(10, 3, success, bytes(3))),
        },
        "replies/36/84": {
            "count": 1,
            "hex": shown(reply_content(84, 4, success, bytes([1, 0, 255, 1]))),
        },
        # The response that names the PowerPack is counted, not kept.
        "replies/36/151": {"count": 1, "hex": None},
        "replies/36/48": {
            "count": 1,
            "hex": shown(reply_content(48, 6, success, bytes(3))),
        },
        "replies/36/3": {
            "count": 1,
            "hex": shown(reply_content(3, 7, success, bytes(3))),
        },
        # Pending first, then answered.
        "replies/36/34": {
            "count": 2,
            "hex": shown(reply_content(34, 8, success, bytes(data_range))),
        },
        "replies/36/22": {
            "count": 1,
            "hex": shown(reply_content(22, 9, success, bytes([11, 0, 0]))),
        },
        "replies/36/23": {
            "count": 1,
            "hex": shown(reply_content(23, 10, success, bytes(3))),
        },
        "data/49/1": {
            "count": 1,
            "hex": shown(marker_content(MetadataKind.BATCH_START)),
        },
        "data/47/18": {"count": 1, "hex": shown(record)},
        "data/49/2": {
            "count": 1,
            "hex": shown(marker_content(MetadataKind.BATCH_END, token=token(314))),
        },
        "data/49/3": {"count": 1, "hex": shown(marker_content(MetadataKind.COMPLETE))},
        "data/40": {"count": 1, "hex": shown(live_heart_rate_content(64))},
        "events/48/3": {
            "count": 1,
            "hex": shown(
                event_content(EventId.BATTERY_LEVEL, RECORDED + 60, battery_tenths=655)
            ),
        },
    }
    assert diagnostics["device"] == {
        "state": {
            "address": REDACTED,
            "kind": "strap",
            "name": REDACTED,
            "generation": 5,
            "model": "5.0",
            "serial": REDACTED,
            "hardware_version": "WG50_r45",
            "firmware_version": "50.38.1.0",
            "rssi": -60,
            "in_range": True,
            "connected": True,
            "heart_rate_service": None,
            "heart_rate": 64,
            "hrv_rmssd": None,
            "rr_interval": None,
            "battery": 65.5,
            "battery_voltage": 4.124,
            "worn": True,
            "charging": None,
            "powerpack_attached": None,
            "skin_temperature": 33.1,
            "steps": 1234,
            "activity": "walk",
            "movement": 0.25,
            "rest_state": "wake",
            "blood_oxygen": None,
            "blood_oxygen_at": None,
            "sleep_stage": None,
            "last_sleep": False,
            "last_record": "2026-12-23T22:30:00+00:00",
            "counters": {
                "sessions": 1,
                "history_records": 1,
                "history_batches": 1,
                "heart_rate_samples": 1,
            },
        },
        "mode": "standalone",
        "stored_records": "read_and_clear",
        "live_heart_rate": True,
        "link": {"dropped_bytes": 0, "rejected_frames": 0, "unmatched_replies": 0},
        "data_range": {
            "read_page": 313,
            "write_page": 314,
            "trim_page": 313,
            "capacity_pages": 131072,
            "estimated_records": 1,
            "last_written": 0,
        },
        "powerpack": {
            "present": True,
            "address": REDACTED,
            "serial": REDACTED,
            "raw_charge": 33,
        },
    }
    assert diagnostics["advertisement"] == {
        "rssi": -60,
        "source": REDACTED,
        "connectable": True,
        "service_uuids": [UUID_GEN5_SERVICE],
        "manufacturer_ids": [],
        "service_data_uuids": [],
        "has_name": True,
    }
    assert diagnostics["entry"]["options"] == {
        "mode": "standalone",
        "stored_records": "read_and_clear",
        "live_heart_rate": True,
    }
    assert_entry_redacted(diagnostics, "strap")

    assert leaks(diagnostics, PLACEHOLDER_STRAP, PLACEHOLDER_POWERPACK) == set()
    # The same search finds them in what the diagnostics are made from: the
    # strap's own, and those of the PowerPack the strap knows.
    assert leaks(unredacted(entry), PLACEHOLDER_STRAP, PLACEHOLDER_POWERPACK) >= {
        f"address of {STRAP_TITLE}",
        f"serial number of {STRAP_TITLE}",
        f"title of {STRAP_TITLE}",
        f"end of the serial number of {STRAP_TITLE}",
        f"address of {POWERPACK_TITLE}",
        f"serial number of {POWERPACK_TITLE}",
        f"name of {POWERPACK_TITLE}",
    }

    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_powerpack(
    hass: HomeAssistant, network: SimNetwork, hass_client: ClientSessionGenerator
) -> None:
    pack = network.add(SimPowerPack(POWERPACK_ADDRESS))
    inject_service_info(hass, POWERPACK_SERVICE_INFO)
    entry = powerpack_entry()
    await setup_entry(hass, entry)
    state = entry.runtime_data.state
    await wait_for(lambda: state.counters.get("sessions") == 1 and not state.connected)

    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    last_sync = diagnostics["device"]["state"].pop("last_sync")
    assert _TIME_STAMP.fullmatch(last_sync)
    services = diagnostics["device"].pop("services")
    assert [service["uuid"] for service in services] == [
        UUID_BATTERY_SERVICE,
        UUID_DEVICE_INFORMATION_SERVICE,
        UUID_POWERPACK_SERVICE,
    ]
    assert services == services_of(pack)
    assert diagnostics["device"] == {
        "state": {
            "address": REDACTED,
            "kind": "powerpack",
            "name": REDACTED,
            "generation": None,
            "model": "Wireless PowerPack",
            "serial": REDACTED,
            "hardware_version": "16",
            "firmware_version": "3.30.7.0",
            "rssi": -60,
            "in_range": True,
            "connected": False,
            "heart_rate_service": None,
            "heart_rate": None,
            "hrv_rmssd": None,
            "rr_interval": None,
            "battery": 3.0,
            "battery_voltage": None,
            "worn": None,
            "charging": None,
            "powerpack_attached": None,
            "skin_temperature": None,
            "steps": None,
            "activity": None,
            "movement": None,
            "rest_state": None,
            "blood_oxygen": None,
            "blood_oxygen_at": None,
            "sleep_stage": None,
            "last_sleep": False,
            "last_record": None,
            "counters": {"sessions": 1},
        },
        "mode": "broadcast",
        "stored_records": "keep",
        "live_heart_rate": True,
        "link": None,
        "data_range": None,
        "powerpack": None,
        # A PowerPack is read, not listened to: no packet of it is kept.
        "packets": {},
    }
    assert diagnostics["advertisement"] == {
        "rssi": -60,
        "source": REDACTED,
        "connectable": True,
        "service_uuids": [UUID_POWERPACK_SERVICE],
        "manufacturer_ids": [],
        "service_data_uuids": [],
        "has_name": True,
    }
    assert diagnostics["entry"]["options"] == {}
    assert diagnostics["entry"]["data"]["generation"] is None
    assert_entry_redacted(diagnostics, "powerpack")

    assert leaks(diagnostics, PLACEHOLDER_POWERPACK) == set()
    # The same search finds it in what the diagnostics are made from.
    assert leaks(unredacted(entry), PLACEHOLDER_POWERPACK) == {
        f"address of {POWERPACK_TITLE}",
        f"address in lower case of {POWERPACK_TITLE}",
        f"serial number of {POWERPACK_TITLE}",
        f"title of {POWERPACK_TITLE}",
        f"end of the serial number by the name of {POWERPACK_TITLE}",
        f"end of the serial number of {POWERPACK_TITLE}",
    }

    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_strap_heard_by_a_proxy(
    hass: HomeAssistant, network: SimNetwork, hass_client: ClientSessionGenerator
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    info = make_service_info(
        service_uuids=[UUID_HEART_RATE_SERVICE], rssi=-71, source=PROXY_ADDRESS
    )
    # What rides along in an advertisement can name the device. The download
    # tells which kinds of data there are, not the data.
    info.manufacturer_data[0x0A3F] = PLACEHOLDER_STRAP.raw_address
    info.manufacturer_data[0x004C] = b"\x10\x05"
    info.service_data[UUID_HEART_RATE_SERVICE] = STRAP_SERIAL.encode()
    inject_service_info(hass, info)
    entry = strap_entry()
    await setup_entry(hass, entry)
    await wait_for(lambda: entry.runtime_data.state.connected)
    heard = bluetooth.async_last_service_info(hass, STRAP_ADDRESS, connectable=True)
    assert heard.source == PROXY_ADDRESS
    assert heard.manufacturer_data[0x0A3F] == PLACEHOLDER_STRAP.raw_address

    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    # How the strap is received is told. By which proxy is not: its address
    # identifies a device in the user's home.
    assert diagnostics["advertisement"] == {
        "rssi": -71,
        "source": REDACTED,
        "connectable": True,
        "service_uuids": [UUID_HEART_RATE_SERVICE],
        "manufacturer_ids": [0x004C, 0x0A3F],
        "service_data_uuids": [UUID_HEART_RATE_SERVICE],
        "has_name": True,
    }
    assert diagnostics["device"]["state"]["rssi"] == -71
    assert leaks(diagnostics, PLACEHOLDER_STRAP, sources=(PROXY_ADDRESS,)) == set()
    # The same search finds the address in what the advertisement holds.
    assert leaks({"source": heard.source}, sources=(PROXY_ADDRESS,)) == {
        f"address of the scanner {PROXY_ADDRESS}"
    }

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert strap.commands == []


async def test_device_that_is_not_heard(
    hass: HomeAssistant, network: SimNetwork, hass_client: ClientSessionGenerator
) -> None:
    entry = strap_entry()
    await setup_entry(hass, entry)

    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    assert diagnostics["advertisement"] is None
    state = diagnostics["device"]["state"]
    assert state["in_range"] is False
    assert state["connected"] is False
    assert state["rssi"] is None
    assert state["model"] is None
    # Nothing was read: there is no serial number to blank yet.
    assert state["serial"] is None
    assert state["counters"] == {}
    assert diagnostics["device"]["mode"] == "broadcast"
    # Never connected to: no service table, and no packet.
    assert diagnostics["device"]["services"] is None
    assert diagnostics["device"]["packets"] == {}
    assert diagnostics["entry"]["title"] == REDACTED
    assert diagnostics["entry"]["unique_id"] == REDACTED
    assert leaks(diagnostics, PLACEHOLDER_STRAP) == set()

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert network.attempts == 0


# --- The packets and the service table a download keeps ---------------------------


async def test_packets_and_services_outlast_a_session(
    hass: HomeAssistant, network: SimNetwork, hass_client: ClientSessionGenerator
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    inject_service_info(hass, STRAP_BROADCAST_SERVICE_INFO)
    entry = strap_entry()
    await setup_entry(hass, entry)
    coordinator = entry.runtime_data
    await wait_for(lambda: coordinator.state.connected)
    for heart_rate in (95, 96, 97):
        strap.send_heart_rate_measurement(heart_rate)

    # The strap goes out of reach. What it sent is still there to download.
    strap.refuse_connections = True
    strap.drop()
    await wait_for(lambda: not coordinator.state.connected)
    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)
    assert diagnostics["device"]["state"]["connected"] is False
    assert diagnostics["device"]["packets"] == {
        "heart_rate_measurement": {"count": 3, "hex": "0061"}
    }
    assert diagnostics["device"]["services"] == services_of(strap)

    # Back in reach without its heart rate service: the table is the one of
    # this connection.
    strap.heart_rate_broadcast = False
    strap.refuse_connections = False
    await wait_for(lambda: coordinator.state.heart_rate_service is False)
    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)
    assert [service["uuid"] for service in diagnostics["device"]["services"]] == [
        UUID_GEN5_SERVICE,
        UUID_BATTERY_SERVICE,
        UUID_DEVICE_INFORMATION_SERVICE,
    ]
    assert diagnostics["device"]["packets"]["heart_rate_measurement"]["count"] == 3

    # With the service again, the count goes on where it was.
    strap.heart_rate_broadcast = True
    await wait_for(lambda: coordinator.state.connected)
    strap.send_heart_rate_measurement(98, (1024,))
    strap.send_heart_rate_measurement(99, (1075, 1024))

    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)
    assert diagnostics["device"]["packets"] == {
        "heart_rate_measurement": {"count": 5, "hex": "106333040004"}
    }
    assert diagnostics["device"]["services"] == services_of(strap)

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert strap.commands == []


async def test_packets_of_a_standalone_strap_add_up_over_sessions(
    hass: HomeAssistant, network: SimNetwork, hass_client: ClientSessionGenerator
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    inject_service_info(hass, STRAP_SERVICE_INFO)
    entry = strap_entry(mode=Mode.STANDALONE, stored_records=StoredRecords.KEEP)
    await setup_entry(hass, entry)
    coordinator = entry.runtime_data
    await wait_for(lambda: coordinator.state.connected)
    strap.send_live_heart_rate(64)
    strap.send_event(UNKNOWN_EVENT, RECORDED)
    strap.send(UUID_GEN5_DATA, event_content(UNKNOWN_EVENT, RECORDED))

    def counts(diagnostics: dict[str, Any]) -> dict[str, int]:
        return {
            kind: seen["count"]
            for kind, seen in diagnostics["device"]["packets"].items()
        }

    # One session: each command answered once, the opening one three times.
    # The same event pushed and stored is two kinds.
    one_session = {
        "replies/36/145": 3,
        "replies/36/10": 1,
        "replies/36/84": 1,
        "replies/36/151": 1,
        "replies/36/48": 1,
        "replies/36/3": 1,
        "data/40": 1,
        f"events/48/{UNKNOWN_EVENT}": 1,
        f"data/48/{UNKNOWN_EVENT}": 1,
    }
    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)
    assert counts(diagnostics) == one_session
    # Not known to carry anything that identifies the strap, the event is
    # kept whole: type 48, event 200, and when it happened.
    assert diagnostics["device"]["packets"][f"events/48/{UNKNOWN_EVENT}"]["hex"] == (
        "3000c800" + struct.pack("<I", RECORDED).hex()
    )

    strap.drop()
    await wait_for(
        lambda: (
            coordinator.state.counters["sessions"] == 2 and coordinator.state.connected
        )
    )
    strap.send_live_heart_rate(65)

    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)
    assert counts(diagnostics) == {
        **{kind: 2 * count for kind, count in one_session.items()},
        f"events/48/{UNKNOWN_EVENT}": 1,
        f"data/48/{UNKNOWN_EVENT}": 1,
    }
    assert diagnostics["device"]["packets"]["data/40"]["hex"] == shown(
        live_heart_rate_content(65)
    )

    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_kinds_of_packet_beyond_the_limit_are_only_counted(
    hass: HomeAssistant, network: SimNetwork, hass_client: ClientSessionGenerator
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    inject_service_info(hass, STRAP_SERVICE_INFO)
    entry = strap_entry(mode=Mode.STANDALONE, stored_records=StoredRecords.KEEP)
    await setup_entry(hass, entry)
    await wait_for(lambda: entry.runtime_data.state.connected)
    # Opening the session took six kinds of response.
    opened_with = 6
    assert MAX_PACKET_KINDS == 64
    assert OTHER_PACKETS == "other"

    # Seventy events that are told apart by their number: 58 make the 64
    # kinds full, twelve are too many.
    numbers = range(130, 200)
    for number in numbers:
        strap.send_event(number, RECORDED)
    kept, too_many = numbers[: 64 - opened_with], numbers[64 - opened_with :]
    assert (len(kept), len(too_many)) == (58, 12)

    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)
    packets = diagnostics["device"]["packets"]
    assert len(packets) == MAX_PACKET_KINDS + 1
    assert {f"events/48/{number}" for number in kept} <= set(packets)
    assert not {f"events/48/{number}" for number in too_many} & set(packets)
    assert packets[OTHER_PACKETS] == {"count": 12, "hex": None}
    assert packets[f"events/48/{kept[-1]}"] == {
        "count": 1,
        "hex": shown(event_content(kept[-1], RECORDED)),
    }

    # A kind that has its place keeps counting there. One that has none
    # adds to the others, whatever it is.
    strap.send_event(kept[0], RECORDED + 1)
    strap.send_event(too_many[0], RECORDED + 1)
    strap.send_live_heart_rate(64)

    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)
    packets = diagnostics["device"]["packets"]
    assert len(packets) == MAX_PACKET_KINDS + 1
    assert packets[f"events/48/{kept[0]}"] == {
        "count": 2,
        "hex": shown(event_content(kept[0], RECORDED + 1)),
    }
    assert packets[OTHER_PACKETS] == {"count": 14, "hex": None}
    assert "data/40" not in packets

    assert await hass.config_entries.async_unload(entry.entry_id)


class NamingStrap(SimStrap):
    """A strap that names the PowerPack it knows, as a real one does."""

    def __init__(self, strap: Identity, pack: Identity, **kwargs: Any) -> None:
        super().__init__(strap.address, serial=strap.serial, **kwargs)
        self.pack = pack
        # Text for the field every recorded opening reply holds after the
        # serial number.
        self.second_text: bytes | None = None

    def _answer(self, command: int, payload: bytes) -> bytes:
        if command == Command.GET_POWERPACK_INFO:
            return (
                bytes([1, 1])
                + self.pack.raw_address
                + self.pack.name.encode().ljust(16, b"\x00")
                + struct.pack("<H", 33)
                + bytes(2)
            )
        body = bytearray(super()._answer(command, payload))
        if command == Command.GET_HELLO and self.second_text is not None:
            body[49:65] = self.second_text
        return bytes(body)


def leaky_strap_entry(mode: Mode) -> MockConfigEntry:
    """Return the entry of the strap that is looked for in downloads."""
    options: dict[str, Any] = {CONF_MODE: mode.value}
    if mode is Mode.STANDALONE:
        options[CONF_STORED_RECORDS] = StoredRecords.READ_AND_CLEAR.value
        options[CONF_LIVE_HEART_RATE] = True
    return MockConfigEntry(
        domain=DOMAIN,
        title=LEAKY_STRAP.title,
        unique_id=LEAKY_STRAP.address,
        data={
            CONF_KIND: "strap",
            CONF_GENERATION: 5,
            CONF_SERIAL_TAIL: LEAKY_STRAP.tail,
        },
        options=options,
    )


def hear_leaky_strap(hass: HomeAssistant, service: str) -> None:
    """Let a proxy hear the strap that is looked for in downloads."""
    inject_service_info(
        hass,
        make_service_info(
            address=LEAKY_STRAP.address,
            name=LEAKY_STRAP.name,
            service_uuids=[service],
            source=LEAKY_PROXY,
        ),
    )


async def test_what_is_refused_as_a_frame_is_counted_and_not_kept(
    hass: HomeAssistant, network: SimNetwork, hass_client: ClientSessionGenerator
) -> None:
    strap = NamingStrap(LEAKY_STRAP, LEAKY_POWERPACK)
    network.add(strap)
    hear_leaky_strap(hass, UUID_GEN5_SERVICE)
    entry = leaky_strap_entry(Mode.STANDALONE)
    await setup_entry(hass, entry)
    await wait_for(lambda: entry.runtime_data.state.last_sync is not None)
    own = LEAKY_STRAP.raw_address

    async def link() -> dict[str, Any]:
        diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)
        return diagnostics["device"]["link"]

    assert await link() == {
        "dropped_bytes": 0,
        "rejected_frames": 0,
        "unmatched_replies": 0,
    }

    # Fourteen bytes that start like a frame, of a format that is not known:
    # the address of the strap, in order and reversed.
    stray = bytes.fromhex("aa02") + own + own[::-1]
    strap.notify(UUID_GEN5_DATA, stray)
    assert await link() == {
        "dropped_bytes": 14,
        "rejected_frames": 0,
        "unmatched_replies": 0,
    }

    # A frame with the address in it whose last byte was damaged on the way.
    # It is stamped with a time no packet of this session holds.
    frame = bytearray(
        wrap_content(G5, event_content(UNKNOWN_EVENT, RECORDED - 86400) + own)
    )
    frame[-1] ^= 0xFF
    assert len(frame) == 28
    assert 0xAA not in frame[1:]
    strap.notify(UUID_GEN5_DATA, bytes(frame))
    assert await link() == {
        "dropped_bytes": 14 + 27,
        "rejected_frames": 1,
        "unmatched_replies": 0,
    }

    # A response to a command that was not sent, as when another host talks
    # to the strap too. It is a packet like any other.
    strap.send(
        UUID_GEN5_REPLIES,
        reply_content(
            145, 99, CommandResult.SUCCESS, hello_body(655, LEAKY_STRAP.serial)
        ),
    )
    assert await link() == {
        "dropped_bytes": 14 + 27,
        "rejected_frames": 1,
        "unmatched_replies": 1,
    }

    # Of what was refused, the download holds the counts and nothing else:
    # no four bytes in a row of either are anywhere in its text.
    whole = await download(hass, hass_client, entry)
    text = json.dumps(whole).lower()
    refused = {
        data[at : at + 4].hex()
        for data in (stray, bytes(frame))
        for at in range(len(data) - 3)
    }
    # Eleven of the stray bytes and 25 of the frame, three of them, inside
    # the address, in both.
    assert len(refused) == 11 + 25 - 3
    assert [window for window in sorted(refused) if window in text] == []
    assert set(whole["data"]["device"]["link"]) == {
        "dropped_bytes",
        "rejected_frames",
        "unmatched_replies",
    }
    packets = whole["data"]["device"]["packets"]
    assert f"data/48/{UNKNOWN_EVENT}" not in packets
    assert packets["replies/36/145"] == {
        "count": 4,
        "hex": shown(
            reply_content(
                145, 99, CommandResult.SUCCESS, hello_body(655, LEAKY_STRAP.serial)
            ),
            LEAKY_STRAP.serial.encode(),
        ),
    }
    assert leaks(whole, LEAKY_STRAP, sources=(LEAKY_PROXY,)) == set()

    assert await hass.config_entries.async_unload(entry.entry_id)


class UnlistableServices:
    """The services of a connection that can be asked for but not listed."""

    def __init__(self, services: Any, error: Exception) -> None:
        self._services = services
        self._error = error

    def __iter__(self) -> Iterator[Any]:
        raise self._error

    def get_service(self, uuid: str) -> object | None:
        return self._services.get_service(uuid)

    def get_characteristic(self, uuid: str) -> Any:
        return self._services.get_characteristic(uuid)


class UnlistableStrap(SimStrap):
    """A strap whose service table fails when it is read through."""

    def __init__(self, address: str, error: Exception) -> None:
        super().__init__(address)
        self.error = error

    def connect(self, on_disconnect: Callable[[Any], None] | None) -> FakeClient:
        client = super().connect(on_disconnect)
        client.services = UnlistableServices(client.services, self.error)
        return client


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(BleakError("Service discovery has not been done"), id="bleak"),
        pytest.param(TimeoutError(), id="timeout"),
        pytest.param(AttributeError("uuid"), id="attribute"),
        pytest.param(TypeError("not iterable"), id="type"),
        pytest.param(
            RuntimeError("the table changed while it was read"),
            id="runtime",
        ),
    ],
)
async def test_service_table_that_cannot_be_read_costs_no_session(
    hass: HomeAssistant,
    network: SimNetwork,
    hass_client: ClientSessionGenerator,
    error: Exception,
) -> None:
    strap = UnlistableStrap(STRAP_ADDRESS, error)
    network.add(strap)
    inject_service_info(hass, STRAP_BROADCAST_SERVICE_INFO)
    entry = strap_entry()
    await setup_entry(hass, entry)
    coordinator = entry.runtime_data
    await wait_for(lambda: network.attempts >= 3 or coordinator.state.connected)
    opened = (coordinator.state.connected, network.attempts)
    strap.send_heart_rate_measurement(72)
    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert opened == (True, 1)
    assert diagnostics["device"]["state"]["heart_rate"] == 72
    # The download says that there is no table, and holds everything else.
    assert diagnostics["device"]["services"] is None
    assert diagnostics["device"]["packets"] == {
        "heart_rate_measurement": {"count": 1, "hex": "0048"}
    }
    assert strap.commands == []


# --- What a download must not tell --------------------------------------------


async def setup_leaky_powerpack(
    hass: HomeAssistant, network: SimNetwork
) -> MockConfigEntry:
    """Set up the PowerPack that is looked for in downloads, and read it."""
    pack = SimPowerPack(LEAKY_POWERPACK.address)
    pack.values[UUID_SERIAL_NUMBER] = LEAKY_POWERPACK.serial.encode()
    network.add(pack)
    inject_service_info(
        hass,
        make_service_info(
            address=LEAKY_POWERPACK.address,
            name=LEAKY_POWERPACK.name,
            service_uuids=[UUID_POWERPACK_SERVICE],
            source=LEAKY_PROXY,
        ),
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=LEAKY_POWERPACK.title,
        unique_id=LEAKY_POWERPACK.address,
        data={
            CONF_KIND: "powerpack",
            CONF_GENERATION: None,
            CONF_SERIAL_TAIL: LEAKY_POWERPACK.tail,
        },
    )
    await setup_entry(hass, entry)
    state = entry.runtime_data.state
    await wait_for(lambda: state.counters.get("sessions") == 1 and not state.connected)
    assert state.serial == LEAKY_POWERPACK.serial
    return entry


def identifying_packets() -> dict[str, tuple[bytes, tuple[bytes, ...]]]:
    """Return packets as a strap sends them, each full of what identifies it.

    With each, the values in it that a download must not show if it shows
    the packet at all.
    """
    own, other = LEAKY_STRAP.raw_address, LEAKY_POWERPACK.raw_address
    serial = LEAKY_STRAP.serial.encode()
    pack_name = LEAKY_POWERPACK.name.encode()
    # The name of a PowerPack as a strap sends it: padded to sixteen bytes,
    # with the address before it or after it. Here it stands in both places.
    named = other + pack_name.ljust(16, b"\x00") + other
    return {
        # The two events a strap stores when it starts: its address in its
        # own order, and its serial number.
        "start": (
            event_content(61, RECORDED) + bytes(4) + strap_order(own) + GAP + serial,
            (strap_order(own), serial),
        ),
        "started": (
            event_content(62, RECORDED) + strap_order(own) + GAP + serial + bytes(2),
            (strap_order(own), serial),
        ),
        # What a strap tells about its PowerPack: in an event, and in a
        # packet of the kind it passes on from the PowerPack.
        "powerpack": (
            event_content(109, RECORDED) + named + bytes(4),
            (other, pack_name),
        ),
        "powerpack packet": (
            bytes([PacketType.PACK_EVENT, 7, 20, 0]) + named + bytes(4),
            (other, pack_name),
        ),
        # A line of console text.
        "console": (
            bytes([PacketType.CONSOLE_LOG, 9])
            + f"I (1234) ble: {LEAKY_STRAP.serial} at {LEAKY_STRAP.address}".encode(),
            (serial, LEAKY_STRAP.address.encode()),
        ),
        # An event nobody has looked at, with everything in it: the address
        # in order, reversed and in the strap's order, as text in both cases,
        # the serial number, its end alone, the title, and the PowerPack's
        # name with its address around it, and that address reversed and in
        # strap order.
        "unknown": (
            event_content(UNKNOWN_EVENT, RECORDED)
            + GAP.join(
                (
                    own,
                    own[::-1],
                    strap_order(own),
                    serial,
                    LEAKY_STRAP.tail.encode(),
                    LEAKY_STRAP.address.encode(),
                    LEAKY_STRAP.address.lower().encode(),
                    LEAKY_STRAP.title.encode(),
                    named,
                    other[::-1],
                    strap_order(other),
                )
            ),
            (
                own,
                own[::-1],
                strap_order(own),
                serial,
                LEAKY_STRAP.tail.encode(),
                LEAKY_STRAP.address.encode(),
                LEAKY_STRAP.address.lower().encode(),
                LEAKY_STRAP.title.encode(),
                pack_name,
                other,
                other[::-1],
                strap_order(other),
            ),
        ),
    }


async def test_a_last_sleep_is_reported_as_being_there_without_its_figures(
    hass: HomeAssistant, network: SimNetwork, hass_client: ClientSessionGenerator
) -> None:
    network.add(SimStrap(STRAP_ADDRESS))
    inject_service_info(hass, STRAP_SERVICE_INFO)
    entry = strap_entry(
        mode=Mode.STANDALONE, stored_records=StoredRecords.READ_AND_CLEAR
    )
    await setup_entry(hass, entry)
    coordinator = entry.runtime_data
    await wait_for(lambda: coordinator.state.connected)
    before = await get_diagnostics_for_config_entry(hass, hass_client, entry)
    assert before["device"]["state"]["last_sleep"] is False

    coordinator.state.sleep_stage = "deep"
    coordinator.state.last_sleep = SleepSummary(
        start=1798103250,
        end=1798127820,
        complete=True,
        minutes={"awake": 85.0, "light": 183.0, "deep": 54.0, "rem": 87.5},
        missing_minutes=0.0,
        resting_heart_rate=55.03,
        hrv_rmssd_ms=44.79,
        respiratory_rate=15.82,
        blood_oxygen=95.03,
        skin_temperature=34.87,
    )
    after = await get_diagnostics_for_config_entry(hass, hass_client, entry)
    assert after["device"]["state"]["last_sleep"] is True
    assert after["device"]["state"]["sleep_stage"] == "deep"
    text = json.dumps(after)
    for figure in ("1798103250", "1798127820", "183.0", "87.5", "55.03", "44.79"):
        assert figure not in text
    for figure in ("15.82", "95.03", "34.87"):
        assert figure not in text


async def test_standalone_strap_tells_nothing_that_identifies_it(
    hass: HomeAssistant, network: SimNetwork, hass_client: ClientSessionGenerator
) -> None:
    pack_entry = await setup_leaky_powerpack(hass, network)
    packets = identifying_packets()
    strap = NamingStrap(LEAKY_STRAP, LEAKY_POWERPACK)
    # Stored: a record, and each of the packets, as a transfer brings them.
    record = record_content(RECORDED, steps=1234, intervals=(1024, 1075))
    strap.batches.append(
        Batch(token(314), [record, *(content for content, _ in packets.values())])
    )
    network.add(strap)
    hear_leaky_strap(hass, UUID_GEN5_SERVICE)
    entry = leaky_strap_entry(Mode.STANDALONE)
    await setup_entry(hass, entry)
    coordinator = entry.runtime_data
    await wait_for(lambda: coordinator.state.last_sync is not None)
    # Pushed: the same packets as they happen, a live sample, and events of
    # more numbers than kinds are kept, each with the strap's address in it.
    for content, _ in packets.values():
        strap.send(UUID_GEN5_EVENTS, content)
    strap.send_live_heart_rate(64, (1024, 1075))
    for number in range(130, 200):
        strap.send(
            UUID_GEN5_EVENTS,
            event_content(number, RECORDED) + LEAKY_STRAP.raw_address,
        )
    assert coordinator.powerpack_info.address == LEAKY_POWERPACK.address
    assert coordinator.state.serial == LEAKY_STRAP.serial

    whole = await download(hass, hass_client, entry)
    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)
    assert whole["data"]["device"]["packets"] == diagnostics["device"]["packets"]

    # The strap did send all of it, and the search does find it there.
    sent = {name: as_received(content).hex() for name, (content, _) in packets.items()}
    assert leaks(sent, LEAKY_STRAP, LEAKY_POWERPACK) == {
        f"address bytes in order of {LEAKY_STRAP.title}",
        f"address bytes reversed of {LEAKY_STRAP.title}",
        f"address bytes in strap order of {LEAKY_STRAP.title}",
        f"address as bytes of {LEAKY_STRAP.title}",
        f"address in lower case as bytes of {LEAKY_STRAP.title}",
        f"serial number as bytes of {LEAKY_STRAP.title}",
        f"title as bytes of {LEAKY_STRAP.title}",
        f"end of the serial number as bytes of {LEAKY_STRAP.title}",
        f"address bytes in order of {LEAKY_POWERPACK.title}",
        f"address bytes reversed of {LEAKY_POWERPACK.title}",
        f"address bytes in strap order of {LEAKY_POWERPACK.title}",
        f"serial number as bytes of {LEAKY_POWERPACK.title}",
        f"name as bytes of {LEAKY_POWERPACK.title}",
        f"end of the serial number as bytes of {LEAKY_POWERPACK.title}",
    }

    # None of it is in the file a user would download and attach to a
    # report, and neither is the proxy that hears the two.
    assert leaks(whole, LEAKY_STRAP, LEAKY_POWERPACK, sources=(LEAKY_PROXY,)) == set()

    kept = diagnostics["device"]["packets"]
    assert len(kept) == MAX_PACKET_KINDS + 1
    assert kept[OTHER_PACKETS] == {"count": 32, "hex": None}
    # The kinds that are known to identify a device were counted, pushed
    # and stored, and not kept.
    assert {
        kind: seen
        for kind, seen in kept.items()
        if kind.endswith(("/48/61", "/48/62", "/48/109", "/54", "/50", "/36/151"))
    } == {
        "events/48/61": {"count": 1, "hex": None},
        "events/48/62": {"count": 1, "hex": None},
        "events/48/109": {"count": 1, "hex": None},
        "events/54": {"count": 1, "hex": None},
        "events/50": {"count": 1, "hex": None},
        "data/48/61": {"count": 1, "hex": None},
        "data/48/62": {"count": 1, "hex": None},
        "data/48/109": {"count": 1, "hex": None},
        "data/54": {"count": 1, "hex": None},
        "data/50": {"count": 1, "hex": None},
        "replies/36/151": {"count": 1, "hex": None},
    }
    # The event nobody has looked at was kept, pushed and stored, with
    # every identifier in it taken out and everything else left.
    unknown, hidden = packets["unknown"]
    assert kept[f"events/48/{UNKNOWN_EVENT}"] == {
        "count": 1,
        "hex": shown(unknown, *hidden),
    }
    assert kept[f"data/48/{UNKNOWN_EVENT}"] == kept[f"events/48/{UNKNOWN_EVENT}"]
    assert kept[f"events/48/{UNKNOWN_EVENT}"]["hex"].startswith(
        "3000c800" + struct.pack("<I", RECORDED).hex() + HIDDEN * 6 + "eeee"
    )
    # So were the events with the address alone, the opening reply less
    # the serial number, and what holds nothing of the kind: the stored
    # record and the live sample, whole.
    assert kept["events/48/130"] == {
        "count": 1,
        "hex": shown(
            event_content(130, RECORDED) + LEAKY_STRAP.raw_address,
            LEAKY_STRAP.raw_address,
        ),
    }
    opening = reply_content(
        145, 2, CommandResult.SUCCESS, hello_body(871, LEAKY_STRAP.serial)
    )
    assert kept["replies/36/145"] == {
        "count": 3,
        "hex": shown(opening, LEAKY_STRAP.serial.encode()),
    }
    assert kept["data/47/18"] == {"count": 1, "hex": shown(record)}
    assert kept["data/40"] == {
        "count": 1,
        "hex": shown(live_heart_rate_content(64, (1024, 1075))),
    }

    # The download of the PowerPack tells as little of either.
    whole = await download(hass, hass_client, pack_entry)
    assert whole["data"]["device"]["state"]["serial"] == REDACTED
    assert whole["data"]["device"]["packets"] == {}
    assert leaks(whole, LEAKY_STRAP, LEAKY_POWERPACK, sources=(LEAKY_PROXY,)) == set()

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert await hass.config_entries.async_unload(pack_entry.entry_id)


async def test_broadcast_strap_tells_nothing_that_identifies_it(
    hass: HomeAssistant, network: SimNetwork, hass_client: ClientSessionGenerator
) -> None:
    pack_entry = await setup_leaky_powerpack(hass, network)
    strap = NamingStrap(LEAKY_STRAP, LEAKY_POWERPACK)
    network.add(strap)
    hear_leaky_strap(hass, UUID_HEART_RATE_SERVICE)
    entry = leaky_strap_entry(Mode.BROADCAST)
    await setup_entry(hass, entry)
    coordinator = entry.runtime_data
    await wait_for(lambda: coordinator.state.connected)

    # The one thing that is kept of a strap in this mode is its last Heart
    # Rate Measurement. This one holds what no measurement holds: after the
    # heart rate, the identifiers of the strap and of the PowerPack, which
    # in this mode is known only as the other device set up here.
    own, other = LEAKY_STRAP.raw_address, LEAKY_POWERPACK.raw_address
    hidden = (
        own,
        own[::-1],
        strap_order(own),
        LEAKY_STRAP.serial.encode(),
        LEAKY_STRAP.title.encode(),
        other[::-1],
        other,
        LEAKY_POWERPACK.name.encode(),
    )
    measurement = bytes([0x00, 72]) + GAP.join(hidden[:-1]) + hidden[-1] + GAP
    strap.notify(UUID_HEART_RATE_MEASUREMENT, measurement)
    assert coordinator.state.heart_rate == 72
    assert coordinator.powerpack_info is None

    whole = await download(hass, hass_client, entry)
    assert leaks({"sent": measurement.hex()}, LEAKY_STRAP, LEAKY_POWERPACK) == {
        f"address bytes in order of {LEAKY_STRAP.title}",
        f"address bytes reversed of {LEAKY_STRAP.title}",
        f"address bytes in strap order of {LEAKY_STRAP.title}",
        f"serial number as bytes of {LEAKY_STRAP.title}",
        f"title as bytes of {LEAKY_STRAP.title}",
        f"end of the serial number as bytes of {LEAKY_STRAP.title}",
        f"address bytes in order of {LEAKY_POWERPACK.title}",
        f"address bytes reversed of {LEAKY_POWERPACK.title}",
        f"serial number as bytes of {LEAKY_POWERPACK.title}",
        f"name as bytes of {LEAKY_POWERPACK.title}",
        f"end of the serial number as bytes of {LEAKY_POWERPACK.title}",
    }
    assert leaks(whole, LEAKY_STRAP, LEAKY_POWERPACK, sources=(LEAKY_PROXY,)) == set()
    # Kept are the heart rate and the bytes between the identifiers.
    assert whole["data"]["device"]["packets"] == {
        "heart_rate_measurement": {
            "count": 1,
            "hex": with_hidden(measurement, *hidden),
        }
    }
    assert whole["data"]["device"]["packets"]["heart_rate_measurement"][
        "hex"
    ].startswith("0048" + HIDDEN * 6 + "eeee" + HIDDEN * 6 + "eeee")

    whole = await download(hass, hass_client, pack_entry)
    assert leaks(whole, LEAKY_STRAP, LEAKY_POWERPACK, sources=(LEAKY_PROXY,)) == set()

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert await hass.config_entries.async_unload(pack_entry.entry_id)
    assert strap.commands == []


async def test_powerpack_the_session_does_not_know(
    hass: HomeAssistant, network: SimNetwork, hass_client: ClientSessionGenerator
) -> None:
    # The strap does not answer the command that asks about its PowerPack,
    # and the PowerPack is not set up: nothing knows which PowerPack it is.
    strap = NamingStrap(LEAKY_STRAP, LEAKY_POWERPACK)
    strap.failing.add(Command.GET_POWERPACK_INFO)
    network.add(strap)
    hear_leaky_strap(hass, UUID_GEN5_SERVICE)
    entry = leaky_strap_entry(Mode.STANDALONE)
    await setup_entry(hass, entry)
    coordinator = entry.runtime_data
    await wait_for(lambda: coordinator.state.last_sync is not None)
    assert coordinator.powerpack_info is None
    other = LEAKY_POWERPACK.raw_address
    pack_name = LEAKY_POWERPACK.name.encode()
    # The PowerPack as a strap names it: its address before the name, and
    # after the sixteen bytes the name is padded to.
    named = (
        event_content(UNKNOWN_EVENT, RECORDED)
        + other
        + pack_name.ljust(16, b"\x00")
        + other
        + GAP
    )
    # And in an event of another number: its address somewhere, in two
    # orders, and its serial number.
    apart = event_content(UNKNOWN_EVENT + 1, RECORDED) + GAP.join(
        (other, other[::-1], LEAKY_POWERPACK.serial.encode())
    )
    strap.send(UUID_GEN5_EVENTS, named)
    strap.send(UUID_GEN5_EVENTS, apart)

    # A name of the form a PowerPack has is hidden with the six bytes
    # before it and the six after its field, and a serial number by its
    # form: none of them needs to be known.
    alone = await download(hass, hass_client, entry)
    packets = alone["data"]["device"]["packets"]
    assert packets[f"events/48/{UNKNOWN_EVENT}"] == {
        "count": 1,
        "hex": shown(named, other, pack_name),
    }
    assert leaks(packets[f"events/48/{UNKNOWN_EVENT}"], LEAKY_POWERPACK) == set()
    assert LEAKY_POWERPACK.serial.encode().hex() not in json.dumps(alone)
    assert leaks(alone, LEAKY_STRAP, sources=(LEAKY_PROXY,)) == set()

    # Once the PowerPack is a device here, its address is hidden wherever it
    # stands, in the packets the strap had sent before: what is taken out is
    # decided when a download is made.
    pack_entry = await setup_leaky_powerpack(hass, network)
    whole = await download(hass, hass_client, entry)
    assert leaks(whole, LEAKY_STRAP, LEAKY_POWERPACK, sources=(LEAKY_PROXY,)) == set()
    assert whole["data"]["device"]["packets"][f"events/48/{UNKNOWN_EVENT + 1}"] == {
        "count": 1,
        "hex": shown(apart, other, other[::-1], LEAKY_POWERPACK.serial.encode()),
    }

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert await hass.config_entries.async_unload(pack_entry.entry_id)


def test_recorded_opening_replies_hold_a_second_text() -> None:
    # In every recording, of both firmware versions, the reply that opens a
    # session holds sixteen characters of text 35 bytes after the start of
    # the serial number. In the fixtures they read as a serial number that
    # was replaced reads: zeros and a last digit.
    found: list[tuple[int, bytes, bytes]] = []
    for name in (
        "whoop5_first_session.json",
        "whoop5_app_session.json",
        "whoop5_evening_actions.json",
    ):
        for frame in load_fixture(name)["frames"]:
            packet = parse_frame(G5, bytes.fromhex(frame["hex"]))
            assert packet is not None
            content = packet.content
            if content[0] == PacketType.COMMAND_RESPONSE and (
                content[2],
                content[4],
            ) == (Command.GET_HELLO, CommandResult.SUCCESS):
                body = content[5:]
                found.append((len(body), body[14:24], body[49:65]))
    assert found == [
        (107, b"5C00000001", b"0000000000000001"),
        (107, b"5C00000001", b"0000000000000001"),
        (107, b"5C00000001", b"0000000000000001"),
        (107, b"5C00000001", b"0000000000000001"),
        (111, b"5C00000001", b"0000000000000001"),
    ]


async def test_opening_reply_shows_no_second_text(
    hass: HomeAssistant, network: SimNetwork, hass_client: ClientSessionGenerator
) -> None:
    strap = NamingStrap(LEAKY_STRAP, LEAKY_POWERPACK)
    strap.second_text = SECOND_TEXT
    network.add(strap)
    hear_leaky_strap(hass, UUID_GEN5_SERVICE)
    entry = leaky_strap_entry(Mode.STANDALONE)
    await setup_entry(hass, entry)
    await wait_for(lambda: entry.runtime_data.state.last_sync is not None)

    whole = await download(hass, hass_client, entry)
    kept = whole["data"]["device"]["packets"]["replies/36/145"]["hex"]

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert leaks(whole, LEAKY_STRAP, LEAKY_POWERPACK, sources=(LEAKY_PROXY,)) == set()
    assert SECOND_TEXT.hex() not in kept
    assert SECOND_TEXT.hex() not in json.dumps(whole)


async def test_download_with_a_repair_issue(
    hass: HomeAssistant, network: SimNetwork, hass_client: ClientSessionGenerator
) -> None:
    strap = NamingStrap(LEAKY_STRAP, LEAKY_POWERPACK, heart_rate_broadcast=False)
    network.add(strap)
    hear_leaky_strap(hass, UUID_HEART_RATE_SERVICE)
    entry = leaky_strap_entry(Mode.BROADCAST)
    await setup_entry(hass, entry)
    state = entry.runtime_data.state
    await wait_for(lambda: state.heart_rate_service is False and not strap.connected)

    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)
    assert diagnostics["device"]["state"]["heart_rate_service"] is False
    assert diagnostics["device"]["state"]["battery"] == 87.0

    # The file Home Assistant hands out also lists the integration's repair
    # issues. The one about the heart rate broadcast names the strap where
    # it is shown, and must not name it here.
    whole = await download(hass, hass_client, entry)
    assert [issue["issue_id"] for issue in whole["issues"]] == [
        f"heart_rate_broadcast_off_{entry.entry_id}"
    ]
    assert leaks(whole["issues"], LEAKY_STRAP) == set()
    assert leaks(whole["data"], LEAKY_STRAP, sources=(LEAKY_PROXY,)) == set()
    assert leaks(whole, LEAKY_STRAP, sources=(LEAKY_PROXY,)) == set()

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert strap.commands == []
