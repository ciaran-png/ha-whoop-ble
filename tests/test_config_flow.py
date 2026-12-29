"""Test the WHOOP BLE config flow and options flow."""

from collections.abc import AsyncGenerator, Callable, Generator
from contextlib import ExitStack
from dataclasses import dataclass
from functools import partial
import json
from pathlib import Path
import re
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from habluetooth import BaseHaRemoteScanner
import probatio
import pytest

from custom_components.whoop_ble.config_flow import (
    MARKS_CONFIRM_ONLY,
    WhoopBleConfigFlow,
)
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
from custom_components.whoop_ble.protocol import Command, parse_raw_advertisement
from custom_components.whoop_ble.protocol.const import (
    UUID_GEN5_SERVICE,
    UUID_HEART_RATE_SERVICE,
    UUID_POWERPACK_SERVICE,
)
from homeassistant.components import bluetooth
from homeassistant.components.bluetooth import SOURCE_LOCAL, BluetoothServiceInfoBleak
from homeassistant.config_entries import (
    SOURCE_BLUETOOTH,
    SOURCE_IGNORE,
    SOURCE_USER,
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowContext,
    ConfigFlowResult,
)
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import (
    EVENT_DATA_ENTRY_FLOW_PROGRESSED,
    FlowResultType,
    InvalidData,
    UnknownFlow,
)
from homeassistant.helpers import entity_registry as er

from . import (
    POWERPACK_ADDRESS,
    POWERPACK_NAME,
    POWERPACK_TITLE,
    STRAP_ADDRESS,
    STRAP_NAME,
    STRAP_TITLE,
)
from .common import (
    inject_service_info,
    make_service_info,
    powerpack_entry,
    service_info_from_raw,
    settle,
    strap_entry,
    wait_for,
)
from .helpers import MockConfigEntry, async_capture_events
from .sim import SimNetwork, SimStrap, load_fixture

# A discovery that is wrongly awaited while an entry is loaded never returns:
# the session of an entry is a background task without an end.
pytestmark = pytest.mark.timeout(30)

# A generation 4 strap, by the service and the name it advertises.
GEN4_ADDRESS = "AA:BB:CC:50:00:04"
GEN4_NAME = "WHOOP 4A0000001"
GEN4_SERVICE = "61080001-8d6d-82b8-614a-1c8cb0f8dcc6"

# A strap that only a scanner without connections hears, and devices of
# other makes.
UNREACHABLE_ADDRESS = "AA:BB:CC:50:00:03"
LOOK_ALIKE_ADDRESS = "AA:BB:CC:50:00:05"
CHEST_STRAP_ADDRESS = "AA:BB:CC:50:00:06"
CHEST_STRAP_NAME = "HRM Chest Strap"

# Bluetooth proxies, by the address they report as their source.
UNKNOWN_PROXY = "AA:BB:CC:50:00:07"
KITCHEN_PROXY = "AA:BB:CC:50:00:08"
GARAGE_PROXY = "AA:BB:CC:50:00:09"

STRAP_WITHOUT_SERIAL = "WHOOP"
POWERPACK_WITHOUT_SERIAL = "WHOOP PowerPack"
# The name of another strap, whose serial number ends differently.
OTHER_STRAP_NAME = "WHOOP 5C00000002"

BROADCAST = {CONF_MODE: "broadcast"}
# What is submitted to add a device at each of the two first steps, and the
# options the entry then has.
ADD: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {
    "powerpack": ({}, {}),
    "strap": (BROADCAST, BROADCAST),
    "broadcast_only": ({}, BROADCAST),
}

# The entities every strap has, those only a standalone strap has, and those
# of a strap whose stored records are read, by the end of their unique id.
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

INTEGRATION = Path(__file__).parent.parent / "custom_components" / DOMAIN
STRINGS = json.loads((INTEGRATION / "strings.json").read_text())

# What the texts of the strap, standalone and PowerPack steps can refer to.
RECEPTION = {"name", "address", "rssi", "scanner"}

# Stands for a field that is shown without a default.
NO_DEFAULT = object()


def _core_marks_confirm_only() -> bool:
    """Return whether this Home Assistant release marks a plain confirmation.

    Home Assistant is asked, not the integration: older releases put the mark
    into the context of the flow, newer ones still have the method that did
    so but it changes nothing.
    """
    flow = SimpleNamespace(context={}, handler=DOMAIN)
    # Where the method changes nothing it reports that it was called, for
    # which Home Assistant would have to be running.
    with patch("homeassistant.config_entries.report_usage"):
        ConfigFlow._set_confirm_only(flow)
    return flow.context == {"confirm_only": True}


CORE_MARKS_CONFIRM_ONLY = _core_marks_confirm_only()


@dataclass(frozen=True)
class Captured:
    """An advertisement captured from a device, and what the flow makes of it."""

    raw: bytes
    address: str
    rssi: int
    step: str
    title: str
    kind: str
    generation: int | None

    def service_info(self, *, padded: bool = False) -> BluetoothServiceInfoBleak:
        """Return the service info a scanner reports for the advertisement.

        Padded, the raw data is the fixed buffer of 62 bytes some scanners
        hand over, with zero bytes after the data.
        """
        raw = self.raw.ljust(62, b"\x00") if padded else self.raw
        return service_info_from_raw(raw, self.address, self.rssi)

    @property
    def data(self) -> dict[str, Any]:
        """Return the data of the entry the flow creates."""
        return _data(self.kind, self.generation)


def _captured(role: str, **expected: Any) -> Captured:
    """Return one of the advertisements of the capture fixture."""
    (advertisement,) = [
        advertisement
        for advertisement in load_fixture("whoop5_esp32_advertisements.json")[
            "esp32_proxy_advertisements"
        ]
        if advertisement["role"] == role
    ]
    return Captured(
        bytes.fromhex(advertisement["raw_hex"]),
        advertisement["address"],
        advertisement["rssi"],
        **expected,
    )


def _data(
    kind: str, generation: int | None, serial_tail: str | None = "0001"
) -> dict[str, Any]:
    """Return the data of a config entry."""
    return {
        CONF_KIND: kind,
        CONF_GENERATION: generation,
        CONF_SERIAL_TAIL: serial_tail,
    }


POWERPACK = _captured(
    "powerpack",
    step="powerpack",
    title=POWERPACK_TITLE,
    kind="powerpack",
    generation=None,
)
STRAP = _captured(
    "strap_unpaired",
    step="strap",
    title=STRAP_TITLE,
    kind="strap",
    generation=5,
)
STRAP_BROADCAST = _captured(
    "strap_heart_rate_broadcast",
    step="strap",
    title=STRAP_TITLE,
    kind="strap",
    generation=None,
)
CAPTURED = [
    pytest.param(POWERPACK, id="powerpack"),
    pytest.param(STRAP, id="strap"),
    pytest.param(STRAP_BROADCAST, id="strap_heart_rate_only"),
]
PADDED = [
    pytest.param(False, id="as_captured"),
    pytest.param(True, id="padded_to_62_bytes"),
]

# An advertisement holds 31 bytes at most. What a device has to say beyond
# that is in its scan response, which a scanner gets a moment later, or never
# if it only listens. The captures hold both parts, one after the other.
POWERPACK_ADVERTISEMENT, POWERPACK_SCAN_RESPONSE = (
    POWERPACK.raw[:21],
    POWERPACK.raw[21:],
)
STRAP_ADVERTISEMENT, STRAP_SCAN_RESPONSE = STRAP.raw[:21], STRAP.raw[21:]

POWERPACK_WITHOUT_NAME = service_info_from_raw(
    POWERPACK_ADVERTISEMENT, POWERPACK_ADDRESS, POWERPACK.rssi
)
STRAP_WITHOUT_NAME = make_service_info(name=None, service_uuids=[UUID_GEN5_SERVICE])
GEN4_SERVICE_INFO = make_service_info(
    address=GEN4_ADDRESS, name=GEN4_NAME, service_uuids=[GEN4_SERVICE], rssi=-93
)


@pytest.fixture(autouse=True)
async def end_sessions(
    hass: HomeAssistant, network: SimNetwork
) -> AsyncGenerator[None]:
    """Keep the sessions of the entries a flow adds simulated, and end them.

    An entry a flow creates is set up at once, which starts its session. It
    is unloaded here, whether its test passed or not, so that no session
    outlives the test.
    """
    yield
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.state is ConfigEntryState.LOADED:
            assert await hass.config_entries.async_unload(entry.entry_id)


class _RemoteScanner(BaseHaRemoteScanner):
    """A remote scanner, such as a Bluetooth proxy, that is fed by hand."""

    def hear(self, raw: bytes, address: str, rssi: int) -> None:
        """Report raw advertising data this scanner received."""
        self._async_on_raw_advertisement(
            address, rssi, raw, {}, bluetooth.MONOTONIC_TIME()
        )


type AddScanner = Callable[[str, str], _RemoteScanner]


@pytest.fixture
def add_scanner(hass: HomeAssistant) -> Generator[AddScanner]:
    """Return a function that registers a connectable remote scanner."""
    with ExitStack() as stack:

        def _add(source: str, adapter: str) -> _RemoteScanner:
            scanner = _RemoteScanner(source, adapter, None, True)
            stack.callback(scanner.async_setup())
            stack.callback(bluetooth.async_register_scanner(hass, scanner))
            return scanner

        yield _add


def _flows(hass: HomeAssistant) -> list[ConfigFlowResult]:
    """Return the flows of the integration that wait for the user."""
    return hass.config_entries.flow.async_progress_by_handler(DOMAIN)


def _context(hass: HomeAssistant, flow_id: str) -> ConfigFlowContext:
    """Return the context of a flow that is in progress."""
    return hass.config_entries.flow.async_get(flow_id)["context"]


async def _async_settle_discovery(hass: HomeAssistant) -> None:
    """Let the discovery flows that advertisements started run to their form.

    Not for a test in which an entry is loaded: Home Assistant starts a
    discovery flow as a background task, and waiting for those would also
    wait for the session of the entry, which never ends.
    """
    await hass.async_block_till_done(wait_background_tasks=True)


async def _async_hear(hass: HomeAssistant, *infos: BluetoothServiceInfoBleak) -> None:
    """Let Home Assistant hear advertisements and settle what they start."""
    for info in infos:
        inject_service_info(hass, info)
    await _async_settle_discovery(hass)


async def _async_discover(
    hass: HomeAssistant, info: BluetoothServiceInfoBleak
) -> ConfigFlowResult:
    """Start a Bluetooth discovery flow by hand, for one advertisement."""
    return await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_BLUETOOTH}, data=info
    )


async def _async_start_user_flow(hass: HomeAssistant) -> ConfigFlowResult:
    """Start a flow from the integrations page."""
    return await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )


