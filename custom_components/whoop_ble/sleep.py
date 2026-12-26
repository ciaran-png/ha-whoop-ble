"""An estimate of sleep from the one-second records a strap stores.

The strap sends no sleep stages, and no figures for a night. It stores, every
second, a heart rate, the beat intervals, movement, the direction of gravity,
a blood oxygen reading now and then, and its own four-state flag (wake,
still, sleep, up). This module folds those records into 30-second epochs as
they arrive and works out from them where a sleep began and ended, a stage
for each epoch of it (awake, light, deep, REM), and a few numbers for the
night. Nothing but the epochs is kept: 36 hours of them at most.

It is an estimate, checked against the WHOOP app's figures for two nights of
one wearer. docs/sleep-estimate.md says how it was checked and what that
does and does not show.

A sleep period
    The strap's flag is the gate. A period opens when the flag first says
    "sleep", and reaches back to where the flag left "wake" before that. It
    stays open through "up" and "still", and through "wake" shorter than
    ``end_wake_minutes``. It closes once the flag has said "wake", or records
    have been missing, for that long.

    Inside it, sleep starts at the first ``onset_minutes`` without an awake
    epoch in which the heart rate has come down by ``onset_drop`` from where
    it was when the wearer first lay still, and at the latest when the flag
    says "sleep". It ends at the last epoch that is not awake. Start and end
    are then moved inwards to the nearest five-minute mark, which is how the
    WHOOP app gives them.

An epoch, judged over ``window`` epochs either side
    awake: the wearer moved, or turned, in at least ``awake_move`` of them;
    or in ``awake_some`` of them with the heart rate over the window
    ``awake_heart_rate`` above the night's low.
    REM: the body is still and the heart is not settled. The slow swings of
    the beat intervals outweigh the beat-to-beat ones (their standard
    deviation over RMSSD is at least ``rem_ratio``), the heart rate is
    ``rem_heart_rate`` above the night's low, and sleep began at least
    ``rem_latency_minutes`` ago.
    deep: nothing moved in the whole window, the beat-to-beat swings
    dominate (the same ratio is at most ``deep_ratio``) and the heart rate is
    steady: second by second it spreads no wider than ``deep_steadiness``
    over ``steady_window`` epochs either side. Nothing moved in the
    ``deep_settle`` epochs before the window either, and the skin has warmed
    by ``deep_warming`` over the last ``warm_window`` epochs.
    light: everything else.
    A majority vote over ``smooth`` epochs either side removes flicker.

The numbers of a night
    Resting heart rate: the median of the epochs' heart rates over the sleep.
    Heart rate variability: RMSSD over the last five minutes that are mostly
    deep sleep; with none, over the deep sleep, or over all the sleep when
    there are under five minutes of it.
    Respiratory rate: the median, over the five-minute blocks that lie wholly
    in light or deep sleep, of the strongest rhythm of the beat intervals
    between 9 and 24 a minute; over all the sleep when there are under three
    such blocks.
    Blood oxygen and skin temperature: the mean of what the strap recorded
    during the sleep.
    Time in bed runs from falling asleep to the end; efficiency is the share
    of it spent asleep; restorative sleep is deep and REM together; a wake
    event is one unbroken stretch awake in between.
"""

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from itertools import groupby
import math
from typing import Any

from .protocol.records import HistoryRecord

EPOCH_SECONDS = 30
# 36 hours of epochs.
MAX_EPOCHS = 36 * 3600 // EPOCH_SECONDS
# Beat intervals outside this range are not beats.
MIN_INTERVAL_MS = 300
MAX_INTERVAL_MS = 2000
# Two intervals more than this far apart, relatively, are not neighbours.
MAX_INTERVAL_STEP = 0.2
# The band a sleeper's breathing falls in, in Hz, and the block it is read
# from: ten epochs.
BREATH_BAND = (0.15, 0.40)
BREATH_BLOCK_EPOCHS = 10
BREATH_SAMPLE_HZ = 2.0
BREATH_BIN_HZ = 0.005
# Deep sleep shorter than this is not enough to take the variability from.
MIN_DEEP_SECONDS = 300
HRV_BLOCK_EPOCHS = 10
SNAP_EPOCHS = 10

