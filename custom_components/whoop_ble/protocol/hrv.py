"""Heart rate variability from beat-to-beat intervals."""

from collections import deque
import math

from .const import RR_MAX_MS, RR_MIN_MS

# How far back intervals count, how many it takes for a value, and how much
# an interval may differ from the one before it and still be a heartbeat.
WINDOW_SECONDS = 120.0
MIN_INTERVALS = 10
MAX_STEP_RATIO = 0.25


def rmssd(intervals_ms: list[int] | tuple[int, ...]) -> float | None:
    """Return the root mean square of successive differences, in milliseconds.

    Intervals outside what a heart does are left out, and so is a step
    between two intervals that differ by more than a quarter of the shorter
    one: that is a missed or an extra beat, not variability.
    """
    squares: list[float] = []
    previous: int | None = None
    for interval in intervals_ms:
        if not RR_MIN_MS <= interval <= RR_MAX_MS:
            previous = None
            continue
        if previous is not None:
            if abs(interval - previous) <= MAX_STEP_RATIO * min(interval, previous):
                squares.append(float(interval - previous) ** 2)
        previous = interval
    if len(squares) < MIN_INTERVALS - 1:
        return None
    return round(math.sqrt(sum(squares) / len(squares)), 1)


class RollingRmssd:
    """Heart rate variability over the last two minutes of intervals.

    A strap sends no intervals while the wrist moves. The last value then
    stays: it is only replaced once enough new intervals have arrived.
    """

    def __init__(self, window_seconds: float = WINDOW_SECONDS) -> None:
        """Initialize the window."""
        self._window = window_seconds
        self._intervals: deque[tuple[float, int]] = deque()
        self.value: float | None = None
        self.last_interval_ms: int | None = None

    def add(self, now: float, intervals_ms: tuple[int, ...]) -> float | None:
        """Add the intervals received at ``now`` and return the current value."""
        for interval in intervals_ms:
            self._intervals.append((now, interval))
            self.last_interval_ms = interval
        while self._intervals and now - self._intervals[0][0] > self._window:
            self._intervals.popleft()
        if intervals_ms:
            current = rmssd([interval for _, interval in self._intervals])
            if current is not None:
                self.value = current
        return self.value

    def clear(self) -> None:
        """Forget everything, as when the strap disconnects."""
        self._intervals.clear()
        self.value = None
        self.last_interval_ms = None
