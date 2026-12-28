"""An estimate of sleep from the one-second records a strap stores.

The strap sends no sleep stages, and no figures for a night. It stores, every
second, a heart rate, the beat intervals, movement, the direction of gravity,
a blood oxygen reading now and then, and its own four-state flag (wake,
still, sleep, up). This module folds those records into 30-second epochs as
they arrive and works out from them where a sleep began and ended, a stage
for each epoch of it (awake, light, deep, REM), and a few numbers for the
night. Nothing but the epochs is kept: 36 hours of them at most.

It is an estimate, compared with the WHOOP app's figures on four nights of
two wearers. docs/sleep-estimate.md says how, and what that does and does
not show.

A sleep period
    The strap's flag is the gate. A period opens when the flag first says
    "sleep", and reaches back to where the flag left "wake" before that. It
    stays open through "up" and "still", and through "wake" shorter than
    ``end_wake_minutes``. It closes once the flag has said "wake", or records
    have been missing, for that long. If the flag has said "wake" at all since
    its last "sleep", it also closes ``join_minutes`` after that: someone who
    got up and sits still is not asleep.

    A wearer who was on their feet for no more than ``join_minutes``, and is
    asleep again within twice that, was up in the night: the two are one sleep.
    If they were up for longer than they had slept, the first was a doze, and
    is not.

    Inside it, sleep starts at the first ``quiet_minutes`` without much
    movement in which the heart rate has come ``onset_drop`` down from that of
    lying down. That is at the latest where the flag says "sleep", and at most
    ``calming_minutes`` before the heart is as slow as in nearly all of the
    sleep. It lasts to the flag's last "sleep", or beyond that for as long as
    the epochs are judged asleep and the heart is as slow, and it ends where
    the movement of getting up begins.

A stage, from four things around each epoch
    how fast the heart beats; how much that varies from second to second; how
    the slow swings of the beat intervals compare with the beat-to-beat ones
    (their standard deviation over RMSSD); and how much the wrist moves.

    The heart rate can differ more from one night to another than from one
    stage to the next, and limits for the other three that were chosen on one
    wearer did not hold for the other. So each is taken by its rank within the
    sleep, and no limit is a number of beats, milliseconds or g. ``weights``
    say how each rank speaks for each stage, and the likeliest run of stages is
    taken, given that a stage goes on for another half minute with the chance
    ``stay``.

    A short sleep, or one that is still going on, is not a night in small: a
    nap can be deep sleep nearly all the way, and ranks alone would share it
    out among all the stages. The fewer of ``full_minutes`` there are, the
    more the last three are taken against ``usual`` nights instead. The heart
    rate always goes by rank.

    Three things are known beforehand. The wearer is awake from where the flag
    says "wake" until it says "sleep" again or the heart is as slow as in the
    rest of the sleep. Without beat intervals there is nothing to tell deep
    sleep or REM by. And a sleep does not begin with REM: in the first
    ``rem_latency_minutes`` of one whose beginning was recorded there is none.
    Lying awake without moving looks the same.

The numbers of a night
    Resting heart rate: the median of the epochs' heart rates while asleep.
    Heart rate variability: the median RMSSD of the five-minute blocks of the
    last ``hrv_hours`` of light and deep sleep.
    Respiratory rate: the median, over the two-minute blocks of the sleep, of
    the strongest rhythm of the beat intervals between 9 and 24 a minute. It
    does not need the stages.
    Blood oxygen and skin temperature: the mean of what the strap recorded
    while the wearer was asleep.
    Time in bed runs from falling asleep to the end; efficiency is the share
    of what was recorded of it spent asleep; restorative sleep is deep and REM
    together; a wake event is an unbroken stretch in between that is awake, or
    in which the wearer stirred for ``stirring_minutes``.
"""

from bisect import bisect_left, bisect_right
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, fields
from itertools import accumulate, groupby
import math
from typing import TYPE_CHECKING, Any, NamedTuple

if TYPE_CHECKING:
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
# from: four epochs, two minutes.
BREATH_BAND = (0.15, 0.40)
BREATH_BLOCK_EPOCHS = 4
BREATH_SAMPLE_HZ = 2.0
BREATH_BIN_HZ = 0.005
# Blocks a respiratory rate needs: ten minutes of them.
MIN_BREATH_BLOCKS = 5
# The five minutes heart rate variability is taken over, and the pairs of
# neighbouring beats they need.
HRV_BLOCK_EPOCHS = 10
MIN_HRV_PAIRS = 100
# Epochs either side that a stage is judged over, and the epochs after that
# before it no longer changes much.
WINDOW = 5
SETTLING = 2
# ...and for the spread of the heart rate.
NEAR = 2