async def _async_show(hass: HomeAssistant, flow_id: str) -> ConfigFlowResult:
    """Return what a flow shows when the user opens or refreshes it."""
    return await hass.config_entries.flow.async_configure(flow_id)


async def _async_submit(
    hass: HomeAssistant, flow_id: str, user_input: dict[str, Any]
) -> ConfigFlowResult:
    """Submit the form a flow shows, and let an entry it creates set up."""
    result = await hass.config_entries.flow.async_configure(flow_id, user_input)
    await hass.async_block_till_done()
    return result


async def _async_start_standalone(
    hass: HomeAssistant, info: BluetoothServiceInfoBleak
) -> ConfigFlowResult:
    """Discover a strap by hand and choose standalone mode for it."""
    result = await _async_discover(hass, info)
    assert result["step_id"] == "strap"
    return await _async_submit(hass, result["flow_id"], {CONF_MODE: "standalone"})


async def _async_options(hass: HomeAssistant, entry: ConfigEntry) -> ConfigFlowResult:
    """Open the options of an entry."""
    return await hass.config_entries.options.async_init(entry.entry_id)


async def _async_submit_options(
    hass: HomeAssistant, flow_id: str, user_input: dict[str, Any]
) -> ConfigFlowResult:
    """Submit a form of the options flow, and let a reload it causes finish."""
    result = await hass.config_entries.options.async_configure(flow_id, user_input)
    await hass.async_block_till_done()
    return result


async def _async_setup_strap(
    hass: HomeAssistant, network: SimNetwork, entry: MockConfigEntry
) -> SimStrap:
    """Set up the entry of a strap that is in reach, and wait for its session."""
    strap = SimStrap(STRAP_ADDRESS)
    network.add(strap)
    entry.add_to_hass(hass)
    inject_service_info(hass, STRAP.service_info())
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await wait_for(lambda: entry.runtime_data.state.connected)
    return strap


def _defaults(result: ConfigFlowResult) -> dict[str, Any]:
    """Return the fields of a form, in their order, each with its default."""
    schema = result["data_schema"]
    assert schema is not None
    defaults: dict[str, Any] = {}
    for marker in schema.schema:
        # Home Assistant only fills in the default of a required field.
        assert isinstance(marker, probatio.Required)
        defaults[marker.schema] = (
            NO_DEFAULT
            if isinstance(marker.default, probatio.Undefined)
            else marker.default()
        )
    return defaults


def _options_of(result: ConfigFlowResult, field: str) -> list[str]:
    """Return what the selector of a field lets the user choose from."""
    schema = result["data_schema"]
    assert schema is not None
    return schema.schema[field].config["options"]


def _choices(result: ConfigFlowResult) -> dict[str, str]:
    """Return the devices offered by the picker of the user step."""
    assert _defaults(result) == {CONF_ADDRESS: NO_DEFAULT}
    schema = result["data_schema"]
    assert schema is not None
    return schema.schema[CONF_ADDRESS].container


def _label(title: str, rssi: int, address: str) -> str:
    """Return how the picker of the user step lists a device."""
    return f"{title} ({rssi} dBm, {address})"


def _placeholders(
    title: str, address: str, *, rssi: int | None = None, scanner: str = "?"
) -> dict[str, str]:
    """Return what a step tells the user about a device and its reception."""
    return {
        "name": title,
        "address": address,
        "rssi": "?" if rssi is None else str(rssi),
        "scanner": scanner,
    }


def _assert_form(
    result: ConfigFlowResult, step_id: str, placeholders: dict[str, str] | None = None
) -> None:
    """Assert that a flow shows the form of a step."""
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == step_id
    assert result["description_placeholders"] == placeholders
    assert not result["errors"]


def _assert_abort(result: ConfigFlowResult, reason: str) -> None:
    """Assert that a flow ended without an entry, for a reason it has a text for."""
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == reason
    assert reason in STRINGS["config"]["abort"]


def _assert_entry(
    result: ConfigFlowResult,
    *,
    title: str,
    address: str,
    data: dict[str, Any],
    options: dict[str, Any],
    source: str = SOURCE_BLUETOOTH,
) -> ConfigEntry:
    """Assert that a flow ended with the loaded config entry of a device."""
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == title
    assert result["data"] == data
    assert result["options"] == options
    assert result["context"]["unique_id"] == address
    entry = result["result"]
    assert entry.domain == DOMAIN
    assert entry.unique_id == address
    assert entry.title == title
    assert dict(entry.data) == data
    assert dict(entry.options) == options
    assert entry.source == source
    assert (entry.version, entry.minor_version) == (1, 1)
    assert entry.state is ConfigEntryState.LOADED
    return entry


def _entity_keys(hass: HomeAssistant, entry: ConfigEntry) -> set[str]:
    """Return what the entities of an entry are, by the end of their unique id."""
    return {
        entity.unique_id.removeprefix(f"{entry.unique_id}_")
        for entity in er.async_entries_for_config_entry(
            er.async_get(hass), entry.entry_id
        )
    }


# --- The captured advertisements ---------------------------------------------


def test_captures_hold_advertisement_and_scan_response() -> None:
    assert (len(POWERPACK_ADVERTISEMENT), len(POWERPACK_SCAN_RESPONSE)) == (21, 15)
    powerpack = parse_raw_advertisement(POWERPACK_ADVERTISEMENT)
    assert (powerpack.local_name, powerpack.service_uuids) == (
        None,
        (UUID_POWERPACK_SERVICE,),
    )
    powerpack = parse_raw_advertisement(POWERPACK_SCAN_RESPONSE)
    assert (powerpack.local_name, powerpack.service_uuids) == (POWERPACK_NAME, ())

    assert (len(STRAP_ADVERTISEMENT), len(STRAP_SCAN_RESPONSE)) == (21, 18)
    strap = parse_raw_advertisement(STRAP_ADVERTISEMENT)
    assert (strap.local_name, strap.service_uuids) == (STRAP_NAME, ())
    strap = parse_raw_advertisement(STRAP_SCAN_RESPONSE)
    assert (strap.local_name, strap.service_uuids) == (None, (UUID_GEN5_SERVICE,))


# --- Discovery: the three captured advertisements -----------------------------


@pytest.mark.parametrize("padded", PADDED)
@pytest.mark.parametrize("captured", CAPTURED)
async def test_bluetooth_discovery_of_captured_advertisement(
    hass: HomeAssistant, captured: Captured, padded: bool
) -> None:
    info = captured.service_info(padded=padded)
    assert info.raw is not None
    assert len(info.raw) == (62 if padded else len(captured.raw))

    result = await _async_discover(hass, info)

    # Started by hand: the Bluetooth manager has not heard the device.
    _assert_form(result, captured.step, _placeholders(captured.title, captured.address))
    if captured.step == "powerpack":
        assert result["data_schema"] is None
    else:
        assert _defaults(result) == BROADCAST
    (flow,) = _flows(hass)
    assert flow["flow_id"] == result["flow_id"]
    assert flow["step_id"] == captured.step
    assert flow["context"]["source"] == SOURCE_BLUETOOTH
    assert flow["context"]["unique_id"] == captured.address
    assert flow["context"]["title_placeholders"] == {"name": captured.title}
    assert STRINGS["config"]["flow_title"] == "{name}"

    user_input, options = ADD[captured.step]
    result = await _async_submit(hass, result["flow_id"], user_input)

    entry = _assert_entry(
        result,
        title=captured.title,
        address=captured.address,
        data=captured.data,
        options=options,
    )
    assert hass.config_entries.async_entries(DOMAIN) == [entry]
    assert _flows(hass) == []


@pytest.mark.parametrize("padded", PADDED)
@pytest.mark.parametrize("captured", CAPTURED)
async def test_home_assistant_discovers_captured_advertisement(
    hass: HomeAssistant, captured: Captured, padded: bool
) -> None:
    await _async_hear(hass, captured.service_info(padded=padded))

    (flow,) = _flows(hass)
    assert flow["step_id"] == captured.step
    assert flow["context"]["source"] == SOURCE_BLUETOOTH
    assert flow["context"]["unique_id"] == captured.address
    assert flow["context"]["title_placeholders"] == {"name": captured.title}
    if captured.step == "powerpack":
        assert flow["context"].get("confirm_only", False) is CORE_MARKS_CONFIRM_ONLY
    else:
        assert "confirm_only" not in flow["context"]

    result = await _async_show(hass, flow["flow_id"])
    _assert_form(
        result,
        captured.step,
        _placeholders(
            captured.title, captured.address, rssi=captured.rssi, scanner=SOURCE_LOCAL
        ),
    )


@pytest.mark.parametrize(
    ("name", "service_uuids", "step", "title", "data"),
    [
        pytest.param(
            None,
            [UUID_GEN5_SERVICE],
            "strap",
            STRAP_WITHOUT_SERIAL,
            _data("strap", 5, None),
            id="generation_5_service",
        ),
        pytest.param(
            None,
            [GEN4_SERVICE],
            "broadcast_only",
            STRAP_WITHOUT_SERIAL,
            _data("strap", 4, None),
            id="generation_4_service",
        ),
        pytest.param(
            None,
            [UUID_POWERPACK_SERVICE],
            "powerpack",
            POWERPACK_WITHOUT_SERIAL,
            _data("powerpack", None, None),
            id="powerpack_service",
        ),
        pytest.param(
            STRAP_NAME, [], "strap", STRAP_TITLE, _data("strap", None), id="strap_name"
        ),
    ],
)
async def test_home_assistant_discovers_by_each_matcher_alone(
    hass: HomeAssistant,
    name: str | None,
    service_uuids: list[str],
    step: str,
    title: str,
    data: dict[str, Any],
) -> None:
    await _async_hear(hass, make_service_info(name=name, service_uuids=service_uuids))

    (flow,) = _flows(hass)
    assert flow["step_id"] == step
    assert flow["context"]["title_placeholders"] == {"name": title}

    user_input, options = ADD[step]
    result = await _async_submit(hass, flow["flow_id"], user_input)

    _assert_entry(
        result, title=title, address=STRAP_ADDRESS, data=data, options=options
    )


