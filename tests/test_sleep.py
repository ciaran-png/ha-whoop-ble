"""Tests for the estimate of sleep from the stored records.

The nights are made up (see ``nights.py``): each is built from stretches of
light, deep and REM sleep and of lying awake, so what the estimate should
say of every half minute is known. They test that the module does what it
describes. How it compares with the WHOOP app on a real night is in
docs/sleep-estimate.md.
"""

from collections import Counter
from dataclasses import replace
from itertools import groupby, pairwise
import math
from types import SimpleNamespace

import pytest

from custom_components.whoop_ble.protocol import Generation
from custom_components.whoop_ble.protocol.framing import Packet
from custom_components.whoop_ble.protocol.records import (
    HistoryRecord,
    parse_history_record,
)
from custom_components.whoop_ble.sensor import SENSORS
from custom_components.whoop_ble.sleep import (
    AWAKE,
    DEEP,
    EPOCH_SECONDS,
    LIGHT,
    MAX_EPOCHS,
    REM,
    STAGES,
    Params,
    SleepSummary,
    SleepTracker,
    breathing_rate,
)

from .nights import (
    FULL_NIGHT,
    FULL_NIGHT_ASLEEP_AFTER,
    FULL_NIGHT_MINUTES,
    FULL_NIGHT_UP_AFTER,
    SHORT_NIGHT,
    Phase,
    light,
    lying_still,
    night,
    rem,
    up_and_about,
)
from .sim import load_fixture, record_content

# A night with a quarter of an hour on the feet in the middle of it.
WOKEN_NIGHT = [*FULL_NIGHT[:8], up_and_about(15), *FULL_NIGHT[8:]]

# On a boundary of ten minutes, so that the phases start on whole epochs.
START = 1_800_000_000 - 1_800_000_000 % 600
# How the records reach the tracker: two minutes' worth at a time.
BATCH = 120


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations() -> None:
    """Replace the conftest fixture: these tests need no Home Assistant."""


@pytest.fixture(autouse=True)
def auto_enable_bluetooth() -> None:
    """Replace the conftest fixture: these tests need no Home Assistant."""


@pytest.fixture(autouse=True)
def fail_on_usage_report() -> None:
    """Replace the conftest fixture: these tests need no Home Assistant."""


def tracked(phases: list[Phase], *, batch: int = BATCH) -> SleepTracker:
    """Return a tracker that was given a night the way a strap sends it."""
    tracker = SleepTracker()
    records = night(START, phases)
    for first in range(0, len(records), batch):
        tracker.add_many(records[first : first + batch])
    return tracker


def built(phases: list[Phase]) -> dict[int, str]:
    """Return what each epoch of a made-up night is, by its start."""
    stages: dict[int, str] = {}
    minute = 0.0
    for phase in phases:
        if phase.rest_state == "wake" or phase.movement > 0.05 or phase.beat == 830:
            stage = AWAKE
        else:
            stage = {1150: DEEP, 940: REM}.get(phase.beat, LIGHT)
        for epoch in range(round(phase.minutes * 60 / EPOCH_SECONDS)):
            stages[START + round(minute * 60) + epoch * EPOCH_SECONDS] = stage
        minute += phase.minutes
    return stages


def minute_of(timestamp: int) -> float:
    return (timestamp - START) / 60


# --- A real night, against the WHOOP app --------------------------------------

REAL_NIGHT = load_fixture("whoop5_night.json")
APP = REAL_NIGHT["app"]
APP_STAGES = {"A": AWAKE, "L": LIGHT, "D": DEEP, "R": REM}


def records_of(fixture: dict) -> list[HistoryRecord]:
    """Return a recorded night's records, decoded the way a strap's are."""
    first = fixture["first_second"]
    records = []
    for second, heart_rate, ticks, movement, x, y, z, state, oxygen, skin in fixture[
        "records"
    ]:
        record = parse_history_record(
            Packet(
                Generation.GEN5,
                record_content(
                    first + second,
                    heart_rate=heart_rate,
                    intervals=tuple(ticks),
                    movement=movement,
                    gravity=(x, y, z),
                    rest_state=state,
                    oxygen=oxygen,
                    skin_raw=skin,
                ),
            )
        )
        assert record is not None
        records.append(record)
    return records


def real_night() -> list[HistoryRecord]:
    """Return the first night's records."""
    return records_of(REAL_NIGHT)


def estimate_of(records: list[HistoryRecord]) -> SleepSummary:
    """Return the estimate for a recorded night, fed two minutes at a time."""
    tracker = SleepTracker()
    edge = records[0].timestamp + BATCH
    batch: list[HistoryRecord] = []
    for record in records:
        if record.timestamp >= edge:
            tracker.add_many(batch)
            batch = []
            edge += BATCH
        batch.append(record)
    tracker.add_many(batch)
    # The recording stops ten minutes after the wearer got up.
    assert tracker.last_sleep is None
    tracker.finish()
    summary = tracker.last_sleep
    assert summary is not None
    return summary


@pytest.fixture(scope="module")
def real() -> SleepSummary:
    """Return the estimate for the first night."""
    return estimate_of(real_night())


