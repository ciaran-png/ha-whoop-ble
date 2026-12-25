"""The captures from real hardware, replayed end to end through Home Assistant.

Each fixture is fed in where the hardware would deliver it: advertisements to
the Bluetooth manager, everything else through the simulated connection. What
comes out is read from the config flow, the entity states and the registries.
"""

import asyncio
from collections import Counter
from collections.abc import Generator
from datetime import timedelta
import time
from typing import Any
from unittest.mock import patch

import pytest

from custom_components.whoop_ble.const import (
    CONF_GENERATION,
    CONF_LIVE_HEART_RATE,
    CONF_MODE,
    CONF_STORED_RECORDS,
    DOMAIN,
    HEART_RATE_MAX_AGE,
    HRV_MAX_AGE,
    Mode,
    StoredRecords,
)
from custom_components.whoop_ble.protocol import (
    Command,
    EventId,
    MetadataKind,
    PacketType,
    PowerPackInfo,
    parse_event,
    parse_frame,
    parse_history_marker,
    parse_history_record,
)
from custom_components.whoop_ble.protocol.const import (
    UUID_BATTERY_LEVEL,
    UUID_FIRMWARE_REVISION,
    UUID_GEN5_DATA,
    UUID_GEN5_EVENTS,
    UUID_GEN5_SERVICE,
    UUID_HARDWARE_REVISION,
    UUID_HEART_RATE_MEASUREMENT,
    UUID_HEART_RATE_SERVICE,
    UUID_MODEL_NUMBER,
    UUID_POWERPACK_SERVICE,
    UUID_SERIAL_NUMBER,
)
from homeassistant.components.bluetooth import BluetoothServiceInfoBleak
from homeassistant.config_entries import (
    RELOAD_AFTER_UPDATE_DELAY,
    SOURCE_BLUETOOTH,
    ConfigEntry,
    ConfigEntryState,
)
from homeassistant.const import (
    EVENT_STATE_CHANGED,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import Event, HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.util import dt as dt_util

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
    inject_service_info,
    powerpack_entry,
    service_info_from_raw,
    settle,
    setup_entry,
    strap_entry,
    wait_for,
)
from .helpers import async_capture_events, async_fire_time_changed
from .sim import (
    G5,
    FakeClient,
    SimNetwork,
    SimPowerPack,
    SimStrap,
    TranscriptStrap,
    load_fixture,
)

CONNECTED = "binary_sensor.whoop_0001_connectivity"
ON_WRIST = "binary_sensor.whoop_0001_on_wrist"
CHARGING = "binary_sensor.whoop_0001_charging"
POWERPACK_ATTACHED = "binary_sensor.whoop_0001_powerpack_attached"
BUZZ = "button.whoop_0001_buzz"
DOUBLE_TAP = "event.whoop_0001_double_tap"
HEART_RATE = "sensor.whoop_0001_heart_rate"
HRV = "sensor.whoop_0001_heart_rate_variability"
RR_INTERVAL = "sensor.whoop_0001_r_r_interval"
BATTERY = "sensor.whoop_0001_battery"
BATTERY_VOLTAGE = "sensor.whoop_0001_battery_voltage"
SKIN_TEMPERATURE = "sensor.whoop_0001_skin_temperature"
STEPS = "sensor.whoop_0001_steps"
ACTIVITY = "sensor.whoop_0001_activity"
MOVEMENT = "sensor.whoop_0001_movement"
REST_STATE = "sensor.whoop_0001_sleep_state"
BLOOD_OXYGEN = "sensor.whoop_0001_blood_oxygen"
# What is estimated here from the stored records: the stage, and the last
# sleep that ended.
SLEEP_ESTIMATES = tuple(
    f"sensor.whoop_0001_{name}"
    for name in (
        "sleep_stage",
        "last_sleep_start",
        "last_sleep_end",
        "last_sleep_duration",
        "last_sleep_awake",
        "last_sleep_light",
        "last_sleep_deep",
        "last_sleep_rem",
        "last_sleep_time_in_bed",
        "last_sleep_restorative",
        "last_sleep_efficiency",
        "last_sleep_wake_events",
        "resting_heart_rate",
        "sleep_heart_rate_variability",
        "respiratory_rate",
        "sleep_blood_oxygen",
        "sleep_skin_temperature",
    )
)
LAST_SYNC = "sensor.whoop_0001_last_sync"
SIGNAL_STRENGTH = "sensor.whoop_0001_signal_strength"
POWERPACK_BATTERY = "sensor.whoop_powerpack_0001_battery"
POWERPACK_LAST_SYNC = "sensor.whoop_powerpack_0001_last_sync"
POWERPACK_SIGNAL_STRENGTH = "sensor.whoop_powerpack_0001_signal_strength"

STRAP_SERIAL = "5C00000001"

# The three captured advertisements, in the order of the fixture.
ADVERTISED_BY_POWERPACK = 0
ADVERTISED_BY_UNPAIRED_STRAP = 1
ADVERTISED_BY_BROADCASTING_STRAP = 2

# Size of the buffer a proxy hands an advertisement over in: the advertisement
# and the scan response, 31 bytes each.
PROXY_BUFFER = 62

COORDINATOR = "custom_components.whoop_ble.coordinator"

# The heart rates of the live stream captured from the unpaired strap, and of
# the live samples in the phone-app session.
UNPAIRED_LIVE_HEART_RATES = [
    84, 84, 82, 81, 80, 79, 79, 78, 79, 79, 80, 79, 80, 80, 80, 81, 81, 81, 81,
]  # fmt: skip
APP_LIVE_HEART_RATES = [
    77, 77, 77, 76, 76, 76, 76, 76, 76, 76, 77, 77, 77, 76,
    77, 77, 74, 73, 73, 74, 73, 72, 72, 71, 71, 71, 71, 71,
]  # fmt: skip


# The Heart Rate Measurement notifications recorded from the strap next to
# its phone app: what each of them reports.
AT_REST_HEART_RATES = [
    97, 97, 97, 96, 95, 95, 94, 93, 93, 95, 97, 98, 98, 98, 97, 96, 94, 91, 89, 89,
    89, 89, 88, 88, 87, 87, 87, 88, 89, 90, 90, 91, 89, 87, 84, 83, 81, 82, 82, 83,
    84, 84, 84, 84, 84, 84, 85, 86, 86, 86, 86, 86, 86, 84, 85, 85, 86, 86, 87, 86,
    85, 84, 83, 83, 82, 81, 81, 81, 80, 81, 81, 81, 82, 82, 84, 86, 88, 92, 93, 94,
    94, 94, 94, 95, 96, 98, 98, 98, 98, 97, 96, 95, 94, 93, 93, 92, 91, 90, 87, 85,
    84, 83, 83, 83, 83, 83, 84, 84, 85, 85, 86, 85, 85, 85, 85, 86, 88, 89, 93, 96,
]  # fmt: skip
# The interval between two beats the sensor shows after each of them: the
# newest it carries that a heart could have made, 300 ms to 2000 ms, or
# else the one shown before.
AT_REST_INTERVALS = [
    None, None, 390, 648, 685, 723, 706, 602, 554, 552, 534, 534, 534, 422,
    422, 816, 746, 689, 631, 640, 588, 626, 807, 807, 807, 750, 750, 571,
    588, 671, 714, 812, 797, 815, 779, 729, 693, 679, 656, 660, 680, 708,
    798, 704, 744, 669, 669, 325, 641, 600, 733, 654, 654, 695, 648, 630,
    670, 670, 1585, 785, 714, 671, 792, 793, 803, 765, 986, 986, 646, 754,
    754, 754, 754, 668, 591, 1269, 558, 1180, 1180, 1180, 509, 1133, 496, 573,
    542, 570, 596, 637, 636, 636, 636, 636, 923, 1158, 1003, 734, 788, 779,
    764, 724, 756, 756, 756, 756, 1275, 514, 437, 422, 362, 731, 731, 660,
    660, 325, 644, 613, 575, 571, 562, 560,
]  # fmt: skip
# The heart rate variability after every tenth of them.
AT_REST_VARIABILITY = [
    "47.4", "53.5", "55.4", "51.4", "54.2", "58.0",
    "58.5", "58.8", "56.9", "57.4", "56.9", "54.7",
]  # fmt: skip
NO_READING_HEART_RATES = [
    118, 120, 120, 120, 120, 120, 0, 0, 0, 0, 0, 0, 0,
    0, 0, 0, 0, 67, 66, 63, 61, 60, 59, 53, 54, 54,
]  # fmt: skip
CONSECUTIVE_HEART_RATES = [
    62, 67, 84, 101, 111, 110, 110, 110, 110, 110, 110, 110, 110, 109,
    108, 108, 108, 109, 110, 112, 114, 114, 116, 116, 116, 117, 117, 119,
    121, 122, 122, 121, 119, 119, 118, 119, 121, 121, 123, 124,
]  # fmt: skip
# The last interval between two beats of each of them, in milliseconds.
CONSECUTIVE_INTERVALS = [
    506, 531, 541, 500, 458, 531, 549, 555, 527, 522, 525, 532, 541, 570,
    557, 515, 515, 500, 515, 499, 497, 997, 496, 539, 499, 514, 463, 458,
    490, 489, 513, 528, 1069, 479, 490, 446, 434, 454, 472, 437,
]  # fmt: skip