@pytest.mark.parametrize(
    ("info", "reasons"),
    [
        pytest.param(
            make_service_info(
                address=LOOK_ALIKE_ADDRESS, name="WHOOPINGS", service_uuids=[]
            ),
            ["not_supported"],
            id="name_that_begins_alike",
        ),
        pytest.param(
            make_service_info(
                address=LOOK_ALIKE_ADDRESS, name="WHOOP", service_uuids=[]
            ),
            ["not_supported"],
            id="name_without_serial",
        ),
        pytest.param(
            make_service_info(
                address=CHEST_STRAP_ADDRESS,
                name=CHEST_STRAP_NAME,
                service_uuids=[UUID_HEART_RATE_SERVICE],
            ),
            [],
            id="heart_rate_chest_strap",
        ),
        pytest.param(
            make_service_info(address=UNREACHABLE_ADDRESS, connectable=False),
            [],
            id="strap_no_scanner_can_connect_to",
        ),
    ],
)
async def test_home_assistant_offers_no_look_alike(
    hass: HomeAssistant, info: BluetoothServiceInfoBleak, reasons: list[str]
) -> None:
    # The name matcher of the manifest can only say how a name begins. What
    # it lets through, the flow turns away before the user sees anything.
    turned_away: list[str] = []
    step_bluetooth = WhoopBleConfigFlow.async_step_bluetooth

    async def _step_bluetooth(
        flow: WhoopBleConfigFlow, discovery_info: BluetoothServiceInfoBleak
    ) -> ConfigFlowResult:
        result = await step_bluetooth(flow, discovery_info)
        assert result["type"] is FlowResultType.ABORT
        turned_away.append(result["reason"])
        return result

    with patch.object(WhoopBleConfigFlow, "async_step_bluetooth", _step_bluetooth):
        await _async_hear(hass, info)

    assert turned_away == reasons
    assert hass.config_entries.flow.async_progress() == []
    assert hass.config_entries.async_entries(DOMAIN) == []


@pytest.mark.parametrize(
    ("name", "service_uuids"),
    [
        pytest.param("WHOOPINGS", [], id="name_that_begins_alike"),
        pytest.param("WHOOP", [], id="name_without_serial"),
        pytest.param("WHOOP STRAPS", [], id="name_of_letters_only"),
        pytest.param(
            CHEST_STRAP_NAME, [UUID_HEART_RATE_SERVICE], id="heart_rate_chest_strap"
        ),
        pytest.param(POWERPACK_NAME, [], id="powerpack_name_without_its_service"),
        pytest.param(None, [], id="nothing_to_go_by"),
    ],
)
async def test_bluetooth_step_turns_other_devices_away(
    hass: HomeAssistant, name: str | None, service_uuids: list[str]
) -> None:
    result = await _async_discover(
        hass,
        make_service_info(
            address=LOOK_ALIKE_ADDRESS, name=name, service_uuids=service_uuids
        ),
    )

    _assert_abort(result, "not_supported")
    assert _flows(hass) == []
    assert hass.config_entries.async_entries(DOMAIN) == []


@pytest.mark.parametrize("source", [SOURCE_BLUETOOTH, SOURCE_USER, SOURCE_IGNORE])
@pytest.mark.parametrize("captured", CAPTURED)
async def test_bluetooth_discovery_of_configured_device(
    hass: HomeAssistant, captured: Captured, source: str
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=captured.title,
        unique_id=captured.address,
        data=captured.data,
        source=source,
    )
    entry.add_to_hass(hass)

    result = await _async_discover(hass, captured.service_info())

    _assert_abort(result, "already_configured")

    # Nor does Home Assistant offer the device when it hears it.
    await _async_hear(hass, captured.service_info())

    assert _flows(hass) == []
    assert hass.config_entries.async_entries(DOMAIN) == [entry]


@pytest.mark.parametrize(
    "second",
    [
        pytest.param(STRAP, id="same_advertisement"),
        pytest.param(STRAP_BROADCAST, id="strap_now_broadcasts_heart_rate"),
    ],
)
async def test_second_discovery_of_same_address(
    hass: HomeAssistant, second: Captured
) -> None:
    first = await _async_discover(hass, STRAP.service_info())
    _assert_form(first, "strap", _placeholders(STRAP_TITLE, STRAP_ADDRESS))

    result = await _async_discover(hass, second.service_info())

    _assert_abort(result, "already_in_progress")
    (flow,) = _flows(hass)
    assert flow["flow_id"] == first["flow_id"]

    # The flow that was first goes on with what it found.
    result = await _async_submit(hass, first["flow_id"], BROADCAST)
    _assert_entry(
        result,
        title=STRAP_TITLE,
        address=STRAP_ADDRESS,
        data=_data("strap", 5),
        options=BROADCAST,
    )


async def test_home_assistant_offers_device_heard_twice_once(
    hass: HomeAssistant,
) -> None:
    await _async_hear(hass, STRAP.service_info())
    (flow,) = _flows(hass)

    # The same strap, now advertising the heart rate service.
    await _async_hear(hass, STRAP_BROADCAST.service_info())

    assert _flows(hass) == [flow]


# --- A plain confirmation, and a choice ---------------------------------------


def test_flow_knows_whether_confirmations_are_marked() -> None:
    assert MARKS_CONFIRM_ONLY is CORE_MARKS_CONFIRM_ONLY


@pytest.mark.parametrize("marks", [True, False], ids=["with_mark", "without_mark"])
async def test_powerpack_confirmation_is_marked_only_where_mark_exists(
    hass: HomeAssistant, marks: bool
) -> None:
    with (
        patch("custom_components.whoop_ble.config_flow.MARKS_CONFIRM_ONLY", marks),
        patch.object(WhoopBleConfigFlow, "_set_confirm_only", autospec=True) as mark,
    ):
        result = await _async_discover(hass, POWERPACK.service_info())

    _assert_form(result, "powerpack", _placeholders(POWERPACK_TITLE, POWERPACK_ADDRESS))
    assert mark.call_count == int(marks)


async def test_choice_of_mode_is_not_a_plain_confirmation(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_BLUETOOTH, "confirm_only": True},
        data=STRAP.service_info(),
    )

    _assert_form(result, "strap", _placeholders(STRAP_TITLE, STRAP_ADDRESS))
    assert "confirm_only" not in _context(hass, result["flow_id"])


# --- The strap step -------------------------------------------------------------


async def test_strap_step_offers_both_modes(hass: HomeAssistant) -> None:
    result = await _async_discover(hass, STRAP.service_info())

    _assert_form(result, "strap", _placeholders(STRAP_TITLE, STRAP_ADDRESS))
    assert _defaults(result) == {CONF_MODE: "broadcast"}
    assert _options_of(result, CONF_MODE) == ["broadcast", "standalone"]
    assert set(STRINGS["selector"]["mode"]["options"]) == {"broadcast", "standalone"}


async def test_strap_step_submitted_untouched_adds_broadcast_strap(
    hass: HomeAssistant,
) -> None:
    result = await _async_discover(hass, STRAP.service_info())

    result = await _async_submit(hass, result["flow_id"], {})

    _assert_entry(
        result,
        title=STRAP_TITLE,
        address=STRAP_ADDRESS,
        data=_data("strap", 5),
        options=BROADCAST,
    )


async def test_strap_step_only_takes_a_mode(hass: HomeAssistant) -> None:
    result = await _async_discover(hass, STRAP.service_info())

    with pytest.raises(InvalidData) as invalid:
        await _async_submit(hass, result["flow_id"], {CONF_MODE: "listen"})

    assert set(invalid.value.schema_errors) == {CONF_MODE}
    (flow,) = _flows(hass)
    assert flow["step_id"] == "strap"
    assert hass.config_entries.async_entries(DOMAIN) == []


@pytest.mark.parametrize(
    "captured",
    [
        pytest.param(STRAP, id="strap"),
        pytest.param(STRAP_BROADCAST, id="strap_heart_rate_only"),
    ],
)
async def test_standalone_mode_asks_about_stored_records(
    hass: HomeAssistant, captured: Captured
) -> None:
    result = await _async_start_standalone(hass, captured.service_info())

    _assert_form(result, "standalone", _placeholders(STRAP_TITLE, STRAP_ADDRESS))
    # Leaving the records on the strap is what the form shows as chosen.
    assert _defaults(result) == {
        CONF_STORED_RECORDS: "keep",
        CONF_LIVE_HEART_RATE: True,
    }
    assert _options_of(result, CONF_STORED_RECORDS) == ["keep", "read_and_clear"]
    assert set(STRINGS["selector"]["stored_records"]["options"]) == {
        "keep",
        "read_and_clear",
    }
    (flow,) = _flows(hass)
    assert flow["step_id"] == "standalone"
    assert hass.config_entries.async_entries(DOMAIN) == []


# --- The standalone step --------------------------------------------------------


@pytest.mark.parametrize(
    ("user_input", "stored_records", "live_heart_rate"),
    [
        pytest.param({}, "keep", True, id="untouched"),
        pytest.param({CONF_LIVE_HEART_RATE: False}, "keep", False, id="only_live_off"),
        pytest.param({CONF_STORED_RECORDS: "keep"}, "keep", True, id="keep"),
        pytest.param(
            {CONF_STORED_RECORDS: "keep", CONF_LIVE_HEART_RATE: False},
            "keep",
            False,
            id="keep_and_live_off",
        ),
        pytest.param(
            {CONF_STORED_RECORDS: "read_and_clear"},
            "read_and_clear",
            True,
            id="read_and_clear",
        ),
        pytest.param(
            {CONF_STORED_RECORDS: "read_and_clear", CONF_LIVE_HEART_RATE: False},
            "read_and_clear",
            False,
            id="read_and_clear_and_live_off",
        ),
    ],
)
async def test_standalone_step_stores_what_was_chosen(
    hass: HomeAssistant,
    user_input: dict[str, Any],
    stored_records: str,
    live_heart_rate: bool,
) -> None:
    result = await _async_start_standalone(hass, STRAP.service_info())

    result = await _async_submit(hass, result["flow_id"], user_input)

    # The records are only read and cleared if that was chosen in so many words.
    assert (stored_records == "read_and_clear") is (
        user_input.get(CONF_STORED_RECORDS) == "read_and_clear"
    )
    entry = _assert_entry(
        result,
        title=STRAP_TITLE,
        address=STRAP_ADDRESS,
        data=_data("strap", 5),
        options={
            CONF_MODE: "standalone",
            CONF_STORED_RECORDS: stored_records,
            CONF_LIVE_HEART_RATE: live_heart_rate,
        },
    )
    assert entry.runtime_data.standalone
    assert entry.runtime_data.reads_stored_records is (
        stored_records == "read_and_clear"
    )
    assert entry.runtime_data.live_heart_rate is live_heart_rate
    assert _flows(hass) == []


async def test_standalone_step_of_strap_of_unknown_generation(
    hass: HomeAssistant,
) -> None:
    result = await _async_start_standalone(hass, STRAP_BROADCAST.service_info())

    result = await _async_submit(hass, result["flow_id"], {})

    _assert_entry(
        result,
        title=STRAP_TITLE,
        address=STRAP_ADDRESS,
        data=_data("strap", None),
        options={
            CONF_MODE: "standalone",
            CONF_STORED_RECORDS: "keep",
            CONF_LIVE_HEART_RATE: True,
        },
    )


