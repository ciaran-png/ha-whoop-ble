# The sleep estimate

A WHOOP strap sends no sleep stages and no figures for a night. In standalone
mode, with its stored records read by Home Assistant, this integration works
out an estimate of both from those records, in Home Assistant, with nothing
sent anywhere. This page says how, and how the estimate compared with the
WHOOP app on the two nights it has been checked against.

It is an estimate. It was looked at against two nights of one wearer, its
settings were chosen with both in view, and nothing here has been held back
to test it on.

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
that: on the first night checked, the strap said `sleep` 43 minutes after the
app's sleep start. The period stays open through `up` and `still`. It closes once
the state has said `wake`, or records have been missing, for 20 minutes.

Inside the period, sleep starts at the first five minutes without movement in
which the heart rate has come down by a tenth from where it was when the
wearer first lay still, and at the latest when the strap says `sleep`. It
ends at the last stretch that is not awake.

Once the sleep is over, its start and end are moved inwards to the nearest
five-minute mark: the first mark after it began and the last before it
ended. The WHOOP app gives a sleep from one five-minute mark to another, on
all four ends of the two nights checked.

## How a stage is given

Each 30-second stretch is judged over the five stretches either side of it:

- **Awake:** the wearer moved, or turned over, in at least seven of the
  eleven; or in five of them with the heart rate over those five and a half
  minutes three tenths above the night's low.
- **REM:** the body is still and the heart is not settled. The slow swings of
  the beat intervals outweigh the beat-to-beat ones (their standard deviation
  is at least twice their RMSSD), the heart rate is a tenth above the night's
  low, and sleep began at least 45 minutes ago.
- **Deep:** nothing moved in the whole window nor in the three minutes before
  it, the beat-to-beat swings lead (the same ratio is at most 1.5), and the
  heart rate is steady: second by second it spreads no wider than 1.6 beats a
  minute over the two stretches either side.
- **Light:** everything else.

A majority vote over two stretches either side then removes flicker.

## The figures of a night

| Figure | How |
| --- | --- |
| Resting heart rate | The median heart rate over the sleep |
| Heart rate variability | RMSSD of the beat intervals over the last five minutes that are mostly deep sleep, counting the sleep in fives from its start. With no such five minutes: over all the deep sleep, or over all the sleep when there are under five minutes of deep sleep |
| Respiratory rate | The heart speeds up breathing in and slows breathing out. For every five minutes that lie wholly in light or deep sleep, the strongest rhythm of the beat intervals between 9 and 24 a minute is taken; the figure is the median of those. With under three such stretches, all the sleep is used |
| Blood oxygen, skin temperature | The mean of what the strap recorded during the sleep |
| Time in bed | From the start of the sleep to its end |
| Efficiency | The share of the time in bed spent asleep |
| Restorative sleep | Deep and REM together |
| Wake events | The unbroken stretches awake between the first and the last stretch asleep |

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

## Two nights against the WHOOP app

One wearer, a WHOOP 5.0 on firmware `50.44.1.0`. The strap's one-second
records of both nights are in the repository as plain numbers, with the stage
timeline and the figures the app showed for each
(`tests/fixtures/whoop5_night.json`, `tests/fixtures/whoop5_night_2.json`).
The tests feed them to the estimate two minutes at a time, as a strap would,
and check what follows (`tests/test_sleep.py`).

- **First night**, 2026-12-23 to 2026-12-24: 27,989 records, all of the night.
- **Second night**, 2026-12-24 to 2026-12-25: 27,844 records from 01:14 on.
  The app's sleep began at 23:10; the records of the first two hours were
  lost before they could be saved. Where the app's figure is for the whole
  night and the estimate's is not, the table says so.