AWAKE = "awake"
LIGHT = "light"
DEEP = "deep"
REM = "rem"
STAGES = (AWAKE, LIGHT, DEEP, REM)


@dataclass(frozen=True, slots=True)
class Params:
    """The free parameters. See the module and docs/sleep-estimate.md."""

    # An epoch counts as moved above this peak movement, in g.
    move_g: float = 0.05
    # ...or when gravity swung by this much from the epoch before, in g.
    turn_g: float = 0.15
    # Epochs either side that an epoch is judged over (5 = 5.5 minutes).
    window: int = 5
    # Share of moved epochs in the window that makes an epoch awake.
    awake_move: float = 0.6
    # ...or a smaller share of them, when the heart rate over the window is
    # this far above the night's low.
    awake_some: float = 0.45
    awake_heart_rate: float = 0.30
    # SDNN / RMSSD at or above which the heart is "unsettled".
    rem_ratio: float = 2.0
    # ...and how far above the night's 10th-percentile heart rate it must be.
    rem_heart_rate: float = 0.10
    # Minutes after sleep began before an unsettled, still epoch can be REM.
    rem_latency_minutes: float = 45.0
    # SDNN / RMSSD at or below which a motionless window can be deep sleep...
    deep_ratio: float = 1.5
    # ...when the heart rate, second by second, also spreads no wider than
    # this over ``steady_window`` epochs either side, in bpm.
    deep_steadiness: float = 1.6
    steady_window: int = 2
    # Epochs before the window in which nothing may have moved either.
    deep_settle: int = 6
    # How much the skin must have warmed over ``warm_window`` epochs, in
    # degrees Celsius: going into deep sleep the wrist warms.
    deep_warming: float = 0.08
    warm_window: int = 20
    # Epochs either side of the majority vote.
    smooth: int = 2
    # Minutes without an awake epoch that start the sleep...
    onset_minutes: float = 5.0
    # ...once the heart rate is this far below its level on lying still.
    onset_drop: float = 0.10
    # Minutes of "wake" (or of no records) that close a sleep period.
    end_wake_minutes: float = 20.0
    # Minutes flagged "sleep" below which a period is not reported.
    min_sleep_minutes: float = 20.0


@dataclass(slots=True)
class _Epoch:
    index: int
    # One bit per second already folded in: a batch sent twice counts once.
    seen: int = 0
    heart_sum: int = 0
    heart_sq: int = 0
    heart_n: int = 0
    move_max: float = 0.0
    gravity_sum: list[float] = field(default_factory=lambda: [0.0, 0.0, 0.0])
    gravity_n: int = 0
    # Beat intervals: count, sum and sum of squares, and the same for the
    # differences between neighbours.
    rr_n: int = 0
    rr_sum: float = 0.0
    rr_sq: float = 0.0
    diff_n: int = 0
    diff_sq: float = 0.0
    flags: dict[str, int] = field(default_factory=dict)
    oxygen_sum: int = 0
    oxygen_n: int = 0
    skin_sum: float = 0.0
    skin_n: int = 0

    @property
    def heart_rate(self) -> float | None:
        return self.heart_sum / self.heart_n if self.heart_n else None

    @property
    def gravity(self) -> tuple[float, float, float] | None:
        if not self.gravity_n:
            return None
        n = self.gravity_n
        return (
            self.gravity_sum[0] / n,
            self.gravity_sum[1] / n,
            self.gravity_sum[2] / n,
        )

    @property
    def flag(self) -> str | None:
        if not self.flags:
            return None
        return max(self.flags.items(), key=lambda item: item[1])[0]