def against_the_app(summary: SleepSummary) -> list[tuple[str, str]]:
    """Return (the app's stage, the estimate's) for every epoch of either sleep.

    An epoch outside one of the two sleeps counts as awake there.
    """
    theirs = {
        APP["sleep_start"] + position * EPOCH_SECONDS: APP_STAGES[letter]
        for position, letter in enumerate(APP["stages"])
    }
    ours = dict(summary.stages)
    first = min(APP["sleep_start"], summary.start)
    last = max(APP["sleep_end"], summary.end)
    return [
        (theirs.get(start, AWAKE), ours.get(start) or AWAKE)
        for start in range(first - first % EPOCH_SECONDS, last, EPOCH_SECONDS)
    ]


def test_real_night_fixture() -> None:
    assert REAL_NIGHT["columns"] == [
        "second",
        "heart_rate",
        "beat_intervals",
        "movement",
        "gravity_x",
        "gravity_y",
        "gravity_z",
        "rest_state",
        "oxygen",
        "skin_temperature",
    ]
    records = real_night()
    assert len(records) == 27989
    # One for every second, but for four seconds without and three twice.
    steps = Counter(
        after.timestamp - before.timestamp for before, after in pairwise(records)
    )
    assert steps == {1: 27981, 2: 4, 0: 3}
    assert records[-1].timestamp - records[0].timestamp == 27989
    assert Counter(record.rest_state for record in records) == {
        "sleep": 14940,
        "up": 5703,
        "still": 5670,
        "wake": 1676,
    }
    assert Counter(
        record.blood_oxygen for record in records if record.blood_oxygen
    ) == {92: 1, 93: 1, 94: 75, 95: 102, 96: 26, 97: 29, 98: 2}
    # The app's sleep: 405 minutes, half a minute to a letter.
    assert APP["sleep_end"] - APP["sleep_start"] == 405 * 60
    assert len(APP["stages"]) == 810
    # Read off its screen to three quarters of a minute, its bars add up to
    # its own figures to within three minutes.
    read_off = {
        APP_STAGES[letter]: count / 2
        for letter, count in Counter(APP["stages"]).items()
    }
    assert read_off == {AWAKE: 74.0, LIGHT: 189.0, DEEP: 57.5, REM: 84.5}
    assert APP["minutes"] == {AWAKE: 77, LIGHT: 189, DEEP: 56, REM: 83}
    assert APP["hours_of_sleep_minutes"] == 189 + 56 + 83


def test_real_night_start_and_end(real: SleepSummary) -> None:
    """The app: asleep from 01:10 to 07:55."""
    assert real.start == APP["sleep_start"]
    assert real.end == APP["sleep_end"]
    assert real.missing_minutes == 0
    assert real.complete


def test_real_night_minutes_of_each_stage(real: SleepSummary) -> None:
    """The app: 77 awake, 189 light, 56 deep, 83 REM; 5 h 28 min of sleep."""
    assert real.minutes == {AWAKE: 84.5, LIGHT: 202.0, DEEP: 35.0, REM: 83.5}
    assert real.sleep_minutes == 320.5
    for stage in STAGES:
        assert abs(real.minutes[stage] - APP["minutes"][stage]) <= 21
    assert abs(real.minutes[REM] - APP["minutes"][REM]) <= 0.5
    assert abs(real.sleep_minutes - APP["hours_of_sleep_minutes"]) <= 7.5


def test_real_night_figures_that_follow_from_the_stages(real: SleepSummary) -> None:
    """The app: 6 h 45 min in bed, 81 % efficiency, 2 h 19 min restorative, 12 wake events.

    Its own figures follow from its own stages the same way: 328 of 405
    minutes is 81 %, and 56 and 83 minutes make 139.
    """
    assert (
        round(100 * APP["hours_of_sleep_minutes"] / APP["time_in_bed_minutes"])
        == (APP["efficiency_percent"])
    )
    assert APP["minutes"]["deep"] + APP["minutes"]["rem"] == APP["restorative_minutes"]
    assert real.time_in_bed_minutes == APP["time_in_bed_minutes"] == 405
    assert real.efficiency == pytest.approx(79.1, abs=0.05)
    assert real.restorative_minutes == 118.5
    assert real.wake_events == APP["wake_events"] == 12
    assert abs(real.efficiency - APP["efficiency_percent"]) < 1.9
    assert abs(real.restorative_minutes - APP["restorative_minutes"]) <= 20.5


def test_real_night_numbers(real: SleepSummary) -> None:
    """The app: 54 bpm, 49 ms, 16.1 breaths a minute."""
    assert real.resting_heart_rate == pytest.approx(54.6, abs=0.05)
    assert real.hrv_rmssd_ms == pytest.approx(49.3, abs=0.05)
    assert real.respiratory_rate == pytest.approx(16.11, abs=0.01)
    assert abs(real.resting_heart_rate - APP["resting_heart_rate"]) < 0.7
    assert abs(real.hrv_rmssd_ms - APP["heart_rate_variability_ms"]) < 0.3
    assert abs(real.respiratory_rate - APP["respiratory_rate"]) < 0.02
    # The app showed neither of these for the night.
    assert real.blood_oxygen == pytest.approx(95.0, abs=0.05)
    assert real.skin_temperature == pytest.approx(34.86, abs=0.005)


