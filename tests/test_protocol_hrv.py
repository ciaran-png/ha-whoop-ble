"""Tests for heart rate variability from beat-to-beat intervals.

The expected values were worked out by hand: the differences between
neighbouring intervals are squared, averaged, and the root is rounded to one
decimal. The values for the recorded notifications come from a second
implementation in this file, which shares no code with the integration.
"""

from itertools import pairwise
import math
from typing import Any

import pytest

from custom_components.whoop_ble.protocol import (
    Generation,
    RollingRmssd,
    hrv,
    parse_frame,
    parse_heart_rate_measurement,
    parse_live_heart_rate,
    rmssd,
)
from custom_components.whoop_ble.protocol.const import RR_MAX_MS, RR_MIN_MS

from .sim import load_fixture

# Ten intervals that differ by 20 ms from one to the next: nine steps of 20.
STEADY_20 = (800, 820, 800, 820, 800, 820, 800, 820, 800, 820)
# Ten intervals that differ by 40 ms: nine steps of 40.
STEADY_40 = (900, 940, 900, 940, 900, 940, 900, 940, 900, 940)

# Heart Rate Measurement notifications of a strap, by section.
RECORDED = {
    section["name"]: section["samples"]
    for section in load_fixture("whoop5_heart_rate_intervals.json")["sections"]
}


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations() -> None:
    """Replace the conftest fixture: these tests need no Home Assistant."""


@pytest.fixture(autouse=True)
def auto_enable_bluetooth() -> None:
    """Replace the conftest fixture: these tests need no Bluetooth stack."""


# --- rmssd -------------------------------------------------------------------


def test_limits() -> None:
    assert hrv.WINDOW_SECONDS == 120.0
    assert hrv.MIN_INTERVALS == 10
    assert hrv.MAX_STEP_RATIO == 0.25
    assert (RR_MIN_MS, RR_MAX_MS) == (300, 2000)


@pytest.mark.parametrize(
    ("intervals", "expected"),
    [
        # Nine steps of 20: the root of 400.
        pytest.param(STEADY_20, 20.0, id="steps_of_20"),
        pytest.param(STEADY_40, 40.0, id="steps_of_40"),
        pytest.param((1000,) * 10, 0.0, id="no_variation"),
        pytest.param((1000, 1001) * 5, 1.0, id="steps_of_1"),
        # Steps of 10, 20, 15, 10, 5, 15, 15, 10 and 10: the squares add up to
        # 1500, a ninth of that is 166.67, and its root is 12.91.
        pytest.param(
            (800, 810, 790, 805, 795, 800, 815, 800, 790, 800), 12.9, id="mixed_steps"
        ),
        # Five steps of 7 and four of 8: (5 * 49 + 4 * 64) / 9 = 55.67, root 7.46.
        pytest.param(
            (900, 907, 899, 906, 898, 905, 897, 904, 896, 903), 7.5, id="rounded_up"
        ),
        # Nineteen steps of 20, and the same value as for nine.
        pytest.param(STEADY_20 * 2, 20.0, id="twenty_intervals"),
        # Nine steps of 20 and nine of 40 around one of 80:
        # (3600 + 6400 + 14400) / 19 = 1284.21, root 35.84.
        pytest.param(STEADY_20 + STEADY_40, 35.8, id="two_levels"),
    ],
)
def test_rmssd(intervals: tuple[int, ...], expected: float) -> None:
    assert rmssd(intervals) == expected
    assert rmssd(list(intervals)) == expected
    # The same steps the other way round.
    assert rmssd(intervals[::-1]) == expected


def test_rmssd_is_a_float_with_one_decimal() -> None:
    value = rmssd((800, 810, 790, 805, 795, 800, 815, 800, 790, 800))
    assert isinstance(value, float)
    assert str(value) == "12.9"


@pytest.mark.parametrize("count", range(10))
def test_rmssd_needs_ten_intervals(count: int) -> None:
    assert rmssd(STEADY_20[:count]) is None
    assert rmssd((1000,) * count) is None


def test_rmssd_with_exactly_ten_intervals() -> None:
    assert rmssd(STEADY_20[:9]) is None
    assert rmssd(STEADY_20[:10]) == 20.0
    assert rmssd(()) is None
    assert rmssd([]) is None


@pytest.mark.parametrize(
    ("interval", "usable"),
    [
        (299, False),
        (300, True),
        (301, True),
        (1999, True),
        (2000, True),
        (2001, False),
        (0, False),
        (-800, False),
        (65535, False),
    ],
)
def test_rmssd_interval_limits(interval: int, usable: bool) -> None:
    assert rmssd((interval,) * 10) == (0.0 if usable else None)


