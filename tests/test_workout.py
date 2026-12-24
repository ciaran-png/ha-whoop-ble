"""A strength workout, against the WHOOP app.

A second wearer took the strap to a gym: a walk there, about an hour of
lifting, and the walk back. The fixture holds what the strap stored of every
second, and what the WHOOP app showed for the activity it detected in that
time. The tests count the seconds of the strap's heart rate in each of the
app's zones, and look at what else the records say about a body in motion.
"""

import statistics

from custom_components.whoop_ble.backfill import HEART_RATE_STEP, Backfill
from custom_components.whoop_ble.protocol import (
    Generation,
    HistoryRecord,
    Packet,
    parse_history_record,
)

from .sim import load_fixture, record_content

WORKOUT = load_fixture("whoop5_workout.json")
APP = WORKOUT["app"]
FIRST = WORKOUT["first_second"]
BEGAN = FIRST + APP["began_second"]
LENGTH = APP["duration_seconds"]


def workout() -> list[HistoryRecord]:
    """Return the workout's records, decoded the way a strap's are."""
    records = []
    for (
        second,
        heart_rate,
        ticks,
        movement,
        x,
        y,
        z,
        steps,
        activity,
        state,
        oxygen,
        skin,
        _second_count,
    ) in WORKOUT["records"]:
        record = parse_history_record(
            Packet(
                Generation.GEN5,
                record_content(
                    FIRST + second,
                    heart_rate=heart_rate,
                    intervals=tuple(ticks),
                    movement=movement,
                    gravity=(x, y, z),
                    steps=steps,
                    activity=activity,
                    rest_state=state,
                    oxygen=oxygen,
                    skin_raw=skin,
                ),
            )
        )
        assert record is not None
        records.append(record)
    return records


RECORDS = workout()
HEART_RATE = {record.timestamp: record.heart_rate for record in RECORDS}


def in_zones(began: int) -> list[int]:
    """Return the seconds of an activity of the app's length in each of its zones."""
    rates = [HEART_RATE.get(second, 0) for second in range(began, began + LENGTH)]
    return [
        sum(1 for rate in rates if zone["from"] <= rate <= zone["to"])
        for zone in APP["zones"]
    ]


def activity() -> list[HistoryRecord]:
    """Return the records of the activity as the app has it."""
    return [record for record in RECORDS if BEGAN <= record.timestamp < BEGAN + LENGTH]


def test_the_strap_stored_every_second_with_a_heart_rate() -> None:
    assert len(RECORDS) == 6678
    assert [record.timestamp for record in RECORDS] == list(range(FIRST, FIRST + 6678))
    assert all(record.heart_rate for record in RECORDS)


def test_the_time_in_each_heart_rate_zone_is_the_apps_to_the_second() -> None:
    expected = [zone["seconds"] for zone in APP["zones"]]

    assert sum(expected) == LENGTH == 5818
    assert in_zones(BEGAN) == expected == [166, 4617, 751, 270, 14, 0]


def test_the_zones_agree_only_where_the_app_has_the_activity_begin() -> None:
    expected = [zone["seconds"] for zone in APP["zones"]]
    agreeing = [
        offset for offset in range(-180, 181) if in_zones(BEGAN + offset) == expected
    ]

    # The app gives the minute, 11:43. The count agrees for 31 of the start
    # times from ten seconds before it to 34 seconds into it, and for no
    # other in six minutes.
    assert (agreeing[0], agreeing[-1], len(agreeing)) == (-10, 34, 31)
    assert 0 in agreeing


def test_the_highest_heart_rate_is_the_apps() -> None:
    assert max(record.heart_rate for record in activity()) == 166
    assert APP["maximum_heart_rate"] == 166


def test_the_apps_average_is_lower_than_the_mean_of_the_seconds() -> None:
    rates = [record.heart_rate for record in activity()]

    # Which average the app shows is not known. It is not the mean.
    assert round(statistics.fmean(rates), 1) == 125.4
    assert statistics.median(rates) == 123
    assert APP["average_heart_rate"] == 122


def test_a_wrist_in_motion_has_hardly_any_beat_intervals() -> None:
    with_intervals = [record for record in activity() if record.rr_intervals_ms]

    assert len(with_intervals) == 95
    assert len(with_intervals) / LENGTH < 0.02


def test_the_strap_has_no_class_for_lifting() -> None:
    classes = [record.activity for record in activity()]

    assert set(classes) == {"still", "walk"}
    assert round(100 * classes.count("walk") / len(classes)) == 39
    # It never took the wearer to be resting.
    assert {record.rest_state for record in RECORDS} == {"wake"}


def test_the_steps_only_go_up() -> None:
    steps = [record.steps for record in activity()]

    assert steps == sorted(steps)
    assert (steps[0], steps[-1]) == (911, 3560)


def test_the_skin_is_cooler_out_of_doors() -> None:
    skin = [record.skin_temperature_c for record in activity()]

    assert (min(skin), max(skin)) == (25.13, 31.71)


def test_had_the_strap_been_away_the_workout_would_fill_the_history() -> None:
    filled = Backfill(
        None,  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
        lambda key, amount: None,
        live_heart_rate=True,
    )
    filled.async_add_records(RECORDS)
    rates = [value for key, value, _at in filled._waiting if key == "heart_rate"]

    # A value for nearly every ten seconds: the heart rate rarely stood still.
    assert 550 < len(rates) <= len(RECORDS) // HEART_RATE_STEP + 1
    assert (min(rates), max(rates)) == (96, 163)
    # Too few beat intervals for more than a moment of heart rate variability.
    assert len([v for key, v, _at in filled._waiting if key == "hrv" and v]) == 2
