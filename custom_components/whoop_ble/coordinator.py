"""Bluetooth sessions with one WHOOP strap or Wireless PowerPack."""

import asyncio
from collections import deque
from collections.abc import Callable, Iterable
from contextlib import suppress
from dataclasses import asdict, dataclass, field, replace
import datetime as dt
import logging
import time
from typing import Any

from bleak import BleakClient
from bleak.exc import BleakError
from bleak_retry_connector import BleakClientWithServiceCache, establish_connection

from homeassistant.components import bluetooth
from homeassistant.components.bluetooth import (
    BluetoothCallbackMatcher,
    BluetoothChange,
    BluetoothScanningMode,
    BluetoothServiceInfoBleak,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, issue_registry as ir
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util
from homeassistant.util.file import WriteError

from .backfill import Backfill
from .const import (
    BLOOD_OXYGEN_MAX_AGE,
    CONF_GENERATION,
    CONF_KIND,
    CONF_LIVE_HEART_RATE,
    CONF_MODE,
    CONF_SERIAL_TAIL,
    CONF_STORED_RECORDS,
    DEFAULT_LIVE_HEART_RATE,
    DEFAULT_MODE,
    DEFAULT_STORED_RECORDS,
    DOMAIN,
    DOUBLE_TAP_MAX_AGE,
    HEART_RATE_MAX_AGE,
    HISTORY_IDLE_TIMEOUT,
    HISTORY_INTERVAL,
    HISTORY_MAX_DURATION,
    HRV_MAX_AGE,
    POWERPACK_POLL_INTERVAL,
    RECONNECT_MAX,
    RECONNECT_MIN,
    RECORD_MAX_AGE,
    STABLE_SESSION,
    STORED_EVENT_MAX_AGE,
    Mode,
    StoredRecords,
)
from .link import CommandError, CommandTimeoutError, PairingRefusedError, StrapLink
from .models import PacketLog, WhoopState
from .protocol import (
    HELLO_REVISIONS,
    Channel,
    Command,
    CommandNotAllowedError,
    CommandReply,
    DataRange,
    DeviceKind,
    EventId,
    Generation,
    HistoryMarker,
    HistoryRecord,
    MetadataKind,
    Packet,
    PacketType,
    PowerPackInfo,
    RollingRmssd,
    StrapEvent,
    address_forms,
    buzz_payload,
    hello_payload,
    history_acknowledge_payload,
    is_known_history_record,
    parse_battery_level,
    parse_body_status,
    parse_data_range,
    parse_event,
    parse_heart_rate_measurement,
    parse_hello,
    parse_history_marker,
    parse_history_record,
    parse_live_heart_rate,
    parse_powerpack_info,
    realtime_heart_rate_payload,
    set_clock_payload,
)
from .protocol.const import (
    RR_MAX_MS,
    RR_MIN_MS,
    UUID_BATTERY_LEVEL,
    UUID_FIRMWARE_REVISION,
    UUID_GEN4_SERVICE,
    UUID_GEN5_SERVICE,
    UUID_HARDWARE_REVISION,
    UUID_HEART_RATE_MEASUREMENT,
    UUID_MODEL_NUMBER,
    UUID_SERIAL_NUMBER,
)
from .sleep import SleepSummary, SleepTracker

_LOGGER = logging.getLogger(__name__)

type WhoopConfigEntry = ConfigEntry[WhoopCoordinator]

# Seconds between two battery reads of a standalone strap.
BATTERY_REFRESH_INTERVAL = 600.0
# Seconds between two looks at the signal strength. Home Assistant does not
# tell an integration about an advertisement that only differs in strength.
RSSI_REPORT_INTERVAL = 30.0
# Seconds between two checks that the heart rate is still current.
HEART_RATE_CHECK_INTERVAL = 5.0
# A session in which this many commands in a row went unanswered is closed
# and opened again.
MAX_UNANSWERED_COMMANDS = 3
# A stored event stamped further ahead of the clock than this many seconds
# was stored while the strap's clock was wrong.
MAX_CLOCK_AHEAD = 120
# A machine without a battery clock starts with an old time and gets the right
# one from the network a little later. For this many seconds after a start,
# what seems to be ahead of the clock stays on the strap: told that it has
# arrived, the strap would not send it again.
CLOCK_SETTLING_TIME = 900.0
# Half minutes of sleep further ahead of the clock than this many seconds came
# in while it was wrong. They would keep out what the strap records now.
SLEEP_MAX_AHEAD = 6 * 3600
# Where the last sleep that ended is kept, per strap.
SLEEP_STORE_VERSION = 1
# Where the half minutes of a sleep that is going on are kept, and the seconds
# after which what came in is written. It is also written when Home Assistant
# stops, so only a power cut loses some. After time away hours of records come
# in at once, and the strap does not send them again: they are written each
# time this many are there, one a second, while the rest still comes in.
NIGHT_STORE_VERSION = 1
NIGHT_SAVE_INTERVAL = 600.0
NIGHT_SAVE_RECORDS = 1200
SOON = 1.0


def sleep_store_key(entry_id: str) -> str:
    """Return the name of the file that keeps a strap's last sleep."""
    return f"{DOMAIN}.sleep.{entry_id}"


def night_store_key(entry_id: str) -> str:
    """Return the name of the file that keeps a sleep that is going on."""
    return f"{DOMAIN}.night.{entry_id}"


# Events kept from one batch. The strap stores far fewer in the time between
# two transfers; a first transfer after months can hold thousands, all old.
MAX_BATCH_EVENTS = 2000
# A Bluetooth proxy passes on fewer frames a second than a strap sends, and
# drops the rest: of a batch of sixty, a third can be missing. The link is
# slowed down, to this connection interval in units of 1.25 ms with this
# supervision timeout in units of 10 ms, so that the strap sends less at a
# time. A batch that still comes up short is asked for again at once, this
# many times, and pieced together from what each sending brought.
HISTORY_CONNECTION_INTERVAL = 320
HISTORY_CONNECTION_TIMEOUT = 600
HISTORY_BATCH_ATTEMPTS = 8
# A strap that is not acknowledged for a batch repeats the end marker of it
# every two and a half seconds, two to four times, and takes no request for
# the batch until it has stopped. After this many seconds without a marker
# the batch is asked for again.
HISTORY_REPEAT_QUIET = 4.0
# Seconds to wait for the next marker of a transfer before looking at how
# long the strap has been quiet.
HISTORY_MARKER_WAIT = 1.0
# Pushed events remembered per kind, to tell the stored copy of one from news.
MAX_EVENTS_KEPT = 64
# The kinds of event that set a state which is unknown again once a session
# has ended.
_STATE_EVENT_KINDS = ("charging", "powerpack", "worn")
# What an event says about one of the binary sensors, by the sensor's key.
_EVENT_STATES: dict[int, tuple[str, bool]] = {
    EventId.WRIST_ON: ("worn", True),
    EventId.WRIST_OFF: ("worn", False),
    EventId.CHARGING_ON: ("charging", True),
    EventId.CHARGING_OFF: ("charging", False),
    EventId.POWERPACK_CONNECTED: ("powerpack_attached", True),
    EventId.POWERPACK_REMOVED: ("powerpack_attached", False),
}
# A strap that refuses to pair is asked again soon at first, so that the
# moment its wearer puts it in pairing mode is not missed, and seldom later.
PAIRING_RETRY_SOON = 10.0
PAIRING_RETRY_LATER = 300.0
PAIRING_SOON_ATTEMPTS = 60
# Seconds before a strap without the heart rate service is tried again.
BROADCAST_OFF_RETRY = 300.0
# Seconds before a PowerPack that could not be read is tried again, at first.
POWERPACK_RETRY_MIN = 60.0

_SESSION_ERRORS = (BleakError, TimeoutError, OSError, CommandError, EOFError)


def _service_table(client: BleakClient) -> list[dict[str, Any]]:
    """Return the services a connected device offers, for diagnostics.

    The identifiers name kinds of service, the same on every device of a
    model: nothing in the table tells one device from another.
    """
    return [
        {
            "uuid": str(service.uuid),
            "characteristics": [
                {
                    "uuid": str(characteristic.uuid),
                    "properties": sorted(characteristic.properties),
                }
                for characteristic in service.characteristics
            ],
        }
        for service in client.services
    ]


@dataclass
class _Batch:
    """The frames of one batch of a history transfer, until it is committed."""

    # The frames received between the markers, by their content. Live heart
    # rate samples arrive among them on the same characteristic and are not
    # frames of the batch.
    packets: dict[bytes, Packet] = field(default_factory=dict)
    # How many frames this sending of the batch brought.
    received: int = 0
    live_samples: int = 0

    @property
    def frames(self) -> int:
        """Return how many different frames of the batch are here."""
        return len(self.packets)

    def add(self, packet: Packet) -> None:
        """Take a frame that arrived between the markers."""
        self.received += 1
        self.packets.setdefault(packet.content, packet)

    def holds(self, announced: int) -> bool:
        """Return whether every frame the strap says it sent is here.

        The strap does not count a live sample that falls into a batch: in a
        recording, every batch with one inside announced its other frames.
        """
        return announced in (self.received, len(self.packets))


class WhoopCoordinator(DataUpdateCoordinator[WhoopState]):
    """Keeps the state of one WHOOP device current.

    Nothing is polled on a schedule Home Assistant runs: a background task
    holds the session with the device and updates the state as data arrives.
    """

    config_entry: WhoopConfigEntry

    def __init__(self, hass: HomeAssistant, entry: WhoopConfigEntry) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass, _LOGGER, config_entry=entry, name=f"{DOMAIN} {entry.title}"
        )
        assert entry.unique_id is not None
        self.address: str = entry.unique_id
        self.kind = DeviceKind(entry.data[CONF_KIND])
        generation = entry.data.get(CONF_GENERATION)
        self._chosen_mode = Mode(entry.options.get(CONF_MODE, DEFAULT_MODE))
        self.stored_records = StoredRecords(
            entry.options.get(CONF_STORED_RECORDS, DEFAULT_STORED_RECORDS)
        )
        self.live_heart_rate: bool = entry.options.get(
            CONF_LIVE_HEART_RATE, DEFAULT_LIVE_HEART_RATE
        )
        self.state = WhoopState(
            address=self.address,
            kind=self.kind,
            name=entry.title,
            generation=Generation(generation) if generation else None,
        )
        self.data = self.state
        self.powerpack_info: PowerPackInfo | None = None
        self.data_range: DataRange | None = None
        # For the diagnostics download: the services the device offers and
        # the last packet of each kind it sent.
        self.packets = PacketLog()
        self.services: list[dict[str, Any]] | None = None

        # An estimate of sleep, made from the stored records where they are
        # read. The last sleep that ended is kept across restarts.
        self.sleep: SleepTracker | None = (
            SleepTracker() if self.reads_stored_records else None
        )
        self._sleep_store: Store[dict[str, Any]] = Store(
            hass, SLEEP_STORE_VERSION, sleep_store_key(entry.entry_id)
        )
        # And what a sleep that is going on is made of, now and then.
        self._night_store: Store[dict[str, Any]] = Store(
            hass, NIGHT_STORE_VERSION, night_store_key(entry.entry_id)
        )
        # When that will be written, if it is waiting to be, and the records
        # taken in since it last was.
        self._night_save_at: float | None = None
        self._night_unsaved = 0
        # What the strap recorded while Home Assistant could not hear it is
        # written into the history of the entities: see backfill.py.
        self.backfill: Backfill | None = (
            Backfill(
                hass,
                entry,
                self.state.count,
                live_heart_rate=self.live_heart_rate,
            )
            if self.reads_stored_records
            else None
        )

        self._hrv = RollingRmssd()
        self._made_at = time.monotonic()
        # How far the clock the strap was given is from one that never jumps.
        self._clock_given: float | None = None
        self._task: asyncio.Task[None] | None = None
        self._stopping = False
        self._seen = asyncio.Event()
        self._wake = asyncio.Event()
        self._link: StrapLink | None = None
        self._unsubscribe: list[CALLBACK_TYPE] = []
        self._double_tap_listeners: list[Callable[[dt.datetime], None]] = []

        # The markers of a running history transfer, each end marker with the
        # batch it closes.
        self._history_markers: (
            asyncio.Queue[tuple[HistoryMarker, _Batch | None]] | None
        ) = None
        self._history_rx = 0.0
        self._heart_rate_at = 0.0
        self._heart_rate_max_age = HEART_RATE_MAX_AGE
        self._hrv_at = 0.0
        self._session_opened_at: float | None = None
        # The newest record of a running transfer, shown once it has ended.
        self._newest_record: HistoryRecord | None = None
        self._newest_oxygen: HistoryRecord | None = None
        # What the newest record said when the last session ended: shown
        # again once the strap has caught up, where it brought nothing newer.
        self._held: dict[str, Any] = {}
        self._batch: _Batch | None = None
        # The frames of a batch that came up short, with the token of its end
        # marker: the strap sends the batch again until it is acknowledged.
        self._pieces: tuple[bytes, dict[bytes, Packet]] | None = None
        # Strap time of the newest event applied, per kind of event. A stored
        # event that is older than what is already known changes nothing.
        self._event_times: dict[str, tuple[int, int]] = {}
        # The events the strap pushed of late, per kind. Each comes back as a
        # stored copy, which changes nothing, whatever was pushed after it.
        self._events_pushed: dict[str, deque[tuple[int, int]]] = {}
        # Whether the log says that the strap's records are of a kind that is
        # not known.
        self._unknown_records_logged = False
        # How often in a row the strap has refused to pair.
        self._pairing_refusals = 0

    async def _async_update_data(self) -> WhoopState:
        """Return the state as it is: nothing is fetched on request."""
        return self.state

    # --- What the entities ask ------------------------------------------

    @property
    def standalone_withheld(self) -> bool:
        """Return whether standalone mode is chosen for a strap that has none.

        Its commands have not been tested on a generation 4 strap, so none is
        sent to one. An entry can still ask for it: one made before that was so, or
        one made while the generation was not known.
        """
        return (
            self._chosen_mode is Mode.STANDALONE
            and self.state.generation is Generation.GEN4
        )

    @property
    def mode(self) -> Mode:
        """Return the mode the strap is used in."""
        return Mode.BROADCAST if self.standalone_withheld else self._chosen_mode

    @property
    def standalone(self) -> bool:
        """Return whether Home Assistant talks to the strap directly."""
        return self.kind is DeviceKind.STRAP and self.mode is Mode.STANDALONE

    @property
    def reads_stored_records(self) -> bool:
        """Return whether the strap's stored records are read and cleared."""
        return self.standalone and self.stored_records is StoredRecords.READ_AND_CLEAR

    @property
    def in_session(self) -> bool:
        """Return whether a session with a strap is open."""
        return self.state.connected and self.kind is DeviceKind.STRAP

    @property
    def in_range(self) -> bool:
        """Return whether the device is connected or heard by a scanner."""
        return self.state.connected or self.state.in_range

    @callback
    def async_add_double_tap_listener(
        self, listener: Callable[[dt.datetime], None]
    ) -> CALLBACK_TYPE:
        """Call ``listener`` with the time of each double tap."""
        self._double_tap_listeners.append(listener)

        @callback
        def _remove() -> None:
            self._double_tap_listeners.remove(listener)

        return _remove

    async def async_buzz(self, pulses: int) -> None:
        """Buzz the strap on the wrist."""
        link = self._link
        if not self.standalone:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="buzz_needs_standalone"
            )
        if link is None or not self.state.connected:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="not_connected"
            )
        try:
            await link.request(Command.RUN_HAPTICS_GEN5, buzz_payload(pulses))
        except (*_SESSION_ERRORS, CommandNotAllowedError) as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="buzz_failed",
                translation_placeholders={"error": str(err)},
            ) from err

    @property
    def secrets(self) -> list[bytes]:
        """Return what identifies this device, in every form a packet may hold."""
        state = self.state
        found = list(address_forms(self.address))
        texts = [state.serial, state.name, self.config_entry.data.get(CONF_SERIAL_TAIL)]
        if pack := self.powerpack_info:
            found.extend(address_forms(pack.address))
            texts.append(pack.serial)
        found.extend(text.encode() for text in texts if text)
        return found

    def diagnostics(self, secrets: Iterable[bytes] = ()) -> dict[str, Any]:
        """Return the state of the device and its session.

        ``secrets`` are values to hide in raw packets on top of this device's
        own: a strap names the PowerPack it is attached to.
        """
        state = asdict(self.state)
        # A night's figures say more about the wearer than a report of a
        # problem needs: only whether there are any.
        state["last_sleep"] = self.state.last_sleep is not None
        return {
            "state": state,
            "mode": self.mode,
            "stored_records": self.stored_records,
            "live_heart_rate": self.live_heart_rate,
            "link": self._link.statistics if self._link is not None else None,
            "data_range": asdict(self.data_range) if self.data_range else None,
            "powerpack": asdict(self.powerpack_info) if self.powerpack_info else None,
            "services": self.services,
            "packets": self.packets.as_dict([*self.secrets, *secrets]),
        }

    # --- Life cycle ------------------------------------------------------

    async def async_load(self) -> None:
        """Bring back the last sleep that was kept, and the one going on."""
        if self.sleep is not None:
            self.state.last_sleep = SleepSummary.from_dict(
                await self._sleep_store.async_load()
            )
            self.sleep = SleepTracker.from_dict(await self._night_store.async_load())

    @callback
    def async_start(self) -> None:
        """Start listening for the device and open its session."""
        self._stopping = False
        self._async_report_standalone_withheld()
        self._unsubscribe.append(
            bluetooth.async_register_callback(
                self.hass,
                self._async_advertisement,
                BluetoothCallbackMatcher(address=self.address, connectable=True),
                BluetoothScanningMode.ACTIVE,
            )
        )
        self._unsubscribe.append(
            bluetooth.async_track_unavailable(
                self.hass, self._async_unavailable, self.address, connectable=True
            )
        )
        self._unsubscribe.append(
            async_track_time_interval(
                self.hass,
                self._async_refresh_signal,
                dt.timedelta(seconds=RSSI_REPORT_INTERVAL),
            )
        )
        runner = (
            self._run_powerpack
            if self.kind is DeviceKind.POWERPACK
            else self._run_strap
        )
        self._task = self.config_entry.async_create_background_task(
            self.hass, runner(), name=f"{DOMAIN} session {self.address}"
        )

    async def async_stop(self) -> None:
        """Close the session and stop listening."""
        self._stopping = True
        self._wake.set()
        for unsubscribe in self._unsubscribe:
            unsubscribe()
        self._unsubscribe.clear()
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        if self.sleep is not None:
            # At once: a write left waiting would come after a reload has read
            # the file, or after the entry was removed.
            if self.state.last_sleep is not None:
                await self._async_save_now(
                    self._sleep_store, self.state.last_sleep.as_dict()
                )
            await self._async_save_now(self._night_store, self.sleep.as_dict())
        # The notices are about a session that no longer exists.
        for notice in (
            "heart_rate_broadcast_off",
            "pairing_refused",
            "standalone_not_available",
        ):
            ir.async_delete_issue(
                self.hass, DOMAIN, f"{notice}_{self.config_entry.entry_id}"
            )

    async def _async_save_now(
        self, store: Store[dict[str, Any]], data: dict[str, Any]
    ) -> None:
        """Save, or say that it was not possible.

        Home Assistant raises the error from 2027.1 on. The entry unloads all the same.
        """
        try:
            await store.async_save(data)
        except WriteError as err:
            _LOGGER.error("The sleep of the strap could not be saved: %s", err)

    @callback
    def _async_advertisement(
        self, service_info: BluetoothServiceInfoBleak, change: BluetoothChange
    ) -> None:
        state = self.state
        appeared = not state.in_range
        state.in_range = True
        self._seen.set()
        if appeared:
            state.rssi = service_info.rssi
            self.async_update_listeners()

    @callback
    def _async_refresh_signal(self, _now: dt.datetime | None = None) -> None:
        """Take the signal strength of the latest advertisement.

        A strap advertises several times a second and its signal strength
        never holds still: the entities are told at most twice a minute.
        """
        info = bluetooth.async_last_service_info(
            self.hass, self.address, connectable=True
        )
        if info is None or not self.state.in_range or info.rssi == self.state.rssi:
            return
        self.state.rssi = info.rssi
        self.async_update_listeners()

    @callback
    def _async_unavailable(self, service_info: BluetoothServiceInfoBleak) -> None:
        self.state.in_range = False
        self.state.rssi = None
        self.async_update_listeners()

    async def _async_pause(self, seconds: float, *, until_seen: bool = False) -> None:
        """Wait, but not longer than it takes to be stopped (or heard again)."""
        waiter = self._seen if until_seen else self._wake
        if until_seen:
            self._seen.clear()
        with suppress(TimeoutError):
            async with asyncio.timeout(seconds):
                await waiter.wait()

    def _ble_device(self) -> Any:
        return bluetooth.async_ble_device_from_address(
            self.hass, self.address, connectable=True
        )

    async def _async_connect(self, disconnected: asyncio.Event) -> BleakClient | None:
        device = self._ble_device()
        if device is None:
            return None
        loop = self.hass.loop

        def _on_disconnect(_client: BleakClient) -> None:
            loop.call_soon_threadsafe(self._async_link_lost, disconnected)

        client = await establish_connection(
            BleakClientWithServiceCache,
            device,
            self.state.name,
            disconnected_callback=_on_disconnect,
        )
        # An attempt that dropped before this one succeeded has reported its
        # disconnect too. Only what happens from here on ends the session.
        await asyncio.sleep(0)
        if client.is_connected:
            disconnected.clear()
        # For diagnostics only: never a reason to give up a connection,
        # whatever goes wrong while reading it.
        with suppress(Exception):
            self.services = _service_table(client)
        return client

    @callback
    def _async_link_lost(self, disconnected: asyncio.Event) -> None:
        """Note that the strap disconnected, and stop waiting for its answers."""
        disconnected.set()
        if self._link is not None:
            self._link.fail_pending("The strap disconnected")

    @staticmethod
    def _require_link(client: BleakClient, disconnected: asyncio.Event) -> None:
        """Raise if the strap has disconnected.

        A proxy forgets the services of a device whose connection dropped. Read
        after that, the empty list looks like a strap that offers nothing.
        """
        if disconnected.is_set() or not client.is_connected:
            raise BleakError("The strap disconnected before it was used")

    async def _async_forget_services(self, client: BleakClient) -> None:
        """Have the strap's services read afresh at the next connection.

        An adapter or proxy remembers the services of a device. A strap whose
        heart rate service was missing would otherwise look that way after it
        has been turned on.
        """
        clear = getattr(client, "clear_cache", None)
        if clear is not None:
            with suppress(*_SESSION_ERRORS, NotImplementedError):
                await clear()

    async def _async_disconnect(self, client: BleakClient | None) -> None:
        if client is None:
            return
        with suppress(*_SESSION_ERRORS):
            if client.is_connected:
                await client.disconnect()

    # --- Device information ---------------------------------------------

    async def _async_read_text(self, client: BleakClient, uuid: str) -> str | None:
        if client.services.get_characteristic(uuid) is None:
            return None
        try:
            raw = await client.read_gatt_char(uuid)
        except _SESSION_ERRORS:
            return None
        return (
            bytes(raw).split(b"\x00", 1)[0].decode("utf-8", errors="replace").strip()
            or None
        )

    async def _async_read_device_information(self, client: BleakClient) -> None:
        state = self.state
        state.model = (
            await self._async_read_text(client, UUID_MODEL_NUMBER) or state.model
        )
        state.serial = (
            await self._async_read_text(client, UUID_SERIAL_NUMBER) or state.serial
        )
        state.hardware_version = (
            await self._async_read_text(client, UUID_HARDWARE_REVISION)
            or state.hardware_version
        )
        state.firmware_version = (
            await self._async_read_text(client, UUID_FIRMWARE_REVISION)
            or state.firmware_version
        )
        self._async_update_device_registry()

    @callback
    def _async_update_device_registry(self) -> None:
        registry = dr.async_get(self.hass)
        device = registry.async_get_device_by_identifier(
            (DOMAIN, self.address), self.config_entry.entry_id
        )
        if device is None:
            return
        state = self.state
        # Only what is known: an empty value would wipe what an earlier
        # session read.
        known = {
            "model": self.device_model(),
            "hw_version": state.hardware_version,
            "sw_version": state.firmware_version,
            "serial_number": state.serial,
        }
        if details := {key: value for key, value in known.items() if value}:
            registry.async_update_device(device.id, **details)

    @property
    def model_name(self) -> str | None:
        """Return the model as the device page shows it, if it is known.

        A strap of the current generation says which model it is only in a
        session. Until then there is nothing to show, and nothing to put in
        place of what an earlier session read.
        """
        return self.read_model_name or self._fallback_model_name

    @property
    def read_model_name(self) -> str | None:
        """Return the model as the device itself gave it, if it has."""
        if not self.state.model:
            return None
        if self.kind is DeviceKind.POWERPACK:
            return self.state.model
        return f"WHOOP {self.state.model}"

    @property
    def _fallback_model_name(self) -> str | None:
        """Return what to call a device that has not said which model it is."""
        if self.kind is DeviceKind.POWERPACK:
            return "Wireless PowerPack"
        if self.state.generation is Generation.GEN4:
            return "WHOOP 4.0"
        return None

    def device_model(self) -> str | None:
        """Return the model to write to the device registry, if any.

        What the device said is written. What it is called until then is only
        written where the registry holds nothing: after a reload while the
        device is away, it must not take the place of what was read.
        """
        if model := self.read_model_name:
            return model
        device = dr.async_get(self.hass).async_get_device_by_identifier(
            (DOMAIN, self.address), self.config_entry.entry_id
        )
        if device is not None and device.model:
            return None
        return self._fallback_model_name

    async def _async_read_battery_service(self, client: BleakClient) -> bool:
        """Read the standard battery level; False if that did not work."""
        if client.services.get_characteristic(UUID_BATTERY_LEVEL) is None:
            return False
        try:
            raw = await client.read_gatt_char(UUID_BATTERY_LEVEL)
        except _SESSION_ERRORS:
            return False
        if not raw or not 0 <= raw[0] <= 100:
            return False
        self.state.battery = float(raw[0])
        return True

    def _async_resolve_generation(self, client: BleakClient) -> None:
        """Learn the strap's generation from its services, once."""
        if self.state.generation is not None:
            return
        if client.services.get_service(UUID_GEN5_SERVICE) is not None:
            generation = Generation.GEN5
        elif client.services.get_service(UUID_GEN4_SERVICE) is not None:
            generation = Generation.GEN4
        else:
            return
        self.state.generation = generation
        entry = self.config_entry
        self.hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_GENERATION: int(generation)}
        )
        # The model shown for a strap without a model number is its generation.
        self._async_update_device_registry()
        if self._chosen_mode is Mode.STANDALONE:
            # A generation 4 strap is used in broadcast mode from here on,
            # this session included, and has the entities of that mode.
            self.hass.config_entries.async_schedule_reload(entry.entry_id)

    # --- Strap -----------------------------------------------------------

    async def _run_strap(self) -> None:
        """Hold a session with the strap for as long as the entry is loaded."""
        backoff = RECONNECT_MIN
        while not self._stopping:
            if self._ble_device() is None:
                await self._async_pause(RECONNECT_MAX, until_seen=True)
                continue
            client: BleakClient | None = None
            disconnected = asyncio.Event()
            self._session_opened_at = None
            retry_in: float | None = None
            try:
                client = await self._async_connect(disconnected)
                if client is None:
                    continue
                await self._async_read_device_information(client)
                self._async_resolve_generation(client)
                if self.mode is Mode.BROADCAST:
                    served = await self._async_serve_broadcast(client, disconnected)
                    if not served:
                        retry_in = BROADCAST_OFF_RETRY
                else:
                    await self._async_serve_standalone(client, disconnected)
            except PairingRefusedError as err:
                _LOGGER.debug("%s refused to pair: %s", self.state.name, err)
                self._pairing_refusals += 1
                self._async_report_pairing(refused=True)
                retry_in = (
                    PAIRING_RETRY_SOON
                    if self._pairing_refusals <= PAIRING_SOON_ATTEMPTS
                    else PAIRING_RETRY_LATER
                )
            except _SESSION_ERRORS as err:
                _LOGGER.debug("Session with %s ended: %r", self.state.name, err)
            except Exception:
                # Anything else is a fault in this integration. It must not
                # end the task: the strap would stay unavailable until the
                # entry is reloaded.
                _LOGGER.exception("Session with %s failed", self.state.name)
            finally:
                self._link = None
                self._batch = None
                self._history_markers = None
                await asyncio.shield(self._async_disconnect(client))
                self._hrv.clear()
                if self.backfill is not None and self.state.connected:
                    self.backfill.session_ended(
                        time.time(),
                        {
                            "worn": self.state.worn,
                            "charging": self.state.charging,
                            "powerpack_attached": self.state.powerpack_attached,
                        },
                    )
                self.state.clear_live_values()
                if self.reads_stored_records:
                    # The next session reads the records of the time in
                    # between first. What the last record said is kept
                    # aside, for a strap that has nothing newer.
                    self._held.update(self.state.take_record_values())
                # What the strap said about these is unknown again, so the
                # stored copy of the last event may say it once more.
                for kind in _STATE_EVENT_KINDS:
                    self._event_times.pop(kind, None)
                    self._events_pushed.pop(kind, None)
                self._async_notify()
            if self._stopping:
                break
            opened = self._session_opened_at
            if opened is not None and time.monotonic() - opened >= STABLE_SESSION:
                # The session worked for a while: the next attempt need not
                # wait long. One that opened and failed at once keeps backing
                # off, or a strap that rejects something would be reconnected
                # every few seconds for good.
                backoff = RECONNECT_MIN
            await self._async_pause(retry_in if retry_in is not None else backoff)
            backoff = min(RECONNECT_MAX, backoff * 2)

    def _async_session_open(self) -> None:
        if self._pairing_refusals:
            self._pairing_refusals = 0
            self._async_report_pairing(refused=False)
        self.state.connected = True
        self.state.count("sessions")
        self._session_opened_at = time.monotonic()
        if self.backfill is not None:
            self.backfill.session_started(time.time())
        self.async_update_listeners()

    @callback
    def _async_notify(self) -> None:
        """Tell the entities, without letting a failing one end the session task."""
        try:
            self.async_update_listeners()
        except Exception:
            _LOGGER.exception("An entity of %s failed to update", self.state.name)

    async def _async_serve_broadcast(
        self, client: BleakClient, disconnected: asyncio.Event
    ) -> bool:
        """Read the standard services until the strap disconnects.

        Returns False if the strap does not offer the heart rate service. The
        session is then closed again, so that Home Assistant does not hold a
        connection the WHOOP app may need.
        """
        state = self.state
        await self._async_read_battery_service(client)
        has_heart_rate = (
            client.services.get_characteristic(UUID_HEART_RATE_MEASUREMENT) is not None
        )
        if not has_heart_rate:
            self._require_link(client, disconnected)
        state.heart_rate_service = has_heart_rate
        self._async_report_broadcast(has_heart_rate)
        if not has_heart_rate:
            await self._async_forget_services(client)
            self.async_update_listeners()
            return False
        if client.services.get_characteristic(UUID_BATTERY_LEVEL) is not None:
            with suppress(*_SESSION_ERRORS):
                await client.start_notify(UUID_BATTERY_LEVEL, self._on_battery_level)
        try:
            await client.start_notify(
                UUID_HEART_RATE_MEASUREMENT, self._on_heart_rate_measurement
            )
        except _SESSION_ERRORS:
            # The service may be one the adapter remembers and the strap no
            # longer offers.
            await self._async_forget_services(client)
            raise
        self._async_session_open()
        while not disconnected.is_set():
            with suppress(TimeoutError):
                async with asyncio.timeout(HEART_RATE_CHECK_INTERVAL):
                    await disconnected.wait()
            self._async_expire_heart_rate()
        return True

    @callback
    def _async_report_pairing(self, refused: bool) -> None:
        """Say, or stop saying, that the strap has to be put in pairing mode."""
        issue_id = f"pairing_refused_{self.config_entry.entry_id}"
        if not refused:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="pairing_refused",
            translation_placeholders={"name": self.state.name},
        )

    @callback
    def _async_report_standalone_withheld(self) -> None:
        """Say that a strap set up in standalone mode is not used in it."""
        if not self.standalone_withheld:
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            f"standalone_not_available_{self.config_entry.entry_id}",
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="standalone_not_available",
            translation_placeholders={"name": self.state.name},
        )

    @callback
    def _async_report_broadcast(self, available: bool) -> None:
        issue_id = f"heart_rate_broadcast_off_{self.config_entry.entry_id}"
        if available:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="heart_rate_broadcast_off",
            translation_placeholders={"name": self.state.name},
        )

    def _on_battery_level(self, _characteristic: object, data: bytearray) -> None:
        if data and 0 <= data[0] <= 100 and self.state.battery != float(data[0]):
            self.state.battery = float(data[0])
            self.async_update_listeners()

    def _on_heart_rate_measurement(
        self, _characteristic: object, data: bytearray
    ) -> None:
        self.packets.add_raw("heart_rate_measurement", bytes(data))
        measurement = parse_heart_rate_measurement(bytes(data))
        if measurement is None:
            return
        self.state.count("heart_rate_samples")
        self._async_set_heart_rate(*measurement)

    @callback
    def _async_set_heart_rate(
        self,
        heart_rate: int,
        intervals_ms: tuple[int, ...],
        *,
        max_age: float | None = None,
    ) -> None:
        """Take a heart rate reading, and for how long it may be shown."""
        state = self.state
        before = (state.heart_rate, state.hrv_rmssd, state.rr_interval)
        self._heart_rate_at = time.monotonic()
        self._heart_rate_max_age = HEART_RATE_MAX_AGE if max_age is None else max_age
        if max_age is None and self.backfill is not None:
            # A reading the strap sent as it took it. The record of the same
            # second, which comes later, need not be written into the history.
            self.backfill.note_live(time.time())
        if intervals_ms:
            self._hrv_at = self._heart_rate_at
        # The strap reports 0 while it has no reading, as when it is not worn.
        state.heart_rate = heart_rate or None
        state.hrv_rmssd = self._hrv.add(time.monotonic(), intervals_ms)
        # The newest interval a heart could have made: the strap sends its
        # ceiling when it has no beat to report. A reading without intervals
        # keeps the last one, which goes when the heart rate does.
        beats = [i for i in intervals_ms if RR_MIN_MS <= i <= RR_MAX_MS]
        if state.heart_rate is None:
            state.rr_interval = None
        elif beats:
            state.rr_interval = beats[-1]
        if before != (state.heart_rate, state.hrv_rmssd, state.rr_interval):
            self.async_update_listeners()

    @callback
    def _async_expire_heart_rate(self) -> None:
        """Stop showing a heart rate the strap no longer reports.

        The session can stay open while the strap sends nothing, as it does
        on its charger.
        """
        state = self.state
        now = time.monotonic()
        changed = False
        if (
            state.heart_rate is not None
            and now - self._heart_rate_at > self._heart_rate_max_age
        ):
            state.heart_rate = None
            state.rr_interval = None
            changed = True
        if state.hrv_rmssd is not None and now - self._hrv_at > HRV_MAX_AGE:
            # No beat intervals for a long while: the value says nothing
            # about now any more.
            self._hrv.clear()
            state.hrv_rmssd = None
            changed = True
        if changed:
            self.async_update_listeners()

    async def _async_serve_standalone(
        self, client: BleakClient, disconnected: asyncio.Event
    ) -> None:
        """Talk to a generation 5 strap directly until it disconnects."""
        generation = self.state.generation
        if generation is not Generation.GEN5:
            self._require_link(client, disconnected)
            _LOGGER.warning(
                "%s offers neither WHOOP strap service; nothing to talk to",
                self.state.name,
            )
            return
        link = StrapLink(
            client,
            generation,
            self._on_packet,
            allow_history_acknowledge=self.reads_stored_records,
            on_any_packet=self._log_packet,
        )
        await link.start()
        self._link = link
        await self._async_open_gen5(link)
        if self.live_heart_rate:
            await link.request(
                Command.TOGGLE_REALTIME_HR, realtime_heart_rate_payload(True)
            )
        if self.reads_stored_records:
            await self._async_slow_down(client)
        # What the strap left unanswered while the session opened is not held
        # against it: from here on, silence means the link has gone quiet.
        link.unanswered = 0
        self._async_session_open()
        try:
            await self._async_standalone_loop(link, disconnected)
        finally:
            if self.live_heart_rate and client.is_connected:
                # Bounded as a whole: another command may hold the link, and
                # unloading must not wait for it.
                with suppress(*_SESSION_ERRORS, CommandNotAllowedError):
                    async with asyncio.timeout(4.0):
                        await link.request(
                            Command.TOGGLE_REALTIME_HR,
                            realtime_heart_rate_payload(False),
                            timeout=3.0,
                        )

    async def _async_slow_down(self, client: BleakClient) -> None:
        """Ask for a connection on which the strap sends less at a time.

        A strap sends its stored records as fast as the link takes them. A
        Bluetooth proxy takes them faster than it passes them on, and drops
        what it cannot hold. With fewer connection events a second less
        arrives at a time. One reading a second and a command now and then
        need no more.
        """
        slow_down = getattr(client, "set_connection_params", None)
        if slow_down is None:
            return
        try:
            await slow_down(
                HISTORY_CONNECTION_INTERVAL,
                HISTORY_CONNECTION_INTERVAL,
                0,
                HISTORY_CONNECTION_TIMEOUT,
            )
        except (*_SESSION_ERRORS, ValueError) as err:
            _LOGGER.debug(
                "The connection to %s was not slowed down: %r", self.state.name, err
            )

    async def _async_open_gen5(self, link: StrapLink) -> None:
        state = self.state
        hello = parse_hello(await self._async_hello(link))
        if hello is not None:
            state.battery = hello.battery_percent
            state.serial = hello.serial or state.serial
            state.firmware_version = hello.firmware
            self._async_update_device_registry()
        await self._async_set_clock(link)
        worn = await self._async_optional(link, Command.GET_BODY_STATUS, b"\x01")
        if worn is not None:
            state.worn = parse_body_status(worn)
            # Stored wrist events from before this moment say nothing newer.
            self._event_times["worn"] = (int(time.time()), -1)
        pack = await self._async_optional(link, Command.GET_POWERPACK_INFO, b"\x01")
        if pack is not None:
            self.powerpack_info = parse_powerpack_info(pack)
        await self._async_optional(link, Command.SEND_EVENTS, b"\x01")

    async def _async_set_clock(self, link: StrapLink) -> None:
        """Give the strap the time. It stamps its events and records with it."""
        self._clock_given = time.time() - time.monotonic()
        await self._async_optional(
            link, Command.SET_CLOCK, set_clock_payload(int(time.time()))
        )

    async def _async_hello(self, link: StrapLink) -> CommandReply:
        """Open the session, with the newest revision the strap accepts.

        A strap that rejects a revision is asked for the next older one. One
        that does not answer at all is not asked again.
        """
        *newer, oldest = HELLO_REVISIONS
        for revision in newer:
            try:
                return await link.request(Command.GET_HELLO, hello_payload(revision))
            except CommandTimeoutError:
                raise
            except CommandError:
                continue
        return await link.request(Command.GET_HELLO, hello_payload(oldest))

    async def _async_optional(
        self, link: StrapLink, command: Command, payload: bytes
    ) -> Any:
        """Send a command the session can do without; None if it fails."""
        try:
            return await link.request(command, payload)
        except CommandError as err:
            _LOGGER.debug("%s: %s", self.state.name, err)
            return None

    async def _async_refresh_battery(self, link: StrapLink) -> None:
        reply = await self._async_optional(link, Command.GET_BATTERY_LEVEL, b"\x00")
        if reply is None:
            return
        percent = parse_battery_level(link.generation, reply)
        current = self.state.battery
        # Generation 5 answers in whole percent. A finer value from an event
        # is kept until the two disagree.
        if percent is not None and (current is None or abs(current - percent) >= 1.0):
            self.state.battery = percent
            self.async_update_listeners()

    async def _async_standalone_loop(
        self, link: StrapLink, disconnected: asyncio.Event
    ) -> None:
        next_history = time.monotonic()
        next_battery = time.monotonic() + BATTERY_REFRESH_INTERVAL
        while not disconnected.is_set():
            if link.unanswered >= MAX_UNANSWERED_COMMANDS:
                # The link is up but the strap has stopped answering.
                raise CommandTimeoutError("The strap stopped answering commands")
            now = time.monotonic()
            if (
                self._clock_given is not None
                and abs(time.time() - now - self._clock_given) > MAX_CLOCK_AHEAD
            ):
                # The clock was put right after the strap was given the time.
                await self._async_set_clock(link)
            if self.reads_stored_records and now >= next_history:
                await self._async_read_stored_records(link, disconnected)
                next_history = time.monotonic() + HISTORY_INTERVAL
            if now >= next_battery:
                await self._async_refresh_battery(link)
                next_battery = time.monotonic() + BATTERY_REFRESH_INTERVAL
            due = (
                min(next_battery, next_history)
                if self.reads_stored_records
                else next_battery
            )
            wait = min(HEART_RATE_CHECK_INTERVAL, max(1.0, due - time.monotonic()))
            with suppress(TimeoutError):
                async with asyncio.timeout(wait):
                    await disconnected.wait()
            self._async_expire_heart_rate()

    # --- Stored records --------------------------------------------------

    async def _async_next_marker(
        self,
        markers: asyncio.Queue[tuple[HistoryMarker, _Batch | None]],
        disconnected: asyncio.Event,
    ) -> tuple[HistoryMarker, _Batch | None] | None:
        """Wait for the next marker of a transfer; None after a while without one.

        Raises as soon as the strap disconnects.
        """
        marker = asyncio.ensure_future(markers.get())
        gone = asyncio.ensure_future(disconnected.wait())
        try:
            done, _ = await asyncio.wait(
                {marker, gone},
                timeout=HISTORY_MARKER_WAIT,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            for task in (marker, gone):
                if not task.done():
                    task.cancel()
        if marker in done:
            return marker.result()
        if gone in done:
            raise BleakError("The strap disconnected during a transfer")
        return None

    async def _async_read_stored_records(
        self, link: StrapLink, disconnected: asyncio.Event
    ) -> None:
        """Read what the strap has stored and let it discard what was read.

        The strap sends its records in batches and discards a batch once it
        is acknowledged. A batch is acknowledged only if it arrived whole, as
        many frames as its end marker announces, and after it has been taken
        in. One that is not acknowledged is sent again next time.

        What the records say is shown once, when the transfer ends: a strap
        that was away for hours sends hours of records, and the sensors must
        not run through all of them.
        """
        data_range = await self._async_optional(link, Command.GET_DATA_RANGE, b"\x00")
        if data_range is not None:
            self.data_range = parse_data_range(data_range)
        markers: asyncio.Queue[tuple[HistoryMarker, _Batch | None]] = asyncio.Queue()
        self._history_markers = markers
        self._batch = None
        started = self._history_rx = time.monotonic()
        caught_up = False
        try:
            if await self._async_optional(link, Command.SEND_HISTORY, b"\x00") is None:
                return
            # How often in a row a batch has come up short, and whether it
            # is to be asked for again.
            short = 0
            again = False
            # The token of the batch acknowledged last, and when that was.
            acknowledged: tuple[bytes, float] | None = None
            while True:
                received = await self._async_next_marker(markers, disconnected)
                # A transfer can take minutes; a heart rate the strap has
                # stopped repeating must not be shown for that long.
                self._async_expire_heart_rate()
                now = time.monotonic()
                if received is None:
                    quiet = now - self._history_rx
                    if again:
                        # Not silence: the strap is left to stop repeating
                        # the end of the batch. Then it sends the batch again
                        # when asked.
                        if quiet > HISTORY_REPEAT_QUIET:
                            again = False
                            if (
                                await self._async_optional(
                                    link, Command.SEND_HISTORY, b"\x00"
                                )
                                is None
                            ):
                                break
                            self._history_rx = time.monotonic()
                    elif quiet > HISTORY_IDLE_TIMEOUT:
                        await self._async_stop_transfer(link, "it went silent")
                        break
                    continue
                marker, batch = received
                if marker.kind == MetadataKind.BATCH_END:
                    if batch is None:
                        if (
                            acknowledged is not None
                            and acknowledged[0] == marker.token
                            and now - acknowledged[1] <= HISTORY_IDLE_TIMEOUT
                        ):
                            # The strap had repeated the end of this batch
                            # before the acknowledgement reached it. It goes
                            # on with the next one.
                            continue
                        if self._pieces is not None and self._pieces[0] == marker.token:
                            # The strap repeats the end of a batch it is not
                            # acknowledged for. This one is asked for again
                            # once it has stopped.
                            continue
                        # The end of a batch whose start was not seen here.
                        # The strap now waits for an acknowledgement that
                        # must not be given.
                        await self._async_stop_transfer(link, "a batch had no start")
                        break
                    if not self._async_complete(batch, marker):
                        self.state.count("history_incomplete_batches")
                        short += 1
                        reason = (
                            f"{batch.frames} of {marker.count} frames of a batch "
                            f"are here after {short} sendings"
                        )
                        await self._async_stop_transfer(link, reason)
                        if (
                            short >= HISTORY_BATCH_ATTEMPTS
                            or now - started > HISTORY_MAX_DURATION
                        ):
                            break
                        again = True
                        continue
                    if short:
                        self.state.count("history_pieced_batches")
                    short = 0
                    self._pieces = None
                    if self._async_waits_for_clock(batch):
                        await self._async_stop_transfer(
                            link, "a batch is ahead of the clock"
                        )
                        break
                    if self._async_all_unknown(batch):
                        # Acknowledged, the strap would discard what nobody
                        # has read.
                        self.state.count("history_unknown_batches")
                        await self._async_stop_transfer(
                            link, "every record of a batch is of an unknown kind"
                        )
                        break
                    self._async_take_batch(batch)
                    await link.request(
                        Command.ACKNOWLEDGE_HISTORY,
                        history_acknowledge_payload(marker.token),
                    )
                    acknowledged = (marker.token, time.monotonic())
                    self.state.count("history_batches")
                    if now - started > HISTORY_MAX_DURATION:
                        await self._async_stop_transfer(link, "it took too long")
                        break
                elif marker.kind == MetadataKind.COMPLETE:
                    self.state.last_sync = dt_util.utcnow()
                    caught_up = True
                    break
        finally:
            self._history_markers = None
            self._batch = None
            self._async_show_newest_record(caught_up)

    @callback
    def _async_complete(self, batch: _Batch, marker: HistoryMarker) -> bool:
        """Return whether a batch is whole, with what earlier sendings brought.

        Through a Bluetooth proxy a sending of a batch can lose frames, and
        each sending loses others. The frames of a batch that came up short
        are kept, and the strap sends the batch again: it is whole once as
        many different frames are here as the strap announces.
        """
        if batch.holds(marker.count):
            return True
        if self._pieces is not None and self._pieces[0] == marker.token:
            batch.packets = {**self._pieces[1], **batch.packets}
        if len(batch.packets) > marker.count:
            # More frames than the batch has: they are not all of this batch.
            self._pieces = None
            return False
        self._pieces = (marker.token, batch.packets)
        return len(batch.packets) == marker.count

    async def _async_stop_transfer(self, link: StrapLink, reason: str) -> None:
        """Tell the strap to stop sending. What it has left, it sends next time."""
        _LOGGER.debug(
            "Reading the stored records of %s stopped: %s", self.state.name, reason
        )
        await self._async_optional(link, Command.ABORT_HISTORY, b"\x00")

    @callback
    def _async_waits_for_clock(self, batch: _Batch) -> bool:
        """Return whether a batch is from ahead of a clock that may yet be put right.

        Later on it is the clock of the strap that was wrong, and the batch is
        taken without what is stamped so.
        """
        if time.monotonic() - self._made_at > CLOCK_SETTLING_TIME:
            return False
        latest = time.time() + MAX_CLOCK_AHEAD
        for packet in batch.packets.values():
            stored = (
                parse_event(packet)
                if packet.packet_type == PacketType.EVENT
                else parse_history_record(packet)
                if packet.packet_type == PacketType.HISTORICAL_DATA
                else None
            )
            if stored is not None and stored.timestamp > latest:
                return True
        return False

    @callback
    def _async_all_unknown(self, batch: _Batch) -> bool:
        """Return whether a batch has stored records, and none of a known kind."""
        stored = [
            packet
            for packet in batch.packets.values()
            if packet.packet_type == PacketType.HISTORICAL_DATA
        ]
        if not stored or any(map(is_known_history_record, stored)):
            return False
        if not self._unknown_records_logged:
            self._unknown_records_logged = True
            _LOGGER.warning(
                "The stored records of %s are of a kind that is not known (%s). "
                "They are left on the strap",
                self.state.name,
                ", ".join(
                    f"version {version}, {length} bytes"
                    for version, length in sorted(
                        {(packet.content[1], len(packet.content)) for packet in stored}
                    )
                ),
            )
        return True

    @callback
    def _async_take_batch(self, batch: _Batch) -> None:
        """Take in a batch that is whole, before it is acknowledged."""
        events: list[StrapEvent] = []
        records: list[HistoryRecord] = []
        stored = 0
        latest = time.time() + MAX_CLOCK_AHEAD
        for packet in batch.packets.values():
            if packet.packet_type == PacketType.EVENT:
                if (event := parse_event(packet)) is not None:
                    events.append(event)
            elif packet.packet_type == PacketType.HISTORICAL_DATA:
                stored += 1
                record = parse_history_record(packet)
                # A record stamped in the future was written while the
                # strap's clock was wrong. It must not hold the place of the
                # newest one.
                if record is not None and record.timestamp <= latest:
                    records.append(record)
        self.state.count("history_records", stored)
        events.sort(key=lambda item: item.timestamp)
        for event in events[-MAX_BATCH_EVENTS:]:
            self._async_fill_event(event)
            self._async_apply_event(event, stored=True)
        records.sort(key=lambda item: item.timestamp)
        if records:
            newest = self._newest_record
            if newest is None or records[-1].timestamp >= newest.timestamp:
                self._newest_record = records[-1]
            measured = [record for record in records if record.blood_oxygen is not None]
            known = self._newest_oxygen
            if measured and (
                known is None or measured[-1].timestamp >= known.timestamp
            ):
                self._newest_oxygen = measured[-1]
        if self.sleep is not None:
            if records and self.sleep.newest > latest + SLEEP_MAX_AHEAD:
                self.sleep.forget_after(int(latest))
            self.sleep.add_many(records)
            self._night_unsaved += len(records)
            self._async_save_night()
        if self.backfill is not None:
            self.backfill.async_add_records(records)
        if events:
            self.async_update_listeners()

    @callback
    def _async_save_night(self) -> None:
        """Have the sleep that is going on written in a while, or soon if much came in.

        One write is always waiting. Home Assistant puts a write off when it
        is asked for again, so that is only done to bring it forward.
        """
        now = self.hass.loop.time()
        much = self._night_unsaved >= NIGHT_SAVE_RECORDS
        delay = SOON if much else NIGHT_SAVE_INTERVAL
        if self._night_save_at is None or now + delay < self._night_save_at:
            self._night_save_at = now + delay
            self._night_store.async_delay_save(self._async_night_to_save, delay)

    @callback
    def _async_night_to_save(self) -> dict[str, Any]:
        """Return the sleep that is going on, at the moment it is written."""
        assert self.sleep is not None
        self._night_save_at = None
        self._night_unsaved = 0
        return self.sleep.as_dict()

    @callback
    def _async_show_newest_record(self, caught_up: bool = False) -> None:
        """Show what the newest record of the transfer that just ended says.

        ``caught_up`` says that the strap has nothing more: what was shown
        before the last session ended then stands, where nothing newer came.
        """
        state = self.state
        record, oxygen = self._newest_record, self._newest_oxygen
        if (
            not caught_up
            and record is not None
            and time.time() - record.timestamp > RECORD_MAX_AGE
        ):
            # The transfer stopped hours of records short of now. The record
            # says nothing about now: it waits for the next transfer.
            record = oxygen = None
        else:
            self._newest_record = self._newest_oxygen = None
        if oxygen is not None:
            measured = dt_util.utc_from_timestamp(oxygen.timestamp)
            if state.blood_oxygen_at is None or measured >= state.blood_oxygen_at:
                state.blood_oxygen = oxygen.blood_oxygen
                state.blood_oxygen_at = measured
                self._held.pop("blood_oxygen", None)
        newer = False
        if record is not None:
            recorded = dt_util.utc_from_timestamp(record.timestamp)
            if state.last_record is None or recorded >= state.last_record:
                newer = True
                state.last_record = recorded
                self._held = {
                    name: value
                    for name, value in self._held.items()
                    if name == "blood_oxygen"
                }
                state.skin_temperature = record.skin_temperature_c
                state.steps = record.steps
                state.activity = record.activity
                state.movement = record.movement_g
                state.rest_state = record.rest_state
        if caught_up and self._held:
            for name, value in self._held.items():
                if getattr(state, name) is None:
                    setattr(state, name, value)
            self._held = {}
        if (
            state.blood_oxygen is not None
            and state.blood_oxygen_at is not None
            and state.last_record is not None
            and (state.last_record - state.blood_oxygen_at).total_seconds()
            > BLOOD_OXYGEN_MAX_AGE
        ):
            # The strap has gone a measurement or more without repeating it.
            state.blood_oxygen = None
        if self.sleep is not None:
            if caught_up:
                self.sleep.nothing_until(int(time.time()))
            if caught_up or record is not None:
                state.sleep_stage = self.sleep.current_stage
            night = self.sleep.last_sleep
            if night is not None:
                # Its epochs stay with the tracker.
                night = replace(night, stages=())
                known = state.last_sleep
                # One that ended later than now is from when a clock was ahead.
                if night != known and (
                    known is None
                    or night.end >= known.end
                    or known.end > time.time() + MAX_CLOCK_AHEAD
                ):
                    state.last_sleep = night
                    self._sleep_store.async_delay_save(night.as_dict, SOON)
        if newer and record is not None and not self.live_heart_rate:
            # Shown until the next transfer brings a newer one. The beat
            # intervals of records minutes apart say nothing about
            # variability, so they are left out. This tells the entities, so
            # it comes once everything else is as it should be shown.
            self._async_set_heart_rate(
                record.heart_rate,
                (),
                max_age=2 * HISTORY_INTERVAL + HEART_RATE_MAX_AGE,
            )
        if self.backfill is not None:
            self.backfill.async_flush()
        self._async_notify()

    # --- What the strap sends -------------------------------------------

    def _log_packet(self, channel: Channel, packet: Packet) -> None:
        self.packets.add(channel.value, packet.content)

    def _on_packet(self, channel: Channel, packet: Packet) -> None:
        packet_type = packet.packet_type
        # Live samples share the characteristic with a transfer of stored
        # records, and must not keep a transfer that has gone silent alive.
        if channel is Channel.DATA and packet_type != PacketType.REALTIME_DATA:
            self._history_rx = time.monotonic()
        if (
            channel is Channel.DATA
            and self._batch is not None
            and packet_type != PacketType.METADATA
        ):
            if packet_type == PacketType.REALTIME_DATA:
                self._batch.live_samples += 1
            else:
                self._batch.add(packet)
        if packet_type == PacketType.REALTIME_DATA:
            sample = parse_live_heart_rate(packet)
            if sample is not None:
                self.state.count("heart_rate_samples")
                self._async_set_heart_rate(sample.heart_rate, sample.rr_intervals_ms)
        elif packet_type == PacketType.EVENT:
            event = parse_event(packet)
            if event is None:
                return
            if channel is Channel.EVENTS:
                self._async_apply_event(event, stored=False)
                self.async_update_listeners()
        elif packet_type == PacketType.METADATA:
            marker = parse_history_marker(packet)
            if marker is None or self._history_markers is None:
                return
            # The frames of a batch follow its start marker at once, so the
            # batch is opened and closed here, not by the task that reads
            # the markers.
            batch: _Batch | None = None
            if marker.kind == MetadataKind.BATCH_START:
                self._batch = _Batch()
            else:
                batch, self._batch = self._batch, None
            self._history_markers.put_nowait((marker, batch))

    def _is_news(self, key: str, event: StrapEvent, *, stored: bool) -> bool:
        """Return whether an event says something new about its kind.

        An event pushed as it happens always does, unless it repeats the one
        before it. A stored event does only if it is not the copy of one that
        was pushed in this session, not older than what is known, not a
        repeat of the last one, and not stamped in the future. The strap
        stamps to the second, so two different events can share a timestamp.
        """
        known_time, known_id = self._event_times.get(key, (-1, -1))
        this = (event.timestamp, event.event_id)
        if this == (known_time, known_id):
            return False
        pushed = self._events_pushed.setdefault(key, deque(maxlen=MAX_EVENTS_KEPT))
        if stored:
            if (
                this in pushed
                or event.timestamp < known_time
                or event.timestamp > time.time() + MAX_CLOCK_AHEAD
            ):
                return False
        else:
            pushed.append(this)
        self._event_times[key] = (max(known_time, event.timestamp), event.event_id)
        return True

    @callback
    def _async_fill_event(self, event: StrapEvent) -> None:
        """Give a stored event to the history of the binary sensor it is about."""
        if self.backfill is None or event.timestamp > time.time() + MAX_CLOCK_AHEAD:
            return
        if (shown := _EVENT_STATES.get(event.event_id)) is not None:
            self.backfill.async_add_event(*shown, event.timestamp)

    @staticmethod
    def _is_current(event: StrapEvent, stored: bool) -> bool:
        """Return whether an event still says something about now.

        The strap keeps its events for months and sends them all again with
        its stored records.
        """
        return not stored or time.time() - event.timestamp <= STORED_EVENT_MAX_AGE

    @callback
    def _async_apply_event(self, event: StrapEvent, *, stored: bool) -> None:
        """Apply an event, pushed as it happened or read back from storage."""
        state = self.state
        event_id = event.event_id
        if event_id == EventId.BATTERY_LEVEL:
            # A stored reading is older than what the session already has.
            if stored:
                return
            if event.battery_percent is not None:
                state.battery = event.battery_percent
            if event.battery_millivolts is not None:
                state.battery_voltage = event.battery_millivolts / 1000.0
            if event.charging is not None:
                state.charging = event.charging
        elif event_id in (EventId.CHARGING_ON, EventId.CHARGING_OFF):
            if self._is_current(event, stored) and self._is_news(
                "charging", event, stored=stored
            ):
                state.charging = event_id == EventId.CHARGING_ON
        elif event_id in (EventId.POWERPACK_CONNECTED, EventId.POWERPACK_REMOVED):
            if self._is_current(event, stored) and self._is_news(
                "powerpack", event, stored=stored
            ):
                state.powerpack_attached = event_id == EventId.POWERPACK_CONNECTED
        elif event_id in (EventId.WRIST_ON, EventId.WRIST_OFF):
            if self._is_current(event, stored) and self._is_news(
                "worn", event, stored=stored
            ):
                state.worn = event_id == EventId.WRIST_ON
                if not state.worn and not stored:
                    state.heart_rate = None
        elif event_id == EventId.DOUBLE_TAP:
            if not self._is_news("double_tap", event, stored=stored):
                return
            # A tap read back from storage long after it happened is history,
            # not something to act on.
            if stored and abs(time.time() - event.timestamp) > DOUBLE_TAP_MAX_AGE:
                return
            state.count("double_taps")
            when = (
                dt_util.utc_from_timestamp(event.timestamp)
                if stored
                else dt_util.utcnow()
            )
            for listener in list(self._double_tap_listeners):
                listener(when)

    # --- PowerPack -------------------------------------------------------

    async def _async_read_powerpack(self, client: BleakClient) -> None:
        """Read what a PowerPack offers; raise if its battery level is not read."""
        await self._async_read_device_information(client)
        if not await self._async_read_battery_service(client):
            raise BleakError("The battery level could not be read")

    async def _run_powerpack(self) -> None:
        """Read the PowerPack's battery now and then while it is in range."""
        backoff = POWERPACK_RETRY_MIN
        while not self._stopping:
            if self._ble_device() is None:
                await self._async_pause(RECONNECT_MAX, until_seen=True)
                continue
            client: BleakClient | None = None
            disconnected = asyncio.Event()
            retry_in = backoff
            try:
                client = await self._async_connect(disconnected)
                if client is None:
                    continue
                self.state.connected = True
                await self._async_read_powerpack(client)
                self.state.last_sync = dt_util.utcnow()
                self.state.count("sessions")
                retry_in = POWERPACK_POLL_INTERVAL
                backoff = POWERPACK_RETRY_MIN
            except _SESSION_ERRORS as err:
                _LOGGER.debug("Reading %s failed: %r", self.state.name, err)
                backoff = min(POWERPACK_POLL_INTERVAL, backoff * 2)
            except Exception:
                # A fault in this integration must not end the task.
                _LOGGER.exception("Reading %s failed", self.state.name)
                backoff = min(POWERPACK_POLL_INTERVAL, backoff * 2)
            finally:
                await asyncio.shield(self._async_disconnect(client))
                self.state.connected = False
                self.async_update_listeners()
            if self._stopping:
                break
            await self._async_pause(retry_in)