@pytest.mark.parametrize("stray", [0, 5, 250, 299, 2001, 2500, 60000])
def test_interval_out_of_range_breaks_the_chain(stray: int) -> None:
    """Neither the step to it, nor the step from it, nor one across it counts."""
    # Four steps before and four after: one short of what a value takes.
    assert rmssd((800,) * 5 + (stray,) + (1000,) * 5) is None
    # Five and five. A step across the gap would be one of 200.
    assert rmssd((800,) * 6 + (stray,) + (1000,) * 6) == 0.0
    # The same intervals without the stray one: ten steps of 0 and one of 200,
    # 40000 / 11 = 3636.4, root 60.3.
    assert rmssd((800,) * 6 + (1000,) * 6) == 60.3


def test_several_stray_intervals() -> None:
    intervals = (2500, *STEADY_20[:5], 250, 250, *STEADY_20[:6], 0)
    # Four steps of 20, then five more.
    assert rmssd(intervals) == 20.0
    assert rmssd(intervals[:-2]) is None
    assert rmssd((250, 2500) * 20) is None


def test_jump_of_more_than_a_quarter_is_left_out() -> None:
    """A missed beat: one interval twice as long as its neighbours."""
    # Four steps before and four after, and the two around the long interval.
    assert rmssd((800,) * 5 + (1600,) + (800,) * 5) is None
    # Five and five. Had the two steps of 800 counted: root of 1280000 / 12 = 326.6.
    assert rmssd((800,) * 6 + (1600,) + (800,) * 6) == 0.0


def test_extra_beat_is_left_out() -> None:
    """An extra beat: one interval half as long as its neighbours."""
    assert rmssd((800,) * 5 + (400,) + (800,) * 5) is None
    assert rmssd((800,) * 6 + (400,) + (800,) * 6) == 0.0


@pytest.mark.parametrize(
    ("last", "expected"),
    [
        # A step of exactly a quarter counts: 40000 / 9 = 4444.4, root 66.7.
        (1000, 66.7),
        (999, 66.3),
        # One millisecond more does not: eight steps are left.
        (1001, None),
        (1200, None),
        # Downwards the quarter is taken of the interval that follows, the
        # shorter one: a quarter of 640 is 160. 25600 / 9 = 2844.4, root 53.3.
        (640, 53.3),
        (639, None),
        # A step of 200 down is a third of 600.
        (600, None),
        (599, None),
    ],
)
def test_step_of_a_quarter(last: int, expected: float | None) -> None:
    assert rmssd((800,) * 9 + (last,)) == expected


def test_quarter_is_taken_of_the_shorter_interval() -> None:
    # From 1000 down to 800 is a quarter of 800: 40000 / 9 = 4444.4, root 66.7.
    assert rmssd((1000,) * 9 + (800,)) == 66.7
    assert rmssd((1000,) * 9 + (799,)) is None
    # From 1000 down to 750 is a quarter of 1000, and a third of 750.
    assert rmssd((1000,) * 9 + (750,)) is None
    # From 750 up to 1000 is the same step.
    assert rmssd((750,) * 9 + (1000,)) is None


@pytest.mark.parametrize(
    ("shorter", "longer", "expected"),
    [
        (800, 1000, 66.7),
        (800, 1001, None),
        # 25600 / 9 = 2844.4, root 53.3.
        (640, 800, 53.3),
        (639, 800, None),
        # 10000 / 9 = 1111.1, root 33.3.
        (400, 500, 33.3),
        (400, 501, None),
        # 160000 / 9 = 17777.8, root 133.3.
        (1600, 2000, 133.3),
        (1599, 2000, None),
        # A quarter of 801 is 200.25: a step of 200 counts, one of 201 does not.
        (801, 1001, 66.7),
        (801, 1002, None),
    ],
)
def test_step_is_judged_alike_up_and_down(
    shorter: int, longer: int, expected: float | None
) -> None:
    """Whether a step counts does not depend on its direction."""
    assert rmssd((shorter,) * 9 + (longer,)) == expected
    assert rmssd((longer,) + (shorter,) * 9) == expected
    assert rmssd((longer,) * 9 + (shorter,)) == expected
    assert rmssd((shorter,) + (longer,) * 9) == expected