def test_the_resting_heart_rate_sensor_gives_the_whole_number_below(
    real: SleepSummary,
) -> None:
    """54.6 bpm is shown as 54, the app's figure for the night.

    Over the app's own sleep the median is 54.8 on both nights, and the app
    shows 54 for both.
    """
    description = next(d for d in SENSORS if d.key == "resting_heart_rate")
    assert description.value_fn(SimpleNamespace(last_sleep=None)) is None
    assert description.value_fn(SimpleNamespace(last_sleep=real)) == 54
    assert APP["resting_heart_rate"] == 54
    without = replace(real, resting_heart_rate=None)
    assert description.value_fn(SimpleNamespace(last_sleep=without)) is None


def test_real_night_epoch_by_epoch(real: SleepSummary) -> None:
    pairs = against_the_app(real)
    assert len(pairs) == 810
    table = Counter(pairs)
    # Rows: what the app said. Columns: awake, light, deep, REM here.
    assert [[table[app, here] for here in STAGES] for app in STAGES] == [
        [121, 18, 0, 9],
        [18, 321, 13, 26],
        [0, 58, 57, 0],
        [30, 7, 0, 132],
    ]
    agreed = sum(table[stage, stage] for stage in STAGES) / len(pairs)
    assert agreed == pytest.approx(0.779, abs=0.001)
    # Cohen's kappa: agreement beyond what the shares of the stages give.
    by_chance = (
        sum(
            sum(table[stage, here] for here in STAGES)
            * sum(table[app, stage] for app in STAGES)
            for stage in STAGES
        )
        / len(pairs) ** 2
    )
    assert (agreed - by_chance) / (1 - by_chance) == pytest.approx(0.672, abs=0.005)
    # Asleep or awake only.
    same_side = sum(
        count
        for (app, here), count in table.items()
        if (app == AWAKE) == (here == AWAKE)
    )
    assert same_side / len(pairs) == pytest.approx(0.907, abs=0.001)
    # Calling every epoch light would agree less than half the time.
    assert sum(count for (app, _), count in table.items() if app == LIGHT) / len(
        pairs
    ) == pytest.approx(0.467, abs=0.001)


def test_real_night_the_straps_own_flag_agrees_less(real: SleepSummary) -> None:
    """Read as asleep while it says "sleep", against the app's asleep or awake."""
    flags: dict[int, Counter[str | None]] = {}
    for record in real_night():
        epoch = record.timestamp - record.timestamp % EPOCH_SECONDS
        flags.setdefault(epoch, Counter())[record.rest_state] += 1
    theirs = {
        APP["sleep_start"] + position * EPOCH_SECONDS: APP_STAGES[letter]
        for position, letter in enumerate(APP["stages"])
    }
    first = min(APP["sleep_start"], real.start)
    last = max(APP["sleep_end"], real.end)
    epochs = range(first - first % EPOCH_SECONDS, last, EPOCH_SECONDS)
    agreed = sum(
        (theirs.get(start, AWAKE) == AWAKE)
        == (flags[start].most_common(1)[0][0] != "sleep")
        for start in epochs
    )
    assert agreed / len(epochs) == pytest.approx(0.709, abs=0.005)


# --- A second night, without its first two hours ------------------------------

SECOND_NIGHT = load_fixture("whoop5_night_2.json")
SECOND_APP = SECOND_NIGHT["app"]
# The first half minute there are records for.
SECOND_FROM = (
    SECOND_NIGHT["first_second"] - SECOND_NIGHT["first_second"] % EPOCH_SECONDS
)


@pytest.fixture(scope="module")
def second() -> SleepSummary:
    """Return the estimate for the second night."""
    return estimate_of(records_of(SECOND_NIGHT))


def second_app_stages() -> dict[int, str]:
    """Return the app's stage for every half minute of its sleep."""
    return {
        SECOND_APP["sleep_start"] + position * EPOCH_SECONDS: APP_STAGES[letter]
        for position, letter in enumerate(SECOND_APP["stages"])
    }


def test_second_night_fixture() -> None:
    assert SECOND_NIGHT["columns"] == REAL_NIGHT["columns"]
    records = records_of(SECOND_NIGHT)
    assert len(records) == 27844
    # One for every second, but for one second without.
    steps = Counter(
        after.timestamp - before.timestamp for before, after in pairwise(records)
    )
    assert steps == {1: 27842, 2: 1}
    assert Counter(record.rest_state for record in records) == {
        "sleep": 20374,
        "up": 7470,
    }
    # The app's sleep began two hours and four minutes before the records do.
    assert SECOND_FROM - SECOND_APP["sleep_start"] == 7440
    assert len(SECOND_APP["stages"]) == 1170