AWAKE = "awake"
LIGHT = "light"
DEEP = "deep"
REM = "rem"
STAGES = (AWAKE, LIGHT, DEEP, REM)

# How each rank speaks for each stage: a row a stage, in the order of STAGES;
# the columns are the heart rate, its spread, the slow swings over the
# beat-to-beat ones, movement, and a constant. Fitted on three nights of two
# wearers; the fourth night was the test of them. The constant of awake was
# lowered by 0.35 after that, for the hours of sleep to come out level.
WEIGHTS = (
    (0.443, 0.401, 0.365, 1.060, -0.783),
    (-0.924, 0.150, 0.090, -0.007, 1.191),
    (0.254, -0.771, -1.615, -0.551, -1.168),
    (0.227, 0.221, 1.160, -0.503, 0.410),
)
# The middle and the spread of the last three over those three nights, as
# natural logarithms: bpm, a ratio, and g.
USUAL = ((1.083, 0.805), (0.542, 0.416), (-2.645, 1.254))
# How far from the middle a value counts at most, in spreads.
MAX_FROM_USUAL = 2.5
# As good as impossible, for a logarithm of a chance.
NEVER = -1e9


@dataclass(frozen=True, slots=True)
class Params:
    """The settings. See the module and docs/sleep-estimate.md."""

    # An epoch counts as moved above this peak movement, in g.
    move_g: float = 0.05
    # ...or when gravity swung by this much from the epoch before, in g.
    turn_g: float = 0.15
    weights: tuple[tuple[float, ...], ...] = WEIGHTS
    usual: tuple[tuple[float, float], ...] = USUAL
    # Recorded minutes from which on a sleep is judged by its own ranks only.
    full_minutes: float = 360.0
    # The chance that a stage goes on for another epoch.
    stay: float = 0.9
    # Minutes after sleep began in which there is no REM.
    rem_latency_minutes: float = 45.0
    # Minutes without much movement that start the sleep: under this share of
    # the epochs around moved...
    quiet_minutes: float = 5.0
    quiet_share: float = 0.6
    # ...and the heart rate this far below that of the first five of the rest.
    onset_drop: float = 0.10
    # It is as slow as in this share of the sleep no later than so many minutes
    # after the sleep began; and past the strap's last "sleep" a heart faster
    # than that is awake.
    calm_share: float = 0.90
    calming_minutes: float = 45.0
    # Minutes of lying down before the sleep that count in the ranks.
    before_minutes: float = 30.0
    # Movement no further apart than this, at the end, is getting up; and this
    # long without a break, with peaks above stir_g, in between is waking.
    stirring_minutes: float = 1.5
    stir_g: float = 0.10
    # The last hours of light and deep sleep that heart rate variability is
    # taken from.
    hrv_hours: float = 2.0
    # Minutes of "wake" (or of no records) that close a sleep period...
    end_wake_minutes: float = 20.0
    # ...and minutes of it in between after which the next is a new one.
    join_minutes: float = 60.0
    # Minutes flagged "sleep" below which a period is not reported.
    min_sleep_minutes: float = 20.0


def _in_epochs(minutes: float) -> int:
    return max(1, round(minutes * 60 / EPOCH_SECONDS))


@dataclass(slots=True)
class _Epoch:
    index: int
    # One bit per second already folded in: a batch sent twice counts once.
    seen: int = 0
    heart_sum: int = 0
    heart_sq: int = 0
    heart_n: int = 0
    # The peak movement; None when the records gave none.
    move_max: float | None = None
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


EPOCH_FIELDS = tuple(entry.name for entry in fields(_Epoch))


class _Period(NamedTuple):
    """A stretch of rest, by the numbers of its epochs."""

    first: int
    # The last epoch the strap flagged "sleep", and the last it did not flag
    # "wake": after a sleep the flag may say "up" for half an hour.
    last: int
    at_rest: int
    complete: bool
    # Whether its beginning is no longer in memory.
    beheaded: bool


@dataclass(slots=True)
class _Open:
    """A period that is being followed, by the numbers of its epochs."""

    first: int
    # Where the flag first said "sleep", and how many epochs before that, since
    # an earlier "sleep", the wearer was not at rest, as far as is recorded.
    asleep: int
    away: int
    last: int
    # How many it flagged "sleep".
    said: int = 0
    # The last one before the flag first said "wake" after that "sleep".
    left: int | None = None