def test_step_back_from_a_long_interval_is_left_out() -> None:
    """Both steps around an interval that jumped are no variability.

    1040 is 30 % more than 800, so the step to it is left out. The step back
    is 240 too, which is less than a quarter of 1040 and more than a quarter
    of 800.
    """
    assert rmssd((800,) * 6 + (1040,) + (800,) * 6) == 0.0
    assert rmssd((800,) * 6 + (1001,) + (800,) * 6) == 0.0
    # Both steps around an interval that is a quarter longer count:
    # 80000 / 12 = 6666.7, root 81.6.
    assert rmssd((800,) * 6 + (1000,) + (800,) * 6) == 81.6


def test_step_to_and_from_a_short_interval() -> None:
    # Both steps around an interval that is a fifth shorter count:
    # 51200 / 12 = 4266.7, root 65.3.
    assert rmssd((800,) * 6 + (640,) + (800,) * 6) == 65.3
    assert rmssd((800,) * 6 + (639,) + (800,) * 6) == 0.0


def test_alternating_intervals_a_quarter_apart() -> None:
    # Nine steps of 250, each a quarter of 1000.
    assert rmssd((1000, 1250) * 5) == 250.0
    assert rmssd((1250, 1000) * 5) == 250.0
    assert rmssd((1000, 1251) * 5) is None
    assert rmssd((1251, 1000) * 5) is None


# --- RollingRmssd ------------------------------------------------------------


def test_rolling_starts_empty() -> None:
    rolling = RollingRmssd()
    assert rolling.value is None
    assert rolling.last_interval_ms is None
    assert rolling.add(0.0, ()) is None
    assert rolling.value is None
    assert rolling.last_interval_ms is None


def test_rolling_value_appears_with_the_tenth_interval() -> None:
    rolling = RollingRmssd()
    for second, interval in enumerate(STEADY_20[:9]):
        assert rolling.add(float(second), (interval,)) is None
        assert rolling.last_interval_ms == interval
    assert rolling.add(9.0, (STEADY_20[9],)) == 20.0
    assert rolling.value == 20.0
    assert rolling.last_interval_ms == 820


def test_rolling_takes_several_intervals_at_once() -> None:
    rolling = RollingRmssd()
    assert rolling.add(5.0, STEADY_20[:4]) is None
    assert rolling.last_interval_ms == 820
    assert rolling.add(6.0, STEADY_20[4:7]) is None
    assert rolling.last_interval_ms == 800
    assert rolling.add(7.0, STEADY_20[7:]) == 20.0
    assert rolling.last_interval_ms == 820


def test_rolling_value_follows_the_intervals() -> None:
    rolling = RollingRmssd()
    assert rolling.add(0.0, STEADY_20) == 20.0
    # Twenty intervals in the window: see the two levels above.
    assert rolling.add(1.0, STEADY_40) == 35.8
    assert rolling.value == 35.8
    assert rolling.last_interval_ms == 940


def test_rolling_keeps_its_value_while_no_intervals_arrive() -> None:
    """A strap sends heart rates without intervals while the wrist moves."""
    rolling = RollingRmssd()
    assert rolling.add(0.0, STEADY_20) == 20.0
    for second in (1.0, 60.0, 120.0, 121.0, 3600.0):
        assert rolling.add(second, ()) == 20.0
        assert rolling.value == 20.0
        assert rolling.last_interval_ms == 820


def test_rolling_keeps_its_value_until_enough_new_intervals_arrived() -> None:
    rolling = RollingRmssd()
    assert rolling.add(0.0, STEADY_20) == 20.0
    assert rolling.add(3600.0, ()) == 20.0
    # Five new intervals are too few for a value: the old one stays.
    assert rolling.add(3601.0, STEADY_40[:5]) == 20.0
    assert rolling.last_interval_ms == 900
    assert rolling.add(3602.0, STEADY_40[5:9]) == 20.0
    # With the tenth, the value is that of the new intervals alone.
    assert rolling.add(3603.0, STEADY_40[9:]) == 40.0
    assert rolling.value == 40.0


def test_rolling_value_only_changes_when_intervals_arrive() -> None:
    """A sample without intervals does not move the value, old ones expiring or not."""
    rolling = RollingRmssd()
    assert rolling.add(0.0, STEADY_20) == 20.0
    assert rolling.add(100.0, STEADY_40) == 35.8
    # The first ten are older than two minutes now. The ten that are left
    # would make 40.0, and do once an interval arrives.
    assert rolling.add(121.0, ()) == 35.8
    assert rolling.add(150.0, ()) == 35.8
    assert rolling.add(151.0, (900,)) == 40.0