def test_second_night_app_figures_follow_from_its_stages() -> None:
    """The app: 8 h 42 min of 9 h 45 min asleep, 89 % efficiency, 3 h 58 min
    restorative, 87 % of the 10 h 1 min it says were needed."""
    app = SECOND_APP
    assert sum(app["minutes"].values()) == app["time_in_bed_minutes"] == 585
    assert (
        app["time_in_bed_minutes"] - app["minutes"]["awake"]
        == (app["hours_of_sleep_minutes"])
    )
    assert (
        round(100 * app["hours_of_sleep_minutes"] / app["time_in_bed_minutes"])
        == (app["efficiency_percent"])
    )
    assert app["minutes"]["deep"] + app["minutes"]["rem"] == app["restorative_minutes"]
    assert (
        round(100 * app["hours_of_sleep_minutes"] / app["sleep_needed_minutes"])
        == (app["hours_vs_needed_percent"])
    )
    # Its sleep screen draws ten stretches awake of its 23 wake events: the
    # short ones are narrower than a pixel there.
    drawn = sum(1 for letter, _ in groupby(app["stages"]) if letter == "A")
    assert (drawn, app["wake_events"]) == (10, 23)


def test_second_night_start_and_end(second: SleepSummary) -> None:
    """The app: asleep from 23:10 to 08:55. The records begin at 01:14."""
    assert second.start == SECOND_FROM
    assert second.end == SECOND_APP["sleep_end"]
    assert second.missing_minutes == 0
    assert second.complete


def test_second_night_minutes_of_each_stage(second: SleepSummary) -> None:
    """The app, from 01:14 on: 52.5 awake, 230.5 light, 28.5 deep, 149.5 REM."""
    theirs = Counter(
        stage for start, stage in second_app_stages().items() if start >= SECOND_FROM
    )
    assert {stage: theirs[stage] / 2 for stage in STAGES} == {
        AWAKE: 52.5,
        LIGHT: 230.5,
        DEEP: 28.5,
        REM: 149.5,
    }
    assert second.minutes == {AWAKE: 63.5, LIGHT: 229.5, DEEP: 23.5, REM: 144.5}
    assert second.sleep_minutes == 397.5
    assert second.time_in_bed_minutes == 461.0
    assert second.efficiency == pytest.approx(86.2, abs=0.05)
    assert second.restorative_minutes == 168.0
    assert second.wake_events == 13
    # Eleven minutes more awake than the app's, one less light, five less
    # deep and five less REM.
    assert second.minutes[AWAKE] - theirs[AWAKE] / 2 == 11
    assert second.minutes[LIGHT] - theirs[LIGHT] / 2 == -1
    assert second.minutes[DEEP] - theirs[DEEP] / 2 == -5
    assert second.minutes[REM] - theirs[REM] / 2 == -5


def test_second_night_numbers(second: SleepSummary) -> None:
    """The app: 54 bpm, 46 ms, 15.0 breaths a minute, for the whole night."""
    assert second.resting_heart_rate == pytest.approx(52.0, abs=0.05)
    assert second.hrv_rmssd_ms == pytest.approx(45.6, abs=0.05)
    assert second.respiratory_rate == pytest.approx(15.27, abs=0.01)
    # The heart rate was higher in the two hours that are missing here.
    assert abs(second.resting_heart_rate - SECOND_APP["resting_heart_rate"]) < 2.1
    assert abs(second.hrv_rmssd_ms - SECOND_APP["heart_rate_variability_ms"]) < 0.4
    assert abs(second.respiratory_rate - SECOND_APP["respiratory_rate"]) < 0.3
    assert second.blood_oxygen == pytest.approx(95.7, abs=0.05)
    assert second.skin_temperature == pytest.approx(33.56, abs=0.005)


def test_second_night_epoch_by_epoch(second: SleepSummary) -> None:
    """Every half minute from the first record to the later of the two ends."""
    theirs = second_app_stages()
    ours = dict(second.stages)
    last = max(SECOND_APP["sleep_end"], second.end)
    pairs = [
        (theirs.get(start, AWAKE), ours.get(start) or AWAKE)
        for start in range(SECOND_FROM, last, EPOCH_SECONDS)
    ]
    assert len(pairs) == 922
    table = Counter(pairs)
    # Rows: what the app said. Columns: awake, light, deep, REM here.
    assert [[table[app, here] for here in STAGES] for app in STAGES] == [
        [66, 29, 0, 10],
        [25, 361, 6, 69],
        [0, 16, 41, 0],
        [36, 53, 0, 210],
    ]
    agreed = sum(table[stage, stage] for stage in STAGES) / len(pairs)
    assert agreed == pytest.approx(0.735, abs=0.001)
    by_chance = (
        sum(
            sum(table[stage, here] for here in STAGES)
            * sum(table[app, stage] for app in STAGES)
            for stage in STAGES
        )
        / len(pairs) ** 2
    )
    assert (agreed - by_chance) / (1 - by_chance) == pytest.approx(0.580, abs=0.005)
    same_side = sum(
        count
        for (app, here), count in table.items()
        if (app == AWAKE) == (here == AWAKE)
    )
    assert same_side / len(pairs) == pytest.approx(0.892, abs=0.001)


# --- A whole night -----------------------------------------------------------


def test_a_night_is_found_from_falling_asleep_to_getting_up() -> None:
    summary = tracked(FULL_NIGHT).last_sleep
    assert summary is not None
    assert summary.complete
    # The strap's flag said "sleep" half an hour after the wearer fell
    # asleep. The start is put where the heart rate had come down, two
    # minutes before the made-up wearer fell asleep, and from there on the
    # next five-minute mark: the minute the wearer fell asleep.
    assert minute_of(summary.start) == FULL_NIGHT_ASLEEP_AFTER
    assert minute_of(summary.end) == FULL_NIGHT_UP_AFTER
    assert summary.time_in_bed_minutes == 390.0
    assert summary.missing_minutes == 0