@pytest.mark.parametrize(
    "user_input",
    [
        pytest.param({CONF_STORED_RECORDS: "erase"}, id="unknown_choice"),
        pytest.param({CONF_STORED_RECORDS: None}, id="no_choice"),
        pytest.param({CONF_STORED_RECORDS: True}, id="not_a_choice"),
    ],
)
async def test_standalone_step_only_takes_its_choices(
    hass: HomeAssistant, user_input: dict[str, Any]
) -> None:
    result = await _async_start_standalone(hass, STRAP.service_info())

    with pytest.raises(InvalidData) as invalid:
        await _async_submit(hass, result["flow_id"], user_input)

    assert set(invalid.value.schema_errors) == {CONF_STORED_RECORDS}
    (flow,) = _flows(hass)
    assert flow["step_id"] == "standalone"
    assert hass.config_entries.async_entries(DOMAIN) == []


@pytest.mark.parametrize("opened", [True, False], ids=["opened", "submitted_unopened"])
async def test_generation_4_strap_is_not_offered_standalone_mode(
    hass: HomeAssistant, opened: bool
) -> None:
    result = await _async_discover(hass, GEN4_SERVICE_INFO)
    if opened:
        result = await _async_show(hass, result["flow_id"])

    # There is no choice of a mode: the form has no fields.
    _assert_form(result, "broadcast_only", _placeholders(STRAP_TITLE, GEN4_ADDRESS))
    assert result["data_schema"] is None

    result = await _async_submit(hass, result["flow_id"], {})

    entry = _assert_entry(
        result,
        title=STRAP_TITLE,
        address=GEN4_ADDRESS,
        data=_data("strap", 4),
        options=BROADCAST,
    )
    assert not entry.runtime_data.standalone


async def test_generation_4_strap_does_not_take_standalone_mode(
    hass: HomeAssistant,
) -> None:
    result = await _async_discover(hass, GEN4_SERVICE_INFO)

    # As a client that does not look at the form could send it.
    result = await _async_submit(hass, result["flow_id"], {CONF_MODE: "standalone"})

    _assert_entry(
        result,
        title=STRAP_TITLE,
        address=GEN4_ADDRESS,
        data=_data("strap", 4),
        options=BROADCAST,
    )


# --- The serial number, once the device advertises it --------------------------


@pytest.mark.parametrize("opened", [True, False], ids=["opened", "submitted_unopened"])
async def test_powerpack_serial_is_taken_from_later_advertisement(
    hass: HomeAssistant, opened: bool
) -> None:
    assert POWERPACK_WITHOUT_NAME.raw is not None
    assert len(POWERPACK_WITHOUT_NAME.raw) == 21
    await _async_hear(hass, POWERPACK_WITHOUT_NAME)

    (flow,) = _flows(hass)
    flow_id = flow["flow_id"]
    assert flow["step_id"] == "powerpack"
    assert flow["context"]["title_placeholders"] == {"name": POWERPACK_WITHOUT_SERIAL}
    result = await _async_show(hass, flow_id)
    _assert_form(
        result,
        "powerpack",
        _placeholders(
            POWERPACK_WITHOUT_SERIAL,
            POWERPACK_ADDRESS,
            rssi=POWERPACK.rssi,
            scanner=SOURCE_LOCAL,
        ),
    )

    changes = async_capture_events(hass, EVENT_DATA_ENTRY_FLOW_PROGRESSED)
    await _async_hear(hass, POWERPACK.service_info())

    assert len(_flows(hass)) == 1
    if opened:
        result = await _async_show(hass, flow_id)
        _assert_form(
            result,
            "powerpack",
            _placeholders(
                POWERPACK_TITLE,
                POWERPACK_ADDRESS,
                rssi=POWERPACK.rssi,
                scanner=SOURCE_LOCAL,
            ),
        )
        assert _context(hass, flow_id)["title_placeholders"] == {
            "name": POWERPACK_TITLE
        }
    result = await _async_submit(hass, flow_id, {})

    _assert_entry(
        result,
        title=POWERPACK_TITLE,
        address=POWERPACK_ADDRESS,
        data=_data("powerpack", None, "0001"),
        options={},
    )
    # Whoever shows the flow is told once that its title changed.
    assert [event.data for event in changes] == [
        {"handler": DOMAIN, "flow_id": flow_id, "refresh": True}
    ]


async def test_powerpack_heard_by_proxy_is_named_by_its_scan_response(
    hass: HomeAssistant, add_scanner: AddScanner
) -> None:
    proxy = add_scanner(KITCHEN_PROXY, "Kitchen proxy")
    proxy.hear(POWERPACK_ADVERTISEMENT, POWERPACK_ADDRESS, -66)
    await _async_settle_discovery(hass)

    (flow,) = _flows(hass)
    flow_id = flow["flow_id"]
    assert flow["context"]["title_placeholders"] == {"name": POWERPACK_WITHOUT_SERIAL}

    proxy.hear(POWERPACK_SCAN_RESPONSE, POWERPACK_ADDRESS, -64)
    await _async_settle_discovery(hass)

    result = await _async_show(hass, flow_id)
    _assert_form(
        result,
        "powerpack",
        _placeholders(POWERPACK_TITLE, POWERPACK_ADDRESS, rssi=-64, scanner=proxy.name),
    )
    assert _flows(hass)[0]["context"]["title_placeholders"] == {"name": POWERPACK_TITLE}

    result = await _async_submit(hass, flow_id, {})

    _assert_entry(
        result,
        title=POWERPACK_TITLE,
        address=POWERPACK_ADDRESS,
        data=_data("powerpack", None, "0001"),
        options={},
    )


async def test_flow_started_with_older_advertisement_is_named_at_once(
    hass: HomeAssistant,
) -> None:
    await _async_hear(hass, POWERPACK.service_info())
    (flow,) = _flows(hass)
    hass.config_entries.flow.async_abort(flow["flow_id"])
    assert _flows(hass) == []

    # Home Assistant knows the name by now; the flow is handed less.
    result = await _async_discover(hass, POWERPACK_WITHOUT_NAME)

    _assert_form(
        result,
        "powerpack",
        _placeholders(
            POWERPACK_TITLE,
            POWERPACK_ADDRESS,
            rssi=POWERPACK.rssi,
            scanner=SOURCE_LOCAL,
        ),
    )
    assert _context(hass, result["flow_id"])["title_placeholders"] == {
        "name": POWERPACK_TITLE
    }


@pytest.mark.parametrize(
    ("first", "later", "step", "title", "data"),
    [
        pytest.param(
            STRAP.service_info(),
            (STRAP_BROADCAST.service_info(),),
            "strap",
            STRAP_TITLE,
            _data("strap", 5),
            id="serial_already_known",
        ),
        pytest.param(
            POWERPACK_WITHOUT_NAME,
            (),
            "powerpack",
            POWERPACK_WITHOUT_SERIAL,
            _data("powerpack", None, None),
            id="no_later_advertisement",
        ),
        pytest.param(
            POWERPACK_WITHOUT_NAME,
            (
                service_info_from_raw(POWERPACK_ADVERTISEMENT, POWERPACK_ADDRESS, -51),
                service_info_from_raw(POWERPACK_ADVERTISEMENT, POWERPACK_ADDRESS, -58),
            ),
            "powerpack",
            POWERPACK_WITHOUT_SERIAL,
            _data("powerpack", None, None),
            id="later_advertisements_without_name",
        ),
        pytest.param(
            POWERPACK_WITHOUT_NAME,
            (
                make_service_info(
                    address=POWERPACK_ADDRESS,
                    name=STRAP_NAME,
                    service_uuids=[UUID_GEN5_SERVICE],
                ),
            ),
            "powerpack",
            POWERPACK_WITHOUT_SERIAL,
            _data("powerpack", None, None),
            id="later_advertisement_of_strap",
        ),
        pytest.param(
            STRAP_WITHOUT_NAME,
            (
                make_service_info(
                    name=POWERPACK_NAME, service_uuids=[UUID_POWERPACK_SERVICE]
                ),
            ),
            "strap",
            STRAP_WITHOUT_SERIAL,
            _data("strap", 5, None),
            id="later_advertisement_of_powerpack",
        ),
        pytest.param(
            STRAP_WITHOUT_NAME,
            (
                make_service_info(
                    name=CHEST_STRAP_NAME, service_uuids=[UUID_HEART_RATE_SERVICE]
                ),
            ),
            "strap",
            STRAP_WITHOUT_SERIAL,
            _data("strap", 5, None),
            id="later_advertisement_of_other_make",
        ),
    ],
)
async def test_later_advertisement_that_changes_nothing(
    hass: HomeAssistant,
    first: BluetoothServiceInfoBleak,
    later: tuple[BluetoothServiceInfoBleak, ...],
    step: str,
    title: str,
    data: dict[str, Any],
) -> None:
    await _async_hear(hass, first)
    (flow,) = _flows(hass)
    flow_id = flow["flow_id"]
    assert flow["step_id"] == step
    assert flow["context"]["title_placeholders"] == {"name": title}

    changes = async_capture_events(hass, EVENT_DATA_ENTRY_FLOW_PROGRESSED)
    await _async_hear(hass, *later)

    result = await _async_show(hass, flow_id)
    latest = later[-1] if later else first
    _assert_form(
        result,
        step,
        _placeholders(title, first.address, rssi=latest.rssi, scanner=SOURCE_LOCAL),
    )
    assert _context(hass, flow_id)["title_placeholders"] == {"name": title}

    user_input, options = ADD[step]
    result = await _async_submit(hass, flow_id, user_input)

    _assert_entry(
        result, title=title, address=first.address, data=data, options=options
    )
    assert changes == []


async def test_device_home_assistant_never_heard_keeps_what_flow_was_given(
    hass: HomeAssistant,
) -> None:
    changes = async_capture_events(hass, EVENT_DATA_ENTRY_FLOW_PROGRESSED)

    result = await _async_discover(hass, POWERPACK_WITHOUT_NAME)

    _assert_form(
        result,
        "powerpack",
        _placeholders(POWERPACK_WITHOUT_SERIAL, POWERPACK_ADDRESS),
    )

    result = await _async_submit(hass, result["flow_id"], {})

    _assert_entry(
        result,
        title=POWERPACK_WITHOUT_SERIAL,
        address=POWERPACK_ADDRESS,
        data=_data("powerpack", None, None),
        options={},
    )
    assert changes == []


