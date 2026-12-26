"""Filling Home Assistant's history from a strap's stored records.

A strap stores one record a second whether or not Home Assistant can hear it.
When the records are read here, those from a time for which Home Assistant
has no values of its own are written into its history at the time they were
measured, and every hour that has passed gets its statistics from the records
of that hour.

Neither goes through the state machine. Nothing changes state because of a
value that is hours old, so no automation runs on one.

Home Assistant gives integrations a way to add the statistics of a past hour,
and that is what is used for those. It gives them none to add a past state. A
past state is handed to the recorder the way the state machine hands it a new
one, with the time of the record in place of now. If a release changes how
the recorder takes one in, the first failure is logged and no further past
state is written; everything else carries on.
"""

from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from functools import partial
import logging
import math
import time
from typing import Any, Protocol

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_UNIT_OF_MEASUREMENT, EVENT_STATE_CHANGED
from homeassistant.core import (
    CALLBACK_TYPE,
    Context,
    Event,
    HomeAssistant,
    State,
    callback,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import TemperatureConverter

from .const import BLOOD_OXYGEN_MAX_AGE, HEART_RATE_MAX_AGE, HRV_MAX_AGE
from .protocol import HistoryRecord, RollingRmssd

_LOGGER = logging.getLogger(__name__)

type PastValue = float | int | str | bool | None

# How many seconds of records one value in the history stands for: the mean
# heart rate of ten seconds, and of everything else the value the step ends
# with, at the time it changed to that. The recorder keeps a row for each, so
# a day away is some thousands of rows and not a hundred thousand.
HEART_RATE_STEP = 10
HRV_STEP = 30
LABEL_STEP = 10
SLOW_STEP = 60

# Records older than this are left out of the history. The recorder keeps ten
# days of states unless it is told otherwise, and a strap that lay in a
# drawer has records from long before that.
MAX_AGE = 10 * 86400.0
# A record this many seconds or less behind the newest one is the repeat of a
# batch whose acknowledgement did not arrive, and is skipped. One further back
# means the strap's clock was set back: what is open is closed as it is.
REPEAT_WINDOW = 300
# Two live heart rate samples at most this many seconds apart belong to one
# stretch during which Home Assistant had the heart rate itself.
LIVE_GAP = 15.0
MAX_LIVE_STRETCHES = 512
# A gap between two sessions shorter than this is not worth a value of its
# own for what the strap only says when it changes.
MIN_GAP = 10.0
# How long after a session has ended the value it left stands again. The
# entities turn unavailable when the session ends; this comes after that.
CARRY_DELAY = 2.0
MAX_GAPS = 64

HOUR = 3600
# An hour's statistics are taken from its records only if nearly all of them
# are here. After a restart of Home Assistant the first part of the hour is
# missing, and after the strap's clock was set back an hour has too many.
MIN_HOUR_RECORDS = 3420
MAX_HOUR_RECORDS = 3660
# Seconds after the end of an hour before its statistics are written. The
# recorder writes its own row for the hour a few seconds after it has ended,
# and must have done so first: it does not expect to find one there.
STATISTICS_DELAY = 600.0

# The recorder stops recording when its queue grows too long. Past states
# wait here while it is busy.
MAX_BACKLOG = 20_000
MAX_WAITING = 50_000

# The sensors whose hourly mean, minimum and maximum are taken from the
# records, with the unit the records have them in.
STATISTICS_UNITS: dict[str, str] = {
    "heart_rate": "bpm",
    "hrv": "ms",
    "skin_temperature": "°C",
    "blood_oxygen": "%",
    "movement": "g",
}
# The binary sensors that show what the strap says with an event.
EVENT_KEYS = ("worn", "charging", "powerpack_attached")

_NOTHING: Any = object()


class PastSink(Protocol):
    """An entity whose history can be filled."""

    entity_id: str

    def past_state(self, value: PastValue) -> str | None:
        """Return the state the entity would have with ``value``."""


@dataclass
class _Series:
    """The values of one sensor, one for each step of the records."""

    key: str
    step: int
    # The mean of the step, where it is otherwise the last value in it.
    mean: bool = False
    # Whether Home Assistant may have had the value itself at the time.
    live: bool = False
    bucket: int | None = None
    total: float = 0.0
    count: int = 0
    value: PastValue = None
    at: int = 0
    # What was last written, so that a value is written when it changes.
    written: Any = _NOTHING

    def add(
        self, timestamp: int, value: PastValue
    ) -> tuple[PastValue, int, int] | None:
        """Take the value of one record; return the step before, once over."""
        bucket = timestamp // self.step
        closed = None
        if self.bucket is not None and bucket != self.bucket:
            closed = self.close()
        self.bucket = bucket
        if self.mean:
            if value is not None:
                self.count += 1
                self.total += float(value)
                self.at = timestamp
        elif not self.count or value != self.value:
            # The time is that of the record that first had the value the
            # step ends with, which is when the value changed.
            self.count = 1
            self.value = value
            self.at = timestamp
        return closed

    def close(self) -> tuple[PastValue, int, int] | None:
        """Return the value of the step that is open, its time and its start."""
        if self.bucket is None:
            return None
        start = self.bucket * self.step
        if not self.mean:
            closed: tuple[PastValue, int, int] = (self.value, self.at, start)
        elif self.count:
            closed = (round(self.total / self.count), self.at, start)
        else:
            # No reading in the whole step, as with the strap off the wrist.
            closed = (None, start, start)
        self.bucket = None
        self.total = 0.0
        self.count = 0
        self.value = None
        return closed


@dataclass
class _Figure:
    """The mean, minimum and maximum of one sensor over an hour of records."""

    count: int = 0
    total: float = 0.0
    low: float = math.inf
    high: float = -math.inf

    def add(self, value: float) -> None:
        self.count += 1
        self.total += value
        self.low = min(self.low, value)
        self.high = max(self.high, value)


@dataclass
class _Hour:
    records: int = 0
    figures: dict[str, _Figure] = field(default_factory=dict)


def _series() -> list[_Series]:
    """Return the sensors that are filled from the records."""
    return [
        _Series("heart_rate", HEART_RATE_STEP, mean=True, live=True),
        _Series("hrv", HRV_STEP, live=True),
        _Series("skin_temperature", SLOW_STEP),
        _Series("steps", SLOW_STEP),
        _Series("movement", SLOW_STEP),
        _Series("blood_oxygen", SLOW_STEP),
        _Series("activity", LABEL_STEP),
        _Series("rest_state", LABEL_STEP),
    ]


# The sensors whose history is filled from the records.
RECORD_KEYS = frozenset(series.key for series in _series())


class Backfill:
    """Writes what a strap recorded into the history of its entities."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        count: Callable[[str, int], None],
        *,
        live_heart_rate: bool,
    ) -> None:
        """Initialize, for the strap of one config entry."""
        self._hass = hass
        self._entry = entry
        self._count = count
        self._sinks: dict[str, PastSink] = {}
        self._series = _series()
        if not live_heart_rate:
            # The heart rate of the entity then comes from the records too.
            for series in self._series:
                series.live = False
        self._hrv = RollingRmssd()
        self._hrv_at = 0
        self._oxygen: int | None = None
        self._oxygen_at = 0
        self._newest: int | None = None
        self._hours: dict[int, _Hour] = {}
        self._waiting: deque[tuple[str, PastValue, float]] = deque(maxlen=MAX_WAITING)
        # Stretches of wall-clock time with a live heart rate, oldest first.
        self._live: list[list[float]] = []
        # When the last session ended, and what the strap had said by then.
        self._ended: tuple[float, dict[str, bool | None]] | None = None
        # The times between two sessions, oldest first.
        self._gaps: deque[tuple[float, float]] = deque(maxlen=MAX_GAPS)
        self._event_newest: dict[str, tuple[int, bool]] = {}
        self._states_off = False
        self._statistics_off = False
        self._importing = False

    # --- The entities ----------------------------------------------------

    @callback
    def async_add_sink(self, key: str, sink: PastSink) -> CALLBACK_TYPE:
        """Fill the history of an entity from now on; return how to stop."""
        self._sinks[key] = sink

        @callback
        def _remove() -> None:
            if self._sinks.get(key) is sink:
                del self._sinks[key]

        return _remove

    # --- What Home Assistant had itself ----------------------------------

    def note_live(self, now: float) -> None:
        """Note that a live heart rate arrived at ``now``."""
        if self._live and now - self._live[-1][1] <= LIVE_GAP:
            self._live[-1][1] = now
            return
        self._live.append([now, now])
        if len(self._live) > MAX_LIVE_STRETCHES:
            del self._live[: len(self._live) - MAX_LIVE_STRETCHES]

    def _had_live(self, start: float, end: float) -> bool:
        """Return whether a live heart rate arrived between two times."""
        for first, last in reversed(self._live):
            if last < start:
                return False
            if first <= end:
                return True
        return False

    def session_ended(self, now: float, values: dict[str, bool | None]) -> None:
        """Note that a session ended, and what the strap had said by then."""
        self._ended = (now, dict(values))

    def session_started(self, now: float) -> None:
        """Note that a session opened: the time since the last one is a gap.

        What the strap only says when it changes stood through the gap,
        unless one of its stored events says otherwise.
        """
        if self._ended is None:
            return
        ended, values = self._ended
        self._ended = None
        if now - ended < MIN_GAP:
            return
        self._gaps.append((ended, now))
        for key, value in values.items():
            if value is not None:
                self._waiting.append((key, value, ended + CARRY_DELAY))

    # --- What the strap stored -------------------------------------------

    @callback
    def async_add_records(self, records: Iterable[HistoryRecord]) -> None:
        """Take in records, oldest first, of a batch that arrived whole."""
        oldest = time.time() - MAX_AGE
        for record in records:
            timestamp = record.timestamp
            if timestamp < oldest:
                continue
            if self._newest is not None and timestamp <= self._newest:
                if self._newest - timestamp <= REPEAT_WINDOW:
                    continue
                self._close_all()
            elif self._newest is not None:
                self._close_gap(self._newest, timestamp)
            self._newest = timestamp
            self._take(record)

    def _close_all(self) -> None:
        """Close every step that is open, as before a jump in the records."""
        for series in self._series:
            self._write(series, series.close())
            series.written = _NOTHING
        self._hrv.clear()
        self._oxygen = None

    def _close_gap(self, last: int, following: int) -> None:
        """End what no longer stood while the strap stored nothing.

        Off the wrist a strap stores no records. The heart rate from before
        that would otherwise stand in the history until it is worn again.
        """
        ends = {"heart_rate": last + int(HEART_RATE_MAX_AGE)}
        if self._hrv.value is not None:
            ends["hrv"] = max(last + 1, self._hrv_at + int(HRV_MAX_AGE))
        for series in self._series:
            end = ends.get(series.key)
            if end is None or end >= following:
                continue
            self._write(series, series.close())
            self._write(series, (None, end, end))
            if series.key == "hrv":
                self._hrv.clear()

    def _take(self, record: HistoryRecord) -> None:
        timestamp = record.timestamp
        # The strap stores 0 while it has no heart rate, as off the wrist.
        heart_rate = record.heart_rate or None
        intervals = record.rr_intervals_ms
        if intervals:
            self._hrv_at = timestamp
        hrv = self._hrv.add(float(timestamp), intervals)
        if hrv is not None and timestamp - self._hrv_at > HRV_MAX_AGE:
            self._hrv.clear()
            hrv = None
        # A reading stands until the strap would have measured again.
        if record.blood_oxygen is not None:
            self._oxygen = record.blood_oxygen
            self._oxygen_at = timestamp
        elif (
            self._oxygen is not None
            and timestamp - self._oxygen_at > BLOOD_OXYGEN_MAX_AGE
        ):
            self._oxygen = None
        values: dict[str, PastValue] = {
            "heart_rate": heart_rate,
            "hrv": hrv,
            "skin_temperature": record.skin_temperature_c,
            "steps": record.steps,
            "movement": record.movement_g,
            "blood_oxygen": self._oxygen,
            "activity": record.activity,
            "rest_state": record.rest_state,
        }
        for series in self._series:
            self._write(series, series.add(timestamp, values[series.key]))

        hour = self._hours.setdefault(timestamp // HOUR, _Hour())
        hour.records += 1
        figures: dict[str, float | None] = {
            "heart_rate": heart_rate,
            # Only where beats arrived: a value that merely stands says
            # nothing new about the hour.
            "hrv": hrv if intervals else None,
            "skin_temperature": record.skin_temperature_c,
            "blood_oxygen": record.blood_oxygen,
            "movement": record.movement_g,
        }
        for key, value in figures.items():
            if value is not None:
                hour.figures.setdefault(key, _Figure()).add(float(value))

    def _write(
        self, series: _Series, closed: tuple[PastValue, int, int] | None
    ) -> None:
        """Queue the value of a step that is over, if it says something new."""
        if closed is None:
            return
        value, at, start = closed
        if series.live and self._had_live(start, start + series.step):
            # Home Assistant recorded this itself. The first step after it
            # is written whatever was written before it.
            series.written = _NOTHING
            return
        if series.written is not _NOTHING and series.written == value:
            return
        series.written = value
        self._waiting.append((series.key, value, float(at)))

    @callback
    def async_add_event(self, key: str, on: bool, timestamp: int) -> None:
        """Take a stored event of a kind that a binary sensor shows.

        Only one from between two sessions is written: one from during a
        session was pushed by the strap as it happened, and recorded then.
        """
        if not any(start < timestamp < end for start, end in self._gaps):
            return
        this = (timestamp, on)
        if this <= self._event_newest.get(key, (0, False)):
            return
        self._event_newest[key] = this
        self._waiting.append((key, on, float(timestamp)))

    # --- Into the recorder -----------------------------------------------

    @callback
    def async_flush(self) -> None:
        """Write what waits, as when a transfer of stored records has ended."""
        self._async_write_states()
        if self._statistics_off or self._importing:
            return
        due = self._due_hours(time.time())
        if not due:
            return
        self._importing = True
        self._entry.async_create_background_task(
            self._hass,
            self._async_import(due),
            name=f"whoop_ble statistics {self._entry.entry_id}",
        )

    @callback
    def _async_write_states(self) -> None:
        if not self._waiting:
            return
        recorder = _recorder(self._hass)
        if recorder is None or self._states_off:
            self._waiting.clear()
            return
        written = 0
        try:
            while self._waiting and recorder.backlog < MAX_BACKLOG:
                key, value, timestamp = self._waiting.popleft()
                sink = self._sinks.get(key)
                if sink is not None and _async_record_past_state(
                    self._hass, recorder, sink, value, timestamp
                ):
                    written += 1
        except Exception:
            # The recorder no longer takes a state in this way. Nothing else
            # depends on it.
            _LOGGER.exception(
                "Past values could not be written into the history; "
                "no more will be written until Home Assistant restarts"
            )
            self._states_off = True
            self._waiting.clear()
        if written:
            self._count("history_states", written)

    def _due_hours(self, now: float) -> dict[str, list[tuple[int, _Figure]]]:
        """Take out the hours that are over, per sensor, oldest first."""
        if self._newest is None:
            return {}
        open_hour = self._newest // HOUR
        due: dict[str, list[tuple[int, _Figure]]] = {}
        for index in sorted(self._hours):
            # An hour is over once a record of a later one is here, and is
            # written once the recorder has written its own row for it.
            if index >= open_hour or (index + 1) * HOUR + STATISTICS_DELAY > now:
                break
            hour = self._hours.pop(index)
            if not MIN_HOUR_RECORDS <= hour.records <= MAX_HOUR_RECORDS:
                continue
            for key, figure in hour.figures.items():
                if key in self._sinks:
                    due.setdefault(key, []).append((index * HOUR, figure))
        return due

    async def _async_import(self, due: dict[str, list[tuple[int, _Figure]]]) -> None:
        """Write the statistics of hours that are over."""
        try:
            for key, hours in due.items():
                sink = self._sinks.get(key)
                if sink is None:
                    continue
                if await _async_import_hours(self._hass, sink.entity_id, key, hours):
                    self._count("history_statistics", len(hours))
        except HomeAssistantError as err:
            _LOGGER.debug("Statistics of past hours were not written: %s", err)
        except Exception:
            _LOGGER.exception(
                "Statistics of past hours could not be written; "
                "no more will be written until Home Assistant restarts"
            )
            self._statistics_off = True
        finally:
            self._importing = False


def _recorder(hass: HomeAssistant) -> Any:
    """Return the recorder, if Home Assistant has one running."""
    if "recorder" not in hass.config.components:
        return None
    # Imported here: an installation without the recorder may lack what it
    # needs to be imported at all.
    from homeassistant.components.recorder import get_instance  # noqa: PLC0415

    return get_instance(hass)


@callback
def _async_record_past_state(
    hass: HomeAssistant,
    recorder: Any,
    sink: PastSink,
    value: PastValue,
    timestamp: float,
) -> bool:
    """Hand the recorder a state an entity had at a time that is over."""
    entity_id = sink.entity_id
    # What the entity says about itself now: its unit, its classes, its name.
    current = hass.states.get(entity_id)
    if current is None:
        return False
    if not recorder.enabled or EVENT_STATE_CHANGED in recorder.exclude_event_types:
        return False
    if (recorded := recorder.entity_filter) is not None and not recorded(entity_id):
        return False
    if timestamp < time.time() - recorder.keep_days * 86400.0:
        # The recorder would throw it out the next time it tidies up.
        return False
    state = sink.past_state(value)
    if state is None:
        return False
    when = dt_util.utc_from_timestamp(timestamp)
    context = Context()
    past = State(
        entity_id,
        state,
        current.attributes,
        last_changed=when,
        last_reported=when,
        last_updated=when,
        context=context,
        validate_entity_id=False,
        state_info=current.state_info,
        last_updated_timestamp=timestamp,
    )
    recorder.queue_task(
        Event(
            EVENT_STATE_CHANGED,
            {"entity_id": entity_id, "old_state": None, "new_state": past},
            time_fired_timestamp=timestamp,
            context=context,
        )
    )
    return True


def _in_unit(native: str, unit: str | None) -> Callable[[float], float] | None:
    """Return how to convert a value of the records to a statistics unit."""
    if unit == native:
        return lambda value: value
    if native == "°C" and unit in TemperatureConverter.VALID_UNITS:
        return partial(TemperatureConverter.convert, from_unit=native, to_unit=unit)
    return None


async def _async_import_hours(
    hass: HomeAssistant, entity_id: str, key: str, hours: list[tuple[int, _Figure]]
) -> bool:
    """Write the statistics of one entity for hours that are over."""
    recorder = _recorder(hass)
    if recorder is None:
        return False
    from homeassistant.components.recorder.models import (  # noqa: PLC0415
        StatisticData,
        StatisticMeanType,
        StatisticMetaData,
    )
    from homeassistant.components.recorder.statistics import (  # noqa: PLC0415
        STATISTIC_UNIT_TO_UNIT_CONVERTER,
        async_import_statistics,
        get_metadata,
    )

    known = await recorder.async_add_executor_job(
        partial(get_metadata, hass, statistic_ids={entity_id})
    )
    if entity_id in known:
        # The unit the entity's statistics are kept in, which is the one
        # that counts: a row in another would be read as one in this.
        existing = known[entity_id][1]
        if existing.get("mean_type") is not StatisticMeanType.ARITHMETIC:
            return False
        unit = existing["unit_of_measurement"]
        unit_class = existing["unit_class"]
        name = existing["name"]
    else:
        current = hass.states.get(entity_id)
        if current is None:
            return False
        unit = current.attributes.get(ATTR_UNIT_OF_MEASUREMENT)
        converter = STATISTIC_UNIT_TO_UNIT_CONVERTER.get(unit)
        unit_class = converter.UNIT_CLASS if converter is not None else None
        name = None
    convert = _in_unit(STATISTICS_UNITS[key], unit)
    if convert is None:
        return False
    metadata = StatisticMetaData(
        mean_type=StatisticMeanType.ARITHMETIC,
        has_sum=False,
        name=name,
        source="recorder",
        statistic_id=entity_id,
        unit_class=unit_class,
        unit_of_measurement=unit,
    )
    statistics = [
        StatisticData(
            start=dt_util.utc_from_timestamp(start),
            mean=convert(figure.total / figure.count),
            min=convert(figure.low),
            max=convert(figure.high),
        )
        for start, figure in hours
        if figure.count
    ]
    if not statistics:
        return False
    async_import_statistics(hass, metadata, statistics)
    return True
