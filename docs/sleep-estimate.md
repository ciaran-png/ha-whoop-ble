# The sleep estimate

A WHOOP strap sends no sleep stages and no figures for a night. In standalone
mode, with its stored records read by Home Assistant, this integration works
out an estimate of both from those records, in Home Assistant, with nothing
sent anywhere. This page says how, and how the estimate compared with the
WHOOP app on four nights of two wearers.

In short: on these nights, which it was made with, the four stages agreed with
the app's 70 to 80 % of the time, half minute by half minute, and asleep or
awake 84 to 94 %. For a wearer it was not made from, expect less: 55 to 71 %
when its weights are fitted on one of the two and tried on the other.

## What goes in

Every second the strap stores a heart rate, the beat intervals, how much the
wrist moved, the direction of gravity, its own sleep state (`wake`, `still`,
`sleep`, `up`) and now and then a blood oxygen reading
([protocol notes](protocol.md#stored-records)). The records are folded into
half minutes as they arrive. Only those are kept, 36 hours of them at most.

## How a sleep is found

The strap's own sleep state is the gate. A sleep period opens when the state
first says `sleep`, and reaches back to where the state left `wake` before
that: on the first night checked, the strap said `sleep` 43 minutes after the
app's sleep start. The period stays open through `up` and `still`. It closes
once the state has said `wake`, or records have been missing, for 20 minutes: a
strap that is taken off on waking up stores none. If the state has said `wake`
at all since its last `sleep`, the period also closes an hour after that
`sleep`: someone who gets up and then sits still is not asleep.

Someone who was up in the night and slept on has had one sleep, with the time
in between awake, or unrecorded if the strap was off. That goes by the strap's
state: in between it said `wake`, or recorded nothing, for no more than an
hour, and it said `sleep` again within two. If that took longer than the
wearer had slept before, the first was a doze and stays a sleep of its own.

Inside the period, sleep starts at the first five minutes without much
movement in which the heart rate is a tenth lower than in the first five
minutes of lying down. Where the records begin in the middle of a sleep, the
tenth is not asked for. The start is at the latest where the strap says
`sleep`, and at most 45 minutes before the heart is calm: as slow as it is in
nine tenths of what the strap calls `sleep`.

The strap can say `up` through more than an hour of sleep. So the sleep goes on
past its last `sleep` for as long as half minutes are judged asleep, with a
calm heart and no more than 20 minutes apart. It ends where the movement of
getting up begins. Small movement for over 20 minutes with the strap saying
`sleep`, as in a car, is not getting up.

## How a stage is given

Each half minute is judged by four things around it:

- how fast the heart beats, over the five half minutes either side;
- how much that varies from second to second, over the two either side;
- how the slow swings of the beat intervals compare with the beat-to-beat
  ones (their standard deviation over their RMSSD), over five either side;
- how much the wrist moves, over five either side.

On each of the four nights deep sleep had the steadiest heart rate, the least
movement and the smallest share of slow swings. In REM the slow swings are
large and the heart rate is up and uneven, with little movement. Awake, all
four are up.

How fast the heart beats can differ between two nights, or two people, by more
than it does between the stages. The other three differ less from night to
night than from stage to stage, but limits chosen on one wearer did not hold
for the other. So each of the four is taken by its rank within the sleep, and
on a whole night no stage is decided by a number of beats, milliseconds or g.
A rank is turned into a place: 0 is the middle of the night, −1.7 the lowest
and 1.7 the highest. Each stage then has a score: every number of its row
times the place in that column, added up, plus the constant.

| Stage | Heart rate | Its spread | Slow over beat-to-beat | Movement | Constant |
| --- | ---: | ---: | ---: | ---: | ---: |
| Awake | 0.443 | 0.401 | 0.365 | 1.060 | -0.783 |
| Light | -0.924 | 0.150 | 0.090 | -0.007 | 1.191 |
| Deep | 0.254 | -0.771 | -1.615 | -0.551 | -1.168 |
| REM | 0.227 | 0.221 | 1.160 | -0.503 | 0.410 |

The scores become chances (a softmax), and of all the ways the night could
have gone the likeliest is taken, given that a stage goes on for another half
minute nine times out of ten (the Viterbi algorithm).

Some things are settled beforehand:

- From where the strap itself says `wake`, until it says `sleep` again or the
  heart is calm, the wearer is awake.
- That time is left out of the ranks, and so is whatever lies more than half an
  hour before the start of the sleep. What follows the strap's last `sleep` is
  placed among what came before it. Once the sleep is over, as much of that as
  was still sleep gets a part in the ranks too. An hour on the feet, a long
  evening at rest or a quiet breakfast is not what the night is compared with.
- Without beat intervals there is no deep sleep and no REM.
- A sleep whose beginning was recorded has no REM in its first 45 minutes.
- A short sleep, or one that is still going on, is not a night in small: a nap
  can be deep sleep nearly all the way. With under six hours of records, the
  last three of the four lean on what was usual on the first three nights, the
  more so the less there is. So in a nap, and in the first hours of a night, a
  heart much faster than these two wearers' is given too little deep sleep and
  too much REM.

## The figures of a night

| Figure | How |
| --- | --- |
| Resting heart rate | The median heart rate while asleep. The sensor gives the whole number below it |
| Heart rate variability | RMSSD of the beat intervals for every five minutes that are mostly light or deep sleep, and the median of the last two hours of those |
| Respiratory rate | The heart speeds up breathing in and slows breathing out. For every two minutes, the strongest rhythm of the beat intervals between 9 and 24 a minute; the figure is the median of those, and there is none with under ten minutes of them |
| Blood oxygen, skin temperature | The mean of what the strap recorded while asleep |
| Time in bed | From the start of the sleep to its end |
| Efficiency | The share of the recorded time in bed spent asleep |
| Restorative sleep | Deep and REM together |
| Wake events | The unbroken stretches in between that are awake, or in which the wearer stirred for a minute and a half |

Respiratory rate does not depend on the stages.

## In Home Assistant

- **Sleep stage** is the stage three and a half minutes back, the newest one
  that can be judged, and the records it is judged from arrive every two
  minutes. It has no value until the strap has said `sleep` for 20 minutes,
  and none once the sleep period has closed. Past the last half minute judged
  asleep it reads awake. The finished sleep is worked out once more with all
  of it in view, so a stage shown in the night can turn out otherwise.
- **The last sleep** (start, end, duration, minutes of each stage, and the
  figures above) appears once the period has closed. That is 20 minutes after
  the strap's state went to `wake`, or after it was taken off; and about an
  hour after getting up if the state does not stay on `wake`. If the wearer was
  only up in the night, it is later replaced by the whole of it. It stays until
  the next sleep ends and is removed with the strap.
- Both survive a restart of Home Assistant. A sleep that is going on is
  written to Home Assistant's storage every ten minutes, right after hours of
  records came in at once, and when Home Assistant stops.
- A sleep in which the strap said `sleep` for under 20 minutes is not reported,
  and nor is such a part of a night after the wearer was up. The strap can be
  late to say it (43 minutes on the first night checked), so a nap of up to
  about an hour can be missing.

## Four nights against the WHOOP app

A WHOOP 5.0 on firmware `50.44.1.0`, and two wearers with two nights each. The
records were read from the strap by the WHOOP app on a phone and fed to the
estimate afterwards. No night has been read by Home Assistant itself yet. The
app's stages were read off the timeline on its sleep screen, which is good to a
minute or two and does not show a stretch awake of under a minute. The app is
itself an estimate, not a sleep laboratory.

| The four stages agree | First wearer, first night | First wearer, second night | Second wearer, first night | Second wearer, second night |
| --- | ---: | ---: | ---: | ---: |
| **As shipped** | **80 %** | **72 %** | **70 %** | **70 %** |
| Cohen's kappa | 0.71 | 0.57 | 0.58 | 0.58 |
| Weights fitted without that night | 79 % | 66 % | 69 % | 70 % |
| Cohen's kappa | 0.70 | 0.48 | 0.56 | 0.58 |
| Weights fitted on the other wearer's nights | 71 % | 62 % | 66 % | 55 % |
| Cohen's kappa | 0.59 | 0.42 | 0.51 | 0.38 |
| Version 0.5.2 | 81 % | 72 % | 71 % | 68 % |
| Cohen's kappa | 0.73 | 0.57 | 0.58 | 0.56 |
| Version 0.4.1 | 78 % | 74 % | 53 % | 54 % |
| Cohen's kappa | 0.67 | 0.58 | 0.20 | 0.31 |

Where the weights are fitted anew, the method, its other settings and the 0.35
taken off the constant for awake are still those settled with all four nights
in view. The stages written down before the app's page for the fourth night was
opened agreed 69 % on it, with the beat intervals as they were read up to 0.5.2
([The unit of the beat intervals](#the-unit-of-the-beat-intervals)). The rows of
versions 0.5.2 and 0.4.1 are as those versions read them too.

| Asleep or awake agrees | First wearer, first night | First wearer, second night | Second wearer, first night | Second wearer, second night |
| --- | ---: | ---: | ---: | ---: |
| **As shipped** | **89 %** | **94 %** | **84 %** | **89 %** |
| Version 0.5.2 | 90 % | 94 % | 83 % | 89 % |
| Version 0.4.1 | 91 % | 89 % | 88 % | 89 % |

A half minute outside one of the two sleeps counts as awake there. For
comparison, on the first wearer's nights calling every half minute light would
agree 46 % and 50 % of the time, and the strap's own `sleep`, read as asleep,
agrees on asleep or awake 71 % of the time on both. On the second wearer's
nights the estimate's asleep or awake is no better than calling every half
minute asleep.

| Stage | Of the app's half minutes, found | Of the estimate's half minutes, the app's |
| --- | ---: | ---: |
| Awake | 66 and 64 % | 74 and 81 % |
| Light | 83 and 71 % | 82 and 75 % |
| Deep | 74 and 95 % | 75 and 48 % |
| REM | 90 and 72 % | 82 and 75 % |

Those are the first wearer's first and second night. On the second wearer's,
light, deep and REM were each found 72 to 82 % of the time and awake under
half. Deep sleep was seldom called where the app had something else; REM and
awake often were.

### The first wearer's nights

The strap's one-second records of both are in the repository as plain numbers,
with the stage timeline and the figures the app showed for each
(`tests/fixtures/whoop5_night.json`, `tests/fixtures/whoop5_night_2.json`).
The tests feed them to the estimate two minutes at a time, as a strap would,
and check what follows (`tests/test_sleep.py`).

- **First night**, 2026-12-23 to 2026-12-24: 27,989 records, all of the night.
- **Second night**, 2026-12-24 to 2026-12-25: 27,844 records from 01:14 on.
  The app's sleep began at 23:10; the records of the first two hours were
  lost before they could be saved. Where the app's figure is for the whole
  night and the estimate's is not, the table says so.

| | Estimate, first night | WHOOP app | Estimate, second night from 01:14 | WHOOP app |
| --- | ---: | ---: | ---: | ---: |
| Sleep start | 01:07 | 01:10 | records begin 01:14 | 23:10 |
| Sleep end | 07:55 | 07:55 | 08:55 | 08:55 |
| Time in bed | 6 h 48 min | 6 h 45 min | 7 h 41 min | 9 h 45 min, whole night |
| Hours of sleep | 5 h 40 min | 5 h 28 min | 6 h 59 min | 6 h 48 min from 01:14 |
| Awake | 68 min | 77 min | 42 min | 52.5 min from 01:14 |
| Light | 191 min | 189 min | 219.5 min | 230.5 min from 01:14 |
| Deep | 56.5 min | 56 min | 56.5 min | 28.5 min from 01:14 |
| REM | 92.5 min | 83 min | 143.5 min | 149.5 min from 01:14 |
| Resting heart rate | 55.0 bpm | 54 bpm | 52.1 bpm | 54 bpm, whole night |
| Heart rate variability | 48.9 ms | 49 ms | 50.4 ms | 46 ms, whole night |
| Respiratory rate | 15.3 a minute | 16.1 a minute | 14.9 a minute | 15.0 a minute, whole night |
| Blood oxygen | 95.0 % | not shown | 95.7 % | not shown |
| Skin temperature | 34.84 °C | not shown | 33.55 °C | not shown |
| Efficiency | 83 % | 81 % | 91 % | 89 %, whole night |
| Restorative sleep | 2 h 29 min | 2 h 19 min | 3 h 20 min | 2 h 58 min from 01:14 |
| Wake events | 12 | 12 | 25 | 23, whole night |

The app's figures "from 01:14" are counted from its stage timeline; the
others are the ones it shows. The second night's resting heart rate is low
because the missing two hours are the ones with the highest heart rate: with
the app's own stages and a recording of the heart rate for all of that night,
the median over the sleep is 54 bpm, the app's figure. Its deep sleep is too
long for the same reason. The app had most of that night's deep sleep before
01:14, and the ranks look for a night's share of it in what is left.

Rows are the app's stages, columns the estimate's, in half minutes. First
night:

| | Awake | Light | Deep | REM |
| --- | ---: | ---: | ---: | ---: |
| **Awake** | 101 | 20 | 0 | 33 |
| **Light** | 35 | 315 | 28 | 0 |
| **Deep** | 0 | 30 | 85 | 0 |
| **REM** | 0 | 17 | 0 | 152 |

Second night:

| | Awake | Light | Deep | REM |
| --- | ---: | ---: | ---: | ---: |
| **Awake** | 68 | 25 | 2 | 11 |
| **Light** | 16 | 328 | 57 | 60 |
| **Deep** | 0 | 3 | 54 | 0 |
| **REM** | 0 | 83 | 0 | 216 |

### The second wearer's nights

Their records are in the repository too, from ten minutes before the app's sleep
to ten minutes after it, with the app's stage timeline and the figures compared
here (`tests/fixtures/whoop5_night_3.json`,
`tests/fixtures/whoop5_night_4.json`). The files do not give the date or the
time of day: their times were moved to a made-up day. Blood oxygen and skin
temperature were left out. That changes none of the estimate's numbers, and the
tests check every row of the table below. Version 0.4.1 did use the skin
temperature: its numbers for these two nights, above and below, are from the
full records. From these files it agrees 54 % and 57 % of the time.

The bars of the app's timeline of the first of these nights add up to 80 minutes
awake, where its own figure is 63. Half minute by half minute, that night is
compared with a timeline that is off by that much.

What the estimate gave, against what the app showed:

| | First night | Second night |
| --- | --- | --- |
| Sleep start | 8 min later | 4 min later |
| Sleep end | half a minute earlier | 2.5 min later |
| Hours of sleep | 16.5 min less | 7.5 min less |
| Awake | 9 min more | 6 min more |
| Light | 29 min less | 4.5 min more |
| Deep | 11 min less | 28 min less |
| REM | 23.5 min more | 16 min more |
| Resting heart rate | 0.1 bpm more | 1.0 bpm less |
| Heart rate variability | 0.9 ms more | 0.6 ms more |
| Respiratory rate | 0.7 a minute less | 0.1 a minute less |
| Efficiency | 2.3 points less | 1.8 points less |
| Wake events | 3 fewer | 4 fewer |

### How it came to this

Up to and including 0.4.1 the stages, and where a sleep began and ended, were
decided by twenty limits, numbers of bpm, g and °C among them, chosen on the
first wearer's two nights. They did not carry over to the second wearer: far
too much was called light, 189 and 131.5 minutes too much of it, with 84 and 63
minutes of deep sleep and 76.5 and 48 minutes of REM too few. On that wearer
the same stages have other numbers.

The ranks replaced the limits. The weights were fitted on the first three
nights, and what they made of the fourth was written down before the app's
page for that night was opened. The four stages agreed 69 % of the time
(kappa 0.57), where 0.4.1 agreed 54 %.

After that the rest was settled with all four nights in view, so none of them
is a test of it: when a sleep starts and ends, what is left out of the ranks,
that a sleep does not begin with REM, how short sleeps are treated, which part
of it heart rate variability is taken from, what counts as a wake event, and
one of the weights. As fitted, the estimate gives 16.5, 37.5 and 32 minutes too
little sleep on the three whole nights. The constant for awake was lowered by
0.35 for that, and now it is 12 minutes too much, 16.5 too little and 7.5 too
little. The agreement hardly changed by it.

Getting up in the night, sitting still in the morning, a doze on the sofa, a
nap after a day at a desk and the like were tried on made-up days and by moving
the recorded nights about. That shows what the estimate makes of them, not that
a strap records them that way.

Up to and including 0.4.1 a sleep also ran from one five-minute mark to
another, as the app's did on the first wearer's nights. On the second's it did
not.

### The unit of the beat intervals

A strap sends the time between two heartbeats in milliseconds. Up to and
including 0.5.2 the integration took it for 1/1024 s, the unit of the Bluetooth
heart rate service, and made every interval 2.3 % too short. Set against the
clock, over runs of ten minutes and more, they are milliseconds
([protocol notes](protocol.md#stored-records)), and since 0.5.3
they are read as that.

It is a correction by the clock, not a better match with the app. For the same
beats heart rate variability comes out 2.4 % higher and the respiratory rate
2.3 % lower. On the four nights the respiratory rate fell by 2.0 to 2.2 %, and
variability rose by about 2.4 % on three. On the fourth it stayed the same, 33.6
ms after 33.7, because some of its stages changed and with them the two hours it
is taken from. Variability is nearer to the app's on the first night of each
wearer, further from it on the first wearer's second and as near on the second
wearer's second. Respiratory rate lies a little further from the app's over the
four: 0.4 a minute on average, where it was 0.3. Part of the good match before
was the wrong unit.

The method and its weights are the same; the weights were not fitted again. The
stages rest on ranks and hardly change: 10, 1, 2 and 16 half minutes of the four
nights have another stage. On the first night five minutes that the app has as
awake went from awake to REM, on the fourth seven and a half that it has as deep
sleep went from REM to deep sleep.

### A second wrist

An Amazfit Helio Strap was worn on the other wrist on both of the first
wearer's nights. Its own record of each, read with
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

On these two nights the two products differ from each other by more than the
estimate differs from the app: on the second an hour of deep sleep and 76
minutes of REM. The estimate was fitted to the app's stages of these same
nights, though, and the Amazfit was not. The Amazfit's 00:42 on the first night
is within a minute of when the WHOOP strap's own sleep state went from `wake`
to `still`.

## In the night, short sleeps and gaps

Tried on the four nights. Where stages are compared, the weights are those
fitted without the night in question.

- **While a sleep is going on.** The stage shown agreed with the app's 64 to
  69 % of the time, and asleep or awake 82 to 96 %, depending on the night and
  on when the reads, two minutes apart, happen to fall.
- **Getting up at another time.** Cut off at every fifth minute from an hour and
  a half on, as if the wearer had got up then, 287 times in all, a sleep leaves
  out at most 10 minutes at its end that the app had as sleep.
- **Short sleeps.** With the three whole nights cut off after 30, 45 or 60
  minutes, two of the three gave no sleep at all. After an hour and a half, 52
  to 82 % agreed; after two hours, 61 to 80 %. No real nap has been compared.
- **Up in the night.** Put on the feet for 10, 30 or 45 minutes at 114 places,
  a quarter of an hour apart, with the strap not saying `sleep` until 23
  minutes after that, as on the one return to bed that was recorded: it stays
  one sleep at 109, 94 and 90 of them, and all of that time is awake. Most of
  the others lie in the first hour and a half of a sleep, or so near its end
  that what follows is too short to count. With 75 minutes it becomes two, and
  the last sleep is the second.
- **The strap off in the night.** The same, and the time is unrecorded: it is
  in the time in bed and in none of the stages.
- **Seconds missing.** With one second in ten gone at random the stages hold.
  The respiratory rate stays within one a minute of the app's on three of the
  nights and falls one and a half to three and a half below it on the first
  wearer's first. With four in ten gone there is no respiratory rate. Home
  Assistant asks a strap again for a batch that did not arrive whole, so this
  should be rare.
- **Lying awake.** An hour awake without moving, put before each of the three
  whole nights with the heart rate of the minutes around falling asleep, is
  left out but for four minutes at most. With a heart that has slowed by a
  tenth ten minutes after lying down, sleep starts too early: by 7 minutes on
  one of the three, and by about 50 and 55 on the other two. In the middle of a
  night, lying awake and still is not told from sleep.
- **A fast heart.** 20 bpm faster all night changes the agreement by a point at
  most on three of the nights and lowers it by four on the second wearer's
  second. 22 bpm faster at first and wearing off by the morning lowers Cohen's
  kappa by 0.08 to 0.11.

## The settings

Each varied by a fifth, everything else unchanged, and how often the four
stages then agree, as the mean of the four nights. With all at their values:
73.2 %.

| Setting | Value | A fifth lower | A fifth higher |
| --- | ---: | ---: | ---: |
| Movement that marks a half minute as moved | 0.05 g | 73.2 % | 73.2 % |
| Swing of gravity that counts as turning over | 0.15 g | 73.2 % | 73.2 % |
| Recorded minutes from which on a sleep is judged by its own ranks only | 360 | 73.2 % | 73.3 % |
| Chance that a stage goes on for another half minute | 0.9 | 72.7 % at 0.88 | 73.0 % at 0.92 |
| Minutes of sleep before there is REM | 45 | 73.2 % | 73.0 % |
| Minutes without much movement that start the sleep | 5 | 73.2 % | 73.2 % |
| Share of moved half minutes that is much | 0.6 | 73.3 % | 73.2 % |
| Drop of the heart rate that starts the sleep | 0.10 | 73.3 % | 73.3 % |
| Share of the sleep in which the heart is calm | 0.90 | 73.2 % at 0.88 | 73.2 % at 0.92 |
| Longest time from the start of the sleep to a calm heart, in minutes | 45 | 73.2 % | 73.2 % |
| Minutes before the sleep that count in the ranks | 30 | 73.3 % | 73.2 % |
| Longest pause in the movement of getting up, and shortest stirring that is a wake event, in minutes | 1.5 | 73.0 % | 73.1 % |
| Movement that counts as stirring, for the wake events | 0.10 g | unchanged | unchanged |
| Hours of light and deep sleep that heart rate variability is taken from | 2 | unchanged | unchanged |
| Minutes of `wake` that close a period | 20 | unchanged | unchanged |
| Minutes up after which the next sleep is a new one | 60 | unchanged | unchanged |
| Minutes of `sleep` below which a period is ignored | 20 | unchanged | unchanged |

The stages rest on the twenty weights. With one of them a fifth lower or
higher the mean stays between 69.6 and 73.4 %, but a single night can lose
much more: the fourth falls from 70 to 58 % with the weight of the slow swings
for deep sleep a fifth lower. Seven and a half minutes of that night hang
between deep sleep and REM, so that reading the beat intervals 2.3 % shorter, as
up to 0.5.2, is enough to turn them into REM, and the night then agrees 68 %.
Read the minutes of a stage with that in mind.

## The figures, by other definitions

How far each is from the app's figure, on the four nights in the order above.
The second night lacks its first two hours.

| Definition | Off by | Mean, signs left out |
| --- | --- | ---: |
| **Heart rate variability, ms** | | |
| Median of five-minute RMSSD, last two hours of light and deep sleep (**used**) | -0.1, +4.4, +0.9, +0.6 | 1.5 |
| The same, last hour | +2.7, +3.1, -1.5, +6.3 | 3.4 |
| The same, last hour and a half | +1.4, +3.1, -0.2, +4.7 | 2.3 |
| The same, last three hours | -0.8, +4.2, -1.5, -4.3 | 2.7 |
| The same, last four hours | -1.3, +2.9, -7.9, +0.6 | 3.2 |
| The same, all of the light and deep sleep | -1.3, +2.5, -8.5, +2.1 | 3.6 |
| RMSSD over all the sleep | -4.3, +1.8, -9.7, +0.2 | 4.0 |
| RMSSD over all the deep sleep | -8.2, -1.7, -3.5, +4.1 | 4.4 |
| Last five minutes mostly deep, as 0.4.1 had it | +1.4, +0.7, +18.7, -13.0 | 8.5 |
| **Resting heart rate, bpm** | | |
| Median while asleep (**used**) | +1.0, -1.9, +0.1, -1.0 | 1.0 |
| Mean while asleep | +3.3, -0.6, +1.9, +0.8 | 1.7 |
| Mean in deep sleep | +2.1, -3.3, +0.1, +1.0 | 1.6 |
| Lowest five-minute mean | -5.4, -8.6, -5.0, -7.2 | 6.6 |

The two hours were settled on the first three nights. That they are of light and
deep sleep only was settled with all four in view, so it is no surprise that
they come out closest.

How stray beats are handled matters as much as the window. RMSSD over all the
sleep is 45 ms and 48 ms on the first wearer's nights when neighbouring
intervals more than a fifth apart are dropped, 53 ms and 56 ms at a half, and
63 ms and 76 ms with none dropped.

The app's efficiency, restorative sleep and "hours vs. needed" follow from its
own stages by plain arithmetic: 5 h 28 min of 6 h 45 min is its 81 % on the
first night, 56 minutes of deep and 83 of REM are its 2 h 19 min. So those are
as close to the app's as the stages are.

## What four nights show, and what they do not

They show that the strap's records are enough to place a sleep within eight
minutes of where the app places it, to tell asleep from awake most of the time
on one of the two, to find most of the deep sleep and the REM of two people
whose numbers differ, and to come within 4.5 ms of the app's heart rate
variability, 0.8 a minute of its respiratory rate and, on a whole night, about
one beat of its resting heart rate.

They do not show how well it does on you.

- Two wearers are few. Fitted on one of them, the weights did clearly worse on
  the other.
- Awake is the weak part. On the second wearer's nights over half of the app's
  awake was missed, and over half of what was called awake was asleep in the
  app.
- The ranks need the whole night. They look for a usual share of every stage,
  so a night with hardly any deep sleep is likely to be given too much of it,
  as was the recording that begins two hours in.
- Someone lying awake and still is called asleep: in the middle of a night, in
  the morning before getting up, and in the evening once the heart has slowed.
- The start of sleep depends on the heart rate coming down by a tenth. If it
  never does, sleep starts where the strap says `sleep`. If it does while the
  wearer still lies awake, as it can when reading in bed, sleep starts too
  early.
- More than an hour on the feet makes two sleeps of a night, and only the
  second is the last sleep.
- A breath outside 9 to 24 a minute is misread.
- A generation 4 strap's stored records are not read, so it has no estimate.
- Blood oxygen was not compared with anything: the app showed none.
- What the app adds on its servers is not estimated here: sleep needed, sleep
  performance, sleep stress, recovery and strain. The app's sleep needed and
  sleep performance for the first wearer's nights are in their two files
  (`whoop5_night.json`, `whoop5_night_2.json`), for when there are enough
  nights to look for how they are made. Two things show already. The second
  night's sleep needed, 10 h 1 min, was given as a minimum of 7 h 50 min, 30
  minutes for recent strain and 1 h 41 min of sleep debt, and that debt is half
  of what the first night fell short of its own 8 h 51 min (3 h 23 min). And
  the second night's sleep performance, 85 %, is under both its hours against
  needed (87 %) and its efficiency (89 %), so it is not an average of those
  two.

It is not a medical device, and nothing here is medical information.
