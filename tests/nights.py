"""Made-up nights of stored records, for the tests of the sleep estimate.

A night is a list of phases. Each phase gives the wearer a heart that beats at
a pace, whose rate goes up and down over some seconds by a set amount, and
whose beat intervals swing fast (with the breath, every four seconds) and slow
(once a minute) by set amounts; a body that moves or lies still; and the state
the strap's own flag shows. The estimate goes by these four, and the phases
have about the values the stages of the recorded nights have:

==========  ====  ======  =============================  ========
phase       rate  wobble  slow over beat-to-beat swings  movement
==========  ====  ======  =============================  ========
light       58    2 bpm   about 1.7                      0.04 g
deep        55    1 bpm   about 0.9                      0.012 g
rem         64    4 bpm   about 2.3                      0.03 g
awake       72    4 bpm   about 2.3                      0.02 g
==========  ====  ======  =============================  ========
"""

from dataclasses import dataclass
from functools import lru_cache
import math

from custom_components.whoop_ble.protocol.const import REST_STATE_LABELS
from custom_components.whoop_ble.protocol.records import HistoryRecord

from .sim import record_content

# The breath the fast swing follows: every four seconds, fifteen a minute.
BREATH_SECONDS = 4.0
SLOW_SECONDS = 60.0
# The wave the heart rate goes up and down in.
WOBBLE_SECONDS = 25.0


@dataclass(frozen=True)
class Phase:
    """A stretch of a night in which nothing about the wearer changes."""

    minutes: float
    rest_state: str
    # Milliseconds between beats, and how far the fast and slow swings go.
    beat: int = 1030
    fast: int = 20
    slow: int = 45
    # Beats a minute by which the rate spreads around its middle.
    wobble: float = 2.0
    # Whether the strap has beat intervals to send: it has none in motion.
    intervals: bool = True
    movement: float = 0.04
    # The wearer turns over at the start of every minute.
    turning: bool = False
    skin: float = 34.5
    # A blood oxygen reading in the first half minute of every twentieth.
    oxygen: int | None = None


def up_and_about(minutes: float) -> Phase:
    """Return the wearer on their feet."""
    return Phase(
        minutes,
        "wake",
        beat=700,
        intervals=False,
        movement=0.4,
        turning=True,
        skin=31.0,
    )


def lying_still(minutes: float, rest_state: str = "still") -> Phase:
    """Return the wearer in bed, awake, with a heart that has not come down."""
    return Phase(
        minutes,
        rest_state,
        beat=830,
        fast=15,
        slow=40,
        wobble=4.0,
        movement=0.02,
        skin=33.0,
    )


def light(minutes: float, rest_state: str = "sleep") -> Phase:
    """Return light sleep."""
    return Phase(minutes, rest_state, oxygen=96 if rest_state == "sleep" else None)


def deep(minutes: float) -> Phase:
    """Return deep sleep: a slow, even heart, and a wrist that lies still."""
    return Phase(
        minutes,
        "sleep",
        beat=1090,
        fast=45,
        slow=40,
        wobble=1.0,
        movement=0.012,
        skin=35.5,
        oxygen=95,
    )


def rem(minutes: float) -> Phase:
    """Return REM sleep."""
    return Phase(
        minutes,
        "sleep",
        beat=940,
        fast=20,
        slow=60,
        wobble=4.0,
        movement=0.03,
        oxygen=97,
    )


def stirring(minutes: float) -> Phase:
    """Return the wearer awake in bed and moving."""
    return Phase(
        minutes,
        "up",
        beat=860,
        wobble=6.0,
        intervals=False,
        movement=0.3,
        turning=True,
    )


def night(start: int, phases: list[Phase]) -> list[HistoryRecord]:
    """Return one record a second for the phases, from ``start`` on."""
    return list(_night(start, tuple(phases)))


@lru_cache(maxsize=8)
def _night(start: int, phases: tuple[Phase, ...]) -> tuple[HistoryRecord, ...]:
    records: list[HistoryRecord] = []
    second = start
    # When the next beat falls, in seconds from the start.
    next_beat = 0.0
    for phase in phases:
        for _ in range(round(phase.minutes * 60)):
            elapsed = second - start
            beats: list[int] = []
            while next_beat < elapsed + 1:
                interval = (
                    phase.beat
                    + phase.fast * math.sin(2 * math.pi * next_beat / BREATH_SECONDS)
                    + phase.slow * math.sin(2 * math.pi * next_beat / SLOW_SECONDS)
                )
                if next_beat >= elapsed:
                    beats.append(round(interval))
                next_beat += interval / 1000.0
            turn = (elapsed // 60) % 4 if phase.turning else 0
            gravity = [
                (0.0, 0.0, 1.0),
                (1.0, 0.0, 0.0),
                (0.0, 1.0, 0.0),
                (0.0, 0.0, -1.0),
            ][turn]
            measuring = phase.oxygen is not None and elapsed % 1200 < 30
            records.append(
                HistoryRecord(
                    index=elapsed + 1,
                    timestamp=second,
                    heart_rate=round(
                        60000 / phase.beat
                        + phase.wobble
                        * math.sqrt(2)
                        * math.sin(2 * math.pi * elapsed / WOBBLE_SECONDS)
                    ),
                    rr_intervals_ms=tuple(beats[:4]) if phase.intervals else (),
                    movement_g=phase.movement,
                    gravity_g=gravity,
                    steps=0,
                    activity="still",
                    skin_temperature_c=phase.skin,
                    rest_state=phase.rest_state,
                    blood_oxygen=phase.oxygen if measuring else None,
                )
            )
            second += 1
    return tuple(records)


# A night of about seven hours in bed: 25 minutes to fall asleep, three
# cycles of sleep with ten minutes awake between the second and the third,
# and the strap's flag half an hour behind the wearer at the start.
FULL_NIGHT = [
    up_and_about(20),
    lying_still(5, "wake"),
    lying_still(20),
    light(30, "still"),
    light(20),
    deep(40),
    light(20),
    rem(20),
    light(30),
    deep(30),
    light(20),
    rem(30),
    stirring(10),
    light(30),
    deep(20),
    light(30),
    rem(40),
    light(20),
    up_and_about(30),
]
# What it holds, in minutes, between falling asleep and the last sleep.
FULL_NIGHT_MINUTES = {"awake": 10, "light": 200, "deep": 90, "rem": 90}
# Minutes from its start to the wearer falling asleep, and to getting up.
FULL_NIGHT_ASLEEP_AFTER = 45
FULL_NIGHT_UP_AFTER = 435

# An hour and a half of sleep, for the tests that go through a strap.
SHORT_NIGHT = [
    lying_still(5, "wake"),
    lying_still(10),
    light(30),
    deep(30),
    light(30),
    up_and_about(25),
]


def contents(records: list[HistoryRecord]) -> list[bytes]:
    """Return the records as a strap stores them, to be sent by a simulated one."""
    numbers = {label: number for number, label in REST_STATE_LABELS.items()}
    return [
        record_content(
            record.timestamp,
            index=record.index,
            heart_rate=record.heart_rate,
            steps=record.steps,
            skin_raw=round((record.skin_temperature_c or 0) * 100),
            rest_state=numbers[record.rest_state or "wake"],
            movement=record.movement_g or 0.0,
            # A strap counts in 1/1024 s.
            intervals=tuple(round(ms * 1024 / 1000) for ms in record.rr_intervals_ms),
            oxygen=record.blood_oxygen or 0,
            gravity=record.gravity_g,
        )
        for record in records
    ]