# The live heart rate samples recorded between the strap and its phone app:
# the heart rate of each, the interval between two beats the sensor shows
# after it, and the heart rate variability.
BEAT_HEART_RATES = [
    89, 89, 88, 86, 85, 85, 116, 117, 117, 117, 117, 118, 122, 124, 127, 128, 129,
]  # fmt: skip
BEAT_INTERVALS = [
    None, None, 556, 556, 556, 556, 1349, 428, 421,
    438, 421, 437, 434, 821, 909, 466, 863,
]  # fmt: skip
BEAT_VARIABILITY = [
    None, None, None, None, None, None, None, None, None, None,
    19.0, 17.1, 16.4, 22.7, 31.6, 30.8, 30.8,
]  # fmt: skip

# Stands for the state of the double tap entity after it fired: the time it
# fired at.
FIRED = "fired"
# What the entities of a standalone strap went through as the strap pushed
# what the wearer did one evening, by the seconds into the recording.
EVENING_TIMELINE = [
    # Three double taps, about ten seconds apart.
    (6726.489, {DOUBLE_TAP: FIRED}),
    (6736.386, {DOUBLE_TAP: FIRED}),
    (6750.74, {DOUBLE_TAP: FIRED}),
    # Off the wrist for about a minute, tapped while it was off.
    (6780.437, {ON_WRIST: STATE_OFF}),
    (6827.461, {DOUBLE_TAP: FIRED}),
    (6839.585, {ON_WRIST: STATE_ON}),
    # Off the wrist again, and onto the PowerPack for about two minutes.
    (6894.53, {ON_WRIST: STATE_OFF}),
    (6912.349, {CHARGING: STATE_ON}),
    (6912.35, {POWERPACK_ATTACHED: STATE_ON}),
    (6942.046, {BATTERY: "87.3", BATTERY_VOLTAGE: "4.377"}),
    (6972.239, {BATTERY: "87.6", BATTERY_VOLTAGE: "4.388"}),
    (7002.186, {BATTERY: "88.0", BATTERY_VOLTAGE: "4.394"}),
    (7009.363, {CHARGING: STATE_OFF}),
    (7014.561, {POWERPACK_ATTACHED: STATE_OFF}),
    # Three more double taps, and back on the wrist.
    (7019.758, {DOUBLE_TAP: FIRED}),
    (7020.75, {DOUBLE_TAP: FIRED}),
    (7028.255, {DOUBLE_TAP: FIRED}),
    (7036.414, {ON_WRIST: STATE_ON}),
]
# The characteristic a strap notifies a frame of each kind on.
NOTIFIED_ON = {"events": UUID_GEN5_EVENTS, "data": UUID_GEN5_DATA}


def states(hass: HomeAssistant) -> dict[str, str]:
    return {state.entity_id: state.state for state in hass.states.async_all()}


def history(events: list[Event], entity_id: str) -> list[str]:
    """Return the states an entity went through."""
    return [
        event.data["new_state"].state
        for event in events
        if event.data["entity_id"] == entity_id and event.data["new_state"]
    ]


def registered(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, bool]:
    """Return the entities of an entry, and whether each is enabled."""
    return {
        entity.entity_id: entity.disabled_by is None
        for entity in er.async_entries_for_config_entry(
            er.async_get(hass), entry.entry_id
        )
    }


def proxy_service_info(index: int) -> BluetoothServiceInfoBleak:
    """Return a captured advertisement as a proxy reports it.

    The raw data arrives in a buffer of fixed size, with zero bytes after it.
    """
    capture = load_fixture("whoop5_esp32_advertisements.json")
    advertisement = capture["esp32_proxy_advertisements"][index]
    raw = bytes.fromhex(advertisement["raw_hex"])
    assert len(raw) <= PROXY_BUFFER
    return service_info_from_raw(
        raw.ljust(PROXY_BUFFER, b"\x00"),
        advertisement["address"],
        advertisement["rssi"],
    )


async def discover(
    hass: HomeAssistant, service_info: BluetoothServiceInfoBleak
) -> dict[str, Any]:
    """Feed an advertisement to the Bluetooth manager; return the flow it starts."""
    assert len(service_info.raw) == PROXY_BUFFER
    inject_service_info(hass, service_info)
    await wait_for(lambda: hass.config_entries.flow.async_progress_by_handler(DOMAIN))
    await settle(hass)
    (flow,) = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert flow["context"]["source"] == SOURCE_BLUETOOTH
    assert flow["context"]["unique_id"] == service_info.address
    return flow


async def unload(hass: HomeAssistant, entry: ConfigEntry) -> None:
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert entry.state is ConfigEntryState.NOT_LOADED


class WatchedStrap(SimStrap):
    """A strap that keeps a record of everything written to it."""

    def __init__(self, address: str, **kwargs: Any) -> None:
        super().__init__(address, **kwargs)
        self.writes: list[tuple[str, bytes]] = []

    async def written(self, client: FakeClient, uuid: str, data: bytes) -> None:
        self.writes.append((uuid, data))
        await super().written(client, uuid, data)


class UnpairedStrap(TranscriptStrap):
    """A strap that answers with the session captured from an unpaired strap.

    That session opens with revision 1 of the opening command and has no
    command that sets the clock. Revision 3, which the strap rejected in the
    phone-app session, and anything else the session lacks are answered from
    the phone-app session.
    """

    def __init__(self, address: str) -> None:
        super().__init__(address)
        capture = load_fixture("whoop5_first_session.json")
        information = capture["dis_0x180a"]
        self.values.update(
            {
                UUID_MODEL_NUMBER: information["model_number"].encode(),
                UUID_SERIAL_NUMBER: information["serial_number"].encode(),
                UUID_HARDWARE_REVISION: information["hardware_rev"].encode(),
                UUID_FIRMWARE_REVISION: information["firmware_rev"].encode(),
                UUID_BATTERY_LEVEL: bytes([information["std_battery_0x2a19"]]),
            }
        )
        # The first responses the capture holds to each command, and what the
        # strap sent of its own accord: the live heart rate stream.
        self._captured: dict[tuple[int, bytes], list[bytes]] = {}
        self.stream: list[bytes] = []
        asked: tuple[int, bytes] | None = None
        for frame in capture["frames"]:
            data = bytes.fromhex(frame["hex"])
            packet = parse_frame(G5, data)
            assert packet is not None
            content = packet.content
            if frame["dir"] == "TX":
                asked = (content[2], content[3:4])
                if asked in self._captured:
                    asked = None
                else:
                    self._captured[asked] = []
            elif packet.packet_type != PacketType.COMMAND_RESPONSE:
                self.stream.append(data)
            elif asked is not None and content[2] == asked[0]:
                self._captured[asked].append(data)

    def _responses(
        self, command: int, payload: bytes
    ) -> list[tuple[str, bytes]] | None:
        if captured := self._captured.get((command, payload)):
            return [("replies", frame) for frame in captured]
        return super()._responses(command, payload)


class WatchedTranscriptStrap(TranscriptStrap):
    """A strap that replays the phone-app session and records what it sent."""

    def __init__(self, address: str) -> None:
        super().__init__(address)
        self.sent: list[tuple[str, bytes]] = []

    def notify(self, uuid: str, data: bytes) -> None:
        self.sent.append((uuid, data))
        super().notify(uuid, data)

    def sent_events(self, uuid: str, event_id: int) -> int:
        """Return how many events of one kind went out on a characteristic."""
        return sum(
            1
            for sent_on, data in self.sent
            if sent_on == uuid and data[8] == PacketType.EVENT and data[10] == event_id
        )