| | Estimate, first night | WHOOP app | Estimate, second night from 01:15 | WHOOP app |
| --- | ---: | ---: | ---: | ---: |
| Sleep start | 01:10 | 01:10 | records begin 01:14 | 23:10 |
| Sleep end | 07:55 | 07:55 | 08:55 | 08:55 |
| Time in bed | 6 h 45 min | 6 h 45 min | 7 h 40 min | 9 h 45 min, whole night |
| Hours of sleep | 5 h 20 min | 5 h 28 min | 6 h 36 min | 6 h 48 min from 01:15 |
| Awake | 84.5 min | 77 min | 63.5 min | 52.5 min from 01:15 |
| Light | 200.5 min | 189 min | 215.5 min | 229.5 min from 01:15 |
| Deep | 36.5 min | 56 min | 36.5 min | 28.5 min from 01:15 |
| REM | 83.5 min | 83 min | 144.5 min | 149.5 min from 01:15 |
| Resting heart rate | 54.6 bpm | 54 bpm | 52.0 bpm | 54 bpm, whole night |
| Heart rate variability | 49.3 ms | 49 ms | 47.5 ms | 46 ms |
| Respiratory rate | 16.1 a minute | 16.1 a minute | 15.3 a minute | 15.0 a minute |
| Blood oxygen | 95.0 % | not shown | 95.7 % | not shown |
| Skin temperature | 34.86 °C | not shown | 33.56 °C | not shown |
| Efficiency | 79 % | 81 % | 86 % | 89 %, whole night |
| Restorative sleep | 2 h 0 min | 2 h 19 min | 3 h 1 min | 2 h 58 min from 01:15 |
| Wake events | 12 | 12 | 13 | 23, whole night |

The app's figures "from 01:15" are counted from its stage timeline; the
others are the ones it shows. The second night's resting heart rate is low
because the missing two hours are the ones with the highest heart rate: with
the app's own stages and a recording of the heart rate for all of that night,
the median over the sleep is 54 bpm, the app's figure.

The last three rows follow from the stages by plain arithmetic, and the app's
own figures follow from its own stages the same way. First night: 5 h 28 min
of 6 h 45 min is 81 %, and its 56 minutes of deep and 83 of REM make its
2 h 19 min. Second night: 8 h 42 min of 9 h 45 min is 89 %, 72 and 166
minutes make its 3 h 58 min, and 8 h 42 min is 87 % of the 10 h 1 min it
says were needed, which is its "hours vs. needed". So these are as close to
the app's as the stages are.

The app's timeline was read off its sleep screen. On the first night that is
good to about three quarters of a minute. On the second, longer night a
minute is about one pixel wide there: a change of stage is known to about two
minutes, two ways of reading the screen agree on 95 % of the half minutes,
and a stretch awake of under a minute is not drawn, so ten of the app's 23
wake events show.

### Stretch by stretch

Over the half minutes that either called sleep, with a stretch outside one of
the two sleeps counted as awake there. First night: 810 of them. Second
night: the 922 from the first record on.

| | First night | Second night |
| --- | ---: | ---: |
| The four stages agree | **77.5 %** | **71.4 %** |
| Cohen's kappa | 0.67 | 0.56 |
| Asleep or awake agrees | **90.7 %** | **88.9 %** |

On the first night, calling every stretch light would agree in 46.7 %, and
the strap's own sleep state, read as asleep while it says `sleep`, agrees on
asleep or awake in 70.9 %.

Rows are the app's stages, columns the estimate's. First night:

| | Awake | Light | Deep | REM |
| --- | ---: | ---: | ---: | ---: |
| **Awake** | 121 | 18 | 0 | 9 |
| **Light** | 18 | 318 | 16 | 26 |
| **Deep** | 0 | 58 | 57 | 0 |
| **REM** | 30 | 7 | 0 | 132 |

Second night:

| | Awake | Light | Deep | REM |
| --- | ---: | ---: | ---: | ---: |
| **Awake** | 66 | 29 | 0 | 10 |
| **Light** | 27 | 337 | 28 | 69 |
| **Deep** | 0 | 12 | 45 | 0 |
| **REM** | 36 | 53 | 0 | 210 |

| Stage | Of the app's stretches, found (first, second night) | Of the estimate's stretches, the app's (first, second night) |
| --- | ---: | ---: |
| Awake | 82 %, 63 % | 72 %, 51 % |
| Light | 84 %, 73 % | 79 %, 78 % |
| Deep | 50 %, 79 % | 78 %, 62 % |
| REM | 78 %, 70 % | 79 %, 73 % |

### What the second night changed

Until version 0.3.2 the settings came from the first night alone. The second
night was their first test on anything else, and they did worse on it:

| | First night | Second night |
| --- | ---: | ---: |
| The four stages agree, settings of 0.3.2 | 70.9 % | 61.9 % |
| Asleep or awake agrees, settings of 0.3.2 | 86.4 % | 80.0 % |
| Awake, settings of 0.3.2 | 85 min (app 77) | 116 min (app 52) |
| Heart rate variability, as of 0.3.2 | 44.8 ms (app 49) | 45.6 ms (app 46) |

The second night was called awake for an hour too long: stretches of REM and
light sleep with some movement in them. These things were changed, with both
nights in view:

