"""Tests for the estimate of sleep from the stored records.

Four nights are real: a strap's records, beside what the WHOOP app showed. The
others are made up (see ``nights.py``): each is built from stretches of light,
deep and REM sleep and of lying awake, so what the estimate should say of
every half minute is known. How the estimate compares with the app on all the
nights it was checked against is in docs/sleep-estimate.md.
"""

from collections import Counter
from collections.abc import Iterable
from dataclasses import replace
from itertools import groupby, pairwise
import json
import math
from pathlib import Path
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
    BREATH_BLOCK_EPOCHS,
    DEEP,
    EPOCH_SECONDS,
    LIGHT,
    MAX_EPOCHS,
    REM,
    STAGES,
    WEIGHTS,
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
    deep,
    light,
    lying_still,
    night,
    rem,
    stirring,
    up_and_about,
)
from .sim import load_fixture, record_content

# A night with a quarter of an hour on the feet in the middle of it.
WOKEN_NIGHT = [*FULL_NIGHT[:8], up_and_about(15), *FULL_NIGHT[8:]]
# And one with three quarters of an hour.
BROKEN_NIGHT = [*FULL_NIGHT[:8], up_and_about(45), *FULL_NIGHT[8:]]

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


def tracked(
    phases: list[Phase], *, batch: int = BATCH, params: Params | None = None
) -> SleepTracker:
    """Return a tracker that was given a night the way a strap sends it."""
    tracker = SleepTracker(params)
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
            stage = {1090: DEEP, 940: REM}.get(phase.beat, LIGHT)
        for epoch in range(round(phase.minutes * 60 / EPOCH_SECONDS)):
            stages[START + round(minute * 60) + epoch * EPOCH_SECONDS] = stage
        minute += phase.minutes
    return stages


def minute_of(timestamp: int) -> float:
    return (timestamp - START) / 60


def length_of(phases: list[Phase]) -> float:
    return sum(phase.minutes for phase in phases)


def last_of(phases: list[Phase], **kwargs: object) -> SleepSummary:
    """Return the last sleep of a made-up night."""
    summary = tracked(phases, **kwargs).last_sleep  # type: ignore[arg-type]
    assert summary is not None
    return summary


# --- A real night, against the WHOOP app --------------------------------------

REAL_NIGHT = load_fixture("whoop5_night.json")
APP = REAL_NIGHT["app"]
APP_STAGES = {"A": AWAKE, "L": LIGHT, "D": DEEP, "R": REM}


