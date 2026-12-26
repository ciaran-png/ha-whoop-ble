"""What a strap recorded while away, in Home Assistant's history afterwards.

A strap stores a record a second wherever it is. These tests watch what the
integration makes of the records of a time for which Home Assistant has no
values of its own: which values it writes into the history, at what times,
that none of them goes through the state machine, and what the statistics of
an hour that is over are taken from.

The first part looks at the values alone. The second sets up a recorder and
reads back what it kept.
"""

import datetime as dt
from functools import partial
import logging
import statistics
import time
from typing import Any
from unittest.mock import patch

import pytest

from custom_components.whoop_ble import backfill as backfill_module
from custom_components.whoop_ble.backfill import (
    CARRY_DELAY,
    HEART_RATE_STEP,
    HOUR,
    MAX_AGE,
    MIN_HOUR_RECORDS,
    RECORD_KEYS,
    STATISTICS_DELAY,
    Backfill,
)
from custom_components.whoop_ble.const import (
    BLOOD_OXYGEN_MAX_AGE,
    DOMAIN,
    HEART_RATE_MAX_AGE,
    HISTORY_INTERVAL,
    HRV_MAX_AGE,
)
from custom_components.whoop_ble.coordinator import WhoopCoordinator
from custom_components.whoop_ble.protocol import HistoryRecord, RollingRmssd
from homeassistant.components.recorder import Recorder, get_instance, history
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_import_statistics,
    statistics_during_period,
)
from homeassistant.const import (
    EVENT_STATE_CHANGED,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfTemperature,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from . import STRAP_ADDRESS, test_history as reading
from .common import STRAP_SERVICE_INFO, inject_service_info, settle, wait_for
from .helpers import async_capture_events, async_wait_recording_done
from .nights import FULL_NIGHT, night
from .sim import Batch, EventId, SimNetwork, event_content, record_content, token
from .test_sleep import real_night

# The fixtures of the tests that read a strap's stored records: a session
# that is unloaded when the test ends, a check of every command the straps
# received, and a clock that can be put ahead.
start = reading.start
audit = reading.audit
clock = reading.clock

HistoryStrap = reading.HistoryStrap
reading_entry = reading.reading_entry
entity_id = reading.entity_id
state_of = reading.state_of
taken = reading.taken
in_batches = reading.in_batches

TOKEN_A = reading.TOKEN_A


# --- The values --------------------------------------------------------------


def stored(
    timestamp: int,
    *,
    heart_rate: int = 60,
    intervals: tuple[int, ...] = (),
    steps: int = 0,
    activity: str | None = "still",
    skin: float | None = 33.0,
    rest_state: str | None = "wake",
    oxygen: int | None = None,
    movement: float | None = 0.01,
) -> HistoryRecord:
    """Return what a strap stored of one second."""
    return HistoryRecord(
        index=timestamp,
        timestamp=timestamp,
        heart_rate=heart_rate,
        rr_intervals_ms=intervals,
        movement_g=movement,
        gravity_g=(0.0, 0.0, 1.0),
        steps=steps,
        activity=activity,
        skin_temperature_c=skin,
        rest_state=rest_state,
        blood_oxygen=oxygen,
    )


def a_while_ago(seconds: int = 3 * HOUR) -> int:
    """Return a time in the past that starts an hour."""
    then = int(time.time()) - seconds
    return then - then % HOUR


def filling(*, live_heart_rate: bool = False) -> Backfill:
    """Return what fills the history, without a Home Assistant behind it."""
    return Backfill(
        None,  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
        lambda key, amount: None,
        live_heart_rate=live_heart_rate,
    )


def waiting(filled: Backfill, key: str) -> list[tuple[Any, float]]:
    """Return the values of one entity that wait to be written, with their times."""
    return [(value, at) for name, value, at in filled._waiting if name == key]


def test_every_sensor_the_records_fill_has_its_values() -> None:
    assert sorted(RECORD_KEYS) == [
        "activity",
        "blood_oxygen",
        "heart_rate",
        "hrv",
        "movement",
        "rest_state",
        "skin_temperature",
        "steps",
    ]


def test_the_heart_rate_is_the_mean_of_every_ten_seconds() -> None:
    first = a_while_ago()
    filled = filling()
    rates = [60] * 10 + [70, 72, 74, 76, 78, 80, 82, 84, 86, 88] + [90] * 10
    filled.async_add_records(
        [stored(first + second, heart_rate=rate) for second, rate in enumerate(rates)]
    )

    # The third ten seconds are not over: no record of a later one is here.
    assert waiting(filled, "heart_rate") == [(60, first + 9), (79, first + 19)]

    filled.async_add_records([stored(first + 30, heart_rate=90)])
    assert waiting(filled, "heart_rate")[-1] == (90, first + 29)


def test_a_value_that_does_not_change_is_written_once() -> None:
    first = a_while_ago()
    filled = filling()
    filled.async_add_records(
        [stored(first + second, heart_rate=61) for second in range(10 * 60 + 1)]
    )

    assert waiting(filled, "heart_rate") == [(61, first + 9)]
    assert waiting(filled, "skin_temperature") == [(33.0, first)]
    assert waiting(filled, "activity") == [("still", first)]


def test_a_stretch_without_a_heart_rate_is_unknown() -> None:
    first = a_while_ago()
    filled = filling()
    # Off the wrist for half a minute: the strap stores 0.
    rates = [64] * 10 + [0] * 30 + [66] * 11
    filled.async_add_records(
        [stored(first + second, heart_rate=rate) for second, rate in enumerate(rates)]
    )

    assert waiting(filled, "heart_rate") == [
        (64, first + 9),
        (None, first + 10),
        (66, first + 49),
    ]


def test_a_stretch_without_records_is_unknown() -> None:
    first = a_while_ago(6 * HOUR)
    filled = filling()
    # Off the wrist for four hours: the strap stores no records at all.
    back = first + 4 * HOUR
    filled.async_add_records(
        [
            *(
                stored(first + second, heart_rate=80, intervals=(1000 + second % 7,))
                for second in range(300)
            ),
            *(stored(back + second, heart_rate=65) for second in range(11)),
        ]
    )

    last = first + 299
    assert waiting(filled, "heart_rate") == [
        (80, first + 9),
        (None, last + HEART_RATE_MAX_AGE),
        (65, back + 9),
    ]
    assert waiting(filled, "hrv")[-1] == (None, last + HRV_MAX_AGE)


def test_a_second_without_a_record_changes_nothing() -> None:
    first = a_while_ago()
    filled = filling()
    filled.async_add_records(
        [stored(first + second) for second in range(61) if second % 9]
    )

    assert waiting(filled, "heart_rate") == [(60, first + 8)]


def test_what_home_assistant_had_live_is_not_written_again() -> None:
    first = a_while_ago()
    filled = filling(live_heart_rate=True)
    # A live heart rate arrived from the 40th to the 79th second.
    for second in range(40, 80):
        filled.note_live(float(first + second))
    filled.async_add_records(
        [stored(first + second, heart_rate=70) for second in range(121)]
    )

    # Written before the live stretch, and again after it though the value
    # is the same: Home Assistant has its own values in between.
    assert waiting(filled, "heart_rate") == [(70, first + 9), (70, first + 89)]
    # What only the records have is not held back.
    assert waiting(filled, "skin_temperature") == [(33.0, first)]


def test_without_a_live_heart_rate_every_step_is_written() -> None:
    first = a_while_ago()
    filled = filling(live_heart_rate=False)
    # A reading of now that came from a record is no live one, but should
    # one be noted, it holds nothing back.
    for second in range(40, 80):
        filled.note_live(float(first + second))
    rates = [70 + second // 10 for second in range(121)]
    filled.async_add_records(
        [stored(first + second, heart_rate=rate) for second, rate in enumerate(rates)]
    )

    assert [value for value, _at in waiting(filled, "heart_rate")] == list(
        range(70, 82)
    )


def test_what_changes_slowly_is_written_once_a_minute() -> None:
    first = a_while_ago()
    filled = filling()
    records = [
        stored(
            first + second,
            skin=33.0 + (second // 30) * 0.25,
            steps=second // 2,
        )
        for second in range(181)
    ]
    filled.async_add_records(records)

    # The value each minute ends with, at the second it changed to that.
    assert waiting(filled, "skin_temperature") == [
        (33.25, first + 30),
        (33.75, first + 90),
        (34.25, first + 150),
    ]
    assert waiting(filled, "steps") == [
        (29, first + 58),
        (59, first + 118),
        (89, first + 178),
    ]


def test_a_label_is_written_when_it_changes() -> None:
    first = a_while_ago()
    filled = filling()
    labels = ["still"] * 60 + ["walk"] * 45 + ["run"] * 30 + ["still"] * 16
    states = ["wake"] * 100 + ["still"] * 51
    filled.async_add_records(
        [
            stored(first + second, activity=label, rest_state=state)
            for second, (label, state) in enumerate(zip(labels, states, strict=True))
        ]
    )

    # The label every ten seconds end with, at the second it changed.
    assert waiting(filled, "activity") == [
        ("still", first),
        ("walk", first + 60),
        ("run", first + 105),
        ("still", first + 135),
    ]
    assert waiting(filled, "rest_state") == [
        ("wake", first),
        ("still", first + 100),
    ]


def test_a_blood_oxygen_reading_stands_until_the_strap_would_have_measured_again() -> (
    None
):
    first = a_while_ago()
    filled = filling()
    late = int(BLOOD_OXYGEN_MAX_AGE) + 180
    records = [stored(first + second) for second in range(late)]
    # Half a minute of measuring, a minute in.
    for second in range(60, 90):
        records[second] = stored(first + second, oxygen=96)
    filled.async_add_records(records)

    assert waiting(filled, "blood_oxygen") == [
        # Nothing was known in the first minute.
        (None, first),
        # From the first record that has the reading.
        (96, first + 60),
        # The first record after the last one with it has gone stale.
        (None, first + 89 + int(BLOOD_OXYGEN_MAX_AGE) + 1),
    ]


def test_a_second_reading_keeps_the_blood_oxygen_standing() -> None:
    first = a_while_ago()
    filled = filling()
    records = [stored(first + second) for second in range(45 * 60)]
    for begin, reading_ in ((60, 96), (21 * 60, 95)):
        for second in range(begin, begin + 30):
            records[second] = stored(first + second, oxygen=reading_)
    filled.async_add_records(records)

    assert [value for value, _at in waiting(filled, "blood_oxygen")] == [None, 96, 95]


def test_heart_rate_variability_follows_the_beats_of_the_records() -> None:
    first = a_while_ago(4 * HOUR)
    records = night(first, FULL_NIGHT)[: 40 * 60]
    filled = filling()
    filled.async_add_records(records)

    # The same as the live heart rate gives: two minutes of beats, rolling.
    rolling = RollingRmssd()
    expected: dict[int, float | None] = {}
    for record in records[:-1]:
        value = rolling.add(float(record.timestamp), record.rr_intervals_ms)
        expected[record.timestamp // 30] = value
    written = waiting(filled, "hrv")
    assert len(written) >= 5
    for value, at in written:
        assert value == expected[int(at) // 30]
    assert any(value is not None for value, _at in written)


def test_heart_rate_variability_goes_when_no_beats_arrive_for_long() -> None:
    first = a_while_ago()
    filled = filling()
    quiet = int(HRV_MAX_AGE) + 90
    records = [
        stored(first + second, intervals=(1000 + 20 * (second % 3),))
        for second in range(120)
    ]
    records += [stored(first + 120 + second) for second in range(quiet)]
    filled.async_add_records(records)

    values = [value for value, _at in waiting(filled, "hrv")]
    assert values[0] is None or values[0] > 0
    assert values[-1] is None
    assert any(value for value in values)


def test_a_batch_that_comes_twice_is_taken_once() -> None:
    first = a_while_ago()
    filled = filling()
    batch = [stored(first + second, heart_rate=60 + second) for second in range(25)]
    filled.async_add_records(batch)
    before = list(filled._waiting)
    # Its acknowledgement did not arrive: the strap sends it again.
    filled.async_add_records(batch)

    assert list(filled._waiting) == before
    assert filled._hours[first // HOUR].records == 25


def test_records_from_after_the_clock_was_set_back_are_taken() -> None:
    first = a_while_ago()
    filled = filling()
    filled.async_add_records(
        [stored(first + 1800 + second, heart_rate=80) for second in range(15)]
    )
    # The strap's clock had been half an hour fast. What it stores now is
    # stamped earlier than what it stored before.
    filled.async_add_records(
        [stored(first + second, heart_rate=64) for second in range(21)]
    )

    # The step that was open when the clock went back is closed as it was,
    # with the value that was written already. What follows starts afresh.
    assert waiting(filled, "heart_rate") == [(80, first + 1809), (64, first + 9)]
    assert waiting(filled, "skin_temperature") == [(33.0, first + 1800)]


def test_records_from_long_ago_are_left_out() -> None:
    filled = filling()
    long_ago = int(time.time() - MAX_AGE) - HOUR
    filled.async_add_records([stored(long_ago + second) for second in range(120)])

    assert not filled._waiting
    assert not filled._hours


def test_the_value_a_session_left_stands_through_the_gap() -> None:
    filled = filling()
    filled.session_ended(1000.0, {"worn": True, "charging": False, "odd": None})
    filled.session_started(1900.0)

    assert waiting(filled, "worn") == [(True, 1000.0 + CARRY_DELAY)]
    assert waiting(filled, "charging") == [(False, 1000.0 + CARRY_DELAY)]
    # What the strap had not said is not made up.
    assert waiting(filled, "odd") == []


def test_a_reconnect_within_seconds_leaves_no_gap() -> None:
    filled = filling()
    filled.session_ended(1000.0, {"worn": True})
    filled.session_started(1004.0)
    filled.async_add_event("worn", False, 1002)

    assert not filled._waiting


def test_only_a_stored_event_from_between_two_sessions_is_written() -> None:
    filled = filling()
    filled.session_ended(1000.0, {"worn": True})
    filled.session_started(1900.0)
    # From before the gap: the strap pushed it in the session of then.
    filled.async_add_event("worn", True, 900)
    filled.async_add_event("worn", False, 1200)
    filled.async_add_event("worn", True, 1500)
    # From the session that is open: pushed as it happened.
    filled.async_add_event("worn", False, 1950)

    assert waiting(filled, "worn") == [
        (True, 1000.0 + CARRY_DELAY),
        (False, 1200.0),
        (True, 1500.0),
    ]


def test_a_stored_event_the_strap_sends_again_is_written_once() -> None:
    filled = filling()
    filled.session_ended(1000.0, {"charging": False})
    filled.session_started(1900.0)
    for _transfer in range(3):
        filled.async_add_event("charging", True, 1300)
        filled.async_add_event("charging", False, 1700)

    assert waiting(filled, "charging") == [
        (False, 1000.0 + CARRY_DELAY),
        (True, 1300.0),
        (False, 1700.0),
    ]


def an_hour(first: int, *, heart_rate: int = 60, seconds: int = HOUR) -> list:
    """Return the records of an hour, the heart rate rising by one a quarter."""
    return [
        stored(
            first + second,
            heart_rate=heart_rate + second // 900,
            skin=33.0 + second // 900 * 0.5,
        )
        for second in range(seconds)
    ]


def test_an_hour_gets_its_figures_once_it_is_over_and_the_recorder_has_written() -> (
    None
):
    first = a_while_ago()
    filled = filling()
    filled._sinks = dict.fromkeys(("heart_rate", "skin_temperature"))  # type: ignore[assignment]
    filled.async_add_records(an_hour(first))

    # No record of a later hour is here: more of this one may be on the strap.
    assert filled._due_hours(time.time()) == {}

    filled.async_add_records([stored(first + HOUR)])
    # The recorder writes its own row for the hour right after it. Before
    # that, one must not be there.
    assert filled._due_hours(first + HOUR + STATISTICS_DELAY - 1) == {}

    due = filled._due_hours(first + HOUR + STATISTICS_DELAY)
    assert sorted(due) == ["heart_rate", "skin_temperature"]
    ((start_, figure),) = due["heart_rate"]
    assert start_ == first
    assert (figure.count, figure.low, figure.high) == (HOUR, 60, 63)
    assert figure.total / figure.count == 61.5
    ((_start, skin),) = due["skin_temperature"]
    assert (skin.low, skin.high, skin.total / skin.count) == (33.0, 34.5, 33.75)
    # Handed out once.
    assert filled._due_hours(time.time()) == {}


def test_an_hour_with_part_of_its_records_missing_gets_no_figures() -> None:
    first = a_while_ago()
    filled = filling()
    filled._sinks = dict.fromkeys(("heart_rate",))  # type: ignore[assignment]
    # Home Assistant was restarted in the hour: the records of its first
    # part were read, and discarded by the strap, before that.
    filled.async_add_records(an_hour(first + 300, seconds=MIN_HOUR_RECORDS - 1))
    filled.async_add_records(an_hour(first + HOUR))
    filled.async_add_records([stored(first + 2 * HOUR)])

    due = filled._due_hours(time.time())
    assert [start_ for start_, _figure in due["heart_rate"]] == [first + HOUR]


def test_an_hour_only_counts_the_seconds_with_a_reading() -> None:
    first = a_while_ago()
    filled = filling()
    filled._sinks = dict.fromkeys(("heart_rate", "blood_oxygen", "hrv"))  # type: ignore[assignment]
    records = [stored(first + second, heart_rate=0) for second in range(HOUR)]
    for second in range(600, 630):
        records[second] = stored(first + second, heart_rate=58, oxygen=95)
    filled.async_add_records([*records, stored(first + HOUR)])

    due = filled._due_hours(time.time())
    # Half a minute on the wrist, and one measurement.
    assert due["heart_rate"][0][1].count == 30
    assert due["blood_oxygen"][0][1].count == 30
    # No beats: no heart rate variability for the hour.
    assert "hrv" not in due


def test_an_entity_that_is_not_there_gets_no_figures() -> None:
    first = a_while_ago()
    filled = filling()
    filled.async_add_records([*an_hour(first), stored(first + HOUR)])

    assert filled._due_hours(time.time()) == {}


class _Then:
    """Stands in for the ``time`` module where the history is filled."""

    def __init__(self, now: float) -> None:
        self.now = now

    def time(self) -> float:
        return self.now


def test_a_real_night_is_some_thousand_values_and_every_hour_of_it() -> None:
    records = real_night()
    after = float(records[-1].timestamp + 2 * HOUR)
    filled = filling()
    filled._sinks = dict.fromkeys(RECORD_KEYS)  # type: ignore[assignment]
    with patch.object(backfill_module, "time", _Then(after)):
        filled.async_add_records(records)
        due = filled._due_hours(after)

    # 27,989 seconds of a night, a tenth of that in values.
    rates = waiting(filled, "heart_rate")
    assert 1500 < len(rates) <= len(records) // HEART_RATE_STEP + 1
    assert len(filled._waiting) < 6000
    # Each is the mean of the ten seconds it closes.
    by_second = {record.timestamp: record.heart_rate for record in records}
    for value, at in rates[:200]:
        begin = int(at) - int(at) % HEART_RATE_STEP
        step = [
            by_second[second]
            for second in range(begin, begin + HEART_RATE_STEP)
            if by_second.get(second)
        ]
        assert value == round(statistics.fmean(step))
    # The readings of the night's blood oxygen measurements are among them.
    oxygen = {value for value, _at in waiting(filled, "blood_oxygen")}
    assert oxygen - {None} <= set(range(90, 100))
    assert len(oxygen - {None}) >= 2

    # The whole hours of the night, each from all of its seconds.
    first_hour = records[0].timestamp // HOUR + 1
    last_hour = records[-1].timestamp // HOUR - 1
    starts = [start_ for start_, _figure in due["heart_rate"]]
    assert starts == [hour * HOUR for hour in range(first_hour, last_hour + 1)]
    for start_, figure in due["heart_rate"]:
        hour = [by_second.get(second) for second in range(start_, start_ + HOUR)]
        worn = [rate for rate in hour if rate]
        assert figure.count == len(worn)
        assert figure.total / figure.count == pytest.approx(statistics.fmean(worn))
        assert (figure.low, figure.high) == (min(worn), max(worn))
    assert sorted(due) == [
        "blood_oxygen",
        "heart_rate",
        "hrv",
        "movement",
        "skin_temperature",
    ]


# --- In the recorder ---------------------------------------------------------


@pytest.fixture
async def mock_recorder_before_hass(async_test_recorder: Any) -> None:
    """Have a recorder ready to be set up before Home Assistant is."""


def sensor(hass: HomeAssistant, key: str) -> str:
    """Return the sensor of the strap with ``key``."""
    return entity_id(hass, "sensor", key)


async def kept(
    hass: HomeAssistant, entity: str, since: float | None = None
) -> list[tuple[int, str]]:
    """Return what the recorder kept of an entity: each state and its second."""
    await async_wait_recording_done(hass)
    begin = dt_util.utc_from_timestamp(since if since is not None else 0.0)
    end = dt_util.utcnow() + dt.timedelta(days=1)
    found = await get_instance(hass).async_add_executor_job(
        partial(history.state_changes_during_period, hass, begin, end, entity)
    )
    return [
        (round(state.last_updated.timestamp()), state.state)
        for state in found.get(entity, [])
    ]


async def figures(hass: HomeAssistant, entity: str, first: int) -> list[dict[str, Any]]:
    """Return the hourly statistics the recorder has of an entity."""
    await async_wait_recording_done(hass)
    found = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        dt_util.utc_from_timestamp(first - HOUR),
        None,
        {entity},
        "hour",
        None,
        {"mean", "min", "max"},
    )
    return list(found.get(entity, []))


def away_for_forty_minutes(now: int) -> tuple[int, list[bytes]]:
    """Return the records of forty minutes that ended ten minutes ago.

    The heart rate goes up by ten every five minutes, the skin warms by a
    tenth of a degree a minute, and the wearer walks through the second
    quarter of an hour.
    """
    first = now - 50 * 60
    first -= first % 600
    return first, [
        record_content(
            first + second,
            index=second,
            heart_rate=60 + 10 * (second // 300),
            steps=second // 2,
            skin_raw=3300 + 10 * (second // 60),
            activity=1 if 900 <= second < 1800 else 0,
        )
        for second in range(40 * 60)
    ]


async def test_what_the_strap_recorded_while_away_is_in_the_history_afterwards(
    recorder_mock: Recorder, hass: HomeAssistant, network: SimNetwork, start: Any
) -> None:
    now = int(time.time())
    first, records = away_for_forty_minutes(now)
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = in_batches(records)
    changes = async_capture_events(hass, EVENT_STATE_CHANGED)
    coordinator = await start(reading_entry())
    await wait_for(lambda: coordinator.state.last_sync is not None, timeout=60)
    await settle(hass)

    # The heart rate of every five minutes, at the end of the first ten
    # seconds in which it was measured, and then what the strap says now.
    heart_rate = [
        row for row in await kept(hass, sensor(hass, "heart_rate")) if row[0] < now - 60
    ]
    assert heart_rate == [
        (first + 300 * step + 9, str(60 + 10 * step)) for step in range(8)
    ]
    activity = await kept(hass, sensor(hass, "activity"))
    assert [row for row in activity if row[0] < now - 60] == [
        (first, "still"),
        (first + 900, "walk"),
        (first + 1800, "still"),
    ]
    skin = [
        row
        for row in await kept(hass, sensor(hass, "skin_temperature"))
        if row[0] < now - 60
    ]
    # One value a minute, but for the last minute, which no record closes.
    assert skin == [
        (first + 60 * minute, f"{33.0 + minute / 10:.1f}") for minute in range(39)
    ]
    steps = await kept(hass, sensor(hass, "steps"))
    assert (first + 58, "29") in steps
    assert (first + 60 * 38 + 58, str((60 * 38 + 59) // 2)) in steps

    # None of it went through the state machine: each sensor took the value
    # of the newest record, once.
    assert taken(changes, hass, "heart_rate")[-1:] == ["130"]
    assert [
        value for value in taken(changes, hass, "heart_rate") if value.isdigit()
    ] == ["130"]
    assert [
        value
        for value in taken(changes, hass, "activity")
        if value not in (STATE_UNKNOWN, STATE_UNAVAILABLE)
    ] == ["still"]
    assert state_of(hass, "sensor", "heart_rate") == "130"
    # Heart rate, activity, skin temperature, steps and the sleep state, and
    # that there was no blood oxygen reading and no heart rate variability.
    written = coordinator.state.counters["history_states"]
    assert written == 8 + 3 + 39 + 39 + 1 + 1 + 1
    assert (first, STATE_UNKNOWN) in await kept(hass, sensor(hass, "blood_oxygen"))
    assert strap.acknowledged == [batch.token for batch in in_batches(records)]


async def test_the_values_of_the_history_carry_what_the_sensor_says_of_itself(
    recorder_mock: Recorder, hass: HomeAssistant, network: SimNetwork, start: Any
) -> None:
    now = int(time.time())
    _first, records = away_for_forty_minutes(now)
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = in_batches(records)
    coordinator = await start(reading_entry())
    await wait_for(lambda: coordinator.state.last_sync is not None, timeout=60)
    await settle(hass)
    await async_wait_recording_done(hass)

    entity = sensor(hass, "skin_temperature")
    found = await get_instance(hass).async_add_executor_job(
        partial(
            history.state_changes_during_period,
            hass,
            dt_util.utc_from_timestamp(0),
            dt_util.utcnow(),
            entity,
        )
    )
    past = found[entity][0]
    now_state = hass.states.get(entity)
    assert now_state is not None
    assert past.last_updated < dt_util.utcnow() - dt.timedelta(minutes=40)
    assert past.last_changed == past.last_updated
    for name in ("unit_of_measurement", "device_class", "state_class", "friendly_name"):
        assert past.attributes[name] == now_state.attributes[name]


async def test_a_temperature_shown_in_fahrenheit_is_written_in_fahrenheit(
    recorder_mock: Recorder, hass: HomeAssistant, network: SimNetwork, start: Any
) -> None:
    now = int(time.time())
    first = a_while_ago(2 * HOUR)
    # A whole hour and the first seconds of the next, 33.5 degrees throughout.
    records = [
        record_content(first + second, index=second, skin_raw=3350)
        for second in range(HOUR + 5)
    ]
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = in_batches(records)
    entry = reading_entry()
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    entity = registry.async_get_or_create(
        "sensor", DOMAIN, f"{STRAP_ADDRESS}_skin_temperature", config_entry=entry
    ).entity_id
    registry.async_update_entity_options(
        entity, "sensor", {"unit_of_measurement": UnitOfTemperature.FAHRENHEIT}
    )
    coordinator = await start(entry)
    await wait_for(
        lambda: coordinator.state.counters.get("history_statistics"), timeout=60
    )
    await settle(hass)

    assert first + HOUR < now
    assert (first, "92.3") in await kept(hass, entity)
    (hour,) = await figures(hass, entity, first)
    assert hour["start"] == first
    assert hour["mean"] == pytest.approx(92.3)
    assert hour["min"] == pytest.approx(92.3)
    assert hour["max"] == pytest.approx(92.3)


async def test_an_hour_that_is_over_gets_its_statistics_from_its_records(
    recorder_mock: Recorder, hass: HomeAssistant, network: SimNetwork, start: Any
) -> None:
    first = a_while_ago(2 * HOUR)
    # The hour before the last, whole, and five seconds of the hour after
    # it. The heart rate rises by one every quarter of an hour.
    records = [
        record_content(
            first + second,
            index=second,
            heart_rate=60 + second // 900,
            skin_raw=3300 + 50 * (second // 900),
        )
        for second in range(HOUR + 5)
    ]
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = in_batches(records)
    coordinator = await start(reading_entry())
    await wait_for(
        lambda: coordinator.state.counters.get("history_statistics"), timeout=60
    )
    await settle(hass)

    (hour,) = await figures(hass, sensor(hass, "heart_rate"), first)
    assert hour["start"] == first
    assert hour["mean"] == pytest.approx(61.5)
    assert (hour["min"], hour["max"]) == (60, 63)
    (hour,) = await figures(hass, sensor(hass, "skin_temperature"), first)
    assert hour["mean"] == pytest.approx(33.75)
    assert (hour["min"], hour["max"]) == (pytest.approx(33.0), pytest.approx(34.5))
    # Two sensors, an hour each. The hour that has only begun waits.
    assert coordinator.state.counters["history_statistics"] == 2
    # A count has no mean: the steps get no figures here.
    assert await figures(hass, sensor(hass, "steps"), first) == []


async def test_an_hour_the_recorder_has_figures_for_gets_those_of_the_records(
    recorder_mock: Recorder, hass: HomeAssistant, network: SimNetwork, start: Any
) -> None:
    first = a_while_ago(2 * HOUR)
    records = [
        record_content(first + second, index=second, heart_rate=60 + second // 900)
        for second in range(HOUR + 5)
    ]
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.hold = True
    strap.batches = in_batches(records)
    coordinator = await start(reading_entry())
    # The recorder made its own figures for the hour, from the ten minutes
    # of it in which Home Assistant heard the strap.
    entity = sensor(hass, "heart_rate")
    async_import_statistics(
        hass,
        StatisticMetaData(
            mean_type=StatisticMeanType.ARITHMETIC,
            has_sum=False,
            name=None,
            source="recorder",
            statistic_id=entity,
            unit_class=None,
            unit_of_measurement="bpm",
        ),
        [
            StatisticData(
                start=dt_util.utc_from_timestamp(first), mean=60.0, min=60.0, max=60.0
            )
        ],
    )
    (hour,) = await figures(hass, entity, first)
    assert (hour["mean"], hour["min"], hour["max"]) == (60.0, 60.0, 60.0)

    strap.release()
    await wait_for(
        lambda: coordinator.state.counters.get("history_statistics"), timeout=60
    )
    await settle(hass)

    # One row for the hour, now from every second of it.
    (hour,) = await figures(hass, entity, first)
    assert hour["start"] == first
    assert hour["mean"] == pytest.approx(61.5)
    assert (hour["min"], hour["max"]) == (60, 63)


@pytest.mark.parametrize("recorder_config", [{"purge_keep_days": 1}])
async def test_what_is_older_than_the_recorder_keeps_only_gets_its_statistics(
    recorder_mock: Recorder, hass: HomeAssistant, network: SimNetwork, start: Any
) -> None:
    first = a_while_ago(2 * 86400)
    records = [
        record_content(first + second, index=second, heart_rate=60 + second // 900)
        for second in range(HOUR + 5)
    ]
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = in_batches(records)
    coordinator = await start(reading_entry())
    await wait_for(
        lambda: coordinator.state.counters.get("history_statistics"), timeout=60
    )
    await settle(hass)

    entity = sensor(hass, "heart_rate")
    assert [row for row in await kept(hass, entity) if row[0] < first + 2 * HOUR] == []
    assert "history_states" not in coordinator.state.counters
    (hour,) = await figures(hass, entity, first)
    assert hour["mean"] == pytest.approx(61.5)


async def test_with_a_live_heart_rate_only_the_time_without_it_is_filled(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    network: SimNetwork,
    start: Any,
    clock: Any,
) -> None:
    now = int(time.time())
    first = now - 20 * 60
    first -= first % 60
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    coordinator = await start(reading_entry(live_heart_rate=True))
    await wait_for(lambda: coordinator.state.last_sync is not None)
    first_sync = coordinator.state.last_sync
    strap.send_live_heart_rate(72)
    await wait_for(lambda: coordinator.state.heart_rate == 72)
    heard = int(time.time())
    heard -= heard % HEART_RATE_STEP

    # The next transfer brings ten minutes of records from before the strap
    # was heard here, and the records of the ten seconds in which its heart
    # rate arrived live.
    strap.batches = [
        Batch(
            token(600),
            [
                record_content(first + second, index=second, heart_rate=88)
                for second in range(600)
            ],
        ),
        Batch(
            token(601),
            [
                record_content(heard + second, index=700 + second, heart_rate=71)
                for second in range(HEART_RATE_STEP + 1)
            ],
        ),
    ]
    clock.advance(HISTORY_INTERVAL + 1)
    await wait_for(lambda: coordinator.state.last_sync != first_sync, timeout=30)
    await settle(hass)

    rows = await kept(hass, sensor(hass, "heart_rate"))
    # The ten minutes of before, once: the value did not change. Between them
    # and now the strap stored nothing, and the heart rate is not known.
    assert [row for row in rows if row[0] < now - 60] == [
        (first + 9, "88"),
        (first + 599 + HEART_RATE_MAX_AGE, STATE_UNKNOWN),
    ]
    # Of now there is what the strap sent live, and nothing of the records.
    assert [state for at, state in rows if at >= now - 60 and state.isdigit()] == ["72"]
    assert len(strap.acknowledged) == 2


async def test_what_the_strap_said_with_events_while_away_is_in_the_history(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    network: SimNetwork,
    start: Any,
    clock: Any,
) -> None:
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    coordinator = await start(reading_entry())
    await wait_for(lambda: coordinator.state.last_sync is not None)
    worn = entity_id(hass, "binary_sensor", "worn")
    assert state_of(hass, "binary_sensor", "worn") == STATE_ON
    before = len(await kept(hass, worn))

    # The strap goes out of reach for half an hour. In it, the wearer takes
    # it off for five minutes.
    left = int(clock.time())
    del network.devices[STRAP_ADDRESS]
    strap.drop()
    await wait_for(lambda: not coordinator.state.connected)
    await settle(hass)
    assert state_of(hass, "binary_sensor", "worn") == STATE_UNAVAILABLE
    clock.advance(1800)
    off, on = left + 600, left + 900
    strap.batches = [
        Batch(
            TOKEN_A,
            [
                event_content(EventId.WRIST_OFF, off),
                event_content(EventId.WRIST_ON, on),
                record_content(left + 1790),
            ],
        )
    ]
    first_sync = coordinator.state.last_sync
    network.add(strap)
    inject_service_info(hass, STRAP_SERVICE_INFO)
    await wait_for(lambda: coordinator.state.connected)
    await wait_for(lambda: coordinator.state.last_sync != first_sync)
    await settle(hass)

    since = (await kept(hass, worn))[before:]
    # Unavailable when the session ended, as the state machine had it.
    ended, state = since[0]
    assert state == STATE_UNAVAILABLE
    assert abs(ended - left) <= 1
    # Only the coordinator's clock was put ahead: the session that opened
    # again is recorded at the time of the test, right after that. What
    # lies later is from the half hour away.
    past = [row for row in since if row[0] > ended + 1]
    assert [state for _at, state in past] == [
        # It was on the wrist when the session ended, and the strap stored
        # nothing to the contrary until it was taken off.
        STATE_ON,
        STATE_OFF,
        STATE_ON,
    ]
    carried, taken_off, put_on = (at for at, _state in past)
    assert abs(carried - (ended + CARRY_DELAY)) <= 1
    assert (taken_off, put_on) == (off, on)
    # Events that old say nothing about now: the state is what the strap
    # answered when the session opened.
    assert state_of(hass, "binary_sensor", "worn") == STATE_ON


@pytest.mark.parametrize(
    "recorder_config", [{"exclude": {"entity_globs": ["sensor.*_heart_rate"]}}]
)
async def test_an_entity_the_recorder_is_told_to_leave_out_is_left_out(
    recorder_mock: Recorder, hass: HomeAssistant, network: SimNetwork, start: Any
) -> None:
    now = int(time.time())
    _first, records = away_for_forty_minutes(now)
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = in_batches(records)
    coordinator = await start(reading_entry())
    await wait_for(lambda: coordinator.state.last_sync is not None, timeout=60)
    await settle(hass)

    assert await kept(hass, sensor(hass, "heart_rate")) == []
    assert len(await kept(hass, sensor(hass, "skin_temperature"))) >= 39
    assert coordinator.state.counters["history_states"] == 3 + 39 + 39 + 1 + 1 + 1


async def test_a_recorder_that_takes_no_past_state_is_left_alone(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    network: SimNetwork,
    start: Any,
    clock: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    now = int(time.time())
    _first, records = away_for_forty_minutes(now)
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = in_batches(records)
    with (
        patch.object(
            backfill_module,
            "_async_record_past_state",
            side_effect=TypeError("the recorder has changed"),
        ) as record,
        caplog.at_level(logging.ERROR, logger=backfill_module.__name__),
    ):
        coordinator = await start(reading_entry())
        await wait_for(lambda: coordinator.state.last_sync is not None, timeout=60)
        first_sync = coordinator.state.last_sync
        # The next transfer brings more.
        strap.batches = [
            Batch(TOKEN_A, [record_content(now - 30 + second) for second in range(25)])
        ]
        clock.advance(HISTORY_INTERVAL + 1)
        await wait_for(lambda: coordinator.state.last_sync != first_sync)
        await settle(hass)

    # Tried once, said once, and not again.
    assert record.call_count == 1
    assert len([r for r in caplog.records if r.levelno == logging.ERROR]) == 1
    assert "history_states" not in coordinator.state.counters
    # Everything else goes on: the records are read, acknowledged and shown.
    assert coordinator.state.counters["history_records"] == 40 * 60 + 25
    assert state_of(hass, "sensor", "heart_rate") == "62"
    assert len(strap.acknowledged) == 9


async def test_without_a_recorder_the_records_are_read_as_before(
    hass: HomeAssistant, network: SimNetwork, start: Any
) -> None:
    now = int(time.time())
    _first, records = away_for_forty_minutes(now)
    strap = network.add(HistoryStrap(STRAP_ADDRESS))
    strap.batches = in_batches(records)
    coordinator = await start(reading_entry())
    await wait_for(lambda: coordinator.state.last_sync is not None, timeout=60)
    await settle(hass)

    assert "recorder" not in hass.config.components
    assert "history_states" not in coordinator.state.counters
    assert "history_statistics" not in coordinator.state.counters
    assert coordinator.backfill is not None
    assert not coordinator.backfill._waiting
    assert state_of(hass, "sensor", "heart_rate") == "130"


async def test_a_strap_whose_records_stay_on_it_fills_nothing(
    recorder_mock: Recorder, hass: HomeAssistant, network: SimNetwork
) -> None:
    for entry in (
        reading.strap_entry(mode=reading.Mode.STANDALONE),
        reading.strap_entry(mode=reading.Mode.BROADCAST),
    ):
        entry.add_to_hass(hass)
        assert WhoopCoordinator(hass, entry).backfill is None