def test_rolling_window_is_two_minutes() -> None:
    rolling = RollingRmssd()
    assert rolling.add(1000.0, STEADY_20) == 20.0
    # Exactly two minutes later the first intervals still count.
    assert rolling.add(1120.0, STEADY_40) == 35.8

    rolling = RollingRmssd()
    assert rolling.add(1000.0, STEADY_20) == 20.0
    # A moment later they do not.
    assert rolling.add(1120.5, STEADY_40) == 40.0


def test_rolling_window_drops_the_oldest_intervals_first() -> None:
    rolling = RollingRmssd()
    assert rolling.add(0.0, STEADY_20[:5]) is None
    # Four steps of 20, one of 100 and four of 40:
    # (1600 + 10000 + 6400) / 9 = 2000, root 44.7.
    assert rolling.add(100.0, STEADY_40[:5]) == 44.7
    # The intervals of the first second are gone; nine steps of 40 are left.
    assert rolling.add(121.0, (940, 900, 940, 900, 940)) == 40.0


def test_rolling_window_expires_without_new_intervals() -> None:
    rolling = RollingRmssd()
    assert rolling.add(0.0, STEADY_20[:9]) is None
    assert rolling.add(200.0, ()) is None
    # The nine from before are too old to make ten with this one.
    assert rolling.add(201.0, (820,)) is None
    assert rolling.value is None


def test_rolling_window_of_another_length() -> None:
    rolling = RollingRmssd(window_seconds=10.0)
    assert rolling.add(0.0, STEADY_20) == 20.0
    assert rolling.add(10.0, STEADY_40) == 35.8
    rolling = RollingRmssd(window_seconds=10.0)
    assert rolling.add(0.0, STEADY_20) == 20.0
    assert rolling.add(10.5, STEADY_40) == 40.0
    # The default window would still hold the first ten.
    rolling = RollingRmssd()
    assert rolling.add(0.0, STEADY_20) == 20.0
    assert rolling.add(10.5, STEADY_40) == 35.8


def test_rolling_leaves_out_what_rmssd_leaves_out() -> None:
    rolling = RollingRmssd()
    assert rolling.add(0.0, (800,) * 6) is None
    assert rolling.add(1.0, (1600,)) is None
    assert rolling.add(2.0, (800,) * 6) == 0.0


def test_rolling_clear() -> None:
    rolling = RollingRmssd()
    assert rolling.add(0.0, STEADY_20) == 20.0
    rolling.clear()
    assert rolling.value is None
    assert rolling.last_interval_ms is None
    assert rolling.add(1.0, ()) is None
    # The ten from before the clear do not count any more.
    assert rolling.add(2.0, STEADY_40[:9]) is None
    assert rolling.last_interval_ms == 900
    assert rolling.add(3.0, STEADY_40[9:]) == 40.0


def test_rolling_clear_when_empty() -> None:
    rolling = RollingRmssd()
    rolling.clear()
    assert rolling.value is None
    assert rolling.add(0.0, STEADY_20) == 20.0


# --- Recorded notifications --------------------------------------------------


def _recorded_intervals(sample: dict[str, Any]) -> tuple[int, ...]:
    """Return the beat intervals of one recorded notification."""
    measurement = parse_heart_rate_measurement(bytes.fromhex(sample["hex"]))
    assert measurement is not None
    return measurement[1]


def _by_hand(intervals: list[int]) -> tuple[float, int, int, int]:
    """Work out the value again, and count what went into it.

    Returns the value, the steps that count, the steps that are left out and
    the intervals outside 300 to 2000 ms.
    """
    squares = []
    left_out = 0
    for before, after in pairwise(intervals):
        if not (300 <= before <= 2000 and 300 <= after <= 2000):
            continue
        if 4 * abs(after - before) > min(before, after):
            left_out += 1
        else:
            squares.append((after - before) ** 2)
    stray = sum(not 300 <= interval <= 2000 for interval in intervals)
    value = round(math.sqrt(sum(squares) / len(squares)), 1)
    return value, len(squares), left_out, stray