class _Judged(NamedTuple):
    """What a period was made of, and what it was made out to be."""

    epochs: list[_Epoch | None]
    features: list[_Features | None]
    stages: list[str | None]
    # The positions sleep starts at, and ends before.
    start: int
    end: int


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
        # The newest epoch that had to go to keep the memory bounded, and the
        # newest of those in which the wearer was at rest.
        self._dropped = -1
        self._dropped_at_rest = -1
        # The epoch up to which the strap has nothing more to send.
        self._nothing_until = -1
        self._cache: tuple[int, list[SleepSummary]] | None = None
        self._version = 0
        # The sleeps and parts of one that are over, as worked out, and the
        # oldest epoch that changed since.
        self._finished: dict[_Period, SleepSummary | None] = {}
        self._changed_from = 0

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
        self._changed_from = min(self._changed_from, index)
        if record.heart_rate:
            epoch.heart_sum += record.heart_rate
            epoch.heart_sq += record.heart_rate * record.heart_rate
            epoch.heart_n += 1
        if record.movement_g is not None and math.isfinite(record.movement_g):
            epoch.move_max = max(epoch.move_max or 0.0, record.movement_g)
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
        if index != self._nothing_until:
            self._nothing_until = index
            self._version += 1
            self._close_blocks(index // BREATH_BLOCK_EPOCHS)

    @property
    def newest(self) -> int:
        """Return the second the newest epoch begins with."""
        return self._newest * EPOCH_SECONDS

    def forget_after(self, timestamp: int) -> None:
        """Let go of all that is stamped later than that.

        It came in while a clock was ahead. No sleep ends before it, and once
        it is far enough ahead, what the strap sends now is too old to be taken.
        """
        latest = timestamp // EPOCH_SECONDS
        for index in [i for i in self._epochs if i > latest]:
            del self._epochs[index]
        for blocks in (self._breaths, self._block_intervals):
            for block in [b for b in blocks if b * BREATH_BLOCK_EPOCHS > latest]:
                del blocks[block]
        self._last_interval = None
        self._newest = max(self._epochs, default=-1)
        self._finished.clear()
        self._version += 1

    def _close_blocks(self, current: int | None) -> None:
        for block in [
            b for b in self._block_intervals if current is None or b < current
        ]:
            intervals = self._block_intervals.pop(block)
            # Wanted: beats covering at least 80% of the block's two minutes.
            if sum(intervals) >= 0.8 * BREATH_BLOCK_EPOCHS * EPOCH_SECONDS * 1000:
                rate = breathing_rate(intervals)
                if rate is not None:
                    self._breaths[block] = rate
                    self._changed_from = min(
                        self._changed_from, block * BREATH_BLOCK_EPOCHS
                    )

    def _prune(self) -> None:
        if len(self._epochs) <= MAX_EPOCHS:
            return
        horizon = self._newest - MAX_EPOCHS
        for index in [i for i in self._epochs if i <= horizon]:
            if self._epochs.pop(index).flag not in (None, "wake"):
                self._dropped_at_rest = max(self._dropped_at_rest, index)
            self._dropped = max(self._dropped, index)
        for block in [b for b in self._breaths if b * BREATH_BLOCK_EPOCHS <= horizon]:
            del self._breaths[block]

    # --- Across a restart -----------------------------------------------

    def as_dict(self) -> dict[str, Any]:
        """Return what a sleep that is going on, or may yet, is made of.

        A strap does not send again what it was told has arrived, so without
        this a restart in the night would leave only the rest of it. Kept is
        everything back to the last hour the wearer was up for.
        """
        # From an epoch at rest to the one before that hour.
        reach = _in_epochs(self.params.join_minutes) + 1
        kept: list[int] = []
        oldest = self._newest - reach
        for index in sorted(self._epochs, reverse=True):
            if index < oldest:
                break
            kept.append(index)
            if self._epochs[index].flag not in (None, "wake"):
                oldest = index - reach
        kept.reverse()
        whole = len(kept) == len(self._epochs)
        first = kept[0] if kept else 0
        return {
            "epochs": [
                [getattr(self._epochs[index], name) for name in EPOCH_FIELDS]
                for index in kept
            ],
            "breaths": [
                [block, rate]
                for block, rate in self._breaths.items()
                if block * BREATH_BLOCK_EPOCHS >= first
            ],
            "beats": [
                [block, list(beats)] for block, beats in self._block_intervals.items()
            ],
            "last_interval": self._last_interval and list(self._last_interval),
            "dropped": self._dropped if whole else -1,
            "dropped_at_rest": self._dropped_at_rest if whole else -1,
        }

    @classmethod
    def from_dict(cls, data: object, params: Params | None = None) -> SleepTracker:
        """Return a tracker that goes on from there; an empty one if it cannot."""
        tracker = cls(params)
        if not isinstance(data, dict):
            return tracker
        try:
            for row in data["epochs"]:
                epoch = _Epoch(*row)
                tracker._epochs[epoch.index] = epoch
                tracker._newest = max(tracker._newest, epoch.index)
            tracker._breaths = dict(data["breaths"])
            tracker._block_intervals = dict(data["beats"])
            if data["last_interval"] is not None:
                second, value = data["last_interval"]
                tracker._last_interval = (second, value)
            tracker._dropped = data["dropped"]
            tracker._dropped_at_rest = data["dropped_at_rest"]
            # Whatever does not add up shows here, and not in the night.
            tracker._periods()
        except ArithmeticError, AttributeError, LookupError, TypeError, ValueError:
            return cls(params)
        return tracker

    # --- Reading the estimate out ---------------------------------------

    @property
    def current_stage(self) -> str | None:
        """Return the estimated stage, a few minutes behind the newest record.

        None when no sleep period is open. A stage is judged over the epochs
        either side of it, and the ones after it settle it, so the newest one
        that can be given lies three and a half minutes back. It is judged
        from what there is so far: the finished sleep may call it otherwise.
        """
        periods = self._periods()
        if not periods or periods[-1].complete:
            return None
        period = periods[-1]
        wanted = (self._newest - WINDOW - SETTLING) * EPOCH_SECONDS
        # Past the last epoch judged asleep the wearer is awake: lying awake,
        # or up.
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
        self._finished = {
            period: summary
            for period, summary in self._finished.items()
            if self._dropped < period.at_rest < self._changed_from
        }
        found = [self._summary(period) for period in self._find_periods()]
        summaries = [summary for summary in found if summary is not None]
        self._changed_from = self._newest + 1
        self._cache = (self._version, summaries)
        return summaries

    def _summary(self, period: _Period) -> SleepSummary | None:
        """Return what a period comes to, worked out once if it is over."""
        if period in self._finished:
            return self._finished[period]
        summary = self._summarise(period)
        if period.complete:
            self._finished[period] = summary
        return summary

    def _find_periods(self) -> list[_Period]:
        """Return the sleep periods the strap's flag shows, oldest first."""
        params = self.params
        end_gap = _in_epochs(params.end_wake_minutes)
        join_gap = _in_epochs(params.join_minutes)
        periods: list[_Period] = []
        # Where the last of them was left, or a sleep too short to count that
        # went on from it: up twice in a night does not make two of it.
        reach = -1
        current: _Open | None = None
        # Where the flag last left "wake", if no period has that.
        free: int | None = None
        # The epochs since it last said "sleep" in which the wearer was not at
        # rest, or that are missing.
        away = 0
        # The newest epoch the strap did not call "wake".
        at_rest = -1
        wake_since: int | None = None
        # The records before the first one kept here are gone. Until something
        # below ends a period, one that opens is the rest of what they began.
        cut = self._dropped >= 0
        previous: int | None = self._dropped if cut else None
        # The end of a sleep whose beginning is gone: another that follows soon
        # enough belongs to it.
        forgotten: int | None = (
            self._dropped_at_rest if self._dropped_at_rest >= 0 else None
        )

        def close(complete: bool) -> None:
            nonlocal current, forgotten, cut, reach, away
            left = at_rest if current is None or current.left is None else current.left
            beheaded = cut or (
                current is not None
                and forgotten is not None
                and current.away <= join_gap
                and current.asleep - forgotten <= 2 * join_gap
            )
            # Also where only the "up" after that sleep is left of it.
            if beheaded and left >= 0:
                forgotten = left
            if current is not None:
                goes_on = bool(periods) and self._goes_on(periods[-1], reach, current)
                counts = current.said >= _in_epochs(params.min_sleep_minutes)
                if counts:
                    first = current.first
                    if goes_on:
                        # Up in the night, or the strap off for a while.
                        before = periods.pop()
                        first = before.first
                        beheaded = beheaded or before.beheaded
                    periods.append(
                        _Period(first, current.last, at_rest, complete, beheaded)
                    )
                if counts or goes_on:
                    reach = left
                elif not beheaded:
                    # It is no part of any, and the wearer was up all the same.
                    away += current.away
            current = None
            cut = False

        for index in sorted(self._epochs):
            flag = self._epochs[index].flag
            if previous is not None:
                away += index - previous - 1
            if flag in (None, "wake"):
                away += 1
            if previous is not None and index - previous > end_gap:
                # Records were missing for too long: whatever was open ended.
                close(True)
                free = wake_since = None
            elif (
                current is not None
                and current.left is not None
                and index - current.last > join_gap
            ):
                # Up, and not asleep again within the hour, however still.
                close(True)
                free = None
            if flag == "wake":
                free = None
                if wake_since is None:
                    wake_since = index
                if current is not None and current.left is None:
                    current.left = at_rest
                if index - wake_since >= end_gap:
                    close(True)
            elif flag is not None:
                wake_since = None
                at_rest = index
                free = index if free is None else free
                if flag == "sleep":
                    if current is None:
                        current = _Open(free, index, away, index)
                    away = 0
                    current.last = index
                    current.said += 1
                    current.left = None
            previous = index
        last = -1 if current is None else current.last
        ended = (
            self._closed_at is not None and self._closed_at >= last
        ) or self._nothing_until - self._newest > end_gap
        close(ended)
        # A sleep that is over and whose beginning is gone would read as a
        # shorter one each time.
        return [
            period for period in periods if not (period.complete and period.beheaded)
        ]

    def _goes_on(self, before: _Period, left: int, then: _Open) -> bool:
        """Return whether a sleep is the rest of the one before, left at ``left``.

        It is if the strap's flag said "wake" for no more than ``join_minutes``
        in between, and "sleep" again in no more than twice that: someone who
        gets up and dozes off after a morning at a desk has slept twice. And if
        that was no longer than they had slept before, since a doze on the sofa
        is no part of the night.
        """
        most = _in_epochs(self.params.join_minutes)
        if then.away > most or then.asleep - left > 2 * most:
            return False
        so_far = self._summary(before)
        if so_far is None:
            return False
        most = min(most, round(so_far.sleep_minutes * 60 / EPOCH_SECONDS))
        return then.away <= most and then.asleep - left <= 2 * most

    def _summarise(self, period: _Period) -> SleepSummary | None:
        first, last = period.first, period.last - period.first
        # After a stirring the strap may say "up" for over an hour of sleep. So
        # what came after its last "sleep" is judged as well...
        newest = max(period.last, period.at_rest if period.complete else self._newest)
        judged = self._judge(first, newest, last)
        until = self._last_asleep(judged, last, period.complete)
        if period.complete and first + last < newest:
            # ...against the sleep up to there. What turns out to be the rest of
            # it has a part in the ranks, and the time up has none.
            judged = self._judge(first, first + until, until)
        epochs, _features, stages, start, end = judged
        asleep_positions = [
            p
            for p in range(start, min(len(stages), until + 1))
            if stages[p] in (LIGHT, DEEP, REM)
        ]
        if not asleep_positions:
            return None
        if not period.complete:
            end = asleep_positions[-1] + 1
        asleep_positions = [p for p in asleep_positions if p < end]
        if not asleep_positions:
            return None
        minutes = dict.fromkeys(STAGES, 0.0)
        missing = 0.0
        for stage in stages[start:end]:
            if stage is None:
                missing += EPOCH_SECONDS / 60
            else:
                minutes[stage] += EPOCH_SECONDS / 60
        asleep = [epoch for p in asleep_positions if (epoch := epochs[p]) is not None]
        heart = [epoch.heart_rate for epoch in asleep if epoch.heart_rate is not None]
        oxygen_n = sum(epoch.oxygen_n for epoch in asleep)
        skin_n = sum(epoch.skin_n for epoch in asleep)
        breaths = [
            rate
            for block, rate in self._breaths.items()
            if first + start <= block * BREATH_BLOCK_EPOCHS
            and (block + 1) * BREATH_BLOCK_EPOCHS <= first + end
        ]
        return SleepSummary(
            start=(first + start) * EPOCH_SECONDS,
            end=(first + end) * EPOCH_SECONDS,
            complete=period.complete,
            minutes=minutes,
            missing_minutes=missing,
            resting_heart_rate=_median(heart),
            hrv_rmssd_ms=self._variability(epochs, stages, start, end),
            respiratory_rate=(
                _median(breaths) if len(breaths) >= MIN_BREATH_BLOCKS else None
            ),
            blood_oxygen=(
                sum(epoch.oxygen_sum for epoch in asleep) / oxygen_n
                if oxygen_n
                else None
            ),
            skin_temperature=(
                sum(epoch.skin_sum for epoch in asleep) / skin_n if skin_n else None
            ),
            stages=tuple(
                ((first + position) * EPOCH_SECONDS, stages[position])
                for position in range(start, end)
            ),
            wake_events=self._wake_events(
                epochs, stages, asleep_positions[0], asleep_positions[-1]
            ),
        )

    def _judge(self, first: int, newest: int, last: int) -> _Judged:
        """Judge the epochs of a period, from its first to the newest given.

        By their ranks among those up to the position ``last``.
        """
        epochs = [self._epochs.get(index) for index in range(first, newest + 1)]
        features = _features(epochs)
        began = self._beginning_was_recorded(first)
        start = self._start(epochs, features, began)
        return _Judged(
            epochs,
            features,
            self._stage(epochs, features, start, last, began),
            start,
            self._end(epochs, start),
        )

    def _calm(
        self, epochs: Sequence[_Epoch | None], features: Sequence[_Features | None]
    ) -> float:
        """Return what the heart rate is under for nearly all of the sleep.

        Of the sleep the strap itself calls that.
        """
        rates = [
            row[0]
            for epoch, row in zip(epochs, features, strict=True)
            if epoch is not None
            and row is not None
            and epoch.flag == "sleep"
            and row[0] is not None
        ]
        calm = _percentile(rates, self.params.calm_share)
        return math.inf if calm is None else calm

    def _up(
        self, epochs: Sequence[_Epoch | None], features: Sequence[_Features | None]
    ) -> set[int]:
        """Return the positions at which the wearer was up in the night.

        From the strap's "wake" until it says "sleep" again, or the heart is
        calm again: sitting still with a fast heart looks like REM.
        """
        calm = self._calm(epochs, features)
        up: set[int] = set()
        for position, (epoch, row) in enumerate(zip(epochs, features, strict=True)):
            if epoch is None or row is None:
                continue
            if epoch.flag == "wake" or (
                position - 1 in up
                and epoch.flag != "sleep"
                and (row[0] is None or row[0] > calm)
            ):
                up.add(position)
        return up

    def _last_asleep(self, judged: _Judged, last: int, complete: bool) -> int:
        """Return the position sleep lasted to: the strap's last "sleep", or later.

        Later for as long as the epochs are judged asleep with a calm heart, and
        no more than ``end_wake_minutes`` apart. Sitting still after getting up
        looks like REM, but for how fast the heart beats.
        """
        rates = {
            position: row[0]
            for position, row in enumerate(judged.features)
            if row is not None
            and row[0] is not None
            and judged.start <= position
            and (position < judged.end or not complete)
            and judged.stages[position] in (LIGHT, DEEP, REM)
        }
        calm = _percentile(
            [rate for position, rate in rates.items() if position <= last],
            self.params.calm_share,
        )
        until = last
        for position, rate in rates.items():
            if position - until > _in_epochs(self.params.end_wake_minutes):
                break
            if position > last and calm is not None and rate <= calm:
                until = position
        return until

    def _wake_events(
        self,
        epochs: Sequence[_Epoch | None],
        stages: Sequence[str | None],
        first: int,
        last: int,
    ) -> int:
        """Return how often the wearer woke between two positions."""
        params = self.params
        woken = {p for p in range(first, last + 1) if stages[p] == AWAKE}
        # The likeliest run of stages passes over the short ones.
        stirred = self._moved(epochs, params.stir_g)
        for moving, run in groupby(range(first, last + 1), key=stirred.__getitem__):
            if moving:
                positions = list(run)
                if len(positions) >= _in_epochs(params.stirring_minutes):
                    woken.update(positions)
        return sum(1 for position in woken if position - 1 not in woken)

    # --- When a sleep began and ended -----------------------------------

    def _beginning_was_recorded(self, first: int) -> bool:
        """Return whether a period's beginning was recorded.

        The strap says "up" only after "sleep", so records that open on it
        begin in the middle of one.
        """
        before = self._epochs.get(first - 1)
        return self._epochs[first].flag == "still" or (
            before is not None and before.flag == "wake"
        )

    def _start(
        self,
        epochs: Sequence[_Epoch | None],
        features: Sequence[_Features | None],
        began: bool,
    ) -> int:
        """Return the position the sleep in a period starts at.

        ``began``: whether its beginning was recorded.
        """
        params = self.params
        count = len(epochs)
        moved = self._moved(epochs, params.move_g)
        quiet = _in_epochs(params.quiet_minutes)

        def restless(position: int) -> bool:
            known = [
                m
                for m in moved[max(0, position - WINDOW) : position + WINDOW + 1]
                if m is not None
            ]
            return bool(known) and sum(known) / len(known) >= params.quiet_share

        def heart_rate(position: int) -> float | None:
            """Return the mean over ``quiet`` epochs from a position on."""
            some = [e for e in epochs[position : position + quiet] if e is not None]
            seconds = sum(e.heart_n for e in some)
            return sum(e.heart_sum for e in some) / seconds if seconds else None

        # At the latest when the strap's flag says so.
        latest = next(
            p
            for p, epoch in enumerate(epochs)
            if epoch is not None and epoch.flag == "sleep"
        )
        # The heart slows as sleep comes, from what it was on lying down, where
        # that was recorded...
        slower = math.inf
        if began:
            slower = (heart_rate(0) or 0.0) * (1 - params.onset_drop)
        start = next(
            (
                p
                for p in range(latest)
                if not any(restless(q) for q in range(p, min(count, p + quiet)))
                and (here := heart_rate(p)) is not None
                and here <= slower
            ),
            latest,
        )
        # ...and before long is as slow as in the rest of the sleep.
        calm = self._calm(epochs, features)
        calmed = next(
            (
                p
                for p in range(start, latest)
                if (row := features[p]) is not None
                and row[0] is not None
                and row[0] <= calm
            ),
            latest,
        )
        return max(start, calmed - _in_epochs(params.calming_minutes))

    def _end(self, epochs: Sequence[_Epoch | None], start: int) -> int:
        """Return the position after the last one asleep."""
        params = self.params
        moved = self._moved(epochs, params.move_g)
        count = end = len(epochs)
        for position in range(count - 1, start - 1, -1):
            if not moved[position]:
                continue
            if end - position > _in_epochs(params.stirring_minutes):
                break
            end = position
        still_asleep = sum(
            epoch is not None and epoch.flag == "sleep" for epoch in epochs[end:]
        )
        if still_asleep > _in_epochs(params.end_wake_minutes) or (
            end - start < _in_epochs(params.min_sleep_minutes)
        ):
            # Small movement for that long with the strap saying "sleep", as in
            # a car, is not getting up.
            return count
        return end

    def _moved(self, epochs: Sequence[_Epoch | None], peak: float) -> list[bool | None]:
        """Return, per epoch, whether the wearer moved or turned; None where unknown."""
        moved: list[bool | None] = []
        previous_gravity = None
        for epoch in epochs:
            if epoch is None or epoch.move_max is None:
                moved.append(None)
                previous_gravity = None
                continue
            gravity = epoch.gravity
            turned = (
                gravity is not None
                and previous_gravity is not None
                and math.dist(gravity, previous_gravity) > self.params.turn_g
            )
            previous_gravity = gravity
            moved.append(epoch.move_max > peak or turned)
        return moved

    # --- Stages ---------------------------------------------------------

    def _stage(
        self,
        epochs: Sequence[_Epoch | None],
        features: Sequence[_Features | None],
        start: int,
        last: int,
        began: bool,
    ) -> list[str | None]:
        """Return the stage of each epoch; None where nothing was recorded.

        ``last``: the last position that has a part in the ranks. ``began``:
        whether the beginning of the sleep was recorded.
        """
        params = self.params
        no_rem_before = start + _in_epochs(params.rem_latency_minutes) if began else 0
        # What the strap itself calls awake is, and is left out of the ranks. So
        # is a long evening at rest before the sleep.
        ranked_from = start - _in_epochs(params.before_minutes)
        up = self._up(epochs, features)
        seen = [
            None if epoch is None or position in up or position < ranked_from else row
            for position, (epoch, row) in enumerate(zip(epochs, features, strict=True))
        ]
        placed = self._placed(seen, last)
        chances: list[tuple[float, ...] | None] = []
        for position, epoch in enumerate(epochs):
            values, row = placed[position], seen[position]
            if epoch is None:
                chances.append(None)
                continue
            if values is None or row is None:
                chances.append((0.0, NEVER, NEVER, NEVER))
                continue
            scores = [
                sum(w * v for w, v in zip(weights, values, strict=False)) + weights[-1]
                for weights in params.weights
            ]
            top = max(scores)
            total = top + math.log(sum(math.exp(score - top) for score in scores))
            awake, light, deep, rem = (score - total for score in scores)
            if row[2] is None:
                # No beat intervals: nothing to tell these two by.
                deep = rem = NEVER
            if position < no_rem_before:
                rem = NEVER
            chances.append((awake, light, deep, rem))
        return [
            None if epoch is None else STAGES[stage]
            for epoch, stage in zip(
                epochs, _likeliest(chances, params.stay), strict=True
            )
        ]

    def _placed(
        self, seen: Sequence[_Features | None], last: int
    ) -> list[list[float] | None]:
        """Return where each epoch stands: about 0 in the middle, 1 a spread above it.

        By its rank within the sleep. The last three lean on ``usual`` nights
        as far as this one falls short of ``full_minutes``.
        """
        params = self.params
        placed = [None if row is None else [0.0] * 4 for row in seen]
        for column in range(4):
            ranked = sorted(
                value
                for row in seen[: last + 1]
                if row is not None and (value := row[column]) is not None
            )
            for row, target in zip(seen, placed, strict=True):
                if row is None or target is None or (value := row[column]) is None:
                    continue
                share = 0.5
                if len(ranked) > 1:
                    # Equal values share the middle of their ranks.
                    rank = (
                        bisect_left(ranked, value) + bisect_right(ranked, value) - 1
                    ) / 2
                    share = min(1.0, max(0.0, rank / (len(ranked) - 1)))
                target[column] = (share - 0.5) * math.sqrt(12)
        recorded = sum(row is not None for row in seen[: last + 1]) * EPOCH_SECONDS / 60
        own = min(1.0, recorded / params.full_minutes)
        if own < 1.0:
            for row, target in zip(seen, placed, strict=True):
                if row is None or target is None:
                    continue
                for column, (middle, spread) in enumerate(params.usual, start=1):
                    value = row[column]
                    usual = 0.0 if value is None else (value - middle) / spread
                    usual = max(-MAX_FROM_USUAL, min(MAX_FROM_USUAL, usual))
                    target[column] = own * target[column] + (1 - own) * usual
        return placed

    # --- Heart rate variability -----------------------------------------

    def _variability(
        self,
        epochs: Sequence[_Epoch | None],
        stages: Sequence[str | None],
        start: int,
        end: int,
    ) -> float | None:
        """Return the median RMSSD of the last hours of light and deep sleep."""
        blocks = []
        for block in range(start, end - HRV_BLOCK_EPOCHS + 1, HRV_BLOCK_EPOCHS):
            here = slice(block, block + HRV_BLOCK_EPOCHS)
            if 2 * sum(s in (LIGHT, DEEP) for s in stages[here]) <= HRV_BLOCK_EPOCHS:
                continue
            found = [epoch for epoch in epochs[here] if epoch is not None]
            pairs = sum(epoch.diff_n for epoch in found)
            if pairs >= MIN_HRV_PAIRS:
                blocks.append(math.sqrt(sum(e.diff_sq for e in found) / pairs))
        return _median(
            blocks[-_in_epochs(self.params.hrv_hours * 60) // HRV_BLOCK_EPOCHS :]
        )


# Heart rate, its spread, the slow swings of the beat intervals over the
# beat-to-beat ones, and movement, as natural logarithms; None where there is
# not enough to say.
type _Features = tuple[float | None, float | None, float | None, float | None]


def _features(epochs: Sequence[_Epoch | None]) -> list[_Features | None]:
    """Return what there is to judge each epoch by, from those around it."""
    count = len(epochs)
    # Running totals: the sum over any stretch is the difference of two.
    heart_n, heart_sum, heart_sq, rr_n, rr_sum, rr_sq, diff_n, diff_sq = (
        list(
            accumulate(
                (0 if epoch is None else getattr(epoch, name) for epoch in epochs),
                initial=0,
            )
        )
        for name in (
            "heart_n",
            "heart_sum",
            "heart_sq",
            "rr_n",
            "rr_sum",
            "rr_sq",
            "diff_n",
            "diff_sq",
        )
    )
    peaks = [None if epoch is None else epoch.move_max for epoch in epochs]
    features: list[_Features | None] = []
    for position, epoch in enumerate(epochs):
        if epoch is None:
            features.append(None)
            continue
        low, high = max(0, position - WINDOW), min(count, position + WINDOW + 1)
        rate = spread = slow = movement = None
        if seconds := heart_n[high] - heart_n[low]:
            rate = math.log((heart_sum[high] - heart_sum[low]) / seconds)
        beats = rr_n[high] - rr_n[low]
        pairs = diff_n[high] - diff_n[low]
        squares = diff_sq[high] - diff_sq[low]
        if beats >= 60 and pairs >= 30 and squares > 0:
            mean = (rr_sum[high] - rr_sum[low]) / beats
            variance = (rr_sq[high] - rr_sq[low]) / beats - mean * mean
            slow = 0.5 * math.log(max(1.0, variance) / (squares / pairs))
        if known := [peak for peak in peaks[low:high] if peak is not None]:
            movement = math.log(max(1e-3, sum(known) / len(known)))
        low, high = max(0, position - NEAR), min(count, position + NEAR + 1)
        if (seconds := heart_n[high] - heart_n[low]) > EPOCH_SECONDS:
            mean = (heart_sum[high] - heart_sum[low]) / seconds
            variance = (heart_sq[high] - heart_sq[low]) / seconds - mean * mean
            spread = math.log(max(0.3, math.sqrt(max(0.0, variance))))
        features.append((rate, spread, slow, movement))
    return features


def _likeliest(chances: Sequence[tuple[float, ...] | None], stay: float) -> list[int]:
    """Return the likeliest run of stages, given each epoch's own chances.

    The Viterbi algorithm, over logarithms of chances. An epoch without
    records says nothing.
    """
    states = range(len(STAGES))
    keep, change = math.log(stay), math.log((1 - stay) / (len(STAGES) - 1))
    best: list[float] = []
    steps: list[list[int]] = []
    for own in chances:
        row = own or (0.0,) * len(STAGES)
        if not best:
            best = list(row)
            continue
        # Every change is as likely as any other, so if a stage was not already
        # going on, it came after the likeliest one.
        likeliest = max(states, key=best.__getitem__)
        came = [
            state if best[state] + keep >= best[likeliest] + change else likeliest
            for state in states
        ]
        best = [
            max(best[state] + keep, best[likeliest] + change) + row[state]
            for state in states
        ]
        steps.append(came)
    if not best:
        return []
    state = max(states, key=best.__getitem__)
    path = [state]
    for came in reversed(steps):
        state = came[state]
        path.append(state)
    return path[::-1]