def test_a_night_is_staged_as_it_was_built() -> None:
    summary = tracked(FULL_NIGHT).last_sleep
    assert summary is not None
    truth = built(FULL_NIGHT)
    pairs = Counter((truth[start], stage) for start, stage in summary.stages)
    right = sum(count for (was, said), count in pairs.items() if was == said)
    assert len(summary.stages) == 780
    assert right / len(summary.stages) == pytest.approx(0.947, abs=0.001)
    # Where it is wrong, it is at the joins: a stage is judged over five and
    # a half minutes, so a change shows a few epochs early or late.
    assert pairs == {
        (AWAKE, AWAKE): 19,
        (AWAKE, REM): 1,
        (DEEP, DEEP): 162,
        (DEEP, LIGHT): 18,
        (LIGHT, LIGHT): 378,
        (LIGHT, REM): 22,
        (REM, REM): 180,
    }
    assert summary.minutes == {AWAKE: 9.5, LIGHT: 198.0, DEEP: 81.0, REM: 101.5}
    for stage in STAGES:
        assert summary.minutes[stage] == pytest.approx(
            FULL_NIGHT_MINUTES[stage], abs=12
        )
    assert summary.sleep_minutes == 380.5


def test_the_numbers_of_a_night() -> None:
    summary = tracked(FULL_NIGHT).last_sleep
    assert summary is not None
    # Light sleep, the most of the night, beats every 1030 ms.
    assert summary.resting_heart_rate == 58.0
    # In deep sleep the made-up heart swings 60 ms either way with a breath
    # of four seconds: successive beats 1.15 s apart differ by 67 ms RMS.
    assert summary.hrv_rmssd_ms == pytest.approx(66.6, abs=0.1)
    # That breath, fifteen a minute.
    assert summary.respiratory_rate == pytest.approx(15.0, abs=0.01)
    # Readings of 95 to 97, most of them 96.
    assert summary.blood_oxygen == pytest.approx(96.06, abs=0.01)
    # 34.5 degrees, and warmer in deep sleep.
    assert summary.skin_temperature == pytest.approx(34.65, abs=0.01)


