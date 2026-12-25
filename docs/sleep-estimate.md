# The sleep estimate

A WHOOP strap sends no sleep stages and no figures for a night. In standalone
mode, with its stored records read by Home Assistant, this integration works
out an estimate of both from those records, in Home Assistant, with nothing
sent anywhere. This page says how, and how the estimate compared with the
WHOOP app on the one night it has been checked against.

It is an estimate. It was looked at against one night of one wearer, and
nothing here has been held back to test it on.

## What goes in

Every second the strap stores a heart rate, the beat intervals, how much the
wrist moved, the direction of gravity, its own sleep state (`wake`, `still`,
`sleep`, `up`) and now and then a blood oxygen reading
([protocol notes](protocol.md#stored-records)). The records are folded into
30-second stretches as they arrive. Only those are kept, 36 hours of them at
most, in memory.

## How a sleep is found

The strap's own sleep state is the gate. A sleep period opens when the state
first says `sleep`, and reaches back to where the state left `wake` before
that: on the night checked, the strap said `sleep` 43 minutes after the app's
sleep start. The period stays open through `up` and `still`. It closes once
the state has said `wake`, or records have been missing, for 20 minutes.

Inside the period, sleep starts at the first five minutes without movement in
which the heart rate has come down by a tenth from where it was when the
wearer first lay still, and at the latest when the strap says `sleep`. It
ends at the last stretch that is not awake.

## How a stage is given

Each 30-second stretch is judged over the five stretches either side of it:

- **Awake:** the wearer moved, or turned over, in at least half of them.
- **REM:** the body is still and the heart is not settled. The slow swings of
  the beat intervals outweigh the beat-to-beat ones (their standard deviation
  is at least twice their RMSSD), the heart rate is a tenth above the night's
  low, and sleep began at least 45 minutes ago.
- **Deep:** nothing moved in the whole window and the beat-to-beat swings
  lead (the same ratio is at most 1.35).
- **Light:** everything else.

A majority vote over two stretches either side then removes flicker.

## The figures of a night

| Figure | How |
| --- | --- |
| Resting heart rate | The median heart rate over the sleep |
| Heart rate variability | RMSSD of the beat intervals over the deep sleep, or over all the sleep when there are under five minutes of deep sleep |
| Respiratory rate | The heart speeds up breathing in and slows breathing out. For every five minutes that lie wholly in sleep, the strongest rhythm of the beat intervals between 9 and 24 a minute is taken; the figure is the median of those |
| Blood oxygen, skin temperature | The mean of what the strap recorded during the sleep |
| Time in bed | From falling asleep to the end of the last stretch asleep |
| Efficiency | The share of the time in bed spent asleep |
| Restorative sleep | Deep and REM together |
| Wake events | The unbroken stretches awake in between |

## In Home Assistant

- **Sleep stage** is the stage three and a half minutes back, the newest one
  that can be judged, and the records it is judged from arrive every two
  minutes. It has no value until the strap has said `sleep` for 20 minutes,
  and none once the sleep period has closed. Past the last stretch judged
  asleep it reads awake.
- **The last sleep** (start, end, duration, minutes of each stage, and the
  figures above) appears once the period has closed: 20 minutes after the
  strap's state went to `wake`. It stays until the next sleep ends, is kept
  in Home Assistant's storage across restarts, and is removed with the strap.
- A sleep of under 20 minutes is not reported.

## One night against the WHOOP app

The night of 2026-12-23 to 2026-12-24, one wearer, a WHOOP 5.0 on firmware
`50.44.1.0`. The strap's 27,989 one-second records of that night are in the
repository as plain numbers, with the stage timeline and the figures the app
showed for it (`tests/fixtures/whoop5_night.json`). The tests feed them to
the estimate two minutes at a time, as a strap would, and check what follows
(`tests/test_sleep.py`).

| | Estimate | WHOOP app | Difference |
| --- | ---: | ---: | ---: |
| Sleep start | 01:07:30 | 01:10 | 2.5 min early |
| Sleep end | 07:57:00 | 07:55 | 2 min late |
| Hours of sleep | 5 h 24 min | 5 h 28 min | -4 min |
| Awake | 85 min | 77 min | +8 |
| Light | 183 min | 189 min | -6 |
| Deep | 54 min | 56 min | -2 |
| REM | 88 min | 83 min | +5 |
| Resting heart rate | 55.0 bpm | 54 bpm | +1.0 |
| Heart rate variability | 44.8 ms | 49 ms | -4.2 |
| Respiratory rate | 15.8 a minute | 16.1 a minute | -0.3 |
| Blood oxygen | 95.0 % | not shown | |
| Skin temperature | 34.87 °C | not shown | |
| Time in bed | 6 h 50 min | 6 h 45 min | +5 min |
| Efficiency | 79 % | 81 % | -2 |
| Restorative sleep | 2 h 22 min | 2 h 19 min | +3 min |
| Wake events | 13 | 12 | +1 |

The last four follow from the stages by plain arithmetic, and the app's own
figures follow from its own stages the same way: 5 h 28 min of 6 h 45 min is
81 %, its 56 minutes of deep and 83 of REM make its 2 h 19 min, and its
sleep screen draws twelve stretches awake. So these are as close to the
app's as the stages are.

The app's timeline was read off its sleep screen, to about three quarters of
a minute.

### A second wrist

An Amazfit Helio Strap was worn on the other wrist the same night. Its own
record of the night, read with
[ha-amazfit-helio-ble](https://github.com/ciaran-png/ha-amazfit-helio-ble),
next to the two above:

| | Estimate | WHOOP app | Amazfit Helio Strap |
| --- | ---: | ---: | ---: |
| Asleep | 01:07 to 07:57 | 01:10 to 07:55 | 00:42 to 08:05 |
| Hours of sleep | 5 h 24 min | 5 h 28 min | 6 h 23 min |
| Awake | 85 min | 77 min | 60 min |
| Light | 183 min | 189 min | 263 min |
| Deep | 54 min | 56 min | 61 min |
| REM | 88 min | 83 min | 59 min |
| Resting heart rate | 55.0 bpm | 54 bpm | 53 bpm, its baseline |
| Heart rate variability | 44.8 ms | 49 ms | 50 ms |
| Respiratory rate | 15.8 a minute | 16.1 a minute | 16.6 a minute |
| Skin temperature | 34.87 °C | not shown | 34.87 °C |

The two products differ from each other by more than the estimate differs
from the app: half an hour on when sleep began, 74 minutes of light sleep
and 24 of REM. The Amazfit's 00:42 is the minute the WHOOP strap's own sleep
state went from `wake` to `still`. None of the three is a sleep laboratory.

Stretch by stretch, over the 819 half minutes that either called sleep, with
a stretch outside one of the two sleeps counted as awake there:

- The four stages agree in **70.9 %** of them (Cohen's kappa 0.58). Calling
  every stretch light would agree in 46.2 %.
- Asleep or awake agrees in **86.4 %**. The strap's own sleep state, read as
  asleep while it says `sleep`, agrees in 70.2 %.

Rows are the app's stages, columns the estimate's:

| | Awake | Light | Deep | REM |
| --- | ---: | ---: | ---: | ---: |
| **Awake** | 108 | 36 | 0 | 13 |
| **Light** | 41 | 270 | 46 | 21 |
| **Deep** | 0 | 53 | 62 | 0 |
| **REM** | 21 | 7 | 0 | 141 |

| Stage | Of the app's stretches, found | Of the estimate's stretches, the app's |
| --- | ---: | ---: |
| Awake | 69 % | 64 % |
| Light | 71 % | 74 % |
| Deep | 54 % | 57 % |
| REM | 83 % | 81 % |

## Read the totals with care

The minutes of each stage land within 8 of the app's. That is better than the
stretch-by-stretch agreement supports: deep sleep is in the right place only
about half the time, and the errors happen to cancel. The table below shows
it. The totals move a lot with the thresholds; the agreement does not.

## The thresholds

Thirteen, none of them searched for. Each was set to a round value from what
is known of sleep or from looking at the night, and then varied. The columns
give the agreement, kappa and the minutes awake, light, deep and REM with the
threshold a fifth lower and a fifth higher (whole numbers: one lower, one
higher), everything else unchanged. With all at their values: 70.9 %, 0.58,
85/183/54/88.

| Threshold | Value | A fifth lower | A fifth higher |
| --- | ---: | --- | --- |
| Movement that marks a stretch as moved | 0.05 g | 72.2 %, 0.60, 100/180/44/85 | 72.5 %, 0.60, 78/184/58/91 |
| Swing of gravity that counts as turning over | 0.10 g | 70.0 %, 0.57, 92/178/54/85 | 71.2 %, 0.58, 84/184/54/88 |
| Stretches either side that a stretch is judged over | 5 | 67.6 %, 0.54, 94/166/66/84 | 71.6 %, 0.59, 86/190/42/90 |
| Share of moved stretches that makes one awake | 0.5 | 67.9 %, 0.55, 126/159/54/69 | 71.4 %, 0.58, 66/198/54/94 |
| Ratio at or above which the heart is unsettled (REM) | 2.0 | 67.0 %, 0.53, 85/161/56/108 | 68.5 %, 0.54, 86/203/54/67 |
| Heart rate above the night's low for REM | 0.10 | 70.2 %, 0.57, 85/178/54/93 | 71.8 %, 0.59, 85/188/54/84 |
| Minutes of sleep before REM is looked for | 45 | unchanged | unchanged |
| Ratio at or below which a still window is deep | 1.35 | 71.4 %, 0.57, 85/227/10/88 | 71.9 %, 0.60, 85/175/62/88 |
| Stretches either side of the vote | 2 | 70.5 %, 0.57, 86/182/55/86 | 70.9 %, 0.58, 84/187/52/86 |
| Minutes without movement that start the sleep | 5 | 71.0 %, 0.58, start half a minute later | 70.8 %, 0.58, start a minute earlier |
| Drop of the heart rate that starts the sleep | 0.10 | 70.8 %, 0.58, start a minute earlier | 71.3 %, 0.58, start three minutes later |
| Minutes of `wake` that close a period | 20 | unchanged | unchanged |
| Minutes of `sleep` below which a period is ignored | 20 | unchanged | unchanged |

Agreement stays between 67 % and 73 % and kappa between 0.53 and 0.60: the
values sit on a plateau, and several neighbours score slightly higher. What
swings is the totals. Deep sleep goes from 10 to 62 minutes with its ratio,
awake from 66 to 126 with its share, REM from 67 to 108 with its ratio.

## The figures, by other definitions

The same night, with other ways of working out the figures. The ones used
were chosen for reasons that do not depend on the match: a median heart rate
does not care where sleep is said to start, and deep sleep is where the heart
is most settled.

| Definition | Value | Against the app |
| --- | ---: | ---: |
| Heart rate variability: RMSSD over all the sleep | 42.2 ms | -6.8 |
| RMSSD over the deep sleep (**used**) | 44.8 ms | -4.2 |
| RMSSD over the last deep stretch of the night | 47.6 ms | -1.4 |
| RMSSD over the longest deep stretch | 51.1 ms | +2.1 |
| Median of five-minute windows in sleep | 43.2 ms | -5.8 |
| Resting heart rate: mean over the sleep | 58.7 bpm | +4.7 |
| Median over the sleep (**used**) | 55.0 bpm | +1.0 |
| Mean over the deep sleep | 52.6 bpm | -1.4 |
| Lowest five-minute mean | 48.7 bpm | -5.3 |

How stray beats are handled matters more than the window. RMSSD over the same
sleep is 42 ms when neighbouring intervals more than a fifth apart are
dropped, 50 ms at a half and 58 ms with none dropped; over the deep sleep it
only moves from 44.8 to 47.6. The app's 49 lies inside that spread, so one
night cannot tell which definition the app uses.

## What one night shows, and what it does not

It shows that the strap's records are enough to place the start and end of a
sleep within a few minutes of the app, to tell asleep from awake about as
well as wrist devices usually do, to find REM (a still body with the slow
swings of the heart leading), and to come close on resting heart rate and
respiratory rate.

It does not show that any of this holds on another night or another wearer.

- Thirteen thresholds were looked at against 819 half minutes of one short,
  disturbed night. Nothing was held out.
- Deep against light is weak even here, about half right. Among still, steady
  stretches nothing in the heart told the app's deep sleep from its light
  sleep.
- The start of sleep depends on the heart rate coming down by a tenth, and
  this wearer's was unusually high at bedtime (about 98, against 54 asleep).
  With a drop of 0.05 the start is about 20 minutes early, with 0.20 it is
  19 minutes late. If the heart rate never drops that far, sleep starts where
  the strap says `sleep`.
- Someone lying awake and still after sleep has begun is called light or REM.
- The respiratory rate is the strongest rhythm between 9 and 24 a minute. A
  breath outside that range is misread.
- Without beat intervals there is no deep and no REM, only awake and light,
  and no heart rate variability or respiratory rate. A generation 4 strap's
  stored records are not read, so it has no estimate at all.
- Blood oxygen was not compared with anything: the app showed none for the
  night.

More nights are being recorded with the same strap, and exercise with them.
They will be checked the same way, with the thresholds as they are now.