@dataclass(frozen=True, slots=True)
class SleepSummary:
    """One sleep period, as estimated."""

    start: int
    end: int
    complete: bool
    minutes: dict[str, float]
    # Minutes inside the period for which no records arrived.
    missing_minutes: float
    resting_heart_rate: float | None
    hrv_rmssd_ms: float | None
    respiratory_rate: float | None
    blood_oxygen: float | None
    skin_temperature: float | None
    # (epoch start, stage) for every epoch of the period, None where missing.
    stages: tuple[tuple[int, str | None], ...] = ()
    # The stretches awake between falling asleep and the end.
    wake_events: int | None = None

    @property
    def time_in_bed_minutes(self) -> float:
        """Return the minutes from the start of the sleep to its end."""
        return (self.end - self.start) / 60

    @property
    def sleep_minutes(self) -> float:
        """Return the minutes of the period spent asleep."""
        return sum(self.minutes[stage] for stage in (LIGHT, DEEP, REM))

    @property
    def restorative_minutes(self) -> float:
        """Return the minutes of deep and REM sleep together."""
        return self.minutes[DEEP] + self.minutes[REM]

    @property
    def efficiency(self) -> float | None:
        """Return the share of the staged time spent asleep, in percent."""
        staged = self.sleep_minutes + self.minutes[AWAKE]
        return 100 * self.sleep_minutes / staged if staged > 0 else None

    def as_dict(self) -> dict[str, Any]:
        """Return the summary without its epochs, to be stored."""
        return {
            "start": self.start,
            "end": self.end,
            "minutes": dict(self.minutes),
            "missing_minutes": self.missing_minutes,
            "resting_heart_rate": self.resting_heart_rate,
            "hrv_rmssd_ms": self.hrv_rmssd_ms,
            "respiratory_rate": self.respiratory_rate,
            "blood_oxygen": self.blood_oxygen,
            "skin_temperature": self.skin_temperature,
            "wake_events": self.wake_events,
        }

    @classmethod
    def from_dict(cls, stored: Any) -> SleepSummary | None:
        """Return a stored summary, or None if it is not one."""

        def number(key: str) -> float | None:
            value = stored.get(key)
            return float(value) if isinstance(value, int | float) else None

        if not isinstance(stored, dict):
            return None
        start, end, minutes = (
            stored.get("start"),
            stored.get("end"),
            stored.get("minutes"),
        )
        if (
            not isinstance(start, int)
            or not isinstance(end, int)
            or end <= start
            or not isinstance(minutes, dict)
            or any(not isinstance(minutes.get(stage), int | float) for stage in STAGES)
        ):
            return None
        return cls(
            start=start,
            end=end,
            complete=True,
            minutes={stage: float(minutes[stage]) for stage in STAGES},
            missing_minutes=number("missing_minutes") or 0.0,
            resting_heart_rate=number("resting_heart_rate"),
            hrv_rmssd_ms=number("hrv_rmssd_ms"),
            respiratory_rate=number("respiratory_rate"),
            blood_oxygen=number("blood_oxygen"),
            skin_temperature=number("skin_temperature"),
            wake_events=(
                events
                if isinstance(events := stored.get("wake_events"), int)
                and not isinstance(events, bool)
                and events >= 0
                else None
            ),
        )