@pytest.mark.parametrize(
    ("discovered", "later", "generation"),
    [
        pytest.param(
            UUID_GEN5_SERVICE,
            make_service_info(service_uuids=[UUID_HEART_RATE_SERVICE]),
            5,
            id="later_advertisement_tells_no_generation",
        ),
        pytest.param(
            UUID_GEN5_SERVICE,
            make_service_info(name=GEN4_NAME, service_uuids=[GEN4_SERVICE]),
            5,
            id="later_advertisement_tells_generation_4",
        ),
        pytest.param(
            GEN4_SERVICE,
            make_service_info(),
            4,
            id="later_advertisement_tells_generation_5",
        ),
    ],
)
async def test_generation_found_at_discovery_is_kept(
    hass: HomeAssistant,
    discovered: str,
    later: BluetoothServiceInfoBleak,
    generation: int,
) -> None:
    await _async_hear(hass, make_service_info(name=None, service_uuids=[discovered]))
    (flow,) = _flows(hass)
    flow_id = flow["flow_id"]
    assert flow["context"]["title_placeholders"] == {"name": STRAP_WITHOUT_SERIAL}

    await _async_hear(hass, later)

    # The serial number is taken, the generation is not.
    if generation == 4:
        result = await _async_show(hass, flow_id)
    else:
        result = await _async_submit(hass, flow_id, {CONF_MODE: "standalone"})
    _assert_form(
        result,
        "broadcast_only" if generation == 4 else "standalone",
        _placeholders(
            STRAP_TITLE, STRAP_ADDRESS, rssi=later.rssi, scanner=SOURCE_LOCAL
        ),
    )
    assert _context(hass, flow_id)["title_placeholders"] == {"name": STRAP_TITLE}

    result = await _async_submit(hass, flow_id, {})

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == STRAP_TITLE
    assert result["data"] == _data("strap", generation)


async def test_strap_heard_by_proxy_gets_generation_from_its_scan_response(
    hass: HomeAssistant, add_scanner: AddScanner
) -> None:
    proxy = add_scanner(KITCHEN_PROXY, "Kitchen proxy")
    proxy.hear(STRAP_ADVERTISEMENT, STRAP_ADDRESS, -66)
    await _async_settle_discovery(hass)
    (flow,) = _flows(hass)
    assert flow["context"]["title_placeholders"] == {"name": STRAP_TITLE}

    changes = async_capture_events(hass, EVENT_DATA_ENTRY_FLOW_PROGRESSED)
    proxy.hear(STRAP_SCAN_RESPONSE, STRAP_ADDRESS, -66)
    await _async_settle_discovery(hass)
    latest = bluetooth.async_last_service_info(hass, STRAP_ADDRESS, connectable=True)
    assert latest is not None
    assert (latest.name, latest.service_uuids) == (STRAP_NAME, [UUID_GEN5_SERVICE])

    # Submitted without the form having been opened again.
    result = await _async_submit(hass, flow["flow_id"], BROADCAST)

    _assert_entry(
        result,
        title=STRAP_TITLE,
        address=STRAP_ADDRESS,
        data=_data("strap", 5),
        options=BROADCAST,
    )
    # The name of the flow did not change, so no one was told to show it anew.
    assert changes == []


@pytest.mark.parametrize(
    ("later", "generation"),
    [
        pytest.param(
            make_service_info(service_uuids=[UUID_GEN5_SERVICE]),
            5,
            id="generation_5_service",
        ),
        pytest.param(
            make_service_info(service_uuids=[GEN4_SERVICE]),
            4,
            id="generation_4_service",
        ),
        # The serial number the flow was started with is kept, whatever the
        # name is that comes with the service.
        pytest.param(
            make_service_info(name=OTHER_STRAP_NAME, service_uuids=[UUID_GEN5_SERVICE]),
            5,
            id="generation_5_service_and_another_name",
        ),
        pytest.param(
            make_service_info(name=None, service_uuids=[GEN4_SERVICE]),
            4,
            id="generation_4_service_and_no_name",
        ),
    ],
)
@pytest.mark.parametrize("opened", [True, False], ids=["opened", "submitted_unopened"])
async def test_generation_is_taken_from_later_advertisement(
    hass: HomeAssistant,
    opened: bool,
    later: BluetoothServiceInfoBleak,
    generation: int,
) -> None:
    # Found by its name, with the heart rate service: that tells no generation.
    await _async_hear(hass, STRAP_BROADCAST.service_info())
    (flow,) = _flows(hass)
    flow_id = flow["flow_id"]
    assert flow["context"]["title_placeholders"] == {"name": STRAP_TITLE}

    changes = async_capture_events(hass, EVENT_DATA_ENTRY_FLOW_PROGRESSED)
    await _async_hear(hass, later)

    if opened:
        result = await _async_show(hass, flow_id)
        _assert_form(
            result,
            "broadcast_only" if generation == 4 else "strap",
            _placeholders(
                STRAP_TITLE, STRAP_ADDRESS, rssi=later.rssi, scanner=SOURCE_LOCAL
            ),
        )
    result = await _async_submit(
        hass, flow_id, {} if opened and generation == 4 else BROADCAST
    )

    _assert_entry(
        result,
        title=STRAP_TITLE,
        address=STRAP_ADDRESS,
        data=_data("strap", generation),
        options=BROADCAST,
    )
    # Only a serial number changes the name of a flow.
    assert changes == []


@pytest.mark.parametrize("opened", [True, False], ids=["opened", "submitted_unopened"])
async def test_strap_step_of_strap_that_turned_out_to_be_generation_4(
    hass: HomeAssistant, opened: bool
) -> None:
    await _async_hear(hass, STRAP_BROADCAST.service_info())
    (flow,) = _flows(hass)
    flow_id = flow["flow_id"]
    assert flow["step_id"] == "strap"
    # The strap step was shown for a strap of unknown generation. Since
    # then the strap has advertised the service of generation 4.
    later = make_service_info(service_uuids=[GEN4_SERVICE])
    await _async_hear(hass, later)

    if opened:
        result = await _async_show(hass, flow_id)
    else:
        result = await _async_submit(hass, flow_id, {CONF_MODE: "standalone"})

    # The form that follows says that standalone mode is not for it.
    _assert_form(
        result,
        "broadcast_only",
        _placeholders(
            STRAP_TITLE, STRAP_ADDRESS, rssi=later.rssi, scanner=SOURCE_LOCAL
        ),
    )
    assert hass.config_entries.async_entries(DOMAIN) == []

    result = await _async_submit(hass, flow_id, {})

    _assert_entry(
        result,
        title=STRAP_TITLE,
        address=STRAP_ADDRESS,
        data=_data("strap", 4),
        options=BROADCAST,
    )


@pytest.mark.parametrize("opened", [True, False], ids=["opened", "submitted_unopened"])
@pytest.mark.parametrize(
    "chosen",
    [
        pytest.param({}, id="untouched"),
        pytest.param({CONF_STORED_RECORDS: "keep"}, id="keep"),
        pytest.param({CONF_STORED_RECORDS: "read_and_clear"}, id="read_and_clear"),
    ],
)
async def test_standalone_step_of_strap_that_turned_out_to_be_generation_4(
    hass: HomeAssistant, chosen: dict[str, Any], opened: bool
) -> None:
    await _async_hear(hass, STRAP_BROADCAST.service_info())
    (flow,) = _flows(hass)
    flow_id = flow["flow_id"]
    result = await _async_submit(hass, flow_id, {CONF_MODE: "standalone"})
    # Nothing tells the generation yet: the form is that of standalone mode.
    assert _defaults(result) == {
        CONF_STORED_RECORDS: "keep",
        CONF_LIVE_HEART_RATE: True,
    }

    # While the form is open the strap advertises the service of generation 4.
    await _async_hear(hass, make_service_info(service_uuids=[GEN4_SERVICE]))
    if opened:
        result = await _async_show(hass, flow_id)
    else:
        result = await _async_submit(hass, flow_id, chosen)

    # Nothing is added before the user has seen that this mode is not for it.
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "broadcast_only"
    assert hass.config_entries.async_entries(DOMAIN) == []

    result = await _async_submit(hass, flow_id, {})

    _assert_entry(
        result,
        title=STRAP_TITLE,
        address=STRAP_ADDRESS,
        data=_data("strap", 4),
        options=BROADCAST,
    )


async def test_stored_records_choice_of_strap_that_turned_out_to_be_generation_5(
    hass: HomeAssistant,
) -> None:
    await _async_hear(hass, STRAP_BROADCAST.service_info())
    (flow,) = _flows(hass)
    flow_id = flow["flow_id"]
    result = await _async_submit(hass, flow_id, {CONF_MODE: "standalone"})
    assert CONF_STORED_RECORDS in _defaults(result)

    await _async_hear(hass, make_service_info(service_uuids=[UUID_GEN5_SERVICE]))
    result = await _async_submit(hass, flow_id, {CONF_STORED_RECORDS: "read_and_clear"})

    # For the generation whose records are read, the choice stands.
    entry = _assert_entry(
        result,
        title=STRAP_TITLE,
        address=STRAP_ADDRESS,
        data=_data("strap", 5),
        options={
            CONF_MODE: "standalone",
            CONF_STORED_RECORDS: "read_and_clear",
            CONF_LIVE_HEART_RATE: True,
        },
    )
    assert entry.runtime_data.reads_stored_records


async def test_serial_and_generation_come_from_different_advertisements(
    hass: HomeAssistant,
) -> None:
    # Found by the service alone, the strap tells its generation; found by
    # the name alone, its serial number. Either way the other is taken from
    # what the strap advertises later, and neither is replaced.
    await _async_hear(hass, STRAP_WITHOUT_NAME)
    (flow,) = _flows(hass)
    flow_id = flow["flow_id"]
    assert flow["context"]["title_placeholders"] == {"name": STRAP_WITHOUT_SERIAL}

    changes = async_capture_events(hass, EVENT_DATA_ENTRY_FLOW_PROGRESSED)
    await _async_hear(hass, STRAP_BROADCAST.service_info())
    result = await _async_show(hass, flow_id)
    _assert_form(
        result,
        "strap",
        _placeholders(
            STRAP_TITLE, STRAP_ADDRESS, rssi=STRAP_BROADCAST.rssi, scanner=SOURCE_LOCAL
        ),
    )
    assert [event.data for event in changes] == [
        {"handler": DOMAIN, "flow_id": flow_id, "refresh": True}
    ]

    # Everything is known now: what the strap advertises from here on is
    # not looked at.
    await _async_hear(
        hass, make_service_info(name=OTHER_STRAP_NAME, service_uuids=[GEN4_SERVICE])
    )
    result = await _async_submit(hass, flow_id, BROADCAST)

    _assert_entry(
        result,
        title=STRAP_TITLE,
        address=STRAP_ADDRESS,
        data=_data("strap", 5),
        options=BROADCAST,
    )
    assert len(changes) == 1