def test_the_stage_shown_trails_the_records_by_three_and_a_half_minutes() -> None:
    tracker = SleepTracker()
    records = night(START, FULL_NIGHT)
    shown: dict[int, str | None] = {}
    for first in range(0, len(records), BATCH):
        tracker.add_many(records[first : first + BATCH])
        shown[(first + BATCH) // 60] = tracker.current_stage
    # Nothing until the strap's flag has said "sleep" for twenty minutes:
    # it first said so 75 minutes in.
    assert {shown[minute] for minute in range(2, 96, 2)} == {None}
    assert shown[96] == LIGHT
    # Deep sleep from minute 95 to 135, REM from 155 to 175.
    assert {shown[minute] for minute in range(104, 136, 2)} == {DEEP}
    assert {shown[minute] for minute in range(162, 178, 2)} == {REM}
    # Awake in bed from minute 285 to 295.
    assert {shown[minute] for minute in range(290, 298, 2)} == {AWAKE}
    assert shown[304] == LIGHT
    # Up at minute 435: awake, until the period closes twenty minutes on.
    assert {shown[minute] for minute in range(440, 456, 2)} == {AWAKE}
    assert {shown[minute] for minute in range(458, 466, 2)} == {None}
    assert tracker.sleep_in_progress is None
    assert tracker.last_sleep is not None


def test_a_period_is_open_until_the_wearer_has_been_up_for_twenty_minutes() -> None:
    tracker = SleepTracker()
    records = night(START, FULL_NIGHT)
    up = FULL_NIGHT_UP_AFTER * 60
    tracker.add_many(records[: up + 19 * 60])
    assert tracker.last_sleep is None
    running = tracker.sleep_in_progress
    assert running is not None
    assert not running.complete
    assert minute_of(running.end) == FULL_NIGHT_UP_AFTER

    tracker.add_many(records[up + 19 * 60 : up + 21 * 60])
    assert tracker.sleep_in_progress is None
    finished = tracker.last_sleep
    assert finished is not None
    # While it goes on a sleep starts where it was found to: 43 minutes in.
    # Once it is over it starts on the five-minute mark after that.
    assert minute_of(running.start) == 43.0
    assert minute_of(finished.start) == 45.0
    assert finished.end == running.end
    assert finished.stages == running.stages[4:]
    assert finished.minutes[LIGHT] == running.minutes[LIGHT] - 2


def test_finish_closes_a_period_that_is_open() -> None:
    tracker = SleepTracker()
    tracker.add_many(night(START, FULL_NIGHT[:-1]))
    assert tracker.last_sleep is None
    tracker.finish()
    summary = tracker.last_sleep
    assert summary is not None
    assert summary.complete
    assert minute_of(summary.end) == FULL_NIGHT_UP_AFTER


# --- How records arrive ------------------------------------------------------


@pytest.mark.parametrize("batch", [1, 37, 3600, 100_000])
def test_a_night_reads_the_same_however_it_is_cut_into_batches(batch: int) -> None:
    assert tracked(FULL_NIGHT, batch=batch).last_sleep == tracked(FULL_NIGHT).last_sleep


def test_a_batch_sent_twice_counts_once() -> None:
    once = SleepTracker()
    twice = SleepTracker()
    records = night(START, SHORT_NIGHT)
    for first in range(0, len(records), BATCH):
        batch = records[first : first + BATCH]
        once.add_many(batch)
        twice.add_many(batch)
        twice.add_many(batch)
    assert twice.last_sleep == once.last_sleep
    assert once.last_sleep is not None


def test_records_that_come_late_are_folded_in_where_they_belong() -> None:
    records = night(START, SHORT_NIGHT)
    tracker = SleepTracker()
    # The second half hour arrives after everything else.
    tracker.add_many(records[:1800])
    tracker.add_many(records[3600:])
    tracker.add_many(records[1800:3600])
    in_order = tracked(SHORT_NIGHT).last_sleep
    late = tracker.last_sleep
    assert late is not None
    assert in_order is not None
    assert (late.start, late.end, late.minutes) == (
        in_order.start,
        in_order.end,
        in_order.minutes,
    )


def test_hours_without_records_end_a_period() -> None:
    records = night(START, FULL_NIGHT)
    # Three hours are missing from minute 180 on, in the middle of the night.
    tracker = SleepTracker()
    tracker.add_many(records[: 180 * 60])
    tracker.add_many(records[360 * 60 :])
    first, second = tracker._periods()
    assert first.complete
    assert minute_of(first.start) == 45.0
    assert minute_of(first.end) == 180.0
    # What follows the gap is a sleep of its own, from where it resumes.
    assert second.complete
    assert minute_of(second.start) == 360.0
    assert minute_of(second.end) == FULL_NIGHT_UP_AFTER
    assert tracker.last_sleep == second


def test_minutes_without_records_are_counted_as_missing() -> None:
    records = night(START, FULL_NIGHT)
    tracker = SleepTracker()
    tracker.add_many(records[: 200 * 60])
    tracker.add_many(records[210 * 60 :])
    summary = tracker.last_sleep
    assert summary is not None
    assert summary.missing_minutes == 10.0
    assert sum(summary.minutes.values()) + summary.missing_minutes == 390.0
    assert [stage for start, stage in summary.stages if stage is None] == [None] * 20


def test_memory_is_bounded() -> None:
    tracker = SleepTracker()
    for day in range(3):
        tracker.add_many(night(START + day * 86400, FULL_NIGHT))
    assert len(tracker._epochs) <= MAX_EPOCHS
    assert MAX_EPOCHS * EPOCH_SECONDS == 36 * 3600
    # The newest night is whole.
    summary = tracker.last_sleep
    assert summary is not None
    assert summary.start == START + 2 * 86400 + 45 * 60
    assert summary.minutes == {AWAKE: 9.5, LIGHT: 198.0, DEEP: 81.0, REM: 101.5}


@pytest.mark.parametrize("nap", [FULL_NIGHT, WOKEN_NIGHT])
def test_a_sleep_does_not_shrink_as_its_beginning_is_forgotten(
    nap: list[Phase],
) -> None:
    """A day and a half after it began, the memory lets go of its first part."""
    tracker = SleepTracker()
    records = night(START, [*nap, up_and_about(36 * 60)])
    seen: list[SleepSummary | None] = []
    for first in range(0, len(records), 600):
        tracker.add_many(records[first : first + 600])
        summary = tracker.last_sleep
        if not seen or summary != seen[-1]:
            seen.append(summary)
    # Nothing, the night, and nothing again once part of it is gone.
    assert [summary is None for summary in seen] == [True, False, True]


@pytest.mark.parametrize(
    ("missing_before", "awake", "missing_after"),
    [(0, 18, 12), (0, 19, 19), (19, 19, 19)],
)
def test_a_sleep_with_a_hole_in_it_does_not_shrink_either(
    missing_before: int, awake: int, missing_after: int
) -> None:
    """Up, and without records, each for under twenty minutes: one sleep."""
    before = FULL_NIGHT[:8]
    hole = [
        up_and_about(missing_before),
        up_and_about(awake),
        up_and_about(missing_after),
    ]
    records = night(START, [*before, *hole, *FULL_NIGHT[8:], up_and_about(36 * 60)])
    first = START + round(sum(phase.minutes for phase in before) * 60)
    back = first + 60 * missing_before
    gone = back + 60 * awake
    records = [
        record
        for record in records
        if not first <= record.timestamp < back
        and not gone <= record.timestamp < gone + 60 * missing_after
    ]
    tracker = SleepTracker()
    seen: list[SleepSummary | None] = []
    for position in range(0, len(records), 600):
        tracker.add_many(records[position : position + 600])
        summary = tracker.last_sleep
        if not seen or summary != seen[-1]:
            seen.append(summary)
    assert [summary is None for summary in seen] == [True, False, True]


def test_a_sleep_after_one_that_is_forgotten_stays_whole() -> None:
    """Only the sleep whose beginning is gone goes, not the one after it."""
    records = night(
        START, [*FULL_NIGHT, up_and_about(30), *SHORT_NIGHT, up_and_about(37 * 60)]
    )
    tracker = SleepTracker()
    seen: list[SleepSummary | None] = []
    for position in range(0, len(records), 600):
        tracker.add_many(records[position : position + 600])
        summary = tracker.last_sleep
        if not seen or summary != seen[-1]:
            seen.append(summary)
    assert [summary is None for summary in seen] == [True, False, False, True]


def test_a_strap_taken_off_on_waking_up_ends_the_sleep() -> None:
    """Off the wrist a strap stores no records: none will say ``wake``."""
    records = night(START, FULL_NIGHT[:-1])
    tracker = SleepTracker()
    tracker.add_many(records)
    woke = records[-1].timestamp
    tracker.nothing_until(woke + 19 * 60)
    assert tracker.last_sleep is None
    assert tracker.current_stage is not None
    tracker.nothing_until(woke + 22 * 60)
    assert tracker.current_stage is None
    summary = tracker.last_sleep
    assert summary is not None
    assert minute_of(summary.end) == FULL_NIGHT_UP_AFTER


# --- What there is not enough for --------------------------------------------


def test_an_empty_tracker_has_nothing() -> None:
    tracker = SleepTracker()
    assert tracker.current_stage is None
    assert tracker.last_sleep is None
    assert tracker.sleep_in_progress is None
    tracker.finish()
    assert tracker.last_sleep is None


def test_a_day_on_the_feet_is_no_sleep() -> None:
    tracker = tracked([up_and_about(120), lying_still(30), up_and_about(60)])
    assert tracker.current_stage is None
    assert tracker.last_sleep is None


def test_under_twenty_minutes_of_sleep_are_not_a_period() -> None:
    assert tracked([lying_still(10), light(19), up_and_about(30)]).last_sleep is None
    summary = tracked([lying_still(10), light(21), up_and_about(30)]).last_sleep
    assert summary is not None
    # From one five-minute mark to the next: minute 10 to minute 30.
    assert summary.minutes[LIGHT] == 20.0
    assert summary.time_in_bed_minutes == 20.0


def test_records_without_a_rest_state_give_no_sleep() -> None:
    tracker = SleepTracker()
    tracker.add_many(
        replace(record, rest_state=None) for record in night(START, FULL_NIGHT)
    )
    tracker.finish()
    assert tracker.last_sleep is None


def test_without_beat_intervals_there_is_only_awake_and_light() -> None:
    """A generation 5 strap sends intervals; this is what remains without."""
    tracker = SleepTracker()
    tracker.add_many(
        replace(record, rr_intervals_ms=()) for record in night(START, FULL_NIGHT)
    )
    summary = tracker.last_sleep
    assert summary is not None
    assert summary.minutes[DEEP] == 0
    assert summary.minutes[REM] == 0
    assert summary.minutes[AWAKE] == 9.5
    assert summary.minutes[LIGHT] == 380.5
    assert summary.hrv_rmssd_ms is None
    assert summary.respiratory_rate is None
    # The heart rate, the blood oxygen and the skin temperature are there.
    assert summary.resting_heart_rate == 58.0
    assert summary.blood_oxygen == pytest.approx(96.06, abs=0.01)


def test_a_short_sleep_has_no_rem_before_its_time() -> None:
    """REM is not looked for in the first three quarters of an hour."""
    early = tracked([lying_still(10), light(10), rem(30), light(10), up_and_about(30)])
    summary = early.last_sleep
    assert summary is not None
    assert summary.minutes[REM] == 0
    late = tracked([lying_still(10), light(50), rem(30), light(10), up_and_about(30)])
    summary = late.last_sleep
    assert summary is not None
    assert summary.minutes[REM] == pytest.approx(30, abs=6)


def test_the_thresholds_are_the_documented_ones() -> None:
    assert Params() == Params(
        move_g=0.05,
        turn_g=0.15,
        window=5,
        awake_move=0.6,
        awake_some=0.45,
        awake_heart_rate=0.30,
        rem_ratio=2.0,
        rem_heart_rate=0.10,
        rem_latency_minutes=45.0,
        deep_ratio=1.5,
        deep_steadiness=1.6,
        steady_window=2,
        deep_settle=6,
        deep_warming=0.08,
        warm_window=20,
        smooth=2,
        onset_minutes=5.0,
        onset_drop=0.10,
        end_wake_minutes=20.0,
        min_sleep_minutes=20.0,
    )


def test_a_stricter_threshold_for_deep_sleep_finds_less_of_it() -> None:
    """The made-up deep sleep sits at 0.64, well under the threshold."""
    records = night(START, FULL_NIGHT)
    for ratio, minutes in ((1.5, 81.0), (0.7, 75.0), (0.5, 0.0)):
        tracker = SleepTracker(Params(deep_ratio=ratio))
        tracker.add_many(records)
        summary = tracker.last_sleep
        assert summary is not None
        assert summary.minutes[DEEP] == minutes


def test_deep_sleep_needs_a_wrist_that_warms() -> None:
    """The made-up wrist warms by 0.04 degrees a minute in deep sleep. With a
    skin temperature that does not move nothing is deep. With none at all
    there is nothing to go by, and the warming is not asked for."""
    records = night(START, FULL_NIGHT)
    flat = [replace(record, skin_temperature_c=34.5) for record in records]
    without = [replace(record, skin_temperature_c=None) for record in records]
    for given, warming, minutes in (
        (records, 0.08, 81.0),
        (flat, 0.08, 0.0),
        (without, 0.08, 84.0),
        (flat, 0.0, 84.0),
    ):
        tracker = SleepTracker(Params(deep_warming=warming))
        tracker.add_many(given)
        summary = tracker.last_sleep
        assert summary is not None
        assert summary.minutes[DEEP] == minutes


def test_deep_sleep_needs_a_steady_heart_rate() -> None:
    """The made-up heart rate does not move within a stage. One that goes up
    and down by three beats from second to second is not steady enough."""
    records = [
        replace(record, heart_rate=record.heart_rate + (3 if index % 2 else -3))
        for index, record in enumerate(night(START, FULL_NIGHT))
    ]
    for spread, minutes in ((1.6, 0.0), (2.9, 0.0), (3.1, 81.0)):
        tracker = SleepTracker(Params(deep_steadiness=spread))
        tracker.add_many(records)
        summary = tracker.last_sleep
        assert summary is not None
        assert summary.minutes[DEEP] == minutes


# --- Breathing ---------------------------------------------------------------


def beats_with_breath(breaths_a_minute: float, minutes: float = 5) -> list[int]:
    """Return beat intervals that swing with a breath of the given rate."""
    beats: list[int] = []
    clock = 0.0
    while clock < minutes * 60:
        interval = 1000 + 40 * math.sin(2 * math.pi * clock * breaths_a_minute / 60)
        beats.append(round(interval))
        clock += interval / 1000
    return beats


@pytest.mark.parametrize("rate", [10.0, 12.0, 14.5, 16.1, 18.0, 21.0, 23.0])
def test_breathing_rate_is_the_rhythm_of_the_beat_intervals(rate: float) -> None:
    assert breathing_rate(beats_with_breath(rate)) == pytest.approx(rate, abs=0.15)


def test_a_heart_that_beats_evenly_shows_no_breath() -> None:
    assert breathing_rate([1000] * 300) is None


def test_the_strongest_rhythm_in_the_band_is_taken_whatever_lies_outside_it() -> None:
    """A breath of eight a minute is read as its overtone at sixteen."""
    assert breathing_rate(beats_with_breath(8.0)) == pytest.approx(16.0, abs=0.2)


def test_breathing_rate_needs_a_minute_of_beats() -> None:
    assert breathing_rate([]) is None
    assert breathing_rate(beats_with_breath(15, minutes=0.9)) is None
    assert breathing_rate(beats_with_breath(15, minutes=1.2)) == pytest.approx(
        15, abs=0.3
    )


def test_stray_beats_do_not_move_the_breathing_rate() -> None:
    beats = beats_with_breath(15)
    for position in range(20, len(beats), 60):
        beats[position] = 1900
    assert breathing_rate(beats) == pytest.approx(15, abs=0.5)


# --- Keeping a night ---------------------------------------------------------


def test_a_summary_is_stored_without_its_epochs_and_read_back() -> None:
    summary = tracked(FULL_NIGHT).last_sleep
    assert summary is not None
    stored = summary.as_dict()
    assert set(stored) == {
        "start",
        "end",
        "minutes",
        "missing_minutes",
        "resting_heart_rate",
        "hrv_rmssd_ms",
        "respiratory_rate",
        "blood_oxygen",
        "skin_temperature",
        "wake_events",
    }
    assert SleepSummary.from_dict(stored) == replace(summary, stages=())


@pytest.mark.parametrize(
    "stored",
    [
        None,
        [],
        "night",
        {},
        {"start": 10, "end": 20},
        {"start": 20, "end": 10, "minutes": dict.fromkeys(STAGES, 1.0)},
        {"start": "10", "end": 20, "minutes": dict.fromkeys(STAGES, 1.0)},
        {"start": 10, "end": 20, "minutes": {AWAKE: 1.0, LIGHT: 2.0, DEEP: 3.0}},
        {"start": 10, "end": 20, "minutes": dict.fromkeys(STAGES, "1")},
    ],
)
def test_what_is_not_a_stored_summary_is_not_read(stored: object) -> None:
    assert SleepSummary.from_dict(stored) is None


def test_a_stored_summary_may_lack_its_optional_numbers() -> None:
    summary = SleepSummary.from_dict(
        {"start": 600, "end": 6000, "minutes": dict.fromkeys(STAGES, 22)}
    )
    assert summary == SleepSummary(
        start=600,
        end=6000,
        complete=True,
        minutes=dict.fromkeys(STAGES, 22.0),
        missing_minutes=0.0,
        resting_heart_rate=None,
        hrv_rmssd_ms=None,
        respiratory_rate=None,
        blood_oxygen=None,
        skin_temperature=None,
    )
    assert summary.sleep_minutes == 66.0
    assert summary.time_in_bed_minutes == 90.0