def records_of(fixture: dict) -> list[HistoryRecord]:
    """Return a recorded night's records, decoded the way a strap's are.

    Not every recording holds blood oxygen and skin temperature.
    """
    records = []
    for row in fixture["records"]:
        values = dict(zip(fixture["columns"], row, strict=True))
        record = parse_history_record(
            Packet(
                Generation.GEN5,
                record_content(
                    fixture["first_second"] + values["second"],
                    heart_rate=values["heart_rate"],
                    intervals=tuple(values["beat_intervals"]),
                    movement=values["movement"],
                    gravity=(
                        values["gravity_x"],
                        values["gravity_y"],
                        values["gravity_z"],
                    ),
                    rest_state=values["rest_state"],
                    oxygen=values.get("oxygen", 0),
                    skin_raw=values.get("skin_temperature", 0),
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
    # Each recording stops within about ten minutes of the end of the sleep.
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
    """The app: asleep from 01:10 to 07:55. Here from 01:07:30 to 07:55:30."""
    assert real.start - APP["sleep_start"] == -150
    assert real.end - APP["sleep_end"] == 30
    assert real.missing_minutes == 0
    assert real.complete


def test_real_night_minutes_of_each_stage(real: SleepSummary) -> None:
    """The app: 77 awake, 189 light, 56 deep, 83 REM; 5 h 28 min of sleep."""
    assert real.minutes == {AWAKE: 68.0, LIGHT: 191.0, DEEP: 56.5, REM: 92.5}
    assert real.sleep_minutes == 340.0
    for stage in STAGES:
        assert abs(real.minutes[stage] - APP["minutes"][stage]) < 10
    assert abs(real.sleep_minutes - APP["hours_of_sleep_minutes"]) <= 12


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
    assert APP["time_in_bed_minutes"] == 405
    assert real.time_in_bed_minutes == 408.0
    assert real.efficiency == pytest.approx(83.3, abs=0.05)
    assert real.restorative_minutes == 149.0
    assert abs(real.efficiency - APP["efficiency_percent"]) < 2.4
    assert abs(real.restorative_minutes - APP["restorative_minutes"]) <= 10
    assert real.wake_events == APP["wake_events"] == 12


def test_real_night_numbers(real: SleepSummary) -> None:
    """The app: 54 bpm, 49 ms, 16.1 breaths a minute."""
    assert real.resting_heart_rate == pytest.approx(55.0, abs=0.05)
    assert real.hrv_rmssd_ms == pytest.approx(48.9, abs=0.05)
    assert real.respiratory_rate == pytest.approx(15.33, abs=0.01)
    assert abs(real.resting_heart_rate - APP["resting_heart_rate"]) < 1.1
    assert abs(real.hrv_rmssd_ms - APP["heart_rate_variability_ms"]) < 0.1
    assert abs(real.respiratory_rate - APP["respiratory_rate"]) < 0.8
    # The app showed neither of these for the night.
    assert real.blood_oxygen == pytest.approx(95.0, abs=0.05)
    assert real.skin_temperature == pytest.approx(34.84, abs=0.005)


def test_the_resting_heart_rate_sensor_gives_the_whole_number_below(
    real: SleepSummary,
) -> None:
    """As the app does it: 54.9 bpm is shown as 54, and this night's 55.03 as 55."""
    description = next(d for d in SENSORS if d.key == "resting_heart_rate")
    assert description.value_fn(SimpleNamespace(last_sleep=None)) is None
    just_below = replace(real, resting_heart_rate=54.9)
    assert description.value_fn(SimpleNamespace(last_sleep=just_below)) == 54
    assert description.value_fn(SimpleNamespace(last_sleep=real)) == 55
    assert APP["resting_heart_rate"] == 54
    without = replace(real, resting_heart_rate=None)
    assert description.value_fn(SimpleNamespace(last_sleep=without)) is None


def test_real_night_epoch_by_epoch(real: SleepSummary) -> None:
    pairs = against_the_app(real)
    assert len(pairs) == 816
    table = Counter(pairs)
    # Rows: what the app said. Columns: awake, light, deep, REM here.
    assert [[table[app, here] for here in STAGES] for app in STAGES] == [
        [101, 20, 0, 33],
        [35, 315, 28, 0],
        [0, 30, 85, 0],
        [0, 17, 0, 152],
    ]
    agreed = sum(table[stage, stage] for stage in STAGES) / len(pairs)
    assert agreed == pytest.approx(0.800, abs=0.001)
    # Cohen's kappa: agreement beyond what the shares of the stages give.
    by_chance = (
        sum(
            sum(table[stage, here] for here in STAGES)
            * sum(table[app, stage] for app in STAGES)
            for stage in STAGES
        )
        / len(pairs) ** 2
    )
    assert (agreed - by_chance) / (1 - by_chance) == pytest.approx(0.709, abs=0.005)
    # Asleep or awake only.
    same_side = sum(
        count
        for (app, here), count in table.items()
        if (app == AWAKE) == (here == AWAKE)
    )
    assert same_side / len(pairs) == pytest.approx(0.892, abs=0.001)
    # Calling every epoch light would agree less than half the time.
    assert sum(count for (app, _), count in table.items() if app == LIGHT) / len(
        pairs
    ) == pytest.approx(0.463, abs=0.001)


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
    assert second.end - SECOND_APP["sleep_end"] == 30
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
    assert second.minutes == {AWAKE: 42.0, LIGHT: 219.5, DEEP: 56.5, REM: 143.5}
    assert second.sleep_minutes == 419.5
    assert second.time_in_bed_minutes == 461.5
    assert second.efficiency == pytest.approx(90.9, abs=0.05)
    assert second.restorative_minutes == 200.0
    # The app counted 23 over the whole night, two hours longer.
    assert second.wake_events == 25
    # Ten minutes less awake than the app's, and twice its deep sleep: most of
    # that night's was in the hours that are missing here, and the ranks look
    # for as much of it in what is left.
    assert second.minutes[AWAKE] - theirs[AWAKE] / 2 == -10.5
    assert second.minutes[LIGHT] - theirs[LIGHT] / 2 == -11
    assert second.minutes[DEEP] - theirs[DEEP] / 2 == 28
    assert second.minutes[REM] - theirs[REM] / 2 == -6


def test_second_night_numbers(second: SleepSummary) -> None:
    """The app: 54 bpm, 46 ms, 15.0 breaths a minute, for the whole night."""
    assert second.resting_heart_rate == pytest.approx(52.1, abs=0.05)
    assert second.hrv_rmssd_ms == pytest.approx(50.4, abs=0.05)
    assert second.respiratory_rate == pytest.approx(14.88, abs=0.01)
    # The heart rate was higher in the two hours that are missing here.
    assert abs(second.resting_heart_rate - SECOND_APP["resting_heart_rate"]) < 2.1
    assert abs(second.hrv_rmssd_ms - SECOND_APP["heart_rate_variability_ms"]) < 4.5
    assert abs(second.respiratory_rate - SECOND_APP["respiratory_rate"]) < 0.2
    assert second.blood_oxygen == pytest.approx(95.7, abs=0.05)
    assert second.skin_temperature == pytest.approx(33.55, abs=0.005)


def second_against_the_app(summary: SleepSummary) -> list[tuple[str, str]]:
    """Return (the app's stage, the estimate's) from the first record on."""
    theirs = second_app_stages()
    ours = dict(summary.stages)
    last = max(SECOND_APP["sleep_end"], summary.end)
    return [
        (theirs.get(start, AWAKE), ours.get(start) or AWAKE)
        for start in range(SECOND_FROM, last, EPOCH_SECONDS)
    ]


def test_second_night_epoch_by_epoch(second: SleepSummary) -> None:
    """Every half minute from the first record to the later of the two ends."""
    pairs = second_against_the_app(second)
    assert len(pairs) == 923
    table = Counter(pairs)
    # Rows: what the app said. Columns: awake, light, deep, REM here.
    assert [[table[app, here] for here in STAGES] for app in STAGES] == [
        [68, 25, 2, 11],
        [16, 328, 57, 60],
        [0, 3, 54, 0],
        [0, 83, 0, 216],
    ]
    agreed = sum(table[stage, stage] for stage in STAGES) / len(pairs)
    assert agreed == pytest.approx(0.722, abs=0.001)
    by_chance = (
        sum(
            sum(table[stage, here] for here in STAGES)
            * sum(table[app, stage] for app in STAGES)
            for stage in STAGES
        )
        / len(pairs) ** 2
    )
    assert (agreed - by_chance) / (1 - by_chance) == pytest.approx(0.567, abs=0.005)
    same_side = sum(
        count
        for (app, here), count in table.items()
        if (app == AWAKE) == (here == AWAKE)
    )
    assert same_side / len(pairs) == pytest.approx(0.941, abs=0.001)


# --- Two nights of a second wearer --------------------------------------------

THIRD_NIGHT = load_fixture("whoop5_night_3.json")
FOURTH_NIGHT = load_fixture("whoop5_night_4.json")
OTHER_NIGHTS = [THIRD_NIGHT, FOURTH_NIGHT]
WHICH = pytest.mark.parametrize("which", [0, 1], ids=["third", "fourth"])
# The midnight before their made-up times: 2000-01-01, UTC.
MADE_UP_MIDNIGHT = 946684800


@pytest.fixture(scope="module")
def others() -> list[SleepSummary]:
    """Return the estimates for the second wearer's two nights."""
    return [estimate_of(records_of(fixture)) for fixture in OTHER_NIGHTS]


def beside_the_app(app: dict, summary: SleepSummary) -> list[tuple[str, str]]:
    """Return (the app's stage, the estimate's) for every epoch of either sleep."""
    theirs = {
        app["sleep_start"] + position * EPOCH_SECONDS: APP_STAGES[letter]
        for position, letter in enumerate(app["stages"])
    }
    ours = dict(summary.stages)
    first = min(app["sleep_start"], summary.start)
    last = max(app["sleep_end"], summary.end)
    return [
        (theirs.get(start, AWAKE), ours.get(start) or AWAKE)
        for start in range(first - first % EPOCH_SECONDS, last, EPOCH_SECONDS)
    ]


def agreement(pairs: list[tuple[str, str]]) -> tuple[float, float, float]:
    """Return how often the stages agree, Cohen's kappa, and asleep or awake."""
    table = Counter(pairs)
    agreed = sum(table[stage, stage] for stage in STAGES) / len(pairs)
    by_chance = (
        sum(
            sum(table[stage, here] for here in STAGES)
            * sum(table[app, stage] for app in STAGES)
            for stage in STAGES
        )
        / len(pairs) ** 2
    )
    same_side = sum((app == AWAKE) == (here == AWAKE) for app, here in pairs)
    return agreed, (agreed - by_chance) / (1 - by_chance), same_side / len(pairs)


@WHICH
def test_other_night_fixture(which: int) -> None:
    fixture = OTHER_NIGHTS[which]
    # As the other nights, without blood oxygen and skin temperature.
    assert fixture["columns"] == REAL_NIGHT["columns"][:-2]
    app = fixture["app"]
    assert set(app) == {
        "sleep_start",
        "sleep_end",
        "stages",
        "minutes",
        "hours_of_sleep_minutes",
        "time_in_bed_minutes",
        "efficiency_percent",
        "restorative_minutes",
        "wake_events",
        "heart_rate_variability_ms",
        "resting_heart_rate",
        "respiratory_rate",
    }
    # Its times do not say when the night was: they are on a made-up day, and the
    # first record is less than two minutes after its midnight.
    assert 0 <= fixture["first_second"] - MADE_UP_MIDNIGHT < 120
    records = records_of(fixture)
    assert len(records) == [31979, 25799][which]
    # One for every second, but for two seconds without and one twice.
    steps = Counter(
        after.timestamp - before.timestamp for before, after in pairwise(records)
    )
    assert steps == {1: len(records) - 4, 2: 2, 0: 1}
    # From ten minutes before the app's sleep to ten minutes after it.
    assert app["sleep_start"] - records[0].timestamp == 600
    assert records[-1].timestamp - app["sleep_end"] == 599
    assert (
        Counter(record.rest_state for record in records)
        == [
            {"sleep": 27750, "still": 3000, "wake": 729, "up": 500},
            {"sleep": 24660, "still": 720, "up": 298, "wake": 121},
        ][which]
    )
    assert not any(record.blood_oxygen for record in records)
    assert not any(record.skin_temperature_c for record in records)


@WHICH
def test_other_night_app_figures(which: int) -> None:
    """The app's own figures follow from its own minutes, as on the other nights."""
    app = OTHER_NIGHTS[which]["app"]
    minutes = app["minutes"]
    assert (
        minutes
        == [
            {AWAKE: 63, LIGHT: 245, DEEP: 101, REM: 103},
            {AWAKE: 30, LIGHT: 152, DEEP: 135, REM: 93},
        ][which]
    )
    assert sum(minutes.values()) == app["time_in_bed_minutes"] == [512, 410][which]
    assert sum(minutes.values()) - minutes[AWAKE] == app["hours_of_sleep_minutes"]
    assert minutes[DEEP] + minutes[REM] == app["restorative_minutes"]
    assert (
        round(100 * app["hours_of_sleep_minutes"] / app["time_in_bed_minutes"])
        == (app["efficiency_percent"])
    )
    # Its timeline, half a minute to a letter. On the third night its bars add
    # up to 17 minutes more awake than its own figure.
    assert len(app["stages"]) * EPOCH_SECONDS == app["sleep_end"] - app["sleep_start"]
    read_off = {
        APP_STAGES[letter]: count / 2
        for letter, count in Counter(app["stages"]).items()
    }
    assert (
        read_off
        == [
            {AWAKE: 80.0, LIGHT: 230.5, DEEP: 99.5, REM: 103.0},
            {AWAKE: 36.5, LIGHT: 149.0, DEEP: 135.0, REM: 89.5},
        ][which]
    )


@WHICH
def test_other_night_estimate(which: int, others: list[SleepSummary]) -> None:
    app, summary = OTHER_NIGHTS[which]["app"], others[which]
    assert summary.start - app["sleep_start"] == [480, 240][which]
    assert summary.end - app["sleep_end"] == [-30, 150][which]
    assert summary.complete
    assert summary.missing_minutes == 0
    assert (
        summary.minutes
        == [
            {AWAKE: 72.0, LIGHT: 216.0, DEEP: 90.0, REM: 126.5},
            {AWAKE: 36.0, LIGHT: 156.5, DEEP: 107.0, REM: 109.0},
        ][which]
    )
    assert summary.sleep_minutes == [432.5, 372.5][which]
    assert summary.time_in_bed_minutes == [504.5, 408.5][which]
    assert summary.efficiency == pytest.approx([85.7, 91.2][which], abs=0.05)
    assert summary.wake_events == [23, 12][which]
    assert summary.resting_heart_rate == pytest.approx([52.1, 76.0][which], abs=0.05)
    assert summary.hrv_rmssd_ms == pytest.approx([86.9, 33.6][which], abs=0.05)
    assert summary.respiratory_rate == pytest.approx([13.47, 15.0][which], abs=0.01)
    # What is not in the recording is not made up.
    assert summary.blood_oxygen is None
    assert summary.skin_temperature is None


@WHICH
def test_other_night_epoch_by_epoch(which: int, others: list[SleepSummary]) -> None:
    pairs = beside_the_app(OTHER_NIGHTS[which]["app"], others[which])
    assert len(pairs) == [1026, 825][which]
    table = Counter(pairs)
    # Rows: what the app said. Columns: awake, light, deep, REM here.
    assert [[table[app, here] for here in STAGES] for app in STAGES] == [
        [[76, 50, 1, 33], [45, 332, 15, 69], [3, 32, 164, 0], [37, 18, 0, 151]],
        [[34, 8, 0, 36], [34, 217, 4, 43], [0, 64, 198, 8], [12, 24, 12, 131]],
    ][which]
    agreed, kappa, same_side = agreement(pairs)
    assert agreed == pytest.approx([0.705, 0.703][which], abs=0.001)
    assert kappa == pytest.approx([0.580, 0.583][which], abs=0.001)
    # No better than calling every epoch asleep.
    assert same_side == pytest.approx([0.835, 0.891][which], abs=0.001)
    asleep = sum(app != AWAKE for app, _ in pairs) / len(pairs)
    assert asleep == pytest.approx([0.844, 0.905][which], abs=0.001)


# --- What the documents say of the four nights --------------------------------

SLEEP_ESTIMATE = (Path(__file__).parents[1] / "docs" / "sleep-estimate.md").read_text(
    encoding="utf-8"
)
README = (Path(__file__).parents[1] / "README.md").read_text(encoding="utf-8")


def test_documented_agreement(
    real: SleepSummary, second: SleepSummary, others: list[SleepSummary]
) -> None:
    """The documents give the agreement that the replay of each night gives."""
    results = [
        agreement(against_the_app(real)),
        agreement(second_against_the_app(second)),
        *(
            agreement(beside_the_app(fixture["app"], summary))
            for fixture, summary in zip(OTHER_NIGHTS, others, strict=True)
        ),
    ]
    stages, kappas, same_sides = zip(*results, strict=True)
    assert [round(100 * share) for share in stages] == [80, 72, 70, 70]
    for title, shares in (
        ("The four stages agree", stages),
        ("Asleep or awake agrees", same_sides),
    ):
        cells = " | ".join(f"**{share:.0%}**".replace("%", " %") for share in shares)
        rows = SLEEP_ESTIMATE.split(f"| {title} |")[1].splitlines()
        shipped = next(row for row in rows if row.startswith("| **As shipped** |"))
        assert shipped == f"| **As shipped** | {cells} |"
    cells = " | ".join(f"{kappa:.2f}" for kappa in kappas)
    assert f"| Cohen's kappa | {cells} |" in SLEEP_ESTIMATE
    words = " ".join(README.split())
    first, second_, third, fourth = (round(100 * share) for share in stages)
    assert (
        f"agree with the app's {first} % of the time on the first night and "
        f"{second_} % on the second." in words
    )
    assert f"they agree {third} % and {fourth} %," in words
    counts = [f"{len(fixture['records']):,}" for fixture in OTHER_NIGHTS]
    assert f"two nights of a second wearer, {' and '.join(counts)} records," in words
    # The sentences that give all four as a range.
    lowest, highest = (round(100 * end(stages)) for end in (min, max))
    least, most = (round(100 * end(same_sides)) for end in (min, max))
    assert f"Asleep or awake agrees between {least} and {most} % on the four;" in words
    assert (
        f"agreed with the app's {lowest} to {highest} % of the time, half minute by "
        f"half minute, and asleep or awake {least} to {most} %."
        in " ".join(SLEEP_ESTIMATE.split())
    )


def in_words(difference: float, unit: str, more: str, less: str) -> str:
    """Return a difference as the documents put it."""
    amount = f"{abs(difference):g} {unit}" if unit else f"{abs(difference)}"
    if amount == "0.5 min":
        amount = "half a minute"
    return f"{amount} {more if difference > 0 else less}"


def test_documented_differences_of_the_second_wearer(
    others: list[SleepSummary],
) -> None:
    """Every row of the table of the second wearer's nights is what comes out."""
    rows: dict[str, list[str]] = {}
    for fixture, summary in zip(OTHER_NIGHTS, others, strict=True):
        app = fixture["app"]
        minutes = {
            "Hours of sleep": summary.sleep_minutes - app["hours_of_sleep_minutes"],
            "Awake": summary.minutes[AWAKE] - app["minutes"][AWAKE],
            "Light": summary.minutes[LIGHT] - app["minutes"][LIGHT],
            "Deep": summary.minutes[DEEP] - app["minutes"][DEEP],
            "REM": summary.minutes[REM] - app["minutes"][REM],
        }
        assert summary.resting_heart_rate is not None
        assert summary.hrv_rmssd_ms is not None
        assert summary.respiratory_rate is not None
        for name, words in {
            "Sleep start": in_words(
                (summary.start - app["sleep_start"]) / 60, "min", "later", "earlier"
            ),
            "Sleep end": in_words(
                (summary.end - app["sleep_end"]) / 60, "min", "later", "earlier"
            ),
            **{
                name: in_words(difference, "min", "more", "less")
                for name, difference in minutes.items()
            },
            **{
                name: f"{abs(difference):.1f} {unit} {'more' if difference > 0 else 'less'}"
                for name, unit, difference in (
                    (
                        "Resting heart rate",
                        "bpm",
                        summary.resting_heart_rate - app["resting_heart_rate"],
                    ),
                    (
                        "Heart rate variability",
                        "ms",
                        summary.hrv_rmssd_ms - app["heart_rate_variability_ms"],
                    ),
                    (
                        "Respiratory rate",
                        "a minute",
                        summary.respiratory_rate - app["respiratory_rate"],
                    ),
                    (
                        "Efficiency",
                        "points",
                        summary.efficiency - app["efficiency_percent"],
                    ),
                )
            },
            "Wake events": in_words(
                summary.wake_events - app["wake_events"], "", "more", "fewer"
            ),
        }.items():
            rows.setdefault(name, []).append(words)
    for name, cells in rows.items():
        assert f"| {name} | {' | '.join(cells)} |" in SLEEP_ESTIMATE, (name, cells)
    first, second_ = (cell.removesuffix(" min less") for cell in rows["Hours of sleep"])
    assert (
        f"with the hours of sleep {first} and {second_} minutes under the app's."
        in " ".join(README.split())
    )
    found = []
    for fixture, summary in zip(OTHER_NIGHTS, others, strict=True):
        pairs = beside_the_app(fixture["app"], summary)
        for stage in (LIGHT, DEEP, REM):
            here = [ours for theirs, ours in pairs if theirs == stage]
            found.append(round(100 * here.count(stage) / len(here)))
    assert (
        f"light, deep and REM were each found {min(found)} to {max(found)} % of the time"
        in " ".join(SLEEP_ESTIMATE.split())
    )


# --- A whole night -----------------------------------------------------------


def test_a_night_is_found_from_falling_asleep_to_getting_up() -> None:
    summary = last_of(FULL_NIGHT)
    assert summary.complete
    # The strap's flag said "sleep" half an hour after the wearer fell
    # asleep. The start is put where the heart rate, over five minutes, had
    # come down by a tenth: two of those five are before the made-up wearer
    # fell asleep.
    assert minute_of(summary.start) == FULL_NIGHT_ASLEEP_AFTER - 2
    assert minute_of(summary.end) == FULL_NIGHT_UP_AFTER
    assert summary.time_in_bed_minutes == 392.0
    assert summary.missing_minutes == 0


def test_a_night_is_staged_as_it_was_built() -> None:
    summary = last_of(FULL_NIGHT)
    truth = built(FULL_NIGHT)
    pairs = Counter((truth[start], stage) for start, stage in summary.stages)
    right = sum(count for (was, said), count in pairs.items() if was == said)
    assert len(summary.stages) == 784
    assert right / len(summary.stages) == pytest.approx(0.911, abs=0.001)
    # Where it is wrong, it is at the joins: a stage is judged over five and
    # a half minutes, so a change shows a few epochs early or late.
    assert pairs == {
        (AWAKE, AWAKE): 20,
        (AWAKE, LIGHT): 4,
        (DEEP, DEEP): 149,
        (DEEP, LIGHT): 31,
        (LIGHT, AWAKE): 5,
        (LIGHT, LIGHT): 370,
        (LIGHT, REM): 25,
        (REM, AWAKE): 5,
        (REM, REM): 175,
    }
    assert summary.minutes == {AWAKE: 15.0, LIGHT: 202.5, DEEP: 74.5, REM: 100.0}
    for stage in STAGES:
        assert summary.minutes[stage] == pytest.approx(
            FULL_NIGHT_MINUTES[stage], abs=16
        )
    assert summary.sleep_minutes == 377.0
    assert summary.wake_events == 1


def test_the_numbers_of_a_night() -> None:
    summary = last_of(FULL_NIGHT)
    # Light sleep, the most of the night, beats every 1030 ms.
    assert summary.resting_heart_rate == pytest.approx(58.3, abs=0.1)
    # The last two hours are light and REM for the most part. Their heart
    # swings 20 ms either way with a breath of four seconds: successive beats
    # 1.03 s apart differ by 20.5 ms RMS, and the slow swing adds a little.
    assert summary.hrv_rmssd_ms == pytest.approx(20.7, abs=0.1)
    # That breath, fifteen a minute.
    assert summary.respiratory_rate == pytest.approx(15.0, abs=0.02)
    # Readings of 95 to 97, most of them 96.
    assert summary.blood_oxygen == pytest.approx(96.06, abs=0.01)
    # 34.5 degrees, and 35.5 in deep sleep.
    assert summary.skin_temperature == pytest.approx(34.74, abs=0.01)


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
    assert {shown[minute] for minute in range(102, 138, 2)} == {DEEP}
    assert {shown[minute] for minute in range(158, 182, 2)} == {REM}
    # Awake in bed from minute 285 to 295.
    assert {shown[minute] for minute in range(288, 302, 2)} == {AWAKE}
    assert shown[302] == LIGHT
    # Up at minute 435: awake, until the period closes twenty minutes on.
    assert {shown[minute] for minute in range(438, 456, 2)} == {AWAKE}
    assert {shown[minute] for minute in range(456, 466, 2)} == {None}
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
    # While it goes on it ends with the last epoch judged asleep. Those just
    # before getting up have the getting up in their window.
    assert minute_of(running.end) == FULL_NIGHT_UP_AFTER - 2.5

    tracker.add_many(records[up + 19 * 60 : up + 21 * 60])
    assert tracker.sleep_in_progress is None
    finished = tracker.last_sleep
    assert finished is not None
    assert finished.start == running.start
    assert minute_of(finished.end) == FULL_NIGHT_UP_AFTER
    assert finished.stages[: len(running.stages)] == running.stages


def test_finish_closes_a_period_that_is_open() -> None:
    tracker = SleepTracker()
    tracker.add_many(night(START, FULL_NIGHT[:-1]))
    assert tracker.last_sleep is None
    tracker.finish()
    summary = tracker.last_sleep
    assert summary is not None
    assert summary.complete
    assert minute_of(summary.end) == FULL_NIGHT_UP_AFTER


# --- Where a sleep starts and ends -------------------------------------------


@pytest.mark.parametrize("minutes", [20, 80, 140])
def test_lying_awake_before_sleep_is_not_part_of_it(minutes: float) -> None:
    """The strap says ``still``; the heart has not come down."""
    phases = [up_and_about(20), lying_still(minutes), *FULL_NIGHT[3:]]
    summary = last_of(phases)
    assert minute_of(summary.start) == 20 + minutes - 2
    assert summary.time_in_bed_minutes == 392.0


def test_an_hour_awake_with_a_heart_that_has_settled_is_mostly_left_out() -> None:
    """Down by a tenth, but not to what it is asleep: 45 minutes at most count."""
    settled = replace(lying_still(90), beat=800)
    phases = [up_and_about(20), replace(lying_still(5), beat=700), settled]
    summary = last_of([*phases, *FULL_NIGHT[3:]])
    asleep = length_of(phases)
    assert asleep - 45 <= minute_of(summary.start) <= asleep - 35
    without = last_of([*phases, *FULL_NIGHT[3:]], params=Params(calming_minutes=600))
    assert minute_of(without.start) < 30


def test_a_heart_that_does_not_come_down_leaves_the_start_to_the_strap() -> None:
    """Then a sleep starts where the strap's flag first says ``sleep``."""
    phases = [
        replace(phase, beat=1030, wobble=2.0) if phase.beat == 830 else phase
        for phase in FULL_NIGHT
    ]
    assert minute_of(last_of(phases).start) == 75


def test_a_sleep_ends_where_the_movement_of_getting_up_begins() -> None:
    """The strap's flag may say ``sleep`` for minutes more."""
    rising = replace(stirring(6), rest_state="sleep")
    summary = last_of([*FULL_NIGHT[:-1], rising, FULL_NIGHT[-1]])
    assert minute_of(summary.end) == FULL_NIGHT_UP_AFTER
    # A wearer who moves and lies still again before the end is not up yet.
    summary = last_of([*FULL_NIGHT[:-1], rising, light(5), FULL_NIGHT[-1]])
    assert minute_of(summary.end) == FULL_NIGHT_UP_AFTER + 11


@pytest.mark.parametrize(
    "last",
    [[light(45, "up")], [up_and_about(5), light(40, "still")]],
    ids=["stirred", "to the bathroom"],
)
def test_sleep_after_the_straps_last_sleep_counts(last: list[Phase]) -> None:
    """Asleep again after a stirring, the strap may not say so for an hour."""
    night_until_then = [*FULL_NIGHT[:12], stirring(5)]
    summary = last_of([*night_until_then, *last, up_and_about(30)])
    up_from = length_of([*night_until_then, *last])
    assert minute_of(summary.end) == up_from
    shorter = last_of([*night_until_then, up_and_about(30)])
    assert summary.sleep_minutes == pytest.approx(
        shorter.sleep_minutes + last[-1].minutes, abs=8
    )


@pytest.mark.parametrize("up", [10, 25])
def test_sitting_still_after_getting_up_is_not_sleep(up: int) -> None:
    """At a desk for hours, on "still" and with little movement."""
    phases = [*FULL_NIGHT[:-1], up_and_about(up), lying_still(180), up_and_about(30)]
    records = night(START, phases)
    tracker = SleepTracker()
    got_up = FULL_NIGHT_UP_AFTER * 60
    tracker.add_many(records[:got_up])
    whole = last_of(FULL_NIGHT)
    shown = []
    for first in range(got_up, len(records), BATCH):
        tracker.add_many(records[first : first + BATCH])
        minutes_since = (first + BATCH - got_up) / 60
        # The stage is that of three and a half minutes ago.
        if minutes_since > 6:
            shown.append(tracker.current_stage)
        # The night is given within the hour, however long the wearer sits.
        if minutes_since > 62:
            assert tracker.last_sleep == whole
    assert set(shown) == {AWAKE, None}
    assert shown.count(AWAKE) < 30


@pytest.mark.parametrize("which", ["REAL_NIGHT", "SECOND_NIGHT"])
def test_sitting_still_after_a_night_does_not_change_its_stages(which: str) -> None:
    """What follows the strap's last "sleep" has no part in the night's ranks."""
    records = records_of(globals()[which])
    last = max(r.timestamp for r in records if r.rest_state == "sleep")
    tracker = SleepTracker()
    tracker.add_many([r for r in records if r.timestamp <= last])
    still = night(last + 1, [lying_still(55)])
    seen = []
    for first in range(0, len(still), 600):
        tracker.add_many(still[first : first + 600])
        summary = tracker.sleep_in_progress
        assert summary is not None
        seen.append(summary.stages)
    assert len(seen[0]) > 800
    assert seen == [seen[0]] * 6


@pytest.mark.parametrize("stop", [0, 5])
def test_asleep_in_a_car_the_small_movement_is_not_getting_up(stop: int) -> None:
    """Nor is it if the car stands still for a while."""
    phases = [
        lying_still(10),
        replace(light(45), movement=0.07),
        light(stop),
        replace(light(60), movement=0.07),
        up_and_about(30),
    ]
    summary = last_of(phases)
    assert minute_of(summary.end) == 115 + stop
    assert summary.time_in_bed_minutes == 105.0 + stop


@pytest.mark.parametrize("minutes", [10, 30, 45])
def test_up_in_the_night_is_awake_in_one_sleep(minutes: float) -> None:
    summary = last_of([*FULL_NIGHT[:8], up_and_about(minutes), *FULL_NIGHT[8:]])
    assert minute_of(summary.start) == FULL_NIGHT_ASLEEP_AFTER - 2
    assert minute_of(summary.end) == FULL_NIGHT_UP_AFTER + minutes
    up_from = START + round(length_of(FULL_NIGHT[:8]) * 60)
    during = {
        stage
        for start, stage in summary.stages
        if up_from <= start < up_from + minutes * 60
    }
    assert during == {AWAKE}
    assert summary.minutes[AWAKE] == pytest.approx(15 + minutes, abs=6)
    assert summary.wake_events == 2


def test_an_hour_up_or_more_makes_the_rest_another_sleep() -> None:
    tracker = tracked([*FULL_NIGHT[:8], up_and_about(75), *FULL_NIGHT[8:]])
    first, second = tracker._periods()
    assert minute_of(first.start) == FULL_NIGHT_ASLEEP_AFTER - 2
    assert minute_of(first.end) == length_of(FULL_NIGHT[:8])
    assert minute_of(second.start) == length_of(FULL_NIGHT[:8]) + 75
    assert minute_of(second.end) == FULL_NIGHT_UP_AFTER + 75
    assert first.complete
    assert second.complete
    assert tracker.last_sleep == second


def test_an_hour_in_a_chair_in_the_night_is_awake_in_one_sleep() -> None:
    """The strap says "still" there, and the heart rate looks like REM."""
    chair = [up_and_about(10), lying_still(60)]
    summary = last_of([*FULL_NIGHT[:8], *chair, *FULL_NIGHT[8:]])
    usual = last_of(FULL_NIGHT)
    assert summary.start == usual.start
    assert minute_of(summary.end) == FULL_NIGHT_UP_AFTER + 70
    assert summary.minutes[AWAKE] == pytest.approx(usual.minutes[AWAKE] + 70, abs=6)
    for stage in (LIGHT, DEEP, REM):
        assert summary.minutes[stage] == pytest.approx(usual.minutes[stage], abs=6)


def test_up_twice_in_a_night_is_one_sleep() -> None:
    """The strap was slow to say "sleep" for the short one in between."""
    between = [up_and_about(35), light(30, "still"), light(12), up_and_about(35)]
    phases = [*FULL_NIGHT[:8], *between, *FULL_NIGHT[8:]]
    (summary,) = tracked(phases)._periods()
    assert summary.start == last_of(FULL_NIGHT).start
    assert minute_of(summary.end) == FULL_NIGHT_UP_AFTER + length_of(between)
    # By itself the short one is not a sleep, and does not lengthen the first.
    early = [*FULL_NIGHT[:8], *between]
    (first,) = tracked(early)._periods()
    assert minute_of(first.end) == length_of(FULL_NIGHT[:8])


def test_a_short_sleep_does_not_bridge_more_than_an_hour_up() -> None:
    """It is too short to count, and came too late to belong to the night."""
    between = [up_and_about(65), light(10), up_and_about(25)]
    phases = [*FULL_NIGHT[:8], *between, *FULL_NIGHT[8:]]
    first, second = tracked(phases)._periods()
    assert minute_of(first.end) == length_of(FULL_NIGHT[:8])
    assert minute_of(second.start) == length_of([*FULL_NIGHT[:8], *between])


def test_restless_for_an_hour_and_a_half_is_one_sleep() -> None:
    """In bed all along, but the strap now and then says "wake"."""
    tossing = [up_and_about(10), lying_still(20), up_and_about(10), lying_still(25)]
    tossing += [up_and_about(5), lying_still(20)]
    phases = [*FULL_NIGHT[:8], *tossing, *FULL_NIGHT[8:]]
    (summary,) = tracked(phases)._periods()
    assert summary.start == last_of(FULL_NIGHT).start
    assert summary.minutes[AWAKE] >= length_of(tossing)


def test_up_for_longer_than_the_strap_had_said_sleep_is_one_sleep() -> None:
    """It can take most of an hour to say so, and the wearer slept meanwhile."""
    start = [up_and_about(20), lying_still(15), light(40, "still"), light(22)]
    trip = [up_and_about(35), lying_still(5)]
    phases = [*start, *trip, *FULL_NIGHT[3:]]
    (summary,) = tracked(phases)._periods()
    assert minute_of(summary.start) < 40
    assert minute_of(summary.end) == length_of(phases[:-1])
    awake = last_of(FULL_NIGHT).minutes[AWAKE] + 40
    assert summary.minutes[AWAKE] == pytest.approx(awake, abs=5)


def test_a_doze_on_the_sofa_is_no_part_of_the_night() -> None:
    """The wearer was up for longer after it than it was long."""
    evening = [up_and_about(20), lying_still(15), light(30), up_and_about(50)]
    phases = [*evening, *FULL_NIGHT[2:]]
    doze, asleep = tracked(phases)._periods()
    assert minute_of(doze.end) == 65
    assert minute_of(asleep.start) == length_of(evening) + 20 - 2
    assert minute_of(asleep.end) == length_of(phases[:-1])


def test_a_nap_after_a_morning_at_a_desk_is_another_sleep() -> None:
    """Up for half an hour, but asleep again only after three."""
    morning = [up_and_about(25), lying_still(150)]
    phases = [*FULL_NIGHT[:-1], *morning, light(30), up_and_about(30)]
    first, nap = tracked(phases)._periods()
    whole = last_of(FULL_NIGHT)
    assert (first.start, first.end) == (whole.start, whole.end)
    assert first.minutes == whole.minutes
    assert minute_of(nap.end) == length_of(phases[:-1])
    assert minute_of(nap.start) > FULL_NIGHT_UP_AFTER + 120


def test_asleep_again_within_the_hour_the_sleep_goes_on() -> None:
    """The first part is a sleep of its own until it turns out not to be."""
    records = night(START, [*FULL_NIGHT[:8], up_and_about(40), *FULL_NIGHT[8:]])
    up_from = round(length_of(FULL_NIGHT[:8]) * 60)
    tracker = SleepTracker()
    tracker.add_many(records[: up_from + 39 * 60])
    part = tracker.last_sleep
    assert part is not None
    assert minute_of(part.end) == length_of(FULL_NIGHT[:8])
    assert tracker.current_stage is None
    # Asleep again for a little over twenty minutes.
    tracker.add_many(records[up_from + 39 * 60 : up_from + 62 * 60])
    assert tracker.last_sleep is None
    assert tracker.current_stage == LIGHT
    running = tracker.sleep_in_progress
    assert running is not None
    assert running.start == part.start
    tracker.add_many(records[up_from + 62 * 60 :])
    whole = tracker.last_sleep
    assert whole is not None
    assert (whole.start, minute_of(whole.end)) == (part.start, FULL_NIGHT_UP_AFTER + 40)


def test_what_the_strap_calls_wake_is_awake() -> None:
    """However still the wearer, and however slow the heart."""
    phases = [*FULL_NIGHT[:4], light(20), replace(deep(15), rest_state="wake")]
    phases += FULL_NIGHT[6:]
    summary = last_of(phases)
    woken = START + 95 * 60
    stages = [
        stage for start, stage in summary.stages if woken <= start < woken + 15 * 60
    ]
    assert stages == [AWAKE] * 30


def test_a_minute_and_a_half_of_stirring_is_a_wake_event() -> None:
    """The likeliest run of stages passes over so short a stretch."""

    def restless(minutes: float) -> list[Phase]:
        moving = replace(light(minutes), movement=0.2)
        between = [light(12), moving, light(12), moving, light(12)]
        return [*FULL_NIGHT[:8], *between, *FULL_NIGHT[9:]]

    assert last_of(restless(1)).wake_events == 1
    assert last_of(restless(1.5)).wake_events == 3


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
    # A quarter of an hour arrives after everything else, and after the sleep
    # was worked out without it.
    tracker.add_many(records[: 45 * 60])
    tracker.add_many(records[60 * 60 :])
    without = tracker.last_sleep
    assert without is not None
    assert without.missing_minutes == 15.0
    tracker.add_many(records[45 * 60 : 60 * 60])
    in_order = last_of(SHORT_NIGHT)
    late = tracker.last_sleep
    assert late is not None
    assert (late.start, late.end, late.minutes) == (
        in_order.start,
        in_order.end,
        in_order.minutes,
    )
    # The beats of the last two minutes that came late are counted once
    # something newer closes their block.
    later = records[-1].timestamp + 60 * BREATH_BLOCK_EPOCHS
    tracker.add(replace(records[-1], timestamp=later))
    assert tracker.last_sleep is not None
    assert tracker.last_sleep.respiratory_rate == pytest.approx(
        in_order.respiratory_rate, abs=0.001
    )


def test_a_sleep_that_is_over_is_worked_out_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Records come every two minutes, all day long."""
    tracker = SleepTracker()
    records = night(START, FULL_NIGHT)
    tracker.add_many(records[:-300])
    finished = tracker.last_sleep
    assert finished is not None
    worked_out = []
    summarise = tracker._summarise
    monkeypatch.setattr(
        tracker,
        "_summarise",
        lambda period: worked_out.append(period) or summarise(period),
    )
    tracker.add_many(records[-300:])
    assert tracker.last_sleep is finished
    assert worked_out == []


def test_hours_without_records_end_a_period() -> None:
    records = night(START, FULL_NIGHT)
    # Three hours are missing from minute 180 on, in the middle of the night.
    tracker = SleepTracker()
    tracker.add_many(records[: 180 * 60])
    tracker.add_many(records[360 * 60 :])
    first, second = tracker._periods()
    assert first.complete
    assert minute_of(first.start) == 43.0
    assert minute_of(first.end) == 180.0
    # What follows the gap is a sleep of its own, from where it resumes.
    assert second.complete
    assert minute_of(second.start) == 360.0
    assert minute_of(second.end) == FULL_NIGHT_UP_AFTER
    assert tracker.last_sleep == second


@pytest.mark.parametrize("minutes", [10, 25, 45])
def test_minutes_without_records_are_counted_as_missing(minutes: int) -> None:
    """The strap off for a while, on a charger say: one sleep all the same."""
    records = night(START, FULL_NIGHT)
    tracker = SleepTracker()
    tracker.add_many(records[: 180 * 60])
    tracker.add_many(records[(180 + minutes) * 60 :])
    summary = tracker.last_sleep
    assert summary is not None
    assert summary.missing_minutes == minutes
    assert sum(summary.minutes.values()) + minutes == summary.time_in_bed_minutes
    assert summary.time_in_bed_minutes == 392.0
    unknown = [stage for start, stage in summary.stages if stage is None]
    assert len(unknown) == 2 * minutes
    # What was not recorded counts as time in bed, not as sleep.
    assert summary.sleep_minutes == pytest.approx(377 - minutes, abs=3)


def test_memory_is_bounded() -> None:
    tracker = SleepTracker()
    for day in range(3):
        tracker.add_many(night(START + day * 86400, FULL_NIGHT))
    assert len(tracker._epochs) <= MAX_EPOCHS
    assert MAX_EPOCHS * EPOCH_SECONDS == 36 * 3600
    # The newest night is whole.
    summary = tracker.last_sleep
    assert summary is not None
    assert summary.start == START + 2 * 86400 + 43 * 60
    assert summary.minutes == {AWAKE: 15.0, LIGHT: 202.5, DEEP: 74.5, REM: 100.0}


@pytest.mark.parametrize("nap", [FULL_NIGHT, WOKEN_NIGHT, BROKEN_NIGHT])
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
    # Nothing, the night, and nothing again once part of it is gone. A night
    # broken in two is its first part, and nothing, before it is whole.
    assert [summary is None for summary in seen] == (
        [True, False, True, False, True] if nap is BROKEN_NIGHT else [True, False, True]
    )
    whole = last_of(nap)
    assert seen[-2] == whole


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


def test_a_sleep_does_not_shrink_when_only_getting_up_is_left_of_its_first_part() -> (
    None
):
    """The strap said "up" for half an hour there, and "wake" for longer."""
    phases = [
        up_and_about(30),
        light(150),
        replace(rem(30), rest_state="up"),
        up_and_about(35),
        *FULL_NIGHT[1:-1],
        up_and_about(36 * 60),
    ]
    tracker = SleepTracker()
    records = night(START, phases)
    seen: list[SleepSummary | None] = []
    for position in range(0, len(records), 600):
        tracker.add_many(records[position : position + 600])
        summary = tracker.last_sleep
        if not seen or summary != seen[-1]:
            seen.append(summary)
    # The first part, nothing while the second goes on, and the whole of it.
    assert [summary is None for summary in seen] == [True, False, True, False, True]
    assert seen[3] is not None
    assert minute_of(seen[3].start) == 30
    assert minute_of(seen[3].end) == length_of(phases[:-1])


def test_a_sleep_after_one_that_is_forgotten_stays_whole() -> None:
    """Only the sleep whose beginning is gone goes, not the one after it."""
    records = night(
        START, [*FULL_NIGHT, up_and_about(45), *SHORT_NIGHT, up_and_about(37 * 60)]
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


@pytest.mark.parametrize("ahead", [10, 37, 48, 24 * 400])
def test_records_of_a_clock_that_was_ahead_are_let_go(ahead: int) -> None:
    """Next to them, all that the strap sends afterwards could be too old."""
    tracker = SleepTracker()
    tracker.add_many(night(START + ahead * 3600, [light(40)]))
    tracker.nothing_until(START + ahead * 3600 + 40 * 60)
    assert tracker.sleep_in_progress is not None
    assert tracker.newest == START + ahead * 3600 + 40 * 60 - 30
    # The clock is put right.
    tracker.forget_after(START)
    assert tracker.sleep_in_progress is None
    assert tracker.newest < START
    records = night(START, FULL_NIGHT)
    for first in range(0, len(records), BATCH):
        tracker.add_many(records[first : first + BATCH])
        tracker.nothing_until(records[first].timestamp + BATCH)
        if first == 200 * 60:
            assert tracker.current_stage == LIGHT
            assert tracker.last_sleep is None
    assert tracker.last_sleep == last_of(FULL_NIGHT)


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
    # And the two minutes in which the heart was coming down.
    assert summary.minutes == {AWAKE: 0.0, LIGHT: 23.0, DEEP: 0.0, REM: 0.0}
    assert summary.time_in_bed_minutes == 23.0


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
    assert summary.minutes == {AWAKE: 15.0, LIGHT: 377.0, DEEP: 0.0, REM: 0.0}
    assert summary.hrv_rmssd_ms is None
    assert summary.respiratory_rate is None
    # The heart rate, the blood oxygen and the skin temperature are there.
    assert summary.resting_heart_rate == pytest.approx(58.3, abs=0.1)
    assert summary.blood_oxygen == pytest.approx(96.06, abs=0.01)


def test_records_without_movement_still_give_a_night() -> None:
    tracker = SleepTracker()
    tracker.add_many(
        replace(record, movement_g=None) for record in night(START, FULL_NIGHT)
    )
    summary = tracker.last_sleep
    assert summary is not None
    assert minute_of(summary.start) == FULL_NIGHT_ASLEEP_AFTER - 2
    assert minute_of(summary.end) == FULL_NIGHT_UP_AFTER
    assert summary.minutes[REM] == pytest.approx(90, abs=20)
    assert summary.minutes[AWAKE] == pytest.approx(10, abs=10)


def test_records_without_a_heart_rate_give_no_resting_heart_rate() -> None:
    tracker = SleepTracker()
    tracker.add_many(
        replace(record, heart_rate=0) for record in night(START, FULL_NIGHT)
    )
    summary = tracker.last_sleep
    assert summary is not None
    # Nothing shows when the heart slowed: from the strap's own "sleep" on.
    assert minute_of(summary.start) == 75
    assert minute_of(summary.end) == FULL_NIGHT_UP_AFTER
    assert summary.resting_heart_rate is None
    assert summary.hrv_rmssd_ms == pytest.approx(20.7, abs=0.1)


# --- How the stages are told apart -------------------------------------------


@pytest.mark.parametrize("faster", [1.0, 1.35])
def test_a_night_is_judged_by_the_wearers_own_values(faster: float) -> None:
    """A heart that beats a third faster all night gives the same stages."""
    records = [
        replace(record, heart_rate=round(record.heart_rate * faster))
        for record in night(START, FULL_NIGHT)
    ]
    tracker = SleepTracker()
    tracker.add_many(records)
    summary = tracker.last_sleep
    assert summary is not None
    usual = last_of(FULL_NIGHT)
    assert (summary.start, summary.end) == (usual.start, usual.end)
    for stage in STAGES:
        assert summary.minutes[stage] == pytest.approx(usual.minutes[stage], abs=2)
    assert summary.resting_heart_rate == pytest.approx(58.3 * faster, abs=0.6)


@pytest.mark.parametrize("hours", [1, 3])
def test_a_long_evening_at_rest_does_not_shift_the_stages(hours: int) -> None:
    """In front of a screen the strap says "still" as it does in bed."""
    usual, summary = (
        last_of([*FULL_NIGHT[:2], lying_still(minutes), *FULL_NIGHT[3:]])
        for minutes in (35, 35 + 60 * hours)
    )
    assert summary.start == usual.start + hours * 3600
    for stage in STAGES:
        assert summary.minutes[stage] == pytest.approx(usual.minutes[stage], abs=1)


def test_a_nap_that_is_deep_nearly_all_the_way_stays_so() -> None:
    """By its ranks alone it would be shared out among all the stages."""
    nap = [lying_still(10), light(6), deep(60), light(4), up_and_about(30)]
    summary = last_of(nap)
    assert summary.minutes[DEEP] == pytest.approx(60, abs=3)
    by_ranks_alone = last_of(nap, params=Params(full_minutes=1.0))
    assert by_ranks_alone.minutes[DEEP] < 45


def test_a_sleep_does_not_begin_with_rem() -> None:
    """There is none in the first three quarters of an hour."""
    early = [lying_still(10), light(10), rem(30), light(30), up_and_about(30)]
    assert last_of(early).minutes[REM] == 0
    late = [lying_still(10), light(50), rem(30), light(10), up_and_about(30)]
    assert last_of(late).minutes[REM] == pytest.approx(30, abs=6)
    allowed = last_of(early, params=Params(rem_latency_minutes=1.0))
    assert allowed.minutes[REM] == pytest.approx(30, abs=8)


@pytest.mark.parametrize("rest_state", ["sleep", "up"])
def test_records_that_begin_in_the_middle_of_a_sleep_may_begin_with_rem(
    rest_state: str,
) -> None:
    """The strap says "up" only in a sleep, or after one."""
    records = night(
        START,
        [
            *FULL_NIGHT[:7],
            replace(FULL_NIGHT[7], rest_state=rest_state),
            *FULL_NIGHT[8:],
        ],
    )
    tracker = SleepTracker()
    # From the first of the REM on, asleep since long before.
    tracker.add_many(records[155 * 60 :])
    summary = tracker.last_sleep
    assert summary is not None
    assert minute_of(summary.start) == 155
    assert summary.stages[0][1] == REM
    # With the wearer seen awake just before, the same sleep has just begun.
    woken = [up_and_about(30), *FULL_NIGHT[7:]]
    summary = last_of(woken)
    assert minute_of(summary.start) == 30
    assert summary.stages[0][1] != REM


def variability_with(changed: Iterable[range], phases: list[Phase]) -> float:
    """Return the figure with every other interval 40 ms longer in those minutes."""
    minutes = {minute for some in changed for minute in some}
    tracker = SleepTracker()
    tracker.add_many(
        replace(
            record,
            rr_intervals_ms=tuple(
                value + 40 * (position % 2) for value in record.rr_intervals_ms
            ),
        )
        if position // 60 in minutes
        else record
        for position, record in enumerate(night(START, phases))
    )
    summary = tracker.last_sleep
    assert summary is not None
    assert summary.hrv_rmssd_ms is not None
    return summary.hrv_rmssd_ms


def test_heart_rate_variability_is_that_of_the_last_light_and_deep_sleep() -> None:
    usual = variability_with([], FULL_NIGHT)
    # Two hours of light and deep sleep, and a block of five minutes: from
    # minute 230 on, but for half an hour and forty minutes of REM.
    assert variability_with([range(228)], FULL_NIGHT) == usual
    assert variability_with([range(258, 283), range(378, 412)], FULL_NIGHT) == usual
    changed = [range(235, 255), range(298, 375), range(415, 435)]
    assert variability_with(changed, FULL_NIGHT) > usual + 10


def test_an_hour_awake_in_bed_does_not_change_heart_rate_variability() -> None:
    """The strap goes on saying "sleep", and the beats are far more even."""
    awake = replace(lying_still(60, "sleep"), fast=5)
    lingering = [*FULL_NIGHT[:-1], awake, FULL_NIGHT[-1]]
    assert variability_with([], lingering) == pytest.approx(
        variability_with([], FULL_NIGHT), abs=0.5
    )


def test_the_settings_are_the_documented_ones() -> None:
    params = Params()
    assert params == Params(
        move_g=0.05,
        turn_g=0.15,
        full_minutes=360.0,
        stay=0.9,
        rem_latency_minutes=45.0,
        quiet_minutes=5.0,
        quiet_share=0.6,
        onset_drop=0.10,
        calm_share=0.90,
        calming_minutes=45.0,
        before_minutes=30.0,
        stirring_minutes=1.5,
        stir_g=0.10,
        hrv_hours=2.0,
        end_wake_minutes=20.0,
        join_minutes=60.0,
        min_sleep_minutes=20.0,
    )
    # A row a stage; the columns are the heart rate, its spread, the slow
    # swings over the beat-to-beat ones, movement, and a constant.
    assert params.weights == (
        (0.443, 0.401, 0.365, 1.060, -0.783),
        (-0.924, 0.150, 0.090, -0.007, 1.191),
        (0.254, -0.771, -1.615, -0.551, -1.168),
        (0.227, 0.221, 1.160, -0.503, 0.410),
    )
    assert params.usual == ((1.083, 0.805), (0.542, 0.416), (-2.645, 1.254))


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


# --- Across a restart --------------------------------------------------------


@pytest.mark.parametrize("minute", [1, 33, 90, 101, 240, 434, 445, 460])
@pytest.mark.parametrize("phases", [FULL_NIGHT, BROKEN_NIGHT])
def test_a_night_is_whole_across_a_restart(phases: list[Phase], minute: int) -> None:
    """Whenever Home Assistant is restarted, in the middle of a beat even."""
    records = night(START, phases)
    before = SleepTracker()
    before.add_many(records[: minute * 60 + 7])
    # As it is written to a file, and read back.
    after = SleepTracker.from_dict(json.loads(json.dumps(before.as_dict())))
    assert after.current_stage == before.current_stage
    assert after.sleep_in_progress == before.sleep_in_progress
    after.add_many(records[minute * 60 + 7 :])
    assert after.last_sleep == last_of(phases)


def test_what_is_kept_goes_back_to_the_last_hour_on_the_feet() -> None:
    records = night(START, [*SHORT_NIGHT, up_and_about(120), *FULL_NIGHT])
    tracker = SleepTracker()
    # In the middle of the second sleep, 360 minutes in.
    tracker.add_many(records[: 360 * 60])
    kept = [row[0] * EPOCH_SECONDS for row in tracker.as_dict()["epochs"]]
    # The second sleep's wearer lay down after 275 minutes. An hour before that,
    # and one half minute more: after exactly an hour up, a sleep still goes on.
    assert minute_of(kept[0]) == length_of(SHORT_NIGHT) + 120 + 25 - 60.5
    assert minute_of(kept[-1]) == 359.5
    assert len(kept) == 2 * (360 - minute_of(kept[0]))
    # On the feet for over an hour, there is an hour of nothing much.
    tracker = SleepTracker()
    tracker.add_many(records[: round(length_of(SHORT_NIGHT) + 100) * 60])
    assert len(tracker.as_dict()["epochs"]) == 122


def test_exactly_an_hour_up_is_the_same_across_a_restart() -> None:
    """The last half minute at rest before that hour is among what is kept."""
    records = night(START, [*FULL_NIGHT[:8], up_and_about(60), *FULL_NIGHT[8:]])
    before = SleepTracker()
    lying_down = round((length_of(FULL_NIGHT[:8]) + 60) * 60)
    before.add_many(records[: lying_down + 60])
    after = SleepTracker.from_dict(json.loads(json.dumps(before.as_dict())))
    for tracker in (before, after):
        tracker.add_many(records[lying_down + 60 :])
    assert before.last_sleep is not None
    assert after.last_sleep == before.last_sleep


def test_a_sleep_whose_beginning_is_forgotten_stays_so_across_a_restart() -> None:
    """A sleep of a day and a half: its first part is no longer in memory."""
    records = night(START, [lying_still(10), light(37 * 60), up_and_about(30)])
    before = SleepTracker()
    before.add_many(records[:-1200])
    after = SleepTracker.from_dict(json.loads(json.dumps(before.as_dict())))
    assert len(after._epochs) == len(before._epochs) == MAX_EPOCHS
    for tracker in (before, after):
        tracker.add_many(records[-1200:])
        assert tracker.last_sleep is None


@pytest.mark.parametrize(
    "kept",
    [
        None,
        [],
        "night",
        {},
        {"epochs": [[1, 2, 3]]},
        {"epochs": [["a"]], "breaths": [], "beats": [], "last_interval": None},
        {
            "epochs": [[number, 0] for number in range(60_000_000, 60_000_100)],
            "breaths": [[1]],
            "beats": [],
            "last_interval": None,
            "dropped": -1,
            "dropped_at_rest": -1,
        },
    ],
)
def test_what_is_not_a_kept_night_is_not_read(kept: object) -> None:
    tracker = SleepTracker.from_dict(kept)
    assert tracker.last_sleep is None
    assert tracker.current_stage is None
    tracker.add_many(night(START, SHORT_NIGHT))
    assert tracker.last_sleep == last_of(SHORT_NIGHT)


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


# --- What docs/sleep-estimate.md says ----------------------------------------


def document_tables() -> dict[str, list[list[str]]]:
    """Return the rows of every table of the document, by its first line."""
    path = Path(__file__).parents[1] / "docs" / "sleep-estimate.md"
    tables: dict[str, list[list[str]]] = {}
    for is_table, lines in groupby(
        path.read_text(encoding="utf-8").splitlines(), key=lambda x: x.startswith("|")
    ):
        if is_table:
            head, _rule, *rows = lines
            cells = [
                [cell.strip(" *`") for cell in row[1:-1].split("|")] for row in rows
            ]
            # Two tables of the app's stages against the estimate's have the
            # same head: the first night's and the second's.
            tables[head if head not in tables else f"{head} again"] = cells
    return tables


def test_the_document_has_the_weights() -> None:
    (rows,) = [
        rows
        for head, rows in document_tables().items()
        if head.endswith("| Constant |")
    ]
    assert [name.lower() for name, *_ in rows] == list(STAGES)
    assert tuple(tuple(float(cell) for cell in row[1:]) for row in rows) == WEIGHTS


def test_the_document_has_the_settings() -> None:
    (rows,) = [
        rows
        for head, rows in document_tables().items()
        if head.startswith("| Setting ")
    ]
    params = Params()
    assert [float(row[1].split()[0]) for row in rows] == [
        params.move_g,
        params.turn_g,
        params.full_minutes,
        params.stay,
        params.rem_latency_minutes,
        params.quiet_minutes,
        params.quiet_share,
        params.onset_drop,
        params.calm_share,
        params.calming_minutes,
        params.before_minutes,
        params.stirring_minutes,
        params.stir_g,
        params.hrv_hours,
        params.end_wake_minutes,
        params.join_minutes,
        params.min_sleep_minutes,
    ]


def test_the_document_has_the_stages_of_both_nights(
    real: SleepSummary, second: SleepSummary
) -> None:
    head = "| | Awake | Light | Deep | REM |"
    tables = document_tables()
    for name, pairs in (
        (head, against_the_app(real)),
        (f"{head} again", second_against_the_app(second)),
    ):
        table = Counter(pairs)
        assert tables[name] == [
            [
                {REM: "REM"}.get(app, app.capitalize()),
                *(str(table[app, here]) for here in STAGES),
            ]
            for app in STAGES
        ]


def test_the_document_has_the_figures_of_both_nights(
    real: SleepSummary, second: SleepSummary
) -> None:
    (rows,) = [
        rows
        for head, rows in document_tables().items()
        if head.startswith("| | Estimate, first night ")
    ]
    said = {name: (first, later) for name, first, _, later, _ in rows}

    def hours(minutes: float) -> str:
        return f"{int(minutes // 60)} h {int(minutes % 60)} min"

    for position, summary in enumerate((real, second)):
        expected = {
            "Time in bed": hours(summary.time_in_bed_minutes),
            "Hours of sleep": hours(summary.sleep_minutes),
            "Awake": f"{summary.minutes[AWAKE]:g} min",
            "Light": f"{summary.minutes[LIGHT]:g} min",
            "Deep": f"{summary.minutes[DEEP]:g} min",
            "REM": f"{summary.minutes[REM]:g} min",
            "Resting heart rate": f"{summary.resting_heart_rate:.1f} bpm",
            "Heart rate variability": f"{summary.hrv_rmssd_ms:.1f} ms",
            "Respiratory rate": f"{summary.respiratory_rate:.1f} a minute",
            "Blood oxygen": f"{summary.blood_oxygen:.1f} %",
            "Skin temperature": f"{summary.skin_temperature:.2f} °C",
            "Efficiency": f"{summary.efficiency:.0f} %",
            "Restorative sleep": hours(summary.restorative_minutes),
            "Wake events": str(summary.wake_events),
        }
        assert {name: said[name][position] for name in expected} == expected
    # What is left are the times, which are the wearer's local ones.
    assert set(said) - set(expected) == {"Sleep start", "Sleep end"}