# --- The user step --------------------------------------------------------------


async def test_user_step_lists_devices_strongest_first(hass: HomeAssistant) -> None:
    await _async_hear(
        hass,
        make_service_info(rssi=-71),
        make_service_info(
            address=POWERPACK_ADDRESS,
            name=POWERPACK_NAME,
            service_uuids=[UUID_POWERPACK_SERVICE],
            rssi=-48,
        ),
        GEN4_SERVICE_INFO,
        # Heard best of all, and not offered: a strap no scanner can connect
        # to, and two devices of other makes.
        make_service_info(address=UNREACHABLE_ADDRESS, rssi=-30, connectable=False),
        make_service_info(
            address=LOOK_ALIKE_ADDRESS, name="WHOOPINGS", service_uuids=[], rssi=-20
        ),
        make_service_info(
            address=CHEST_STRAP_ADDRESS,
            name=CHEST_STRAP_NAME,
            service_uuids=[UUID_HEART_RATE_SERVICE],
            rssi=-25,
        ),
    )

    result = await _async_start_user_flow(hass)

    _assert_form(result, "user")
    assert list(_choices(result).items()) == [
        (POWERPACK_ADDRESS, _label(POWERPACK_TITLE, -48, POWERPACK_ADDRESS)),
        (STRAP_ADDRESS, _label(STRAP_TITLE, -71, STRAP_ADDRESS)),
        (GEN4_ADDRESS, _label(STRAP_TITLE, -93, GEN4_ADDRESS)),
    ]
    assert _label(POWERPACK_TITLE, -48, POWERPACK_ADDRESS) == (
        "WHOOP PowerPack (0001) (-48 dBm, AA:BB:CC:50:00:02)"
    )

    with pytest.raises(InvalidData) as invalid:
        await _async_submit(
            hass, result["flow_id"], {CONF_ADDRESS: UNREACHABLE_ADDRESS}
        )
    assert set(invalid.value.schema_errors) == {CONF_ADDRESS}


async def test_user_step_lists_device_without_serial(hass: HomeAssistant) -> None:
    await _async_hear(hass, POWERPACK_WITHOUT_NAME, STRAP_WITHOUT_NAME)

    result = await _async_start_user_flow(hass)

    assert _choices(result) == {
        STRAP_ADDRESS: _label(STRAP_WITHOUT_SERIAL, -60, STRAP_ADDRESS),
        POWERPACK_ADDRESS: _label(POWERPACK_WITHOUT_SERIAL, -66, POWERPACK_ADDRESS),
    }

    # The PowerPack tells its name before it is picked.
    await _async_hear(hass, POWERPACK.service_info())
    result = await _async_submit(
        hass, result["flow_id"], {CONF_ADDRESS: POWERPACK_ADDRESS}
    )

    _assert_form(
        result,
        "powerpack",
        _placeholders(
            POWERPACK_TITLE, POWERPACK_ADDRESS, rssi=-66, scanner=SOURCE_LOCAL
        ),
    )
    assert _context(hass, result["flow_id"])["title_placeholders"] == {
        "name": POWERPACK_TITLE
    }


@pytest.mark.parametrize(
    "infos",
    [
        pytest.param((), id="nothing_heard"),
        pytest.param(
            (
                make_service_info(address=UNREACHABLE_ADDRESS, connectable=False),
                make_service_info(
                    address=LOOK_ALIKE_ADDRESS, name="WHOOPINGS", service_uuids=[]
                ),
                make_service_info(
                    address=CHEST_STRAP_ADDRESS,
                    name=CHEST_STRAP_NAME,
                    service_uuids=[UUID_HEART_RATE_SERVICE],
                ),
            ),
            id="nothing_to_set_up_heard",
        ),
    ],
)
async def test_user_step_without_devices(
    hass: HomeAssistant, infos: tuple[BluetoothServiceInfoBleak, ...]
) -> None:
    await _async_hear(hass, *infos)

    result = await _async_start_user_flow(hass)

    _assert_abort(result, "no_devices_found")


async def test_user_step_leaves_configured_devices_out(hass: HomeAssistant) -> None:
    strap_entry().add_to_hass(hass)
    await _async_hear(hass, STRAP.service_info(), POWERPACK.service_info())

    result = await _async_start_user_flow(hass)

    assert _choices(result) == {
        POWERPACK_ADDRESS: _label(POWERPACK_TITLE, POWERPACK.rssi, POWERPACK_ADDRESS)
    }

    powerpack_entry().add_to_hass(hass)

    result = await _async_start_user_flow(hass)

    _assert_abort(result, "no_devices_found")


@pytest.mark.parametrize(
    ("info", "step", "title", "data"),
    [
        pytest.param(
            STRAP.service_info(), "strap", STRAP_TITLE, _data("strap", 5), id="strap"
        ),
        pytest.param(
            STRAP_BROADCAST.service_info(),
            "strap",
            STRAP_TITLE,
            _data("strap", None),
            id="strap_heart_rate_only",
        ),
        pytest.param(
            GEN4_SERVICE_INFO,
            "broadcast_only",
            STRAP_TITLE,
            _data("strap", 4),
            id="generation_4_strap",
        ),
        pytest.param(
            POWERPACK.service_info(),
            "powerpack",
            POWERPACK_TITLE,
            _data("powerpack", None),
            id="powerpack",
        ),
    ],
)
async def test_user_step_continues_with_picked_device(
    hass: HomeAssistant,
    info: BluetoothServiceInfoBleak,
    step: str,
    title: str,
    data: dict[str, Any],
) -> None:
    await _async_hear(hass, info)
    result = await _async_start_user_flow(hass)

    result = await _async_submit(hass, result["flow_id"], {CONF_ADDRESS: info.address})

    _assert_form(
        result,
        step,
        _placeholders(title, info.address, rssi=info.rssi, scanner=SOURCE_LOCAL),
    )
    context = _context(hass, result["flow_id"])
    assert context["source"] == SOURCE_USER
    assert context["unique_id"] == info.address
    assert context["title_placeholders"] == {"name": title}

    user_input, options = ADD[step]
    result = await _async_submit(hass, result["flow_id"], user_input)

    entry = _assert_entry(
        result,
        title=title,
        address=info.address,
        data=data,
        options=options,
        source=SOURCE_USER,
    )
    # The flow Home Assistant had started for the device is gone with it.
    assert _flows(hass) == []
    assert hass.config_entries.async_entries(DOMAIN) == [entry]


async def test_user_step_device_configured_before_it_is_picked(
    hass: HomeAssistant,
) -> None:
    await _async_hear(hass, STRAP.service_info())
    result = await _async_start_user_flow(hass)
    assert list(_choices(result)) == [STRAP_ADDRESS]

    entry = strap_entry()
    entry.add_to_hass(hass)
    result = await _async_submit(hass, result["flow_id"], {CONF_ADDRESS: STRAP_ADDRESS})

    _assert_abort(result, "already_configured")
    assert hass.config_entries.async_entries(DOMAIN) == [entry]


async def test_user_step_sets_up_ignored_device(hass: HomeAssistant) -> None:
    MockConfigEntry(
        domain=DOMAIN,
        title=STRAP_TITLE,
        unique_id=STRAP_ADDRESS,
        data=_data("strap", 5),
        source=SOURCE_IGNORE,
    ).add_to_hass(hass)
    await _async_hear(hass, STRAP.service_info())
    assert _flows(hass) == []

    result = await _async_start_user_flow(hass)
    assert list(_choices(result)) == [STRAP_ADDRESS]
    result = await _async_submit(hass, result["flow_id"], {CONF_ADDRESS: STRAP_ADDRESS})
    result = await _async_submit(hass, result["flow_id"], BROADCAST)

    entry = _assert_entry(
        result,
        title=STRAP_TITLE,
        address=STRAP_ADDRESS,
        data=_data("strap", 5),
        options=BROADCAST,
        source=SOURCE_USER,
    )
    assert hass.config_entries.async_entries(DOMAIN) == [entry]


# --- A device added while its flow is open --------------------------------------


async def test_other_flow_of_same_device_ends_when_entry_is_created(
    hass: HomeAssistant,
) -> None:
    await _async_hear(hass, STRAP.service_info())
    (discovery,) = _flows(hass)
    result = await _async_start_user_flow(hass)
    result = await _async_submit(hass, result["flow_id"], {CONF_ADDRESS: STRAP_ADDRESS})
    assert {flow["context"]["source"] for flow in _flows(hass)} == {
        SOURCE_BLUETOOTH,
        SOURCE_USER,
    }

    result = await _async_submit(hass, result["flow_id"], BROADCAST)

    entry = _assert_entry(
        result,
        title=STRAP_TITLE,
        address=STRAP_ADDRESS,
        data=_data("strap", 5),
        options=BROADCAST,
        source=SOURCE_USER,
    )
    assert _flows(hass) == []
    with pytest.raises(UnknownFlow):
        await _async_submit(hass, discovery["flow_id"], BROADCAST)
    assert hass.config_entries.async_entries(DOMAIN) == [entry]


@pytest.mark.parametrize(
    ("captured", "steps"),
    [
        pytest.param(POWERPACK, [{}], id="powerpack"),
        pytest.param(STRAP, [BROADCAST], id="broadcast_strap"),
        pytest.param(STRAP, [{CONF_MODE: "standalone"}, {}], id="standalone_strap"),
    ],
)
async def test_device_configured_while_its_flow_was_open(
    hass: HomeAssistant, captured: Captured, steps: list[dict[str, Any]]
) -> None:
    result = await _async_discover(hass, captured.service_info())
    for user_input in steps[:-1]:
        result = await _async_submit(hass, result["flow_id"], user_input)
        assert result["type"] is FlowResultType.FORM

    # Not through a flow, which would have ended this one: as a restored
    # backup adds it.
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=captured.title,
        unique_id=captured.address,
        data=captured.data,
    )
    entry.add_to_hass(hass)
    result = await _async_submit(hass, result["flow_id"], steps[-1])

    _assert_abort(result, "already_configured")
    assert _flows(hass) == []
    assert hass.config_entries.async_entries(DOMAIN) == [entry]
    assert entry.state is ConfigEntryState.NOT_LOADED


# --- How the device is received ------------------------------------------------