class LossyTranscriptStrap(WatchedTranscriptStrap):
    """A strap that replays the phone-app session, less one stored frame.

    ``lose`` names the frame that does not arrive: the batch, of those the
    strap sends, and the frame within it, both counted from one.
    """

    def __init__(self, address: str, lose: tuple[int, int]) -> None:
        super().__init__(address)
        self.lose = lose
        self.lost: list[bytes] = []
        self._batch = 0
        self._frame = 0

    def notify(self, uuid: str, data: bytes) -> None:
        if uuid == UUID_GEN5_DATA:
            if data[8] != PacketType.METADATA:
                self._frame += 1
                if (self._batch, self._frame) == self.lose:
                    self.lost.append(data)
                    return
            elif data[10] == MetadataKind.BATCH_START:
                self._batch += 1
                self._frame = 0
        super().notify(uuid, data)


class Clock:
    """Stands in for the ``time`` module as the coordinator uses it.

    The monotonic clock only moves when a test moves it, so that
    notifications are as far apart as they were when they were recorded. The
    wall clock is the real one.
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
def clock() -> Generator[Clock]:
    """Give the coordinator a clock the test moves, and frequent checks of it."""
    stand_in = Clock()
    with (
        patch(f"{COORDINATOR}.time", stand_in),
        patch(f"{COORDINATOR}.HEART_RATE_CHECK_INTERVAL", 0.01),
    ):
        yield stand_in


def recorded_notifications(section: str) -> list[tuple[float, bytes]]:
    """Return a section of the recorded Heart Rate Measurement notifications.

    Each with the seconds from the first of the section to it.
    """
    (found,) = [
        candidate
        for candidate in load_fixture("whoop5_heart_rate_intervals.json")["sections"]
        if candidate["name"] == section
    ]
    return [(sample["t"], bytes.fromhex(sample["hex"])) for sample in found["samples"]]


async def enable(hass: HomeAssistant, entry: ConfigEntry, entity_id: str) -> None:
    """Turn on an entity that is off by default, and wait for the session.

    Home Assistant reloads the entry half a minute after an entity was
    enabled. That time is passed here.
    """
    assert registered(hass, entry)[entity_id] is False
    er.async_get(hass).async_update_entity(entity_id, disabled_by=None)
    before = entry.runtime_data
    async_fire_time_changed(
        hass, dt_util.utcnow() + timedelta(seconds=RELOAD_AFTER_UPDATE_DELAY + 1)
    )
    await hass.async_block_till_done()
    assert entry.runtime_data is not before
    await wait_for(lambda: entry.runtime_data.state.connected)


async def broadcasting_strap(
    hass: HomeAssistant, network: SimNetwork
) -> tuple[WatchedStrap, ConfigEntry]:
    """Set up a strap that broadcasts its heart rate next to the phone app."""
    strap = WatchedStrap(STRAP_ADDRESS)
    network.add(strap)
    inject_service_info(hass, proxy_service_info(ADVERTISED_BY_BROADCASTING_STRAP))
    entry = strap_entry(generation=None)
    await setup_entry(hass, entry)
    await wait_for(lambda: entry.runtime_data.state.connected)
    return strap, entry


async def test_powerpack_advertisement(
    hass: HomeAssistant, network: SimNetwork
) -> None:
    service_info = proxy_service_info(ADVERTISED_BY_POWERPACK)
    assert service_info.address == POWERPACK_ADDRESS
    assert service_info.name == POWERPACK_NAME
    assert service_info.service_uuids == [UUID_POWERPACK_SERVICE]

    flow = await discover(hass, service_info)
    assert flow["step_id"] == "powerpack"
    assert flow["context"]["title_placeholders"] == {"name": POWERPACK_TITLE}
    form = await hass.config_entries.flow.async_configure(flow["flow_id"])
    assert form["type"] is FlowResultType.FORM
    assert form["step_id"] == "powerpack"
    assert form["description_placeholders"] == {
        "name": POWERPACK_TITLE,
        "address": POWERPACK_ADDRESS,
        "rssi": "-66",
        "scanner": "local",
    }

    network.add(SimPowerPack(POWERPACK_ADDRESS))
    result = await hass.config_entries.flow.async_configure(flow["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == POWERPACK_TITLE
    entry = result["result"]
    assert entry.unique_id == POWERPACK_ADDRESS
    assert dict(entry.data) == {
        "kind": "powerpack",
        "generation": None,
        "serial_tail": "0001",
    }
    assert dict(entry.options) == {}

    state = entry.runtime_data.state
    await wait_for(lambda: state.counters.get("sessions") == 1 and not state.connected)
    assert registered(hass, entry) == {
        POWERPACK_BATTERY: True,
        POWERPACK_LAST_SYNC: True,
        POWERPACK_SIGNAL_STRENGTH: False,
    }
    assert states(hass) == {
        POWERPACK_BATTERY: "3.0",
        POWERPACK_LAST_SYNC: state.last_sync.isoformat(timespec="seconds"),
    }
    assert state.rssi == -66

    await unload(hass, entry)


async def test_unpaired_strap_advertisement(
    hass: HomeAssistant, network: SimNetwork
) -> None:
    service_info = proxy_service_info(ADVERTISED_BY_UNPAIRED_STRAP)
    assert service_info.address == STRAP_ADDRESS
    assert service_info.name == STRAP_NAME
    assert service_info.service_uuids == [UUID_GEN5_SERVICE]

    flow = await discover(hass, service_info)
    assert flow["step_id"] == "strap"
    assert flow["context"]["title_placeholders"] == {"name": STRAP_TITLE}
    form = await hass.config_entries.flow.async_configure(flow["flow_id"])
    assert form["type"] is FlowResultType.FORM
    assert form["step_id"] == "strap"
    assert form["description_placeholders"] == {
        "name": STRAP_TITLE,
        "address": STRAP_ADDRESS,
        "rssi": "-66",
        "scanner": "local",
    }

    # A strap the phone app is not connected to: set up in standalone mode.
    strap = network.add(SimStrap(STRAP_ADDRESS))
    form = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {CONF_MODE: Mode.STANDALONE.value}
    )
    assert form["type"] is FlowResultType.FORM
    assert form["step_id"] == "standalone"
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"],
        {
            CONF_STORED_RECORDS: StoredRecords.KEEP.value,
            CONF_LIVE_HEART_RATE: True,
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == STRAP_TITLE
    entry = result["result"]
    assert entry.unique_id == STRAP_ADDRESS
    assert dict(entry.data) == {"kind": "strap", "generation": 5, "serial_tail": "0001"}
    assert dict(entry.options) == {
        "mode": "standalone",
        "stored_records": "keep",
        "live_heart_rate": True,
    }

    await wait_for(lambda: entry.runtime_data.state.connected)
    assert registered(hass, entry) == {
        CONNECTED: True,
        ON_WRIST: True,
        CHARGING: True,
        POWERPACK_ATTACHED: True,
        BUZZ: True,
        DOUBLE_TAP: True,
        HEART_RATE: True,
        HRV: True,
        RR_INTERVAL: False,
        BATTERY: True,
        BATTERY_VOLTAGE: True,
        SIGNAL_STRENGTH: False,
    }
    strap.send_live_heart_rate(61)
    assert states(hass) == {
        CONNECTED: STATE_ON,
        ON_WRIST: STATE_ON,
        CHARGING: STATE_UNKNOWN,
        POWERPACK_ATTACHED: STATE_UNKNOWN,
        BUZZ: STATE_UNKNOWN,
        DOUBLE_TAP: STATE_UNKNOWN,
        HEART_RATE: "61",
        HRV: STATE_UNKNOWN,
        BATTERY: "87.1",
        BATTERY_VOLTAGE: STATE_UNKNOWN,
    }

    await unload(hass, entry)


async def test_broadcasting_strap_advertisement(
    hass: HomeAssistant, network: SimNetwork
) -> None:
    service_info = proxy_service_info(ADVERTISED_BY_BROADCASTING_STRAP)
    assert service_info.address == STRAP_ADDRESS
    assert service_info.name == STRAP_NAME
    assert service_info.service_uuids == [UUID_HEART_RATE_SERVICE]

    flow = await discover(hass, service_info)
    assert flow["step_id"] == "strap"
    assert flow["context"]["title_placeholders"] == {"name": STRAP_TITLE}
    form = await hass.config_entries.flow.async_configure(flow["flow_id"])
    assert form["type"] is FlowResultType.FORM
    assert form["step_id"] == "strap"
    assert form["description_placeholders"] == {
        "name": STRAP_TITLE,
        "address": STRAP_ADDRESS,
        "rssi": "-75",
        "scanner": "local",
    }

    # A strap that broadcasts its heart rate next to the phone app.
    strap = WatchedStrap(STRAP_ADDRESS)
    network.add(strap)
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {CONF_MODE: Mode.BROADCAST.value}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == STRAP_TITLE
    entry = result["result"]
    assert entry.unique_id == STRAP_ADDRESS
    # The advertisement does not tell the generation. The first session does.
    assert result["data"] == {
        "kind": "strap",
        "generation": None,
        "serial_tail": "0001",
    }
    assert dict(entry.options) == {"mode": "broadcast"}

    await wait_for(lambda: entry.runtime_data.state.connected)
    assert entry.data[CONF_GENERATION] == 5
    assert registered(hass, entry) == {
        CONNECTED: True,
        HEART_RATE: True,
        HRV: True,
        RR_INTERVAL: False,
        BATTERY: True,
        SIGNAL_STRENGTH: False,
    }
    strap.send_heart_rate_measurement(97)
    assert states(hass) == {
        CONNECTED: STATE_ON,
        HEART_RATE: "97",
        HRV: STATE_UNKNOWN,
        BATTERY: "87.0",
    }

    await unload(hass, entry)
    assert strap.writes == []


async def test_powerpack_gatt_capture(
    hass: HomeAssistant, network: SimNetwork, device_registry: dr.DeviceRegistry
) -> None:
    capture = load_fixture("whoop5_powerpack_gatt.json")
    read = {
        characteristic["uuid"]: characteristic
        for service in capture
        for characteristic in service["chars"]
    }
    pack = network.add(SimPowerPack(POWERPACK_ADDRESS))
    inject_service_info(hass, POWERPACK_SERVICE_INFO)
    entry = powerpack_entry()
    await setup_entry(hass, entry)
    state = entry.runtime_data.state
    await wait_for(lambda: state.counters.get("sessions") == 1 and not state.connected)

    battery = hass.states.get(POWERPACK_BATTERY)
    assert battery.state == "3.0"
    assert float(battery.state) == int(read[UUID_BATTERY_LEVEL]["val_hex"], 16) == 3
    assert battery.attributes["unit_of_measurement"] == "%"

    device = device_registry.async_get_device_by_identifier(
        (DOMAIN, POWERPACK_ADDRESS), entry.entry_id
    )
    assert device.name == POWERPACK_TITLE
    assert device.manufacturer == "WHOOP"
    assert device.model == read[UUID_MODEL_NUMBER]["val_txt"] == "Wireless PowerPack"
    assert device.sw_version == read[UUID_FIRMWARE_REVISION]["val_txt"] == "3.30.7.0"
    assert device.hw_version == read[UUID_HARDWARE_REVISION]["val_txt"] == "16"
    assert device.serial_number == read[UUID_SERIAL_NUMBER]["val_txt"] == "B5CP0000001"
    # Read, and let go of.
    assert pack.connections == 1
    assert not pack.connected

    await unload(hass, entry)


async def test_coexistence_capture(hass: HomeAssistant, network: SimNetwork) -> None:
    capture = load_fixture("whoop5_coexistence_0x180d.json")
    samples = capture["hr_samples"]
    assert capture["address"] == STRAP_ADDRESS
    strap = WatchedStrap(STRAP_ADDRESS, battery=capture["battery_0x2a19_pct"])
    network.add(strap)
    # The strap advertises as it did while the phone app was connected to it.
    inject_service_info(hass, proxy_service_info(ADVERTISED_BY_BROADCASTING_STRAP))
    entry = strap_entry(generation=None)
    events = async_capture_events(hass, EVENT_STATE_CHANGED)
    await setup_entry(hass, entry)
    coordinator = entry.runtime_data
    await wait_for(lambda: coordinator.state.connected)

    assert hass.states.get(BATTERY).state == "87.0"
    assert float(hass.states.get(BATTERY).state) == capture["battery_0x2a19_pct"]

    taken: list[str] = []
    for sample in samples:
        strap.notify(UUID_HEART_RATE_MEASUREMENT, bytes.fromhex(sample["hex"]))
        taken.append(hass.states.get(HEART_RATE).state)
        assert hass.states.get(HRV).state == STATE_UNKNOWN
    assert taken == [str(sample["bpm"]) for sample in samples]
    assert taken == ["97", "97", "97", "98", "99", "100", "102", "104", "104", "106"]
    assert history(events, HEART_RATE) == [
        STATE_UNAVAILABLE,
        STATE_UNKNOWN,
        "97",
        "98",
        "99",
        "100",
        "102",
        "104",
        "106",
    ]
    assert coordinator.state.counters["heart_rate_samples"] == 10

    # The capture holds no interval between two beats.
    assert all(sample["rr_ms"] == [] for sample in samples)
    assert coordinator.state.rr_interval is None
    assert coordinator.state.hrv_rmssd is None
    assert set(history(events, HRV)) == {STATE_UNAVAILABLE, STATE_UNKNOWN}

    await unload(hass, entry)
    assert strap.writes == []
    assert strap.commands == []


async def test_unpaired_session_capture(
    hass: HomeAssistant, network: SimNetwork, device_registry: dr.DeviceRegistry
) -> None:
    strap = UnpairedStrap(STRAP_ADDRESS)
    network.add(strap)
    inject_service_info(hass, proxy_service_info(ADVERTISED_BY_UNPAIRED_STRAP))
    entry = strap_entry(mode=Mode.STANDALONE, stored_records=StoredRecords.KEEP)
    await setup_entry(hass, entry)
    coordinator = entry.runtime_data
    await wait_for(lambda: coordinator.state.connected)

    # The session opened on the captured responses: the battery of the first
    # hello, the wear state, and what the strap knows of its PowerPack.
    assert strap.unanswered == []
    assert [command for command, _ in strap.commands] == [
        145, 145, 10, 84, 151, 48, 3,
    ]  # fmt: skip
    assert strap.commands[:2] == [(145, b"\x03"), (145, b"\x01")]
    assert states(hass) == {
        CONNECTED: STATE_ON,
        ON_WRIST: STATE_ON,
        CHARGING: STATE_UNKNOWN,
        POWERPACK_ATTACHED: STATE_UNKNOWN,
        BUZZ: STATE_UNKNOWN,
        DOUBLE_TAP: STATE_UNKNOWN,
        HEART_RATE: STATE_UNKNOWN,
        HRV: STATE_UNKNOWN,
        BATTERY: "70.8",
        BATTERY_VOLTAGE: STATE_UNKNOWN,
    }
    assert coordinator.powerpack_info == PowerPackInfo(
        present=True, address=POWERPACK_ADDRESS, serial=POWERPACK_NAME, raw_charge=33
    )
    device = device_registry.async_get_device_by_identifier(
        (DOMAIN, STRAP_ADDRESS), entry.entry_id
    )
    assert device.sw_version == "50.38.1.0"
    assert device.model == "WHOOP 5.0"
    assert device.hw_version == "WG50_r45"
    assert device.serial_number == STRAP_SERIAL

    # The live heart rate stream, as the strap sent it. The capture does not
    # tell which characteristic a frame arrived on: the samples go out on the
    # one the phone-app session shows them on. One frame among them reports
    # on the PowerPack and changes nothing.
    taken: list[str] = []
    for frame in strap.stream:
        strap.notify(UUID_GEN5_DATA, frame)
        if frame[8] == PacketType.REALTIME_DATA:
            taken.append(hass.states.get(HEART_RATE).state)
    assert len(strap.stream) == len(UNPAIRED_LIVE_HEART_RATES) + 1
    assert taken == [str(heart_rate) for heart_rate in UNPAIRED_LIVE_HEART_RATES]
    assert coordinator.state.counters["heart_rate_samples"] == 19
    assert hass.states.get(HRV).state == STATE_UNKNOWN
    assert hass.states.get(BATTERY).state == "70.8"

    await unload(hass, entry)
    # Stored records stay on the strap: they were neither asked for (22) nor
    # acknowledged (23). The last command stopped the live heart rate.
    sent = [command for command, _ in strap.commands]
    assert 22 not in sent
    assert 23 not in sent
    assert sent == [145, 145, 10, 84, 151, 48, 3, 3]
    assert strap.commands[-1] == (3, b"\x00")
    assert strap.acknowledged == []
    assert strap.unanswered == []


async def read_stored_records(
    hass: HomeAssistant, entry: ConfigEntry, strap: TranscriptStrap, batches: int
) -> int:
    """Let the session read stored records until ``batches`` are acknowledged.

    Returns the number of transfers that took.
    """
    coordinator = entry.runtime_data
    transfers = 0
    synced = None
    while len(strap.acknowledged) < batches:
        await wait_for(lambda previous=synced: coordinator.state.last_sync != previous)
        synced = coordinator.state.last_sync
        transfers += 1
        if len(strap.acknowledged) < batches:
            # The next read of the stored records is due at once, but the
            # session looks for what is due once a second at most. The
            # clock is moved instead of waited for.
            await asyncio.sleep(0.02)
            async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=2))
    await settle(hass)
    return transfers


async def test_app_session_transcript(hass: HomeAssistant, network: SimNetwork) -> None:
    excerpt = [
        parse_frame(G5, bytes.fromhex(frame["hex"]))
        for frame in load_fixture("whoop5_app_session_excerpt.json")["frames"]
    ]
    app_acknowledged = [
        packet.content[4:12]
        for packet in excerpt
        if packet.packet_type == PacketType.COMMAND and packet.content[2] == 23
    ]
    assert len(app_acknowledged) == 40
    assert len(set(app_acknowledged)) == 40

    strap = WatchedTranscriptStrap(STRAP_ADDRESS)
    assert strap.app_acknowledgements == app_acknowledged
    network.add(strap)
    inject_service_info(hass, proxy_service_info(ADVERTISED_BY_UNPAIRED_STRAP))
    entry = strap_entry(
        mode=Mode.STANDALONE, stored_records=StoredRecords.READ_AND_CLEAR
    )
    events = async_capture_events(hass, EVENT_STATE_CHANGED)
    started = dt_util.utcnow()
    with patch(f"{COORDINATOR}.HISTORY_INTERVAL", 0.01):
        await setup_entry(hass, entry)
        coordinator = entry.runtime_data
        transfers = await read_stored_records(hass, entry, strap, 40)

    # The transcript holds five transfers that ran to their end. Every batch
    # arrived whole, as many frames as its end marker announces, and was
    # acknowledged as the app acknowledged it, in the same order.
    assert transfers == 5
    sent = [command for command, _ in strap.commands]
    assert sent.count(22) == 5
    assert sent.count(23) == 40
    assert sent.count(20) == 0
    assert strap.acknowledged == app_acknowledged
    assert strap.unanswered == []
    assert coordinator.state.counters == {
        "sessions": 1,
        "history_batches": 40,
        "history_records": 330,
    }
    assert "history_incomplete_batches" not in coordinator.state.counters

    # The stored double taps came back with the records, long after they
    # happened: the event entity did not fire for any of them.
    assert strap.sent_events(UUID_GEN5_DATA, EventId.DOUBLE_TAP) == 146
    assert history(events, DOUBLE_TAP) == [STATE_UNKNOWN]
    assert hass.states.get(DOUBLE_TAP).attributes["event_type"] is None
    assert "double_taps" not in coordinator.state.counters

    # So did the times the strap was put on its charger and taken off it,
    # months ago: they say nothing about now.
    assert strap.sent_events(UUID_GEN5_DATA, EventId.CHARGING_ON) == 5
    assert strap.sent_events(UUID_GEN5_DATA, EventId.CHARGING_OFF) == 6
    assert history(events, CHARGING) == [STATE_UNAVAILABLE, STATE_UNKNOWN]
    # Nor do the stored times it was taken off the wrist. That it is on the
    # wrist, the strap said as the session opened and again as it happened.
    assert strap.sent_events(UUID_GEN5_DATA, EventId.WRIST_OFF) == 2
    assert strap.sent_events(UUID_GEN5_EVENTS, EventId.WRIST_ON) == 1
    assert strap.sent_events(UUID_GEN5_EVENTS, EventId.WRIST_OFF) == 0
    assert history(events, ON_WRIST) == [STATE_UNAVAILABLE, STATE_ON]

    # What the records say is shown once for each transfer, from its newest
    # record: of 330 records, the sensors took four.
    assert history(events, STEPS) == [
        STATE_UNAVAILABLE,
        STATE_UNKNOWN,
        "27",
        "81",
        "89",
    ]
    assert history(events, SKIN_TEMPERATURE) == [
        STATE_UNAVAILABLE,
        STATE_UNKNOWN,
        "27.64",
        "27.75",
        "27.7",
        "27.63",
    ]
    assert history(events, ACTIVITY) == [STATE_UNAVAILABLE, STATE_UNKNOWN, "still"]
    assert coordinator.state.last_record == dt_util.utc_from_timestamp(1798065480)

    assert started <= coordinator.state.last_sync <= dt_util.utcnow()
    assert states(hass) == {
        CONNECTED: STATE_ON,
        ON_WRIST: STATE_ON,
        CHARGING: STATE_UNKNOWN,
        POWERPACK_ATTACHED: STATE_UNKNOWN,
        BUZZ: STATE_UNKNOWN,
        DOUBLE_TAP: STATE_UNKNOWN,
        HEART_RATE: STATE_UNKNOWN,
        HRV: STATE_UNKNOWN,
        BATTERY: "87.1",
        BATTERY_VOLTAGE: STATE_UNKNOWN,
        SKIN_TEMPERATURE: "27.63",
        STEPS: "89",
        ACTIVITY: "still",
        REST_STATE: "wake",
        BLOOD_OXYGEN: STATE_UNKNOWN,
        # An evening on the wrist: no sleep to estimate anything from.
        **dict.fromkeys(SLEEP_ESTIMATES, STATE_UNKNOWN),
        LAST_SYNC: coordinator.state.last_sync.isoformat(timespec="seconds"),
    }
    assert registered(hass, entry) == {
        CONNECTED: True,
        ON_WRIST: True,
        CHARGING: True,
        POWERPACK_ATTACHED: True,
        BUZZ: True,
        DOUBLE_TAP: True,
        HEART_RATE: True,
        HRV: True,
        RR_INTERVAL: False,
        BATTERY: True,
        BATTERY_VOLTAGE: True,
        SKIN_TEMPERATURE: True,
        STEPS: True,
        ACTIVITY: True,
        MOVEMENT: False,
        REST_STATE: True,
        BLOOD_OXYGEN: True,
        **dict.fromkeys(SLEEP_ESTIMATES, True),
        LAST_SYNC: True,
        SIGNAL_STRENGTH: False,
    }

    # The live samples of the session, which the app asked for after the
    # stored records.
    taken: list[str] = []
    for frame in strap.live_samples:
        strap.notify(UUID_GEN5_DATA, frame)
        taken.append(hass.states.get(HEART_RATE).state)
    assert taken == [str(heart_rate) for heart_rate in APP_LIVE_HEART_RATES]
    assert coordinator.state.counters["heart_rate_samples"] == 28
    assert hass.states.get(HRV).state == STATE_UNKNOWN

    await unload(hass, entry)
    assert strap.unanswered == []
    assert strap.acknowledged == app_acknowledged


async def test_app_session_with_a_lost_frame(
    hass: HomeAssistant, network: SimNetwork
) -> None:
    # Of the 74 frames of the third batch the strap sends, the fifth does
    # not arrive.
    strap = LossyTranscriptStrap(STRAP_ADDRESS, lose=(3, 5))
    app_acknowledged = strap.app_acknowledgements
    network.add(strap)
    inject_service_info(hass, proxy_service_info(ADVERTISED_BY_UNPAIRED_STRAP))
    entry = strap_entry(
        mode=Mode.STANDALONE, stored_records=StoredRecords.READ_AND_CLEAR
    )
    await setup_entry(hass, entry)
    coordinator = entry.runtime_data
    await wait_for(lambda: strap.commands[-1:] == [(Command.ABORT_HISTORY, b"\x00")])
    await settle(hass)

    # What went out for that batch: its two markers, and one frame less than
    # the end marker announces.
    assert len(strap.lost) == 1
    stored = [data for uuid, data in strap.sent if uuid == UUID_GEN5_DATA]
    markers = [
        (position, parse_history_marker(parse_frame(G5, data)))
        for position, data in enumerate(stored)
        if data[8] == PacketType.METADATA
    ]
    assert [marker.kind for _, marker in markers] == [1, 2, 1, 2, 1, 2]
    assert [marker.count for _, marker in markers] == [0, 96, 0, 52, 0, 74]
    assert [
        end - start - 1
        for (start, _), (end, _) in zip(markers[::2], markers[1::2], strict=True)
    ] == [96, 52, 73]

    # The two batches before it were acknowledged. It was not: the transfer
    # was stopped, and the strap keeps the batch for the next one.
    assert strap.acknowledged == app_acknowledged[:2]
    assert markers[5][1].token == app_acknowledged[2]
    assert [command for command, _ in strap.commands] == [
        145, 145, 10, 84, 151, 48, 3, 34, 22, 23, 23, 20,
    ]  # fmt: skip
    assert strap.commands[-1] == (20, b"\x00")
    assert strap.unanswered == []
    assert coordinator.state.counters == {
        "sessions": 1,
        "history_records": 0,
        "history_batches": 2,
        "history_incomplete_batches": 1,
    }
    # The transfer did not run to its end, and the session goes on.
    assert coordinator.state.last_sync is None
    assert hass.states.get(LAST_SYNC).state == STATE_UNKNOWN
    assert hass.states.get(CONNECTED).state == STATE_ON

    await unload(hass, entry)
    assert strap.acknowledged == app_acknowledged[:2]


def test_app_session_holds_every_frame() -> None:
    capture = load_fixture("whoop5_app_session.json")
    assert set(capture) == {"description", "captured_date", "blanked", "frames"}
    frames = capture["frames"]
    assert len(frames) == 2315
    assert all(set(frame) == {"ch", "hex"} for frame in frames)

    packets = []
    for frame in frames:
        packet = parse_frame(G5, bytes.fromhex(frame["hex"]))
        assert packet is not None, frame["hex"]
        packets.append((frame["ch"], packet))
    assert Counter((channel, packet.packet_type) for channel, packet in packets) == {
        ("command", PacketType.COMMAND): 65,
        ("replies", PacketType.COMMAND_RESPONSE): 73,
        ("events", PacketType.EVENT): 5,
        ("data", PacketType.REALTIME_DATA): 29,
        ("data", PacketType.HISTORICAL_DATA): 330,
        ("data", PacketType.EVENT): 380,
        ("data", PacketType.METADATA): 91,
        ("data", PacketType.CONSOLE_LOG): 1191,
        ("data", PacketType.PACK_EVENT): 151,
    }

    # The frames that are kept for the count alone: nothing of what they
    # said is left.
    blanked = [
        packet
        for _, packet in packets
        if packet.packet_type in (PacketType.CONSOLE_LOG, PacketType.PACK_EVENT)
    ]
    assert capture["blanked"] == {
        "console_text_frames": 1191,
        "powerpack_event_frames": 151,
    }
    assert len(blanked) == 1191 + 151
    assert all(set(packet.content[2:]) == {0x20} for packet in blanked)

    # Every batch holds as many frames as its end marker announces.
    announced: list[int] = []
    held: list[int] = []
    frames_in_batch: int | None = None
    orphaned = 0
    for channel, packet in packets:
        if channel != "data":
            continue
        marker = parse_history_marker(packet)
        if marker is None:
            if frames_in_batch is not None:
                frames_in_batch += 1
        elif marker.kind == MetadataKind.BATCH_START:
            assert frames_in_batch is None
            frames_in_batch = 0
        elif marker.kind == MetadataKind.BATCH_END and frames_in_batch is None:
            # The app stopped the first transfer after its first batch. The
            # strap repeated the end of that batch until the next transfer.
            orphaned += 1
        elif marker.kind == MetadataKind.BATCH_END:
            announced.append(marker.count)
            held.append(frames_in_batch)
            frames_in_batch = None
    assert frames_in_batch is None
    assert orphaned == 4
    assert len(announced) == 41
    assert held == announced
    assert announced[:4] == [96, 96, 52, 74]
    assert sum(announced) == 2052


def test_excerpt_frames_verify() -> None:
    capture = load_fixture("whoop5_app_session_excerpt.json")
    assert set(capture) == {"description", "captured_date", "frames"}
    frames = capture["frames"]
    assert len(frames) == 422
    transcript = {
        frame["hex"] for frame in load_fixture("whoop5_app_session.json")["frames"]
    }

    packets = []
    for frame in frames:
        packet = parse_frame(G5, bytes.fromhex(frame["hex"]))
        assert packet is not None, frame["hex"]
        assert packet.packet_type == frame["ptype"]
        assert (packet.packet_type == PacketType.COMMAND) == (frame["dir"] == "TX")
        # An event frame names its event by number, and no other frame does.
        event = parse_event(packet)
        assert frame.get("event") == (event.event_id if event else None)
        # The transcript is the same session, in full.
        assert frame["hex"] in transcript
        packets.append(packet)

    events = [parse_event(packet) for packet in packets]
    battery = [
        event for event in events if event and event.event_id == EventId.BATTERY_LEVEL
    ]
    assert len(battery) == 50
    assert battery[0].battery_percent == 70.4
    assert battery[0].battery_millivolts == 4124
    double_taps = [
        event for event in events if event and event.event_id == EventId.DOUBLE_TAP
    ]
    assert len(double_taps) == 146

    # Thirty stored records, each with the part of the session it is from:
    # ten from before the strap had a heart rate, twenty from the wrist.
    records = {
        frame["hex"]: (frame["phase"], parse_history_record(packet))
        for frame, packet in zip(frames, packets, strict=True)
        if "phase" in frame
    }
    assert len(records) == 30
    assert all(record is not None for _, record in records.values())
    assert Counter(phase for phase, _ in records.values()) == {
        "warmup_no_hr": 10,
        "active_on_wrist": 20,
    }
    assert {
        phase: sorted(
            {record.heart_rate for part, record in records.values() if part == phase}
        )
        for phase in ("warmup_no_hr", "active_on_wrist")
    } == {
        "warmup_no_hr": [0],
        "active_on_wrist": [69, 70, 71, 72, 73, 74, 76, 78, 80, 81, 82, 83, 85, 86],
    }
    assert sum(
        1 for packet in packets if packet.packet_type == PacketType.HISTORICAL_DATA
    ) == len(records)

    # The newest stored record holds what the replay of the session shows.
    newest = max((record for _, record in records.values()), key=lambda r: r.timestamp)
    assert newest.timestamp == 1798065480
    assert newest.steps == 89
    assert newest.skin_temperature_c == 27.63
    assert newest.activity == "still"


# --- Heart Rate Measurement notifications recorded next to the phone app ------


async def test_heart_rate_at_rest_capture(
    hass: HomeAssistant, network: SimNetwork, clock: Clock
) -> None:
    recorded = recorded_notifications("at_rest")
    assert len(recorded) == 120
    assert (recorded[0][0], recorded[-1][0]) == (0.0, 119.0)
    # Four of the notifications carry nothing but 2400, which the strap
    # sends when it has no beat to report, and two more a number above 2000
    # ms.
    carried = [
        [
            round(int.from_bytes(notification[at : at + 2], "little") * 1000 / 1024)
            for at in range(2, len(notification), 2)
        ]
        for _, notification in recorded
    ]
    assert [position for position, sent in enumerate(carried) if sent == [2344]] == [
        12, 72, 91, 103,
    ]  # fmt: skip
    assert (carried[26], carried[80]) == ([2020], [2080, 642, 509])
    strap, entry = await broadcasting_strap(hass, network)
    await enable(hass, entry, RR_INTERVAL)
    coordinator = entry.runtime_data
    events = async_capture_events(hass, EVENT_STATE_CHANGED)

    # Each notification arrives as long after the first as it was recorded.
    started = clock.now
    heart_rates: list[str] = []
    intervals: list[str] = []
    variability: list[str] = []
    for seconds, notification in recorded:
        clock.now = started + seconds
        strap.notify(UUID_HEART_RATE_MEASUREMENT, notification)
        heart_rates.append(hass.states.get(HEART_RATE).state)
        intervals.append(hass.states.get(RR_INTERVAL).state)
        variability.append(hass.states.get(HRV).state)

    assert heart_rates == [str(heart_rate) for heart_rate in AT_REST_HEART_RATES]
    assert coordinator.state.counters["heart_rate_samples"] == 120
    # The interval sensor never shows a number no heart made: where a
    # notification carries none that one could have, it keeps what it showed.
    assert intervals == [
        STATE_UNKNOWN if interval is None else str(interval)
        for interval in AT_REST_INTERVALS
    ]
    assert intervals[10:14] == ["534", "534", "534", "422"]
    assert intervals[25:28] == ["750", "750", "571"]
    assert intervals[79:81] == ["1180", "509"]
    assert not {"2344", "2020", "2080"} & set(intervals)
    # A value takes nine steps from one interval to the next. The tenth
    # notification completes them.
    assert variability[:9] == [STATE_UNKNOWN] * 9
    assert variability[9::10] == AT_REST_VARIABILITY
    assert hass.states.get(HRV).state == "54.7"
    assert coordinator.state.hrv_rmssd == 54.7
    assert coordinator.state.rr_interval == 560
    assert history(events, HRV)[:3] == ["47.4", "45.4", "45.8"]
    assert history(events, HRV)[-3:] == ["55.8", "55.2", "54.7"]

    # The strap falls silent. Past ten seconds its heart rate is no longer
    # shown; the variability of the last two minutes is, for ten minutes.
    clock.advance(HEART_RATE_MAX_AGE + 1)
    await wait_for(lambda: hass.states.get(HEART_RATE).state == STATE_UNKNOWN)
    assert hass.states.get(RR_INTERVAL).state == STATE_UNKNOWN
    assert hass.states.get(HRV).state == "54.7"
    clock.advance(HRV_MAX_AGE)
    await wait_for(lambda: hass.states.get(HRV).state == STATE_UNKNOWN)
    assert hass.states.get(CONNECTED).state == STATE_ON

    await unload(hass, entry)
    assert strap.writes == []
    assert strap.commands == []


async def test_heart_rate_without_a_reading_capture(
    hass: HomeAssistant, network: SimNetwork, clock: Clock
) -> None:
    recorded = recorded_notifications("no_reading")
    assert len(recorded) == 26
    strap, entry = await broadcasting_strap(hass, network)
    await enable(hass, entry, RR_INTERVAL)
    coordinator = entry.runtime_data
    events = async_capture_events(hass, EVENT_STATE_CHANGED)

    started = clock.now
    heart_rates: list[str] = []
    intervals: list[str] = []
    silences: list[tuple[int, float]] = []
    previous = 0.0
    for position, (seconds, notification) in enumerate(recorded):
        clock.now = started + seconds
        if seconds - previous > HEART_RATE_MAX_AGE:
            # The strap had sent nothing for longer than a heart rate is
            # shown: by now the one before is gone.
            await wait_for(lambda: hass.states.get(HEART_RATE).state == STATE_UNKNOWN)
            silences.append((position, round(seconds - previous, 2)))
        previous = seconds
        strap.notify(UUID_HEART_RATE_MEASUREMENT, notification)
        heart_rates.append(hass.states.get(HEART_RATE).state)
        intervals.append(hass.states.get(RR_INTERVAL).state)

    # While the strap has no reading it reports 0, which is not a heart rate.
    assert NO_READING_HEART_RATES.count(0) == 11
    assert heart_rates == [
        str(heart_rate) if heart_rate else STATE_UNKNOWN
        for heart_rate in NO_READING_HEART_RATES
    ]
    assert heart_rates[5:18] == ["120", *[STATE_UNKNOWN] * 11, "67"]
    assert silences == [(6, 16.07)]
    assert history(events, HEART_RATE) == [
        "118", "120", STATE_UNKNOWN, "67", "66", "63", "61", "60", "59", "53", "54",
    ]  # fmt: skip
    assert coordinator.state.counters["heart_rate_samples"] == 26
    # The interval between two beats went with the heart rate, and the
    # heart rates that came back carry none: it stays unknown to the end.
    assert intervals == [
        STATE_UNKNOWN, "1893", "896", "896", "1939", "1371", *[STATE_UNKNOWN] * 20,
    ]  # fmt: skip
    assert history(events, RR_INTERVAL) == [
        "1893", "896", "1939", "1371", STATE_UNKNOWN,
    ]  # fmt: skip
    # Four intervals in all: far too few for a value.
    assert history(events, HRV) == []
    assert hass.states.get(HRV).state == STATE_UNKNOWN
    assert hass.states.get(CONNECTED).state == STATE_ON

    await unload(hass, entry)
    assert strap.writes == []
    assert strap.commands == []


async def test_consecutive_intervals_capture(
    hass: HomeAssistant, network: SimNetwork, clock: Clock
) -> None:
    recorded = recorded_notifications("consecutive_intervals")
    assert len(recorded) == 40
    # The intervals as the strap sent them: sixteen bits each, in 1/1024 s,
    # after the flags and the heart rate.
    sent = [
        [
            round(int.from_bytes(notification[at : at + 2], "little") * 1000 / 1024)
            for at in range(2, len(notification), 2)
        ]
        for _, notification in recorded
    ]
    assert sum(len(intervals) for intervals in sent) == 77
    assert [intervals[-1] for intervals in sent] == CONSECUTIVE_INTERVALS
    assert sent[:3] == [[506], [524, 519, 600, 531], [552, 541]]

    strap, entry = await broadcasting_strap(hass, network)
    # The interval sensor is one the user turns on.
    await enable(hass, entry, RR_INTERVAL)
    coordinator = entry.runtime_data
    assert hass.states.get(RR_INTERVAL).state == STATE_UNKNOWN
    assert hass.states.get(RR_INTERVAL).attributes["unit_of_measurement"] == "ms"

    started = clock.now
    heart_rates: list[str] = []
    intervals: list[str] = []
    variability: list[str] = []
    for seconds, notification in recorded:
        clock.now = started + seconds
        strap.notify(UUID_HEART_RATE_MEASUREMENT, notification)
        heart_rates.append(hass.states.get(HEART_RATE).state)
        intervals.append(hass.states.get(RR_INTERVAL).state)
        variability.append(hass.states.get(HRV).state)

    assert heart_rates == [str(heart_rate) for heart_rate in CONSECUTIVE_HEART_RATES]
    assert intervals == [str(interval) for interval in CONSECUTIVE_INTERVALS]
    # Nine steps from one interval to the next are in by the fifth
    # notification.
    assert variability[:5] == [*[STATE_UNKNOWN] * 4, "39.3"]
    assert variability[9::10] == ["31.9", "26.0", "29.7", "29.6"]
    assert coordinator.state.hrv_rmssd == 29.6
    assert coordinator.state.counters["heart_rate_samples"] == 40

    await unload(hass, entry)
    assert strap.writes == []
    assert strap.commands == []


async def test_beat_intervals_capture(
    hass: HomeAssistant, network: SimNetwork, clock: Clock
) -> None:
    live = [
        (frame["t"], data)
        for frame in load_fixture("whoop5_beat_intervals.json")["frames"]
        if frame["ch"] == "data"
        and (data := bytes.fromhex(frame["hex"]))[8] == PacketType.REALTIME_DATA
    ]
    assert len(live) == 17
    # The intervals as the strap sent them: how many, then sixteen bits each,
    # in 1/1024 s. 2400 is the largest number in the recording.
    sent = [
        [
            int.from_bytes(sample[at : at + 2], "little")
            for at in range(18, 18 + 2 * sample[17], 2)
        ]
        for _, sample in live
    ]
    assert sent[:8] == [[], [2400], [569], [], [], [2400], [1381], [437, 464, 438]]
    assert sum(len(intervals) for intervals in sent) == 24
    assert max(max(intervals) for intervals in sent if intervals) == 2400
    in_milliseconds = [
        [round(interval * 1000 / 1024) for interval in intervals] for intervals in sent
    ]
    # The sensor shows the newest of them that a heart could have made, 300
    # ms to 2000 ms, and else what it showed before: the two samples that
    # carry only the 2344 ms of the strap's largest number change nothing.
    assert BEAT_HEART_RATES.count(0) == 0
    shown: list[int | None] = []
    for intervals in in_milliseconds:
        beats = [interval for interval in intervals if 300 <= interval <= 2000]
        shown.append(beats[-1] if beats else (shown[-1] if shown else None))
    assert shown == BEAT_INTERVALS
    assert [in_milliseconds[1], in_milliseconds[5]] == [[2344], [2344]]

    strap = WatchedStrap(STRAP_ADDRESS)
    network.add(strap)
    inject_service_info(hass, proxy_service_info(ADVERTISED_BY_UNPAIRED_STRAP))
    entry = strap_entry(mode=Mode.STANDALONE, stored_records=StoredRecords.KEEP)
    await setup_entry(hass, entry)
    await wait_for(lambda: entry.runtime_data.state.connected)
    await enable(hass, entry, RR_INTERVAL)
    coordinator = entry.runtime_data
    assert strap.live_heart_rate is True
    assert hass.states.get(RR_INTERVAL).state == STATE_UNKNOWN

    # Each sample arrives as long after the first as it was recorded.
    started = clock.now
    heart_rates: list[str] = []
    intervals: list[str] = []
    variability: list[str] = []
    for seconds, sample in live:
        clock.now = started + seconds - live[0][0]
        strap.notify(UUID_GEN5_DATA, sample)
        heart_rates.append(hass.states.get(HEART_RATE).state)
        intervals.append(hass.states.get(RR_INTERVAL).state)
        variability.append(hass.states.get(HRV).state)

    def as_states(values: list[Any]) -> list[str]:
        return [STATE_UNKNOWN if value is None else str(value) for value in values]

    assert heart_rates == as_states(BEAT_HEART_RATES)
    assert intervals == as_states(BEAT_INTERVALS)
    # The eleventh sample completes nine steps from one interval to the
    # next. The two intervals of 2344 ms are too long to lie between two
    # beats, and the step from 1349 ms to 427 ms is too large to be one
    # between beats that follow each other: they are left out.
    assert variability == as_states(BEAT_VARIABILITY)
    assert coordinator.state.hrv_rmssd == 30.8
    assert coordinator.state.counters["heart_rate_samples"] == 17

    await unload(hass, entry)
    assert [command for command, _ in strap.commands if command in (22, 23)] == []


async def test_evening_actions_capture(
    hass: HomeAssistant, network: SimNetwork, device_registry: dr.DeviceRegistry
) -> None:
    frames = load_fixture("whoop5_evening_actions.json")["frames"]
    assert len(frames) == 101
    assert Counter(frame["ch"] for frame in frames) == {
        "command": 11,
        "replies": 14,
        "events": 26,
        "data": 50,
    }
    # What the strap pushed as it happened, and what it stored and sent with
    # its records, by the number of the event.
    happened: dict[str, Counter[int]] = {"events": Counter(), "data": Counter()}
    for frame in frames:
        packet = parse_frame(G5, bytes.fromhex(frame["hex"]))
        assert packet is not None, frame["hex"]
        if frame["ch"] in happened and (event := parse_event(packet)) is not None:
            happened[frame["ch"]][event.event_id] += 1
    assert {
        event_id: happened["events"][event_id]
        for event_id in (14, 10, 9, 7, 8, 21, 22, 3)
    } == {14: 7, 10: 2, 9: 2, 7: 1, 8: 1, 21: 1, 22: 1, 3: 3}
    assert {
        event_id: happened["data"][event_id]
        for event_id in (14, 10, 9, 7, 8, 21, 22, 3)
    } == {14: 1, 10: 1, 9: 1, 7: 1, 8: 0, 21: 1, 22: 0, 3: 1}

    # A strap on the firmware of that evening, set up to leave its stored
    # records alone.
    strap = WatchedStrap(STRAP_ADDRESS, firmware="50.44.1.0")
    network.add(strap)
    inject_service_info(hass, proxy_service_info(ADVERTISED_BY_UNPAIRED_STRAP))
    entry = strap_entry(mode=Mode.STANDALONE, stored_records=StoredRecords.KEEP)
    await setup_entry(hass, entry)
    coordinator = entry.runtime_data
    await wait_for(lambda: coordinator.state.connected)
    await settle(hass)
    # This firmware answers revision 3 of the command that opens a session,
    # so it is asked once.
    opening = [145, 10, 84, 151, 48, 3]
    assert [command for command, _ in strap.commands] == opening
    assert strap.commands[0] == (145, b"\x03")
    assert (
        device_registry.async_get_device_by_identifier(
            (DOMAIN, STRAP_ADDRESS), entry.entry_id
        ).sw_version
        == "50.44.1.0"
    )
    assert states(hass) == {
        CONNECTED: STATE_ON,
        ON_WRIST: STATE_ON,
        CHARGING: STATE_UNKNOWN,
        POWERPACK_ATTACHED: STATE_UNKNOWN,
        BUZZ: STATE_UNKNOWN,
        DOUBLE_TAP: STATE_UNKNOWN,
        HEART_RATE: STATE_UNKNOWN,
        HRV: STATE_UNKNOWN,
        BATTERY: "87.1",
        BATTERY_VOLTAGE: STATE_UNKNOWN,
    }

    # Everything the strap notified, in order, each on its characteristic.
    events = async_capture_events(hass, EVENT_STATE_CHANGED)
    timeline: list[tuple[float, dict[str, str]]] = []
    tapped_at: list[str] = []
    for frame in frames:
        if frame["ch"] not in NOTIFIED_ON:
            continue
        seen = len(events)
        strap.notify(NOTIFIED_ON[frame["ch"]], bytes.fromhex(frame["hex"]))
        changed: dict[str, str] = {}
        for event in events[seen:]:
            entity_id, state = event.data["entity_id"], event.data["new_state"]
            if entity_id == DOUBLE_TAP:
                assert state.attributes["event_type"] == "double_tap"
                tapped_at.append(state.attributes["tapped_at"])
                changed[entity_id] = FIRED
            else:
                changed[entity_id] = state.state
        if changed:
            timeline.append((frame["t"], changed))

    # The double tap fired for each of the seven the strap pushed, and not
    # for the copy it stored. The wrist, the charger and the PowerPack
    # followed what the strap pushed; what it stored of them, and the stored
    # battery level that arrived after three newer ones, changed nothing.
    assert timeline == EVENING_TIMELINE
    assert len(tapped_at) == 7
    assert coordinator.state.counters == {"sessions": 1, "double_taps": 7}
    assert states(hass) == {
        CONNECTED: STATE_ON,
        ON_WRIST: STATE_ON,
        CHARGING: STATE_OFF,
        POWERPACK_ATTACHED: STATE_OFF,
        BUZZ: STATE_UNKNOWN,
        DOUBLE_TAP: hass.states.get(DOUBLE_TAP).state,
        HEART_RATE: STATE_UNKNOWN,
        HRV: STATE_UNKNOWN,
        BATTERY: "88.0",
        BATTERY_VOLTAGE: "4.394",
    }
    assert hass.states.get(DOUBLE_TAP).state not in (STATE_UNKNOWN, STATE_UNAVAILABLE)

    # Nothing was written to the strap for any of it: its stored records
    # were neither asked for (22) nor acknowledged (23).
    assert [command for command, _ in strap.commands] == opening
    assert len(strap.writes) == len(opening)

    # The strap goes out of reach and comes back. Whether it is on its
    # charger or its PowerPack now is not known until it says so again; that
    # it is on the wrist, it is asked as the session opens.
    strap.drop()
    await wait_for(
        lambda: (
            coordinator.state.counters["sessions"] == 2 and coordinator.state.connected
        )
    )
    await settle(hass)
    assert states(hass) == {
        CONNECTED: STATE_ON,
        ON_WRIST: STATE_ON,
        CHARGING: STATE_UNKNOWN,
        POWERPACK_ATTACHED: STATE_UNKNOWN,
        BUZZ: STATE_UNKNOWN,
        DOUBLE_TAP: hass.states.get(DOUBLE_TAP).state,
        HEART_RATE: STATE_UNKNOWN,
        HRV: STATE_UNKNOWN,
        BATTERY: "87.1",
        BATTERY_VOLTAGE: "4.394",
    }
    assert len(tapped_at) == 7

    await unload(hass, entry)
    assert [command for command, _ in strap.commands] == [*opening, *opening, 3]
    assert strap.commands[-1] == (3, b"\x00")
    assert strap.acknowledged == []


async def test_evening_actions_capture_in_broadcast_mode(
    hass: HomeAssistant, network: SimNetwork
) -> None:
    frames = load_fixture("whoop5_evening_actions.json")["frames"]
    strap = WatchedStrap(STRAP_ADDRESS, firmware="50.44.1.0")
    network.add(strap)
    inject_service_info(hass, proxy_service_info(ADVERTISED_BY_BROADCASTING_STRAP))
    entry = strap_entry()
    await setup_entry(hass, entry)
    coordinator = entry.runtime_data
    await wait_for(lambda: coordinator.state.connected)
    await settle(hass)
    before = {
        CONNECTED: STATE_ON,
        HEART_RATE: STATE_UNKNOWN,
        HRV: STATE_UNKNOWN,
        BATTERY: "87.0",
    }
    assert states(hass) == before
    # Home Assistant listens to the heart rate and the battery level, and to
    # nothing the strap keeps for its phone app.
    (client,) = strap.clients
    assert set(client.subscriptions) == {
        UUID_HEART_RATE_MEASUREMENT,
        UUID_BATTERY_LEVEL,
    }

    events = async_capture_events(hass, EVENT_STATE_CHANGED)
    notified = 0
    for frame in frames:
        if frame["ch"] in NOTIFIED_ON:
            strap.notify(NOTIFIED_ON[frame["ch"]], bytes.fromhex(frame["hex"]))
            notified += 1
    await settle(hass)

    assert notified == 76
    assert events == []
    assert states(hass) == before
    assert registered(hass, entry) == {
        CONNECTED: True,
        HEART_RATE: True,
        HRV: True,
        RR_INTERVAL: False,
        BATTERY: True,
        SIGNAL_STRENGTH: False,
    }
    assert coordinator.state.counters == {"sessions": 1}
    assert coordinator.state.worn is None
    assert coordinator.state.charging is None
    assert coordinator.state.powerpack_attached is None

    await unload(hass, entry)
    assert strap.writes == []
    assert strap.commands == []
