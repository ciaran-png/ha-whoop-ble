"""Test setting up and unloading WHOOP BLE entries, and the buzz action."""

import asyncio
from collections.abc import AsyncGenerator, Callable
from functools import partial
import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import probatio
import pytest
import yaml

from custom_components.whoop_ble import PLATFORMS
from custom_components.whoop_ble.const import (
    ATTR_PULSES,
    CONF_GENERATION,
    CONF_STORED_RECORDS,
    DEFAULT_BUZZ_PULSES,
    DEFAULT_STORED_RECORDS,
    DOMAIN,
    SERVICE_BUZZ,
    Mode,
    StoredRecords,
)
from custom_components.whoop_ble.coordinator import WhoopCoordinator
from custom_components.whoop_ble.protocol import Command, Generation, parse_frame
from custom_components.whoop_ble.protocol.const import (
    MAX_BUZZ_PULSES,
    UUID_GEN5_SERVICE,
    UUID_HEART_RATE_SERVICE,
    UUID_POWERPACK_SERVICE,
)
from custom_components.whoop_ble.sensor import SENSORS, WhoopSensor
from homeassistant.components.bluetooth import BluetoothServiceInfoBleak
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import (
    ATTR_DEVICE_ID,
    EVENT_STATE_CHANGED,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    Platform,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.setup import async_setup_component

from . import POWERPACK_ADDRESS, STRAP_ADDRESS, STRAP_TITLE
from .common import (
    POWERPACK_SERVICE_INFO,
    STRAP_BROADCAST_SERVICE_INFO,
    STRAP_SERVICE_INFO,
    inject_service_info,
    make_service_info,
    powerpack_entry,
    settle,
    strap_entry,
    wait_for,
)
from .helpers import MockConfigEntry, async_capture_events
from .sim import SimDevice, SimNetwork, SimPowerPack, SimStrap, load_fixture

pytestmark = pytest.mark.timeout(30)

# A generation 4 strap, by the service and the name it advertises.
GEN4_ADDRESS = "AA:BB:CC:50:00:04"
GEN4_NAME = "WHOOP 4A0000001"
GEN4_SERVICE = "61080001-8d6d-82b8-614a-1c8cb0f8dcc6"

INTEGRATION = Path(__file__).parent.parent / "custom_components" / DOMAIN
STRINGS = json.loads((INTEGRATION / "strings.json").read_text())

BUZZ_COMMANDS = (Command.RUN_HAPTICS_GEN5, Command.RUN_HAPTICS_GEN4)

STANDALONE = partial(
    strap_entry, mode=Mode.STANDALONE, stored_records=StoredRecords.KEEP
)

# The entities of a strap by the end of their unique id: those every strap
# has, those only a standalone strap has, and those of a strap whose stored
# records are read.
BROADCAST_ENTITIES = {
    "connected",
    "heart_rate",
    "hrv",
    "rr_interval",
    "battery",
    "rssi",
}
STANDALONE_ENTITIES = {
    "worn",
    "charging",
    "powerpack_attached",
    "battery_voltage",
    "buzz",
    "double_tap",
}
STORED_RECORD_ENTITIES = {
    "skin_temperature",
    "steps",
    "activity",
    "movement",
    "rest_state",
    "blood_oxygen",
    "sleep_stage",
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
    "last_sync",
}


def _captured_buzz() -> bytes:
    """Return the payload of the buzz command in the captured app session."""
    (payload,) = [
        packet.content[3:]
        for frame in load_fixture("whoop5_app_session.json")["frames"]
        if frame["ch"] == "command"
        and (packet := parse_frame(Generation.GEN5, bytes.fromhex(frame["hex"])))
        and packet.content[2] == Command.RUN_HAPTICS_GEN5
    ]
    return payload


CAPTURED_BUZZ = _captured_buzz()


@pytest.fixture(autouse=True)
async def end_sessions(
    hass: HomeAssistant, network: SimNetwork
) -> AsyncGenerator[None]:
    """Keep every session simulated, and end those a test left open.

    A test that fails before it unloads its entries would otherwise leave
    their sessions running.
    """
    yield
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.state is ConfigEntryState.LOADED:
            assert await hass.config_entries.async_unload(entry.entry_id)


def _sessions(address: str) -> list[asyncio.Task[Any]]:
    """Return the running background tasks that hold the session with a device."""
    name = f"{DOMAIN} session {address}"
    return [
        task
        for task in asyncio.all_tasks()
        if task.get_name() == name and not task.done()
    ]


async def _async_setup(
    hass: HomeAssistant, entry: MockConfigEntry, *heard: BluetoothServiceInfoBleak
) -> WhoopCoordinator:
    """Set up an entry, once Home Assistant heard the given advertisements."""
    entry.add_to_hass(hass)
    for info in heard:
        inject_service_info(hass, info)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    return entry.runtime_data


async def _async_unload(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Unload an entry."""
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED


async def _async_connect_strap(
    hass: HomeAssistant, network: SimNetwork, entry: MockConfigEntry
) -> SimStrap:
    """Set up the entry of a generation 5 strap and wait for its session."""
    strap = SimStrap(STRAP_ADDRESS)
    network.add(strap)
    coordinator = await _async_setup(hass, entry, STRAP_SERVICE_INFO)
    await wait_for(lambda: coordinator.state.connected)
    return strap


def _entities(hass: HomeAssistant, entry: ConfigEntry) -> list[er.RegistryEntry]:
    """Return the entities of an entry."""
    return er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)


def _states(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, str]:
    """Return the states of an entry's entities, by the end of their unique id."""
    return {
        entity.unique_id.removeprefix(f"{entry.unique_id}_"): state.state
        for entity in _entities(hass, entry)
        if (state := hass.states.get(entity.entity_id)) is not None
    }


def _device_id(hass: HomeAssistant, entry: ConfigEntry) -> str:
    """Return the id of the device of an entry."""
    (device,) = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    return device.id


def _buzzes(device: SimStrap) -> list[tuple[int, bytes]]:
    """Return the buzz commands a strap received."""
    return [
        (command, payload)
        for command, payload in device.commands
        if command in BUZZ_COMMANDS
    ]


def _entity_keys(hass: HomeAssistant, entry: ConfigEntry) -> set[str]:
    """Return what the entities of an entry are, by the end of their unique id."""
    return {
        entity.unique_id.removeprefix(f"{entry.unique_id}_")
        for entity in _entities(hass, entry)
    }


async def _async_buzz(hass: HomeAssistant, device_id: Any, **data: Any) -> None:
    """Call the buzz action.

    Home Assistant reports the use of what it has deprecated, and every test
    in which it reports that of this integration fails.
    """
    await hass.services.async_call(
        DOMAIN, SERVICE_BUZZ, {ATTR_DEVICE_ID: device_id, **data}, blocking=True
    )


def _assert_error(error: HomeAssistantError, key: str) -> None:
    """Assert that an error is one of the integration's, with its English text."""
    assert error.translation_domain == DOMAIN
    assert error.translation_key == key
    message = STRINGS["exceptions"][key]["message"].format(
        **(error.translation_placeholders or {})
    )
    # Home Assistant shows the text without the period at its end.
    assert str(error).rstrip(".") == message.rstrip(".")


# --- Setting up and unloading ---------------------------------------------------


async def test_action_is_registered_without_entries(hass: HomeAssistant) -> None:
    assert not hass.services.has_service(DOMAIN, SERVICE_BUZZ)

    assert await async_setup_component(hass, DOMAIN, {})
    await hass.async_block_till_done()

    assert hass.services.async_services_for_domain(DOMAIN).keys() == {SERVICE_BUZZ}
    assert hass.config_entries.async_entries(DOMAIN) == []


@pytest.mark.parametrize(
    ("make_entry", "info", "standalone", "battery", "platforms"),
    [
        # The battery service tells whole percent, the strap's own answer
        # tenths.
        pytest.param(
            strap_entry,
            STRAP_BROADCAST_SERVICE_INFO,
            False,
            "87.0",
            {Platform.BINARY_SENSOR, Platform.SENSOR},
            id="broadcast",
        ),
        pytest.param(
            STANDALONE,
            STRAP_SERVICE_INFO,
            True,
            "87.1",
            {
                Platform.BINARY_SENSOR,
                Platform.BUTTON,
                Platform.EVENT,
                Platform.SENSOR,
            },
            id="standalone",
        ),
    ],
)
async def test_strap_setup_and_unload(
    hass: HomeAssistant,
    network: SimNetwork,
    make_entry: Callable[[], MockConfigEntry],
    info: BluetoothServiceInfoBleak,
    standalone: bool,
    battery: str,
    platforms: set[Platform],
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    entry = make_entry()
    assert _sessions(STRAP_ADDRESS) == []

    coordinator = await _async_setup(hass, entry, info)

    assert isinstance(coordinator, WhoopCoordinator)
    assert coordinator.address == STRAP_ADDRESS
    assert coordinator.standalone is standalone
    assert len(_sessions(STRAP_ADDRESS)) == 1
    await wait_for(lambda: coordinator.state.connected)
    await settle(hass)
    assert strap.connected
    assert {entity.domain for entity in _entities(hass, entry)} == platforms
    assert set(PLATFORMS) >= platforms
    states = _states(hass, entry)
    assert states["connected"] == STATE_ON
    assert states["battery"] == battery
    assert hass.services.has_service(DOMAIN, SERVICE_BUZZ)

    await _async_unload(hass, entry)

    assert _sessions(STRAP_ADDRESS) == []
    assert not strap.connected
    assert not coordinator.state.connected
    assert set(_states(hass, entry).values()) == {STATE_UNAVAILABLE}
    assert _states(hass, entry).keys() == states.keys()
    # Nor is the strap listened for any longer: an advertisement that is
    # new to Home Assistant goes unnoticed.
    assert coordinator.state.rssi == info.rssi
    inject_service_info(
        hass,
        make_service_info(
            service_uuids=[UUID_GEN5_SERVICE, UUID_HEART_RATE_SERVICE], rssi=-33
        ),
    )
    await hass.async_block_till_done()
    assert coordinator.state.rssi == info.rssi
    # The action belongs to the integration, not to one entry.
    assert hass.services.has_service(DOMAIN, SERVICE_BUZZ)


async def test_powerpack_setup_and_unload(
    hass: HomeAssistant, network: SimNetwork
) -> None:
    powerpack = network.add(SimPowerPack(POWERPACK_ADDRESS))
    entry = powerpack_entry()
    assert _sessions(POWERPACK_ADDRESS) == []

    coordinator = await _async_setup(hass, entry, POWERPACK_SERVICE_INFO)

    assert isinstance(coordinator, WhoopCoordinator)
    assert coordinator.address == POWERPACK_ADDRESS
    assert not coordinator.standalone
    assert len(_sessions(POWERPACK_ADDRESS)) == 1
    await wait_for(lambda: coordinator.state.last_sync is not None)
    await settle(hass)
    assert powerpack.connections == 1
    assert {entity.domain for entity in _entities(hass, entry)} == {Platform.SENSOR}
    battery = coordinator.state.battery
    assert battery is not None
    assert _states(hass, entry)["battery"] == str(battery)
    # Between two reads the session waits: it is not gone.
    assert len(_sessions(POWERPACK_ADDRESS)) == 1

    await _async_unload(hass, entry)

    assert _sessions(POWERPACK_ADDRESS) == []
    assert not powerpack.connected
    assert set(_states(hass, entry).values()) == {STATE_UNAVAILABLE}
    # Nor is the PowerPack listened for any longer.
    assert coordinator.state.rssi == POWERPACK_SERVICE_INFO.rssi
    inject_service_info(
        hass,
        make_service_info(
            address=POWERPACK_ADDRESS,
            name=None,
            service_uuids=[UUID_POWERPACK_SERVICE],
            rssi=-33,
        ),
    )
    await hass.async_block_till_done()
    assert coordinator.state.rssi == POWERPACK_SERVICE_INFO.rssi


def test_platforms_of_integration() -> None:
    assert set(PLATFORMS) == {
        Platform.BINARY_SENSOR,
        Platform.BUTTON,
        Platform.EVENT,
        Platform.SENSOR,
    }
    assert len(PLATFORMS) == 4


async def test_session_starts_once_entities_are_set_up(
    hass: HomeAssistant, network: SimNetwork
) -> None:
    network.add(SimStrap(STRAP_ADDRESS))
    entry = STANDALONE()
    seen: list[tuple[set[str], int]] = []
    start = WhoopCoordinator.async_start

    def _start(coordinator: WhoopCoordinator) -> None:
        seen.append(
            ({entity.domain for entity in _entities(hass, entry)}, network.attempts)
        )
        start(coordinator)

    with patch.object(WhoopCoordinator, "async_start", _start):
        coordinator = await _async_setup(hass, entry, STRAP_SERVICE_INFO)

    # Every platform had its entities, and nothing had been connected to yet.
    assert seen == [(set(PLATFORMS), 0)]
    await wait_for(lambda: coordinator.state.connected)
    assert network.attempts == 1


async def test_unload_twice(hass: HomeAssistant, network: SimNetwork) -> None:
    entry = STANDALONE()
    strap = await _async_connect_strap(hass, network, entry)
    coordinator = entry.runtime_data

    await _async_unload(hass, entry)
    await _async_unload(hass, entry)

    assert _sessions(STRAP_ADDRESS) == []
    assert not strap.connected
    # Stopping what is stopped is no error either.
    await coordinator.async_stop()
    assert not coordinator.state.connected


async def test_session_goes_on_while_entities_do_not_unload(
    hass: HomeAssistant, network: SimNetwork
) -> None:
    entry = STANDALONE()
    strap = await _async_connect_strap(hass, network, entry)
    coordinator = entry.runtime_data

    with patch.object(
        hass.config_entries, "async_unload_platforms", return_value=False
    ) as unload_platforms:
        assert not await hass.config_entries.async_unload(entry.entry_id)

    unload_platforms.assert_awaited_once_with(entry, PLATFORMS)
    assert entry.state is ConfigEntryState.FAILED_UNLOAD
    # The entities are still there, and so is what feeds them.
    assert len(_sessions(STRAP_ADDRESS)) == 1
    assert coordinator.state.connected
    assert strap.connected
    assert _states(hass, entry)["connected"] == STATE_ON

    # Home Assistant does not unload such an entry again: end its session here.
    await coordinator.async_stop()
    assert _sessions(STRAP_ADDRESS) == []
    assert not strap.connected


@pytest.mark.parametrize(
    ("make_entry", "address"),
    [
        pytest.param(strap_entry, STRAP_ADDRESS, id="broadcast_strap"),
        pytest.param(STANDALONE, STRAP_ADDRESS, id="standalone_strap"),
        pytest.param(powerpack_entry, POWERPACK_ADDRESS, id="powerpack"),
    ],
)
async def test_unload_before_device_appeared(
    hass: HomeAssistant,
    network: SimNetwork,
    make_entry: Callable[[], MockConfigEntry],
    address: str,
) -> None:
    entry = make_entry()

    coordinator = await _async_setup(hass, entry)

    (session,) = _sessions(address)
    # Longer than the session waits before it looks for the device again.
    await asyncio.sleep(0.12)
    assert not session.done()
    assert network.attempts == 0
    assert not coordinator.state.connected
    assert not coordinator.state.in_range

    await _async_unload(hass, entry)

    assert session.done()
    assert _sessions(address) == []
    assert network.attempts == 0


@pytest.mark.parametrize(
    ("make_entry", "device", "info"),
    [
        pytest.param(strap_entry, SimStrap, STRAP_SERVICE_INFO, id="broadcast_strap"),
        pytest.param(STANDALONE, SimStrap, STRAP_SERVICE_INFO, id="standalone_strap"),
        pytest.param(
            powerpack_entry, SimPowerPack, POWERPACK_SERVICE_INFO, id="powerpack"
        ),
    ],
)
async def test_unload_while_device_does_not_answer(
    hass: HomeAssistant,
    network: SimNetwork,
    make_entry: Callable[[], MockConfigEntry],
    device: type[SimDevice],
    info: BluetoothServiceInfoBleak,
) -> None:
    simulated = network.add(device(info.address))
    simulated.refuse_connections = True
    entry = make_entry()

    coordinator = await _async_setup(hass, entry, info)
    await wait_for(lambda: network.attempts >= 2)
    assert not coordinator.state.connected

    await _async_unload(hass, entry)

    assert _sessions(info.address) == []
    attempts = network.attempts
    # Longer than the session ever waited between two attempts.
    await asyncio.sleep(0.12)
    assert network.attempts == attempts
    assert simulated.connections == 0


async def test_reload_starts_new_session(
    hass: HomeAssistant, network: SimNetwork
) -> None:
    entry = STANDALONE()
    strap = await _async_connect_strap(hass, network, entry)
    first = entry.runtime_data
    (first_session,) = _sessions(STRAP_ADDRESS)
    assert strap.connections == 1

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    second = entry.runtime_data
    assert second is not first
    assert first_session.done()
    (second_session,) = _sessions(STRAP_ADDRESS)
    assert second_session is not first_session
    await wait_for(lambda: second.state.connected)
    assert not first.state.connected
    assert strap.connections == 2
    assert len(strap.clients) == 1


async def test_entries_have_sessions_of_their_own(
    hass: HomeAssistant, network: SimNetwork
) -> None:
    network.add(SimPowerPack(POWERPACK_ADDRESS))
    strap_config_entry = STANDALONE()
    strap = await _async_connect_strap(hass, network, strap_config_entry)
    powerpack_config_entry = powerpack_entry()
    powerpack = await _async_setup(hass, powerpack_config_entry, POWERPACK_SERVICE_INFO)
    await wait_for(lambda: powerpack.state.last_sync is not None)
    assert len(_sessions(STRAP_ADDRESS)) == 1
    assert len(_sessions(POWERPACK_ADDRESS)) == 1

    await _async_unload(hass, powerpack_config_entry)

    assert _sessions(POWERPACK_ADDRESS) == []
    assert len(_sessions(STRAP_ADDRESS)) == 1
    assert strap.connected
    assert strap_config_entry.state is ConfigEntryState.LOADED
    await _async_buzz(hass, _device_id(hass, strap_config_entry))
    assert len(_buzzes(strap)) == 1


async def test_standalone_strap_that_was_never_asked_keeps_its_records(
    hass: HomeAssistant, network: SimNetwork
) -> None:
    # An entry without the option, as one whose options were written by hand.
    entry = strap_entry(mode=Mode.STANDALONE)
    assert CONF_STORED_RECORDS not in entry.options
    strap = await _async_connect_strap(hass, network, entry)
    coordinator = entry.runtime_data
    await settle(hass)

    # Reading the records makes the strap discard them: it takes choosing.
    assert DEFAULT_STORED_RECORDS is StoredRecords.KEEP
    assert coordinator.standalone
    assert coordinator.stored_records is StoredRecords.KEEP
    assert not coordinator.reads_stored_records
    assert _entity_keys(hass, entry) == BROADCAST_ENTITIES | STANDALONE_ENTITIES
    # The session opens with revision 3 of the opening command, which this
    # firmware rejects, then with revision 1. Nothing asks for the records.
    assert strap.commands == [
        (145, b"\x03"),
        (145, b"\x01"),
        (10, strap.commands[2][1]),
        (84, b"\x01"),
        (151, b"\x01"),
        (48, b"\x01"),
        (3, b"\x01"),
    ]
    sent = [command for command, _ in strap.commands]
    assert Command.GET_DATA_RANGE not in sent
    assert Command.SEND_HISTORY not in sent
    assert Command.ACKNOWLEDGE_HISTORY not in sent
    assert strap.acknowledged == []


async def test_setup_removes_entities_the_device_no_longer_has(
    hass: HomeAssistant, network: SimNetwork, entity_registry: er.EntityRegistry
) -> None:
    network.add(SimStrap(STRAP_ADDRESS))
    entry = strap_entry()
    entry.add_to_hass(hass)
    other = MockConfigEntry(domain="other_integration", unique_id=STRAP_ADDRESS)
    other.add_to_hass(hass)
    # What an earlier setup of the entry in standalone mode left behind, an
    # entity this integration does not have at all, and one of another
    # integration that goes by the same unique id.
    left_behind = [
        entity_registry.async_get_or_create(
            domain, DOMAIN, f"{STRAP_ADDRESS}_{key}", config_entry=entry
        ).entity_id
        for domain, key in (
            ("sensor", "steps"),
            ("sensor", "battery_voltage"),
            ("sensor", "not_a_sensor"),
            ("binary_sensor", "worn"),
            ("button", "buzz"),
            ("event", "double_tap"),
        )
    ]
    foreign = entity_registry.async_get_or_create(
        "sensor", "other_integration", f"{STRAP_ADDRESS}_steps", config_entry=other
    ).entity_id
    assert _entity_keys(hass, entry) == {
        "steps",
        "battery_voltage",
        "not_a_sensor",
        "worn",
        "buzz",
        "double_tap",
    }

    coordinator = await _async_setup(hass, entry, STRAP_BROADCAST_SERVICE_INFO)
    await wait_for(lambda: coordinator.state.connected)

    assert _entity_keys(hass, entry) == BROADCAST_ENTITIES
    assert [entity_registry.async_get(entity_id) for entity_id in left_behind] == (
        [None] * 6
    )
    assert entity_registry.async_get(foreign) is not None


async def test_entities_of_strap_that_turns_out_to_be_generation_4(
    hass: HomeAssistant, network: SimNetwork
) -> None:
    strap = SimStrap(GEN4_ADDRESS, generation=Generation.GEN4, serial="4A0000001")
    network.add(strap)
    # Found by its name alone: its generation is not known yet, and it is
    # set up as a strap whose stored records are read.
    entry = strap_entry(
        mode=Mode.STANDALONE,
        stored_records=StoredRecords.READ_AND_CLEAR,
        generation=None,
        address=GEN4_ADDRESS,
    )
    first = await _async_setup(hass, entry)
    assert first.reads_stored_records
    assert _entity_keys(hass, entry) == (
        BROADCAST_ENTITIES | STANDALONE_ENTITIES | STORED_RECORD_ENTITIES
    )

    # The first connection tells the generation. The entry is set up again
    # for it: the records of this generation are not read.
    inject_service_info(
        hass, make_service_info(address=GEN4_ADDRESS, name=GEN4_NAME, service_uuids=[])
    )
    await wait_for(
        lambda: (
            entry.state is ConfigEntryState.LOADED
            and entry.runtime_data is not first
            and entry.runtime_data.state.connected
        )
    )
    await settle(hass)
    second = entry.runtime_data
    assert entry.data[CONF_GENERATION] == 4
    assert second.state.generation is Generation.GEN4
    assert not second.reads_stored_records
    assert _entity_keys(hass, entry) == BROADCAST_ENTITIES | STANDALONE_ENTITIES
    sent = [command for command, _ in strap.commands]
    assert Command.SEND_HISTORY not in sent
    assert Command.GET_HELLO not in sent
    assert _states(hass, entry)["battery"] == "87.1"
    assert strap.connections == 2


async def test_double_tap_is_available_without_a_session(
    hass: HomeAssistant, network: SimNetwork
) -> None:
    strap = SimStrap(STRAP_ADDRESS)
    network.add(strap)
    entry = STANDALONE()
    coordinator = await _async_setup(hass, entry)

    # The strap has not been heard yet. An event has no value that could be
    # out of date: its entity is there all the same.
    between_sessions = {
        "connected": STATE_OFF,
        "double_tap": STATE_UNKNOWN,
        "worn": STATE_UNAVAILABLE,
        "charging": STATE_UNAVAILABLE,
        "powerpack_attached": STATE_UNAVAILABLE,
        "buzz": STATE_UNAVAILABLE,
        "heart_rate": STATE_UNAVAILABLE,
        "hrv": STATE_UNAVAILABLE,
        "battery": STATE_UNAVAILABLE,
        "battery_voltage": STATE_UNAVAILABLE,
    }
    assert _states(hass, entry) == between_sessions
    (double_tap,) = [
        entity.entity_id
        for entity in _entities(hass, entry)
        if entity.unique_id.endswith("_double_tap")
    ]
    events = async_capture_events(hass, EVENT_STATE_CHANGED)

    inject_service_info(hass, STRAP_SERVICE_INFO)
    await wait_for(lambda: coordinator.state.connected)
    await settle(hass)
    assert _states(hass, entry)["double_tap"] == STATE_UNKNOWN
    assert _states(hass, entry)["buzz"] == STATE_UNKNOWN

    strap.refuse_connections = True
    strap.drop()
    await wait_for(lambda: not coordinator.state.connected)
    await settle(hass)
    # Heard, and not connected.
    assert _states(hass, entry) == between_sessions | {
        "battery": "87.1",
        "battery_voltage": STATE_UNKNOWN,
    }
    # Its state never changed, so nothing that triggers on it ran.
    assert [
        event.data["new_state"].state
        for event in events
        if event.data["entity_id"] == double_tap
    ] == []


async def test_entity_tells_device_registry_only_what_is_known(
    hass: HomeAssistant, network: SimNetwork
) -> None:
    strap = network.add(SimStrap(STRAP_ADDRESS))
    strap.refuse_connections = True
    # The generation is known from the entry. It does not tell which model
    # of that generation the strap is.
    entry = strap_entry()
    assert entry.data[CONF_GENERATION] == 5
    coordinator = await _async_setup(hass, entry, STRAP_BROADCAST_SERVICE_INFO)
    await wait_for(lambda: network.attempts >= 1)
    assert coordinator.model_name is None
    known_from_the_entry: dict[str, Any] = {
        "connections": {(dr.CONNECTION_BLUETOOTH, STRAP_ADDRESS)},
        "identifiers": {(DOMAIN, STRAP_ADDRESS)},
        "name": STRAP_TITLE,
        "manufacturer": "WHOOP",
    }

    # Nothing has been read from the strap: an entity names no model, no
    # versions and no serial number, so that it replaces none the device
    # registry holds from an earlier session.
    assert WhoopSensor(coordinator, SENSORS[0]).device_info == DeviceInfo(
        **known_from_the_entry
    )
    assert WhoopSensor(coordinator, SENSORS[0]).device_info != DeviceInfo(
        **known_from_the_entry, model=None
    )
    (device,) = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert (device.name, device.manufacturer) == (STRAP_TITLE, "WHOOP")
    assert (
        device.model,
        device.hw_version,
        device.sw_version,
        device.serial_number,
    ) == (None, None, None, None)

    strap.refuse_connections = False
    await wait_for(lambda: coordinator.state.connected)

    # An entity made once the strap has been read tells all of it.
    assert WhoopSensor(coordinator, SENSORS[0]).device_info == DeviceInfo(
        **known_from_the_entry,
        model="WHOOP 5.0",
        hw_version="WG50_r45",
        sw_version="50.38.1.0",
        serial_number="5C00000001",
    )


# --- The buzz action ------------------------------------------------------------


@pytest.mark.parametrize(
    ("data", "pulses"),
    [
        pytest.param({}, 2, id="default"),
        pytest.param({ATTR_PULSES: 1}, 1, id="fewest"),
        pytest.param({ATTR_PULSES: 2}, 2, id="two"),
        pytest.param({ATTR_PULSES: 5}, 5, id="five"),
        pytest.param({ATTR_PULSES: 8}, 8, id="most"),
        # What a template renders.
        pytest.param({ATTR_PULSES: "3"}, 3, id="as_text"),
    ],
)
async def test_buzz(
    hass: HomeAssistant, network: SimNetwork, data: dict[str, Any], pulses: int
) -> None:
    entry = STANDALONE()
    strap = await _async_connect_strap(hass, network, entry)
    assert _buzzes(strap) == []

    await _async_buzz(hass, _device_id(hass, entry), **data)

    ((command, payload),) = _buzzes(strap)
    assert command == 19
    # The effect and the pause after it, as the app sends them, then how
    # often they are repeated.
    assert payload[:11] == bytes.fromhex("012f980000000000000000")
    assert payload[11] == pulses - 1
    assert not any(payload[12:])
    if pulses == DEFAULT_BUZZ_PULSES:
        assert payload == CAPTURED_BUZZ
    assert strap.connected


async def test_buzz_button(hass: HomeAssistant, network: SimNetwork) -> None:
    entry = STANDALONE()
    strap = await _async_connect_strap(hass, network, entry)
    (button,) = [
        entity.entity_id
        for entity in _entities(hass, entry)
        if entity.domain == Platform.BUTTON
    ]

    await hass.services.async_call(
        Platform.BUTTON, "press", {"entity_id": button}, blocking=True
    )

    # The button buzzes as the action does when it is not told how often.
    assert _buzzes(strap) == [(19, CAPTURED_BUZZ)]
    assert CAPTURED_BUZZ[11] == DEFAULT_BUZZ_PULSES - 1


async def test_buzz_generation_4_strap(
    hass: HomeAssistant, network: SimNetwork
) -> None:
    strap = SimStrap(GEN4_ADDRESS, generation=Generation.GEN4, serial="4A0000001")
    network.add(strap)
    entry = strap_entry(mode=Mode.STANDALONE, generation=4, address=GEN4_ADDRESS)
    coordinator = await _async_setup(
        hass,
        entry,
        make_service_info(
            address=GEN4_ADDRESS, name=GEN4_NAME, service_uuids=[GEN4_SERVICE]
        ),
    )
    await wait_for(lambda: coordinator.state.connected)

    await _async_buzz(hass, _device_id(hass, entry))

    # This generation has a command of its own for it.
    ((command, _),) = _buzzes(strap)
    assert command == 79


async def test_buzz_broadcast_strap(hass: HomeAssistant, network: SimNetwork) -> None:
    entry = strap_entry()
    strap = await _async_connect_strap(hass, network, entry)

    with pytest.raises(HomeAssistantError) as error:
        await _async_buzz(hass, _device_id(hass, entry))

    _assert_error(error.value, "buzz_needs_standalone")
    # Nothing at all is written to a strap in broadcast mode.
    assert strap.commands == []
    assert strap.connected


@pytest.mark.parametrize(
    "reach",
    ["never_appeared", "does_not_answer", "went_out_of_reach"],
)
async def test_buzz_strap_that_is_not_connected(
    hass: HomeAssistant, network: SimNetwork, reach: str
) -> None:
    entry = STANDALONE()
    strap = SimStrap(STRAP_ADDRESS)
    if reach == "never_appeared":
        coordinator = await _async_setup(hass, entry)
    elif reach == "does_not_answer":
        network.add(strap)
        strap.refuse_connections = True
        coordinator = await _async_setup(hass, entry, STRAP_SERVICE_INFO)
        await wait_for(lambda: network.attempts >= 1)
    else:
        network.add(strap)
        coordinator = await _async_setup(hass, entry, STRAP_SERVICE_INFO)
        await wait_for(lambda: coordinator.state.connected)
        strap.refuse_connections = True
        strap.drop()
        await wait_for(lambda: not coordinator.state.connected)
    # The device of the strap exists whether or not the strap is in reach.
    device_id = _device_id(hass, entry)

    with pytest.raises(HomeAssistantError) as error:
        await _async_buzz(hass, device_id)

    _assert_error(error.value, "not_connected")
    assert _buzzes(strap) == []


async def test_buzz_strap_that_answers_with_failure(
    hass: HomeAssistant, network: SimNetwork
) -> None:
    entry = STANDALONE()
    strap = await _async_connect_strap(hass, network, entry)
    strap.failing.add(Command.RUN_HAPTICS_GEN5)

    with pytest.raises(HomeAssistantError) as error:
        await _async_buzz(hass, _device_id(hass, entry), pulses=3)

    _assert_error(error.value, "buzz_failed")
    assert error.value.translation_placeholders is not None
    assert "RUN_HAPTICS_GEN5" in error.value.translation_placeholders["error"]
    assert str(error.value).startswith("The strap did not buzz: ")
    # The strap was asked, once, and the session goes on.
    assert len(_buzzes(strap)) == 1
    assert entry.runtime_data.state.connected

    strap.failing.clear()
    await _async_buzz(hass, _device_id(hass, entry))
    assert len(_buzzes(strap)) == 2


@pytest.mark.parametrize(
    "device_id",
    ["0123456789abcdef0123456789abcdef", "", STRAP_ADDRESS, STRAP_TITLE],
    ids=["unknown_id", "empty", "address", "name"],
)
async def test_buzz_device_that_does_not_exist(
    hass: HomeAssistant, network: SimNetwork, device_id: str
) -> None:
    strap = await _async_connect_strap(hass, network, STANDALONE())

    with pytest.raises(ServiceValidationError) as error:
        await _async_buzz(hass, device_id)

    _assert_error(error.value, "device_not_found")
    assert strap.connected
    assert _buzzes(strap) == []


async def test_buzz_device_of_another_integration(
    hass: HomeAssistant, network: SimNetwork
) -> None:
    strap = await _async_connect_strap(hass, network, STANDALONE())
    other = MockConfigEntry(domain="other_integration", unique_id=STRAP_ADDRESS)
    other.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=other.entry_id,
        identifiers={("other_integration", STRAP_ADDRESS)},
        name=STRAP_TITLE,
    )

    with pytest.raises(ServiceValidationError) as error:
        await _async_buzz(hass, device.id)

    _assert_error(error.value, "device_not_found")
    assert _buzzes(strap) == []


async def test_buzz_strap_of_entry_that_is_not_loaded(
    hass: HomeAssistant, network: SimNetwork
) -> None:
    entry = STANDALONE()
    strap = await _async_connect_strap(hass, network, entry)
    device_id = _device_id(hass, entry)
    await _async_unload(hass, entry)
    assert _device_id(hass, entry) == device_id

    with pytest.raises(ServiceValidationError) as error:
        await _async_buzz(hass, device_id)

    _assert_error(error.value, "device_not_found")
    assert _buzzes(strap) == []


async def test_buzz_powerpack(hass: HomeAssistant, network: SimNetwork) -> None:
    powerpack = network.add(SimPowerPack(POWERPACK_ADDRESS))
    entry = powerpack_entry()
    coordinator = await _async_setup(hass, entry, POWERPACK_SERVICE_INFO)
    await wait_for(lambda: coordinator.state.last_sync is not None)

    # A WHOOP device of a loaded entry, and still nothing that can buzz: the
    # answer is the one for a device that is no strap, not one about a mode.
    with pytest.raises(ServiceValidationError) as error:
        await _async_buzz(hass, _device_id(hass, entry))

    _assert_error(error.value, "device_not_found")
    assert STRINGS["exceptions"]["device_not_found"]["message"] == (
        "That device is not a WHOOP strap set up in Home Assistant."
    )
    assert powerpack.connections == 1


async def test_buzz_powerpack_next_to_strap(
    hass: HomeAssistant, network: SimNetwork
) -> None:
    network.add(SimPowerPack(POWERPACK_ADDRESS))
    strap_config_entry = STANDALONE()
    strap = await _async_connect_strap(hass, network, strap_config_entry)
    powerpack_config_entry = powerpack_entry()
    powerpack = await _async_setup(hass, powerpack_config_entry, POWERPACK_SERVICE_INFO)
    await wait_for(lambda: powerpack.state.last_sync is not None)

    # The strap is not buzzed in the PowerPack's stead.
    with pytest.raises(ServiceValidationError) as error:
        await _async_buzz(hass, _device_id(hass, powerpack_config_entry))

    _assert_error(error.value, "device_not_found")
    assert _buzzes(strap) == []
    await _async_buzz(hass, _device_id(hass, strap_config_entry))
    assert len(_buzzes(strap)) == 1


async def test_buzz_uses_nothing_deprecated(
    hass: HomeAssistant, network: SimNetwork
) -> None:
    entry = STANDALONE()
    strap = await _async_connect_strap(hass, network, entry)
    (device,) = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    # What the action finds the entry of a device by.
    assert device.config_entry_id == entry.entry_id

    # Everything the device registry reports about how it is used while the
    # action runs.
    reported: list[str] = []
    report_usage = dr.report_usage

    def _report_usage(what: str, **kwargs: Any) -> None:
        reported.append(what)
        report_usage(what, **kwargs)

    with patch.object(dr, "report_usage", _report_usage):
        await _async_buzz(hass, device.id)

    assert len(_buzzes(strap)) == 1
    assert reported == []


@pytest.mark.parametrize(
    "pulses",
    [0, 9, -1, 100, "two", "", "2.5", None, [2], {"count": 2}],
    ids=[
        "zero",
        "nine",
        "negative",
        "hundred",
        "word",
        "empty",
        "fraction_as_text",
        "none",
        "list",
        "mapping",
    ],
)
async def test_buzz_takes_one_to_eight_pulses(
    hass: HomeAssistant, network: SimNetwork, pulses: Any
) -> None:
    entry = STANDALONE()
    strap = await _async_connect_strap(hass, network, entry)

    with pytest.raises(probatio.Invalid) as invalid:
        await _async_buzz(hass, _device_id(hass, entry), pulses=pulses)

    assert [str(part) for part in invalid.value.path] == [ATTR_PULSES]
    assert _buzzes(strap) == []


@pytest.mark.parametrize(
    "data",
    [
        pytest.param({}, id="no_device"),
        pytest.param({ATTR_PULSES: 2}, id="only_pulses"),
        pytest.param({ATTR_DEVICE_ID: None}, id="device_none"),
        pytest.param({ATTR_DEVICE_ID: ["a", "b"]}, id="devices"),
        pytest.param({ATTR_DEVICE_ID: "a", "effect": 47}, id="unknown_field"),
    ],
)
async def test_buzz_takes_one_device(
    hass: HomeAssistant, network: SimNetwork, data: dict[str, Any]
) -> None:
    strap = await _async_connect_strap(hass, network, STANDALONE())

    with pytest.raises(probatio.Invalid):
        await hass.services.async_call(DOMAIN, SERVICE_BUZZ, data, blocking=True)

    assert _buzzes(strap) == []


# --- What the action is described with ------------------------------------------


@pytest.mark.parametrize(
    "key", ["buzz_failed", "buzz_needs_standalone", "device_not_found", "not_connected"]
)
def test_exception_has_text(key: str) -> None:
    translations = json.loads((INTEGRATION / "translations" / "en.json").read_text())

    for texts in (STRINGS, translations):
        assert texts["exceptions"][key]["message"].strip()
    # What the strap answered is part of the text of a buzz that failed.
    assert ("{error}" in STRINGS["exceptions"][key]["message"]) is (
        key == "buzz_failed"
    )
    assert translations["exceptions"][key] == STRINGS["exceptions"][key]


def test_action_is_described_as_its_schema_takes_it() -> None:
    services = yaml.safe_load((INTEGRATION / "services.yaml").read_text())

    assert set(services) == {SERVICE_BUZZ}
    fields = services[SERVICE_BUZZ]["fields"]
    assert set(fields) == {ATTR_DEVICE_ID, ATTR_PULSES}
    assert fields[ATTR_DEVICE_ID]["required"] is True
    assert fields[ATTR_DEVICE_ID]["selector"]["device"]["integration"] == DOMAIN
    assert fields[ATTR_PULSES]["default"] == DEFAULT_BUZZ_PULSES == 2
    assert fields[ATTR_PULSES]["selector"]["number"]["min"] == 1
    assert fields[ATTR_PULSES]["selector"]["number"]["max"] == MAX_BUZZ_PULSES == 8
    assert "required" not in fields[ATTR_PULSES]

    described = STRINGS["services"][SERVICE_BUZZ]
    assert described["name"]
    assert described["description"]
    assert set(described["fields"]) == set(fields)
    for field in described["fields"].values():
        assert field["name"]
        assert field["description"]