async def test_steps_name_scanner_that_hears_device(
    hass: HomeAssistant, add_scanner: AddScanner
) -> None:
    kitchen = add_scanner(KITCHEN_PROXY, "Kitchen proxy")
    assert kitchen.name == f"Kitchen proxy ({KITCHEN_PROXY})"

    kitchen.hear(STRAP.raw, STRAP_ADDRESS, -72)
    kitchen.hear(POWERPACK.raw, POWERPACK_ADDRESS, -81)
    await _async_settle_discovery(hass)

    flows = {flow["step_id"]: flow["flow_id"] for flow in _flows(hass)}
    assert set(flows) == {"strap", "powerpack"}
    result = await _async_show(hass, flows["powerpack"])
    _assert_form(
        result,
        "powerpack",
        _placeholders(
            POWERPACK_TITLE, POWERPACK_ADDRESS, rssi=-81, scanner=kitchen.name
        ),
    )
    result = await _async_show(hass, flows["strap"])
    _assert_form(
        result,
        "strap",
        _placeholders(STRAP_TITLE, STRAP_ADDRESS, rssi=-72, scanner=kitchen.name),
    )
    result = await _async_submit(hass, flows["strap"], {CONF_MODE: "standalone"})
    _assert_form(
        result,
        "standalone",
        _placeholders(STRAP_TITLE, STRAP_ADDRESS, rssi=-72, scanner=kitchen.name),
    )


@pytest.mark.parametrize(
    ("kitchen_rssi", "garage_rssi", "strongest", "rssi"),
    [
        pytest.param(-80, -50, "Garage proxy", -50, id="heard_weaker_first"),
        pytest.param(-50, -80, "Kitchen proxy", -50, id="heard_stronger_first"),
    ],
)
async def test_steps_show_scanner_home_assistant_uses(
    hass: HomeAssistant,
    add_scanner: AddScanner,
    kitchen_rssi: int,
    garage_rssi: int,
    strongest: str,
    rssi: int,
) -> None:
    kitchen = add_scanner(KITCHEN_PROXY, "Kitchen proxy")
    garage = add_scanner(GARAGE_PROXY, "Garage proxy")

    kitchen.hear(STRAP.raw, STRAP_ADDRESS, kitchen_rssi)
    garage.hear(STRAP.raw, STRAP_ADDRESS, garage_rssi)
    await _async_settle_discovery(hass)

    (flow,) = _flows(hass)
    result = await _async_show(hass, flow["flow_id"])
    scanner = {scanner.adapter: scanner for scanner in (kitchen, garage)}[strongest]
    _assert_form(
        result,
        "strap",
        _placeholders(STRAP_TITLE, STRAP_ADDRESS, rssi=rssi, scanner=scanner.name),
    )


@pytest.mark.parametrize("source", [SOURCE_LOCAL, UNKNOWN_PROXY])
async def test_steps_fall_back_to_source_of_advertisement(
    hass: HomeAssistant, add_scanner: AddScanner, source: str
) -> None:
    # A scanner that only hears something else does not count.
    kitchen = add_scanner(KITCHEN_PROXY, "Kitchen proxy")
    kitchen.hear(POWERPACK.raw, POWERPACK_ADDRESS, -40)

    await _async_hear(hass, make_service_info(rssi=-71, source=source))

    flows = {flow["step_id"]: flow["flow_id"] for flow in _flows(hass)}
    result = await _async_show(hass, flows["strap"])
    _assert_form(
        result,
        "strap",
        _placeholders(STRAP_TITLE, STRAP_ADDRESS, rssi=-71, scanner=source),
    )


async def test_reception_is_unknown_for_device_home_assistant_never_heard(
    hass: HomeAssistant,
) -> None:
    # Another device is heard, the one of the flow is not.
    await _async_hear(hass, POWERPACK.service_info())

    result = await _async_discover(hass, STRAP.service_info())

    _assert_form(result, "strap", _placeholders(STRAP_TITLE, STRAP_ADDRESS))
    assert result["description_placeholders"] == {
        "name": "WHOOP (0001)",
        "address": "AA:BB:CC:50:00:01",
        "rssi": "?",
        "scanner": "?",
    }

    result = await _async_submit(hass, result["flow_id"], {CONF_MODE: "standalone"})

    _assert_form(result, "standalone", _placeholders(STRAP_TITLE, STRAP_ADDRESS))


async def test_reception_is_read_again_for_every_step(hass: HomeAssistant) -> None:
    await _async_hear(hass, make_service_info(rssi=-66))
    (flow,) = _flows(hass)
    flow_id = flow["flow_id"]
    result = await _async_show(hass, flow_id)
    _assert_form(
        result,
        "strap",
        _placeholders(STRAP_TITLE, STRAP_ADDRESS, rssi=-66, scanner=SOURCE_LOCAL),
    )

    await _async_hear(hass, make_service_info(rssi=-51))

    result = await _async_show(hass, flow_id)
    _assert_form(
        result,
        "strap",
        _placeholders(STRAP_TITLE, STRAP_ADDRESS, rssi=-51, scanner=SOURCE_LOCAL),
    )

    await _async_hear(hass, make_service_info(rssi=-88))

    result = await _async_submit(hass, flow_id, {CONF_MODE: "standalone"})
    _assert_form(
        result,
        "standalone",
        _placeholders(STRAP_TITLE, STRAP_ADDRESS, rssi=-88, scanner=SOURCE_LOCAL),
    )


@pytest.mark.parametrize(
    ("flow", "step", "provided"),
    [
        pytest.param("config", "user", set(), id="user"),
        pytest.param("config", "strap", RECEPTION, id="strap"),
        pytest.param("config", "standalone", RECEPTION, id="standalone"),
        pytest.param("config", "powerpack", RECEPTION, id="powerpack"),
        pytest.param("options", "init", set(), id="options_init"),
        pytest.param("options", "standalone", set(), id="options_standalone"),
    ],
)
def test_step_text_only_refers_to_what_its_step_provides(
    flow: str, step: str, provided: set[str]
) -> None:
    text = json.dumps(STRINGS[flow]["step"][step])

    assert set(re.findall(r"{(\w+)}", text)) <= provided
    # What tells a neighbor's device from one's own is shown where a device
    # is added.
    if step in ("strap", "powerpack"):
        assert set(re.findall(r"{(\w+)}", text)) == RECEPTION


def test_texts_say_what_standalone_mode_means() -> None:
    translations = json.loads((INTEGRATION / "translations" / "en.json").read_text())

    assert STRINGS["selector"]["mode"]["options"] == {
        "broadcast": "Next to the WHOOP app (heart rate broadcast)",
        "standalone": "In place of the WHOOP app (standalone)",
    }
    # The mode is described where it is chosen: when a strap is added and
    # in its options.
    described = STRINGS["config"]["step"]["strap"]["data_description"][CONF_MODE]
    assert (
        STRINGS["options"]["step"]["init"]["data_description"][CONF_MODE] == described
    )
    assert described.startswith(
        "Next to the WHOOP app: Home Assistant reads heart rate and battery over "
        "a second connection and sends no commands to the strap."
    )
    assert "Turn on Heart Rate Broadcast in the WHOOP app first." in described
    assert "In place of the WHOOP app: Home Assistant talks to the strap directly." in (
        described
    )
    assert "keeps one pairing at a time" in described
    assert described.endswith(
        "Do not use the WHOOP app with the same strap at the same time."
    )

    # Reading the stored records is the one choice that takes something
    # from the strap for good, and says so.
    for flow in ("config", "options"):
        stored = STRINGS[flow]["step"]["standalone"]["data_description"]
        assert stored[CONF_STORED_RECORDS] == (
            "The strap stores a record every second. Reading them here provides "
            "skin temperature, steps, activity, the strap's sleep state, blood "
            "oxygen and an estimate of sleep, and fills in the history of the "
            "time the strap was away. The strap discards what has been read, so "
            "those records never reach the WHOOP app. This cannot be undone."
        )
    assert STRINGS["selector"]["stored_records"]["options"] == {
        "keep": "Leave them on the strap",
        "read_and_clear": "Read them here and clear them from the strap",
    }

    for part in ("config", "options", "selector"):
        assert translations[part] == STRINGS[part]


# --- The options flow -----------------------------------------------------------


@pytest.mark.parametrize(
    ("make_entry", "supported"),
    [
        pytest.param(strap_entry, True, id="broadcast_strap"),
        pytest.param(
            partial(strap_entry, mode=Mode.STANDALONE), True, id="standalone_strap"
        ),
        pytest.param(
            partial(strap_entry, generation=None), True, id="strap_unknown_generation"
        ),
        pytest.param(partial(strap_entry, generation=4), True, id="generation_4_strap"),
        pytest.param(powerpack_entry, False, id="powerpack"),
    ],
)
async def test_only_strap_has_options(
    hass: HomeAssistant, make_entry: Callable[[], MockConfigEntry], supported: bool
) -> None:
    entry = make_entry()
    entry.add_to_hass(hass)

    assert WhoopBleConfigFlow.async_supports_options_flow(entry) is supported
    assert entry.supports_options is supported


@pytest.mark.parametrize(
    ("options", "mode", "stored_records", "live_heart_rate"),
    [
        pytest.param({}, "broadcast", "keep", True, id="nothing_stored"),
        pytest.param(BROADCAST, "broadcast", "keep", True, id="broadcast"),
        pytest.param(
            {CONF_MODE: "standalone", CONF_LIVE_HEART_RATE: True},
            "standalone",
            "keep",
            True,
            id="standalone_never_asked",
        ),
        pytest.param(
            {
                CONF_MODE: "standalone",
                CONF_STORED_RECORDS: "keep",
                CONF_LIVE_HEART_RATE: False,
            },
            "standalone",
            "keep",
            False,
            id="standalone_keep",
        ),
        pytest.param(
            {
                CONF_MODE: "standalone",
                CONF_STORED_RECORDS: "read_and_clear",
                CONF_LIVE_HEART_RATE: True,
            },
            "standalone",
            "read_and_clear",
            True,
            id="standalone_read_and_clear",
        ),
        pytest.param(
            {
                CONF_MODE: "broadcast",
                CONF_STORED_RECORDS: "read_and_clear",
                CONF_LIVE_HEART_RATE: False,
            },
            "broadcast",
            "read_and_clear",
            False,
            id="broadcast_with_earlier_choice",
        ),
    ],
)
@pytest.mark.parametrize("generation", [5, None])
async def test_options_show_what_is_stored(
    hass: HomeAssistant,
    generation: int | None,
    options: dict[str, Any],
    mode: str,
    stored_records: str,
    live_heart_rate: bool,
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=STRAP_TITLE,
        unique_id=STRAP_ADDRESS,
        data=_data("strap", generation),
        options=options,
    )
    entry.add_to_hass(hass)

    result = await _async_options(hass, entry)

    _assert_form(result, "init")
    assert _defaults(result) == {CONF_MODE: mode}
    assert _options_of(result, CONF_MODE) == ["broadcast", "standalone"]

    result = await _async_submit_options(
        hass, result["flow_id"], {CONF_MODE: "standalone"}
    )

    _assert_form(result, "standalone")
    assert _defaults(result) == {
        CONF_STORED_RECORDS: stored_records,
        CONF_LIVE_HEART_RATE: live_heart_rate,
    }
    assert _options_of(result, CONF_STORED_RECORDS) == ["keep", "read_and_clear"]
    assert dict(entry.options) == options