def _percentile(values: list[float], share: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    position = share * (len(ordered) - 1)
    low = int(position)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def _median(values: list[float]) -> float | None:
    return _percentile(values, 0.5)


def breathing_rate(intervals_ms: list[int] | list[float]) -> float | None:
    """Return breaths a minute from a run of beat intervals, or None.

    A sleeper's heart speeds up breathing in and slows breathing out. The
    intervals are laid out in time, evened to two samples a second, and the
    strongest rhythm in the breathing band is taken.
    """
    if len(intervals_ms) < 60:
        return None
    middle = _median(list(intervals_ms))
    assert middle is not None
    beats = [v for v in intervals_ms if abs(v - middle) < 0.3 * middle]
    if len(beats) < 60:
        return None
    times = []
    clock = 0.0
    for value in beats:
        clock += value / 1000.0
        times.append(clock)
    step = 1.0 / BREATH_SAMPLE_HZ
    count = int((times[-1] - times[0]) / step)
    if count < 120:
        return None
    # Linear interpolation onto an even grid.
    series: list[float] = []
    cursor = 0
    for position in range(count):
        moment = times[0] + position * step
        while cursor + 1 < len(times) - 1 and times[cursor + 1] < moment:
            cursor += 1
        t0, t1 = times[cursor], times[cursor + 1]
        v0, v1 = beats[cursor], beats[cursor + 1]
        share = (moment - t0) / (t1 - t0) if t1 > t0 else 0.0
        series.append(v0 + (v1 - v0) * share)
    # Take out the drift: subtract a 15-second running mean.
    half = int(7.5 * BREATH_SAMPLE_HZ)
    prefix = [0.0]
    for value in series:
        prefix.append(prefix[-1] + value)
    detrended = []
    for position in range(count):
        low = max(0, position - half)
        high = min(count, position + half + 1)
        detrended.append(series[position] - (prefix[high] - prefix[low]) / (high - low))
    # A Hann window, then the power at each frequency of the band.
    windowed = [
        value * (0.5 - 0.5 * math.cos(2 * math.pi * position / (count - 1)))
        for position, value in enumerate(detrended)
    ]
    best_power = 0.0
    best_index = -1
    powers: list[float] = []
    bins = round((BREATH_BAND[1] - BREATH_BAND[0]) / BREATH_BIN_HZ) + 1
    for index in range(bins):
        frequency = BREATH_BAND[0] + index * BREATH_BIN_HZ
        omega = 2 * math.pi * frequency / BREATH_SAMPLE_HZ
        # Goertzel: the power at one frequency in one pass.
        coefficient = 2 * math.cos(omega)
        s1 = s2 = 0.0
        for value in windowed:
            s1, s2 = value + coefficient * s1 - s2, s1
        power = s1 * s1 + s2 * s2 - coefficient * s1 * s2
        powers.append(power)
        if power > best_power:
            best_power, best_index = power, index
    if best_index < 0 or best_power <= 0:
        return None
    # A peak on the edge of the band is the shoulder of something outside it.
    if best_index in (0, bins - 1):
        return None
    left, right = powers[best_index - 1], powers[best_index + 1]
    denominator = left - 2 * best_power + right
    shift = 0.5 * (left - right) / denominator if denominator else 0.0
    frequency = BREATH_BAND[0] + (best_index + shift) * BREATH_BIN_HZ
    return 60.0 * frequency


class SleepTracker:
    """Folds records into epochs and estimates the sleep they describe."""

    def __init__(self, params: Params | None = None) -> None:
        """Initialize the tracker."""
        self.params = params or Params()
        self._epochs: dict[int, _Epoch] = {}
        self._newest = -1
        # The last interval folded in and the second it came from.
        self._last_interval: tuple[int, int] | None = None
        # Raw intervals of breathing blocks still filling, and the rate of
        # each finished block.
        self._block_intervals: dict[int, list[int]] = {}
        self._breaths: dict[int, float] = {}
        self._closed_at: int | None = None
        # The newest epoch that had to go to keep the memory bounded.
        self._dropped = -1
        # The epoch up to which the strap has nothing more to send.
        self._nothing_until = -1
        self._cache: tuple[int, list[SleepSummary]] | None = None
        self._version = 0

    # --- Taking records in ----------------------------------------------

    def add(self, record: HistoryRecord) -> None:
        """Fold one record in. Records may come late, twice, or with gaps."""
        index = record.timestamp // EPOCH_SECONDS
        if self._newest >= 0 and index <= self._newest - MAX_EPOCHS:
            return
        epoch = self._epochs.get(index)
        if epoch is None:
            epoch = self._epochs[index] = _Epoch(index)
        bit = 1 << (record.timestamp % EPOCH_SECONDS)
        if epoch.seen & bit:
            return
        epoch.seen |= bit
        self._version += 1
        if record.heart_rate:
            epoch.heart_sum += record.heart_rate
            epoch.heart_sq += record.heart_rate * record.heart_rate
            epoch.heart_n += 1
        if record.movement_g is not None and math.isfinite(record.movement_g):
            epoch.move_max = max(epoch.move_max, record.movement_g)
        if all(math.isfinite(axis) for axis in record.gravity_g):
            for axis in range(3):
                epoch.gravity_sum[axis] += record.gravity_g[axis]
            epoch.gravity_n += 1
        if record.rest_state:
            epoch.flags[record.rest_state] = epoch.flags.get(record.rest_state, 0) + 1
        if record.blood_oxygen is not None:
            epoch.oxygen_sum += record.blood_oxygen
            epoch.oxygen_n += 1
        if record.skin_temperature_c is not None:
            epoch.skin_sum += record.skin_temperature_c
            epoch.skin_n += 1
        block = index // BREATH_BLOCK_EPOCHS
        for value in record.rr_intervals_ms:
            if not MIN_INTERVAL_MS <= value <= MAX_INTERVAL_MS:
                self._last_interval = None
                continue
            epoch.rr_n += 1
            epoch.rr_sum += value
            epoch.rr_sq += value * value
            last = self._last_interval
            # Neighbours only: the interval before came from this second or
            # one of the two before it, and is not wildly different.
            if (
                last is not None
                and 0 <= record.timestamp - last[0] <= 2
                and abs(value - last[1]) < MAX_INTERVAL_STEP * last[1]
            ):
                difference = value - last[1]
                epoch.diff_n += 1
                epoch.diff_sq += difference * difference
            self._last_interval = (record.timestamp, value)
            self._block_intervals.setdefault(block, []).append(value)
        if index > self._newest:
            self._newest = index
            self._close_blocks(block)
            self._prune()

    def add_many(self, records: Iterable[HistoryRecord]) -> None:
        """Fold a batch of records in."""
        for record in records:
            self.add(record)

    def finish(self) -> None:
        """Close a sleep period that is still open, as if the wearer got up.

        For the end of a recording. In live use a period closes when the
        strap's flag has said "wake" for long enough.
        """
        self._close_blocks(None)
        self._closed_at = self._newest
        self._version += 1

    def nothing_until(self, timestamp: int) -> None:
        """Note that the strap has sent all it has recorded up to ``timestamp``.

        Off the wrist it stores no records. One taken off on waking up would
        otherwise leave the sleep open until it is worn again.
        """
        index = timestamp // EPOCH_SECONDS
        if index > self._nothing_until:
            self._nothing_until = index
            self._version += 1

    def _close_blocks(self, current: int | None) -> None:
        for block in [
            b for b in self._block_intervals if current is None or b < current
        ]:
            intervals = self._block_intervals.pop(block)
            # Wanted: beats covering at least 80% of the block's five minutes.
            if sum(intervals) >= 0.8 * BREATH_BLOCK_EPOCHS * EPOCH_SECONDS * 1000:
                rate = breathing_rate(intervals)
                if rate is not None:
                    self._breaths[block] = rate

    def _prune(self) -> None:
        if len(self._epochs) <= MAX_EPOCHS:
            return
        horizon = self._newest - MAX_EPOCHS
        for index in [i for i in self._epochs if i <= horizon]:
            del self._epochs[index]
            self._dropped = max(self._dropped, index)
        for block in [b for b in self._breaths if b * BREATH_BLOCK_EPOCHS <= horizon]:
            del self._breaths[block]

    # --- Reading the estimate out ---------------------------------------

    @property
    def current_stage(self) -> str | None:
        """Return the estimated stage, a few minutes behind the newest record.

        None when no sleep period is open. A stage is judged over the epochs
        either side of it and then voted on, so the newest one that can be
        given lies three and a half minutes back. Past the last epoch that
        was judged asleep, the wearer is awake: lying awake, or up.
        """
        periods = self._periods()
        if not periods or periods[-1].complete:
            return None
        period = periods[-1]
        lag = self.params.window + self.params.smooth
        wanted = (self._newest - lag) * EPOCH_SECONDS
        if wanted >= period.end:
            return AWAKE
        for start, stage in reversed(period.stages):
            if start == wanted:
                return stage
            if start < wanted:
                break
        return None

    @property
    def last_sleep(self) -> SleepSummary | None:
        """Return the most recent sleep period that has ended."""
        for period in reversed(self._periods()):
            if period.complete:
                return period
        return None

    @property
    def sleep_in_progress(self) -> SleepSummary | None:
        """Return the sleep period that is still open, as estimated so far."""
        periods = self._periods()
        if periods and not periods[-1].complete:
            return periods[-1]
        return None

    def _periods(self) -> list[SleepSummary]:
        if self._cache is not None and self._cache[0] == self._version:
            return self._cache[1]
        summaries = [
            summary
            for first, last, complete in self._find_periods()
            if (summary := self._summarise(first, last, complete)) is not None
        ]
        self._cache = (self._version, summaries)
        return summaries

    def _find_periods(self) -> list[tuple[int, int, bool]]:
        """Return (first epoch, last epoch flagged sleep, complete) per period."""
        params = self.params
        end_gap = int(params.end_wake_minutes * 60 / EPOCH_SECONDS)
        periods: list[tuple[int, int, bool]] = []
        run_start: int | None = None
        opened: int | None = None
        last_sleep = -1
        sleep_epochs = 0
        wake_since: int | None = None
        # The records before the first one kept here are gone. Until something
        # below ends a period, one that opens is the rest of what they began.
        cut = self._dropped >= 0
        previous: int | None = self._dropped if cut else None

        def close(complete: bool) -> None:
            nonlocal opened, sleep_epochs
            if (
                opened is not None
                # One whose beginning is gone would read as a shorter sleep
                # each time.
                and not (complete and cut)
                and sleep_epochs * EPOCH_SECONDS >= params.min_sleep_minutes * 60
            ):
                periods.append((opened, last_sleep, complete))
            opened = None
            sleep_epochs = 0

        for index in sorted(self._epochs):
            flag = self._epochs[index].flag
            if previous is not None and index - previous > end_gap:
                # Records were missing for too long: whatever was open ended.
                close(True)
                cut = False
                run_start = None
                wake_since = None
            if flag == "wake":
                if wake_since is None:
                    wake_since = index
                if index - wake_since >= end_gap:
                    close(True)
                    cut = False
                run_start = None
            elif flag is not None:
                wake_since = None
                if run_start is None:
                    run_start = index
                if flag == "sleep":
                    if opened is None:
                        opened = run_start
                    last_sleep = index
                    sleep_epochs += 1
            previous = index
        if opened is not None:
            ended = (
                self._closed_at is not None and self._closed_at >= last_sleep
            ) or self._nothing_until - self._newest > end_gap
            close(ended)
        return periods

    def _summarise(self, first: int, last: int, complete: bool) -> SleepSummary | None:
        epochs = [self._epochs.get(index) for index in range(first, last + 1)]
        moved = self._moved(epochs)
        awake = self._awake(moved)
        start = self._onset(epochs, awake)
        if start is None:
            return None
        epochs = epochs[start:]
        stages = self._stage(epochs, moved[start:], awake[start:])
        asleep_positions = [
            p for p, stage in enumerate(stages) if stage in (LIGHT, DEEP, REM)
        ]
        if not asleep_positions:
            return None
        end = asleep_positions[-1]
        origin = first + start
        # A sleep that is over is given from one five-minute mark to another:
        # the first after it began and the last before it ended.
        # A start that was not seen, because the records begin in the middle
        # of the sleep, stays where the records begin.
        lead = -origin % SNAP_EPOCHS if start else 0
        tail = (origin + end + 1) % SNAP_EPOCHS
        if complete and end + 1 - lead - tail >= SNAP_EPOCHS:
            epochs = epochs[lead : end + 1 - tail]
            stages = stages[lead : end + 1 - tail]
            origin += lead
            asleep_positions = [
                p for p, stage in enumerate(stages) if stage in (LIGHT, DEEP, REM)
            ]
            if not asleep_positions:
                return None
            end = len(stages) - 1
        span = range(end + 1)
        minutes = dict.fromkeys(STAGES, 0.0)
        missing = 0.0
        for position in span:
            stage = stages[position]
            if stage is None:
                missing += EPOCH_SECONDS / 60
            else:
                minutes[stage] += EPOCH_SECONDS / 60
        asleep = [epochs[p] for p in asleep_positions]
        asleep = [epoch for epoch in asleep if epoch is not None]
        heart = [epoch.heart_rate for epoch in asleep if epoch.heart_rate is not None]
        # Variability: the last five minutes that are mostly deep sleep.
        # Failing that, all the deep sleep, or all the sleep when there is
        # little of it.
        settled: list[_Epoch] = []
        for block in range((end + 1) // HRV_BLOCK_EPOCHS - 1, -1, -1):
            positions = range(block * HRV_BLOCK_EPOCHS, (block + 1) * HRV_BLOCK_EPOCHS)
            if 2 * sum(stages[p] == DEEP for p in positions) < HRV_BLOCK_EPOCHS:
                continue
            found = [epoch for p in positions if (epoch := epochs[p]) is not None]
            if sum(epoch.diff_n for epoch in found) >= 100:
                settled = found
                break
        if not settled:
            settled = [
                epoch
                for p in asleep_positions
                if stages[p] == DEEP and (epoch := epochs[p]) is not None
            ]
            if len(settled) * EPOCH_SECONDS < MIN_DEEP_SECONDS:
                settled = asleep
        diff_n = sum(epoch.diff_n for epoch in settled)
        diff_sq = sum(epoch.diff_sq for epoch in settled)
        oxygen_n = sum(epoch.oxygen_n for epoch in asleep)
        skin_n = sum(epoch.skin_n for epoch in asleep)

        # Breathing: the blocks that lie wholly in light and deep sleep, where
        # it is regular; all the sleep when there are too few of those.
        def rates_within(indexes: set[int]) -> list[float]:
            return [
                rate
                for block, rate in self._breaths.items()
                if all(
                    block * BREATH_BLOCK_EPOCHS + offset in indexes
                    for offset in range(BREATH_BLOCK_EPOCHS)
                )
            ]

        rates = rates_within(
            {
                epoch.index
                for p in asleep_positions
                if stages[p] != REM and (epoch := epochs[p]) is not None
            }
        )
        if len(rates) < 3:
            rates = rates_within({epoch.index for epoch in asleep})
        return SleepSummary(
            start=origin * EPOCH_SECONDS,
            end=(origin + end + 1) * EPOCH_SECONDS,
            complete=complete,
            minutes=minutes,
            missing_minutes=missing,
            resting_heart_rate=_median(heart),
            hrv_rmssd_ms=math.sqrt(diff_sq / diff_n) if diff_n >= 100 else None,
            respiratory_rate=_median(rates) if len(rates) >= 3 else None,
            blood_oxygen=(
                sum(epoch.oxygen_sum for epoch in asleep) / oxygen_n
                if oxygen_n
                else None
            ),
            skin_temperature=(
                sum(epoch.skin_sum for epoch in asleep) / skin_n if skin_n else None
            ),
            stages=tuple(
                ((origin + position) * EPOCH_SECONDS, stages[position])
                for position in span
            ),
            wake_events=sum(
                1
                for stage, _run in groupby(
                    stages[asleep_positions[0] : asleep_positions[-1] + 1]
                )
                if stage == AWAKE
            ),
        )

    def _moved(self, epochs: list[_Epoch | None]) -> list[bool | None]:
        """Return, per epoch, whether the wearer moved or turned; None where missing."""
        params = self.params
        moved: list[bool | None] = []
        previous_gravity = None
        for epoch in epochs:
            if epoch is None:
                moved.append(None)
                previous_gravity = None
                continue
            turned = False
            gravity = epoch.gravity
            if gravity is not None and previous_gravity is not None:
                turned = math.dist(gravity, previous_gravity) > params.turn_g
            previous_gravity = gravity
            moved.append(epoch.move_max > params.move_g or turned)
        return moved

    def _awake(self, moved: list[bool | None]) -> list[bool | None]:
        """Return, per epoch, whether enough of its window moved; None where missing."""
        params = self.params
        count = len(moved)
        awake: list[bool | None] = []
        for position, own in enumerate(moved):
            if own is None:
                awake.append(None)
                continue
            present = [
                moved[p]
                for p in range(
                    max(0, position - params.window),
                    min(count, position + params.window + 1),
                )
                if moved[p] is not None
            ]
            awake.append(sum(present) / len(present) >= params.awake_move)
        return awake

    def _onset(
        self, epochs: list[_Epoch | None], awake: list[bool | None]
    ) -> int | None:
        """Return the position of the epoch sleep starts in."""
        params = self.params
        run_length = max(1, int(params.onset_minutes * 60 / EPOCH_SECONDS))
        # The heart rate on lying still: the first stretch of the period.
        early = [
            epoch.heart_rate
            for epoch in epochs[:run_length]
            if epoch is not None and epoch.heart_rate is not None
        ]
        reference = sum(early) / len(early) if early else None
        by_flag = next(
            (
                p
                for p, epoch in enumerate(epochs)
                if epoch is not None and epoch.flag == "sleep"
            ),
            None,
        )
        for position in range(len(epochs) - run_length + 1):
            if by_flag is not None and position >= by_flag:
                break
            stretch = range(position, position + run_length)
            if any(awake[p] is not False for p in stretch):
                continue
            rates = [
                epoch.heart_rate
                for p in stretch
                if (epoch := epochs[p]) is not None and epoch.heart_rate is not None
            ]
            if not rates or reference is None:
                continue
            if sum(rates) / len(rates) <= reference * (1 - params.onset_drop):
                return position
        return by_flag

    def _steadiness(self, epochs: list[_Epoch | None], position: int) -> float | None:
        """Return the spread of the heart rate, second by second, around an epoch."""
        window = self.params.steady_window
        count = total = squares = 0
        for p in range(
            max(0, position - window), min(len(epochs), position + window + 1)
        ):
            other = epochs[p]
            if other is None:
                continue
            count += other.heart_n
            total += other.heart_sum
            squares += other.heart_sq
        if count <= 30:
            return None
        return math.sqrt(max(0.0, squares / count - (total / count) ** 2))

    def _stage(
        self,
        epochs: list[_Epoch | None],
        moved: list[bool | None],
        awake: list[bool | None],
    ) -> list[str | None]:
        """Return the stage of each epoch from the start of sleep; None where missing."""
        params = self.params
        count = len(epochs)
        heart = [
            e.heart_rate for e in epochs if e is not None and e.heart_rate is not None
        ]
        low = _percentile(heart, 0.10)
        latency = params.rem_latency_minutes * 60 / EPOCH_SECONDS
        skin = [
            e.skin_sum / e.skin_n if e is not None and e.skin_n else None
            for e in epochs
        ]
        raw: list[str | None] = []
        for position, epoch in enumerate(epochs):
            if epoch is None:
                raw.append(None)
                continue
            window = range(
                max(0, position - params.window),
                min(count, position + params.window + 1),
            )
            rr_n = rr_sum = rr_sq = diff_sq = 0.0
            diff_n = 0
            still = True
            present = stirred = heart_sum = heart_n = 0
            for p in window:
                other = epochs[p]
                if other is None:
                    continue
                still = still and not moved[p]
                present += 1
                stirred += bool(moved[p])
                heart_sum += other.heart_sum
                heart_n += other.heart_n
                rr_n += other.rr_n
                rr_sum += other.rr_sum
                rr_sq += other.rr_sq
                diff_n += other.diff_n
                diff_sq += other.diff_sq
            ratio = None
            if rr_n >= 60 and diff_n >= 30 and diff_sq > 0:
                variance = max(0.0, rr_sq / rr_n - (rr_sum / rr_n) ** 2)
                ratio = math.sqrt(variance) / math.sqrt(diff_sq / diff_n)
            rate = epoch.heart_rate
            # Stirring with the heart rate well up is awake too.
            roused = (
                bool(low)
                and heart_n > 0
                and stirred >= params.awake_some * present
                and heart_sum / heart_n >= low * (1 + params.awake_heart_rate)
            )
            # Deep sleep takes a while to settle into.
            settled = still and not any(
                moved[p]
                for p in range(
                    max(0, position - params.window - params.deep_settle), position
                )
            )
            # ...and the wrist warms on the way in. Where a reading is missing
            # there is nothing to go by, and this is not asked.
            now = skin[position]
            before = (
                skin[position - params.warm_window]
                if position >= params.warm_window
                else None
            )
            warmed = (
                now is None or before is None or now - before >= params.deep_warming
            )
            if awake[position] or roused:
                stage = AWAKE
            elif (
                ratio is not None
                and ratio >= params.rem_ratio
                and rate is not None
                and low is not None
                and rate >= low * (1 + params.rem_heart_rate)
                and position >= latency
            ):
                stage = REM
            elif (
                settled
                and warmed
                and ratio is not None
                and ratio <= params.deep_ratio
                and (spread := self._steadiness(epochs, position)) is not None
                and spread <= params.deep_steadiness
            ):
                stage = DEEP
            else:
                stage = LIGHT
            raw.append(stage)
        # Majority vote; a tie keeps the epoch's own stage.
        smoothed: list[str | None] = []
        for position, stage in enumerate(raw):
            if stage is None:
                smoothed.append(None)
                continue
            votes = Counter(
                raw[p]
                for p in range(
                    max(0, position - params.smooth),
                    min(count, position + params.smooth + 1),
                )
                if raw[p] is not None
            )
            best = max(votes.values())
            winners = [name for name, n in votes.items() if n == best]
            smoothed.append(stage if stage in winners else winners[0])
        return smoothed