- Awake needs more movement: seven of the eleven stretches, not six, and a
  turn of 0.15 g, not 0.10 g. Less movement does when the heart rate is up
  with it: the app's awake stretches that were missed had the heart rate a
  quarter or more above the night's low, the sleep wrongly called awake did
  not.
- Deep sleep also needs a steady heart rate, and a body that has been still
  for three minutes longer. Its ratio may be a little higher than before,
  1.5 against 1.35. Where the estimate's deep sleep was light in the app, the
  stillness was younger, on both nights.
- A sleep runs from one five-minute mark to another, as the app's do.
- Heart rate variability is taken over the last five minutes that are mostly
  deep sleep, not over all the deep sleep. WHOOP describes its own figure as
  weighted towards the last slow wave sleep of the night.
- Respiratory rate leaves REM out, where breathing is uneven.

They are the settings behind every number above. The first night's hours of
sleep were 4 minutes under the app's and are 7.5 under; the second night's
were 65 under and are 11 under.

Other things were tried on both nights and not taken: a small classifier
trained on one night and scored on the other agreed with the app in 68 % to
82 % of half minutes depending on which night it learned from, and a pass
that only allows plausible changes of stage added a point or two. Two nights
of one wearer are not enough to trust either.

### A second wrist

An Amazfit Helio Strap was worn on the other wrist on both nights. Its own
record of each, read with
[ha-amazfit-helio-ble](https://github.com/ciaran-png/ha-amazfit-helio-ble),
next to the WHOOP app's:

| | WHOOP app, first night | Amazfit | WHOOP app, second night | Amazfit |
| --- | ---: | ---: | ---: | ---: |
| Asleep | 01:10 to 07:55 | 00:42 to 08:05 | 23:10 to 08:55 | 23:12 to 08:58 |
| Hours of sleep | 5 h 28 min | 6 h 23 min | 8 h 42 min | 9 h 26 min |
| Awake | 77 min | 60 min | 63 min | 20 min |
| Light | 189 min | 263 min | 284 min | 342 min |
| Deep | 56 min | 61 min | 72 min | 134 min |
| REM | 83 min | 59 min | 166 min | 90 min |
| Heart rate variability | 49 ms | 50 ms | 46 ms | 52 ms |
| Respiratory rate | 16.1 a minute | 16.6 a minute | 15.0 a minute | 15.9 a minute |

The two products differ from each other by more than the estimate differs
from the app: on the second night an hour of deep sleep and 76 minutes of
REM. The Amazfit's 00:42 on the first night is the minute the WHOOP strap's
own sleep state went from `wake` to `still`. None of the three is a sleep
laboratory.

## Read the totals with care

The minutes of a stage can land near the app's while the stage sits in the
wrong place, and the other way round. On the first night REM is within a
minute of the app's total, and a fifth of it is where the app has something
else. Deep sleep is the reverse: what is called deep is mostly the app's
deep (78 % and 62 %), and a third of the app's is missed on the first night.
The totals move a lot with the thresholds; the agreement moves less.

## The thresholds

Eighteen. Eleven are round values from what is known of sleep or from
looking at the first night; seven (the four for awake and the three for deep
sleep) were picked with both nights in view. Each is varied below: the
agreement on the four stages, first night and second night, with the
threshold a fifth lower and a fifth higher (whole numbers: one lower, one
higher), everything else unchanged. With all at their values: 77.5 % and
71.4 %.

| Threshold | Value | A fifth lower | A fifth higher |
| --- | ---: | --- | --- |
| Movement that marks a stretch as moved | 0.05 g | 76.4 % and 70.1 % | 79.9 % and 72.6 % |
| Swing of gravity that counts as turning over | 0.15 g | 76.7 % and 70.8 % | 77.4 % and 71.5 % |
| Stretches either side that a stretch is judged over | 5 | 75.1 % and 70.5 % | 77.9 % and 71.0 % |
| Share of moved stretches that makes one awake | 0.6 | 75.3 % and 67.1 % | 77.6 % and 74.2 % |
| Smaller share that does with the heart rate up | 0.45 | 75.3 % and 70.6 % | 77.4 % and 71.4 % |
| Heart rate above the night's low for that | 0.30 | 76.9 % and 72.2 % | 79.8 % and 70.8 % |
| Ratio at or above which the heart is unsettled (REM) | 2.0 | 73.3 % and 69.8 % | 75.3 % and 69.7 % |
| Heart rate above the night's low for REM | 0.10 | 76.7 % and 70.2 % | 78.3 % and 70.4 % |
| Minutes of sleep before REM is looked for | 45 | 77.5 % and 70.2 % | 77.5 % and 73.0 % |
| Ratio at or below which a still window can be deep | 1.5 | 74.3 % and 71.4 % | unchanged |
| Spread of the heart rate at or below which it is deep | 1.6 bpm | 74.2 % and 71.4 % | 77.7 % and 70.0 % |
| Stretches either side that the spread is taken over | 2 | 77.4 % and 71.0 % | 77.7 % and 71.4 % |
| Still stretches before the window that deep sleep needs | 6 | 77.3 % and 71.0 % | 77.9 % and 71.4 % |
| Stretches either side of the vote | 2 | 76.7 % and 69.7 % | 78.1 % and 72.3 % |
| Minutes without movement that start the sleep | 5 | unchanged | unchanged |
| Drop of the heart rate that starts the sleep | 0.10 | unchanged | 76.3 % and 71.4 % |
| Minutes of `wake` that close a period | 20 | unchanged | unchanged |
| Minutes of `sleep` below which a period is ignored | 20 | unchanged | unchanged |

Agreement stays between 73 % and 80 % on the first night and between 67 %
and 74 % on the second: the values sit on a plateau, and several neighbours
score a point or two higher on one night or the other.

## The figures, by other definitions

Both nights, with other ways of working out the figures, each against the
app's.

| Definition | First night | Second night |
| --- | ---: | ---: |
| Heart rate variability, in the app | 49 ms | 46 ms |
| RMSSD over the last five minutes that are mostly deep sleep (**used**) | 49.3 ms | 47.5 ms |
| RMSSD over all the sleep | 43.3 ms | 46.7 ms |
| RMSSD over all the deep sleep (used until 0.3.2) | 45.6 ms | 43.8 ms |
| RMSSD over the longest deep stretch | 51.1 ms | 44.4 ms |
| Median of five-minute windows in sleep | 45.1 ms | 46.8 ms |
| Resting heart rate, in the app | 54 bpm | 54 bpm, whole night |
| Median over the sleep (**used**) | 54.6 bpm | 52.0 bpm from 01:15 |
| Mean over the sleep | 57.5 bpm | 53.3 bpm from 01:15 |
| Mean over the deep sleep | 53.8 bpm | 49.8 bpm from 01:15 |
| Lowest five-minute mean | 48.6 bpm | 45.7 bpm from 01:15 |

Which five minutes of deep sleep are the last moves the figure by a
millisecond or two: with the five minutes slid by one minute the second
night gives 46.6 ms.

How stray beats are handled matters as much as the window. RMSSD over all the
sleep is 43 ms and 47 ms when neighbouring intervals more than a fifth apart
are dropped, 50 ms and 55 ms at a half, and 61 ms and 75 ms with none
dropped.

## What two nights show, and what they do not

They show that the strap's records are enough to place a sleep where the app
places it, to tell asleep from awake in nine half minutes of ten, to find
REM (a still body with the slow swings of the heart leading), and to come
within a millisecond or two of the app's heart rate variability and a few
tenths of its respiratory rate.

They do not show that any of this holds on another wearer, or on a night
unlike these two.

- Eighteen thresholds were looked at against 1,732 half minutes of two
  nights of one wearer, seven of them chosen with both nights in view.
  Nothing was held out. The one honest test so far, the first night's
  settings on the second night, lost nine points.
- Deep against light is the weak part. A third to a half of the app's deep
  sleep is missed or misplaced, and on the second night the app had most of
  it before midnight and almost none towards morning.
- Short stretches awake are missed where the app draws them, and the second
  night has eleven minutes too much awake.
- The start of sleep depends on the heart rate coming down by a tenth, and
  this wearer's was unusually high at bedtime on the first night (about 98,
  against 54 asleep). If the heart rate never drops that far, sleep starts
  where the strap says `sleep`. The second night has no start to compare.
- The five-minute marks are the app's on four ends of two sleeps. That the
  estimate's own start and end, moved inwards, land on the app's three
  times out of three may not last.
- Someone lying awake and still after sleep has begun is called light or REM.
- The respiratory rate is the strongest rhythm between 9 and 24 a minute. A
  breath outside that range is misread.
- Without beat intervals there is no deep and no REM, only awake and light,
  and no heart rate variability or respiratory rate. A generation 4 strap's
  stored records are not read, so it has no estimate at all.
- Blood oxygen was not compared with anything: the app showed none for
  either night.
- What the app adds on its servers is not estimated here: sleep needed, sleep
  performance, sleep stress, recovery and strain. The app's figures for both
  nights are in the two files, for when there are enough nights to look for
  how they are made.