@pytest.mark.parametrize(
    "options",
    [
        pytest.param(BROADCAST, id="broadcast"),
        pytest.param(
            {CONF_MODE: "standalone", CONF_LIVE_HEART_RATE: False}, id="standalone"
        ),
        pytest.param(
            {
                CONF_MODE: "standalone",
                CONF_STORED_RECORDS: "read_and_clear",
                CONF_LIVE_HEART_RATE: True,
            },
            id="read_and_clear",
        ),
    ],
)
async def test_options_of_generation_4_strap_only_have_broadcast_mode(
    hass: HomeAssistant, options: dict[str, Any]
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=STRAP_TITLE,
        unique_id=GEN4_ADDRESS,
        data=_data("strap", 4),
        options=options,
    )
    entry.add_to_hass(hass)

    result = await _async_options(hass, entry)
    _assert_form(result, "broadcast_only")
    assert result["data_schema"] is None
    assert dict(entry.options) == options

    result = await _async_submit_options(hass, result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert dict(entry.options) == BROADCAST


@pytest.mark.parametrize("step", ["init", "standalone"])
async def test_options_of_strap_that_turned_out_to_be_generation_4(
    hass: HomeAssistant, step: str
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=STRAP_TITLE,
        unique_id=GEN4_ADDRESS,
        data=_data("strap", None),
        options=BROADCAST,
    )
    entry.add_to_hass(hass)
    result = await _async_options(hass, entry)
    if step == "standalone":
        result = await _async_submit_options(
            hass, result["flow_id"], {CONF_MODE: "standalone"}
        )
    assert result["step_id"] == step

    # A session learns the generation while the form is open.
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_GENERATION: 4}
    )
    chosen = (
        {CONF_MODE: "standalone"}
        if step == "init"
        else {CONF_STORED_RECORDS: "read_and_clear"}
    )
    result = await _async_submit_options(hass, result["flow_id"], chosen)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "broadcast_only"
    assert dict(entry.options) == BROADCAST

    result = await _async_submit_options(hass, result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert dict(entry.options) == BROADCAST


async def test_options_broadcast_to_standalone(
    hass: HomeAssistant, network: SimNetwork
) -> None:
    entry = strap_entry()
    strap = await _async_setup_strap(hass, network, entry)
    broadcast = entry.runtime_data
    assert not broadcast.standalone
    assert not _entity_keys(hass, entry) & STANDALONE_ENTITIES
    assert strap.commands == []

    result = await _async_options(hass, entry)
    assert _defaults(result) == BROADCAST
    result = await _async_submit_options(
        hass, result["flow_id"], {CONF_MODE: "standalone"}
    )
    assert _defaults(result) == {
        CONF_STORED_RECORDS: "keep",
        CONF_LIVE_HEART_RATE: True,
    }
    # Nothing is saved before the last step is submitted.
    assert dict(entry.options) == BROADCAST
    assert entry.runtime_data is broadcast

    result = await _async_submit_options(hass, result["flow_id"], {})

    options = {
        CONF_MODE: "standalone",
        CONF_STORED_RECORDS: "keep",
        CONF_LIVE_HEART_RATE: True,
    }
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == options
    assert dict(entry.options) == options
    # The entry was reloaded: another session talks to the strap now.
    assert entry.state is ConfigEntryState.LOADED
    standalone = entry.runtime_data
    assert standalone is not broadcast
    assert standalone.standalone
    assert not standalone.reads_stored_records
    await wait_for(lambda: standalone.state.connected)
    assert strap.commands[0][0] == Command.GET_HELLO
    assert Command.SEND_HISTORY not in [command for command, _ in strap.commands]
    assert _entity_keys(hass, entry) >= STANDALONE_ENTITIES


async def test_options_read_and_clear_takes_choosing_it(
    hass: HomeAssistant, network: SimNetwork
) -> None:
    entry = strap_entry()
    strap = await _async_setup_strap(hass, network, entry)
    broadcast = entry.runtime_data

    result = await _async_options(hass, entry)
    result = await _async_submit_options(
        hass, result["flow_id"], {CONF_MODE: "standalone"}
    )
    result = await _async_submit_options(
        hass,
        result["flow_id"],
        {CONF_STORED_RECORDS: "read_and_clear", CONF_LIVE_HEART_RATE: False},
    )

    options = {
        CONF_MODE: "standalone",
        CONF_STORED_RECORDS: "read_and_clear",
        CONF_LIVE_HEART_RATE: False,
    }
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == options
    assert dict(entry.options) == options
    standalone = entry.runtime_data
    assert standalone is not broadcast
    assert standalone.reads_stored_records
    assert not standalone.live_heart_rate
    await wait_for(lambda: standalone.state.last_sync is not None)
    commands = [command for command, _ in strap.commands]
    assert Command.SEND_HISTORY in commands
    assert Command.TOGGLE_REALTIME_HR not in commands
    assert _entity_keys(hass, entry) >= STANDALONE_ENTITIES | {
        "skin_temperature",
        "steps",
    }


async def test_options_standalone_to_broadcast(
    hass: HomeAssistant, network: SimNetwork
) -> None:
    entry = strap_entry(
        mode=Mode.STANDALONE,
        stored_records=StoredRecords.READ_AND_CLEAR,
        live_heart_rate=False,
    )
    strap = await _async_setup_strap(hass, network, entry)
    standalone = entry.runtime_data
    assert standalone.standalone

    result = await _async_options(hass, entry)
    assert _defaults(result) == {CONF_MODE: "standalone"}
    result = await _async_submit_options(hass, result["flow_id"], BROADCAST)

    # What only standalone mode has is not kept.
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == BROADCAST
    assert dict(entry.options) == BROADCAST
    assert entry.state is ConfigEntryState.LOADED
    broadcast = entry.runtime_data
    assert broadcast is not standalone
    assert not broadcast.standalone
    assert not broadcast.reads_stored_records

    # Nothing is written to the strap from here on.
    await wait_for(lambda: broadcast.state.connected)
    written = list(strap.commands)
    strap.send_heart_rate_measurement(64)
    await settle(hass)
    assert broadcast.state.heart_rate == 64
    assert strap.commands == written

    # Asked again, the choice of before is not what the form shows.
    result = await _async_options(hass, entry)
    assert _defaults(result) == BROADCAST
    result = await _async_submit_options(
        hass, result["flow_id"], {CONF_MODE: "standalone"}
    )
    assert _defaults(result) == {
        CONF_STORED_RECORDS: "keep",
        CONF_LIVE_HEART_RATE: True,
    }


async def test_options_standalone_to_broadcast_removes_standalone_entities(
    hass: HomeAssistant, network: SimNetwork
) -> None:
    entry = strap_entry(mode=Mode.STANDALONE, stored_records=StoredRecords.KEEP)
    await _async_setup_strap(hass, network, entry)
    assert _entity_keys(hass, entry) == BROADCAST_ENTITIES | STANDALONE_ENTITIES

    result = await _async_options(hass, entry)
    result = await _async_submit_options(hass, result["flow_id"], BROADCAST)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert not entry.runtime_data.standalone
    assert _entity_keys(hass, entry) == BROADCAST_ENTITIES


async def test_options_no_longer_reading_records_removes_their_entities(
    hass: HomeAssistant, network: SimNetwork
) -> None:
    entry = strap_entry(
        mode=Mode.STANDALONE, stored_records=StoredRecords.READ_AND_CLEAR
    )
    await _async_setup_strap(hass, network, entry)
    assert _entity_keys(hass, entry) == (
        BROADCAST_ENTITIES | STANDALONE_ENTITIES | STORED_RECORD_ENTITIES
    )

    result = await _async_options(hass, entry)
    result = await _async_submit_options(
        hass, result["flow_id"], {CONF_MODE: "standalone"}
    )
    result = await _async_submit_options(
        hass, result["flow_id"], {CONF_STORED_RECORDS: "keep"}
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.runtime_data.standalone
    assert not entry.runtime_data.reads_stored_records
    assert _entity_keys(hass, entry) == BROADCAST_ENTITIES | STANDALONE_ENTITIES


async def test_powerpack_has_no_options(hass: HomeAssistant) -> None:
    entry = powerpack_entry()
    entry.add_to_hass(hass)

    # Home Assistant offers no options for a PowerPack. Asked for them all
    # the same, the flow ends at once.
    result = await _async_options(hass, entry)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_options"
    assert STRINGS["options"]["abort"] == {"no_options": "A PowerPack has no options"}
    assert hass.config_entries.options.async_progress() == []
    assert dict(entry.options) == {}


async def test_options_submitted_untouched_change_nothing(
    hass: HomeAssistant, network: SimNetwork
) -> None:
    options = {
        CONF_MODE: "standalone",
        CONF_STORED_RECORDS: "read_and_clear",
        CONF_LIVE_HEART_RATE: False,
    }
    entry = strap_entry(
        mode=Mode.STANDALONE,
        stored_records=StoredRecords.READ_AND_CLEAR,
        live_heart_rate=False,
    )
    await _async_setup_strap(hass, network, entry)
    session = entry.runtime_data

    result = await _async_options(hass, entry)
    result = await _async_submit_options(hass, result["flow_id"], {})
    _assert_form(result, "standalone")
    result = await _async_submit_options(hass, result["flow_id"], {})

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == options
    assert dict(entry.options) == options
    # Nothing changed, so the session with the strap goes on.
    assert entry.runtime_data is session
    assert session.state.connected


async def test_options_only_take_their_choices(hass: HomeAssistant) -> None:
    entry = strap_entry()
    entry.add_to_hass(hass)

    result = await _async_options(hass, entry)
    with pytest.raises(InvalidData) as invalid:
        await _async_submit_options(hass, result["flow_id"], {CONF_MODE: "listen"})
    assert set(invalid.value.schema_errors) == {CONF_MODE}

    result = await _async_submit_options(
        hass, result["flow_id"], {CONF_MODE: "standalone"}
    )
    with pytest.raises(InvalidData) as invalid:
        await _async_submit_options(
            hass, result["flow_id"], {CONF_STORED_RECORDS: "erase"}
        )
    assert set(invalid.value.schema_errors) == {CONF_STORED_RECORDS}
    assert dict(entry.options) == BROADCAST
    assert entry.state is ConfigEntryState.NOT_LOADED