def test_recorded_intervals_at_rest() -> None:
    """Two minutes seated at rest, as the strap sent them."""
    samples = RECORDED["at_rest"]
    assert len(samples) == 120
    assert (samples[0]["t"], samples[-1]["t"]) == (0.0, 119.0)
    rolling = RollingRmssd()
    values = [
        rolling.add(sample["t"], _recorded_intervals(sample)) for sample in samples
    ]
    # The tenth interval that follows another arrives with the tenth
    # notification.
    assert values[:9] == [None] * 9
    assert values[9] == 47.4
    assert rolling.value == values[-1] == 54.7
    assert 30 < rolling.value < 90
    assert (min(values[9:]), max(values[9:])) == (45.1, 59.4)
    assert rolling.last_interval_ms == 560

    # All of it is within the window, so the value is that of every interval.
    intervals = [
        interval for sample in samples for interval in _recorded_intervals(sample)
    ]
    assert len(intervals) == 148
    assert rmssd(intervals) == 54.7
    assert _by_hand(intervals) == (54.7, 102, 33, 6)


def test_recorded_intervals_at_rest_in_a_shorter_window() -> None:
    """With a window of a minute only the second minute is left at the end."""
    samples = RECORDED["at_rest"]
    rolling = RollingRmssd(window_seconds=60.0)
    for sample in samples:
        rolling.add(sample["t"], _recorded_intervals(sample))
    last_minute = [
        interval
        for sample in samples
        if sample["t"] >= 59.0
        for interval in _recorded_intervals(sample)
    ]
    assert len(last_minute) == 70
    assert rolling.value == rmssd(last_minute) == 47.0
    assert _by_hand(last_minute) == (47.0, 39, 22, 4)


def test_recorded_run_of_consecutive_intervals() -> None:
    """Forty seconds after a breath hold, the heart rate rising from 62 to 124."""
    samples = RECORDED["consecutive_intervals"]
    rolling = RollingRmssd()
    values = [
        rolling.add(sample["t"], _recorded_intervals(sample)) for sample in samples
    ]
    intervals = [
        interval for sample in samples for interval in _recorded_intervals(sample)
    ]
    assert len(intervals) == 77
    assert rolling.value == values[-1] == rmssd(intervals) == 29.6
    assert _by_hand(intervals) == (29.6, 72, 4, 0)
    assert rolling.last_interval_ms == 437


def test_recorded_intervals_of_the_live_stream() -> None:
    """Eleven seconds of the live stream, the heart rate rising from 116 to 129.

    The stored records and the standard heart rate service hold the same
    numbers for these seconds, so one value stands for all three.
    """
    frames = load_fixture("whoop5_beat_intervals.json")["frames"]
    rolling = RollingRmssd()
    intervals: list[int] = []
    for frame in frames:
        packet = parse_frame(Generation.GEN5, bytes.fromhex(frame["hex"]))
        assert packet is not None
        sample = parse_live_heart_rate(packet)
        if sample is None or sample.timestamp < 1798070427:
            continue
        rolling.add(frame["t"], sample.rr_intervals_ms)
        intervals.extend(sample.rr_intervals_ms)
    assert intervals == [
        1349, 427, 453, 428, 443, 415, 421, 427, 438, 412, 421, 424, 439, 437, 434,
        495, 821, 909, 451, 466, 863,
    ]  # fmt: skip
    # Four of the twenty steps are jumps of more than a quarter. The squares
    # of the other sixteen add up to 15197: a sixteenth is 949.8, root 30.8.
    assert _by_hand(intervals) == (30.8, 16, 4, 0)
    assert rolling.value == rmssd(intervals) == 30.8
    assert rolling.last_interval_ms == 863


def test_cut_off_interval_is_no_heartbeat() -> None:
    """2400 is the largest value a strap sends: 2344 ms, which is left out."""
    assert rmssd((2344,) * 12) is None
    # It breaks the chain like any interval out of range: five steps before
    # it and five after, and no step across it.
    assert rmssd((800,) * 6 + (2344,) + (1000,) * 6) == 0.0
    rolling = RollingRmssd()
    assert rolling.add(0.0, (2344,)) is None
    assert rolling.last_interval_ms == 2344


def test_recorded_strap_without_a_reading_gives_no_value() -> None:
    """Four intervals in forty seconds are too few, and zeros carry none."""
    rolling = RollingRmssd()
    values = [
        rolling.add(sample["t"], _recorded_intervals(sample))
        for sample in RECORDED["no_reading"]
    ]
    assert values == [None] * 26
    assert rolling.value is None
    # The last interval the strap sent, before it lost its reading.
    assert rolling.last_interval_ms == 1371


def test_rolling_windows_are_separate() -> None:
    first = RollingRmssd()
    second = RollingRmssd()
    assert first.add(0.0, STEADY_20) == 20.0
    assert second.add(0.0, STEADY_40[:5]) is None
    assert second.value is None
    assert first.value == 20.0
