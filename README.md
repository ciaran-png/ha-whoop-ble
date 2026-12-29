# WHOOP BLE for Home Assistant

[![HACS: custom repository](https://img.shields.io/badge/HACS-custom%20repository-41BDF5.svg)](https://hacs.xyz/docs/faq/custom_repositories/)
[![Validate](https://github.com/ciaran-png/ha-whoop-ble/actions/workflows/validate.yml/badge.svg)](https://github.com/ciaran-png/ha-whoop-ble/actions/workflows/validate.yml)
[![Tests](https://github.com/ciaran-png/ha-whoop-ble/actions/workflows/ci.yml/badge.svg)](https://github.com/ciaran-png/ha-whoop-ble/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

Local Bluetooth for WHOOP straps and the WHOOP Wireless PowerPack: live heart
rate, heart rate variability and battery next to the WHOOP app, or the
strap's own sensors with the strap talking to Home Assistant alone. Home
Assistant itself needs no cloud connection, login or API key.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/dashboard-dark.png">
    <img src="docs/images/dashboard-light.png" alt="Home Assistant dashboard for a WHOOP strap: heart rate, heart rate variability and sleep stage right now, the figures of the last sleep, and blood oxygen, skin temperature, battery, double tap and a buzz button" width="860">
  </picture>
  <br>
  <sub>All screenshots show a simulated strap and PowerPack with made-up values. The double tap and the charging changes themselves were recorded from a real strap: see <a href="#how-well-is-it-tested">How well is it tested?</a></sub>
</p>

## Contents

- [Two ways to use a strap](#two-ways-to-use-a-strap)
- [How well is it tested?](#how-well-is-it-tested)
- [A night on the wrist](#a-night-on-the-wrist)
- [A workout on the wrist](#a-workout-on-the-wrist)
- [After time away](#after-time-away)
- [Screenshots](#screenshots)
- [Requirements](#requirements)
- [Installation](#installation)
- [Setup](#setup)
- [Entities](#entities)
- [Actions](#actions)
- [Example automations](#example-automations)
- [What is sent to the strap](#what-is-sent-to-the-strap)
- [Limitations](#limitations)
- [How it works](#how-it-works)
- [Troubleshooting](#troubleshooting)
- [Help verify your strap](#help-verify-your-strap)
- [Development](#development)
- [Where this stands](#where-this-stands)
- [Credits](#credits)
- [License and disclaimer](#license-and-disclaimer)

## Two ways to use a strap

You choose a mode when you add a strap, and can change it later under
**Configure**.

| | Broadcast mode | Standalone mode |
| --- | --- | --- |
| **For** | A strap you use with the WHOOP app | A WHOOP 5.0 or MG that the WHOOP app no longer connects to. Not for a WHOOP 4.0 |
| **How** | Home Assistant connects next to the app and reads the standard Bluetooth heart rate and battery services | Home Assistant talks to the strap in place of the app |
| **You need** | *Heart Rate Broadcast* turned on for the strap in the WHOOP app | The strap paired with Home Assistant, see [Pairing](#choosing-the-mode) |
| **You get** | Heart rate once a second, heart rate variability, battery, and whether the strap is connected | The same, plus on-wrist, charging, PowerPack attached, battery voltage, a double tap event, a wrist buzz, and optionally skin temperature, steps, activity, the strap's own sleep state, blood oxygen, and an estimate of sleep stages and of a night's figures |
| **Sent to the strap** | No commands | A short list of commands, see [What is sent to the strap](#what-is-sent-to-the-strap) |
| **WHOOP app** | Keeps its connection: the strap serves the app and Home Assistant at once | Loses its connection: a strap keeps one pairing at a time, and pairing with Home Assistant ends the one with the phone |

The Wireless PowerPack is its own Bluetooth device. Home Assistant finds it
separately and reads its battery level every half hour while it is in range.

Standalone mode reads the strap's own sensors. It does not provide WHOOP's
Recovery, Strain or Sleep scores, or its sleep stages: nothing the strap sent
in the recordings carries them. If you want those in Home Assistant, an
integration that uses WHOOP's developer API is the tool for that; this one
works next to it. What the strap itself records through a night, and the
estimate of sleep this integration makes from it, are in
[A night on the wrist](#a-night-on-the-wrist).

## How well is it tested?

All hardware results below come from one retail WHOOP 5.0 (hardware `WG50_r45`)
and one Wireless PowerPack (hardware revision `16`, firmware `3.30.7.0`), from
2026-12-23 on. The strap started the first day on firmware `50.38.1.0` and
updated itself to `50.44.1.0` during the evening; what was run on which is said
below. Only an ESPHome Bluetooth proxy (ESPHome 2026.7.3) was used; a Bluetooth
adapter in the Home Assistant machine has not been tried.

**Run on hardware, through Home Assistant 2026.10.4**

| What | Result |
| --- | --- |
| Discovery | Advertisements of the strap and the PowerPack, received through the proxy, started the setup flows |
| Broadcast mode | Sessions of two to twenty minutes on both firmware versions, while the strap stayed connected to the WHOOP app: one heart rate reading a second, battery, model, hardware and firmware revision |
| Lost connections | Over two hours in the evening, with the wearer moving in and out of reach of the proxy, the connection was lost 21 times, for between 6 seconds and 11 minutes. Home Assistant reconnected by itself each time |
| Beat intervals and heart rate variability | The strap sends beat intervals with the heart rate while the wearer keeps still, and hardly any during movement. They are in milliseconds: wherever they run on for ten minutes and more in four recorded nights, they add up to the strap's clock within 0.2 %. Up to version 0.5.2 the integration took them for 1/1024 s, the unit of the Bluetooth heart rate service, and showed them and the heart rate variability 2.3 % too low. Two minutes recorded at rest, replayed, give a variability of 56 ms, and so do the same intervals worked out by hand |
| Off the wrist | The strap reports a heart rate of 0, which is shown as unknown |
| A strap that restarts | When the strap restarted after its firmware update, Home Assistant reconnected by itself after 16 seconds |
| Against a second wearable | With an Amazfit Helio Strap on the other wrist for four minutes, the two heart rates followed each other (correlation 0.76); the WHOOP read 4 bpm higher on average |
| PowerPack | Home Assistant read battery level, model, hardware and firmware revision through the same proxy |
| Standalone mode: pairing | With the strap in pairing mode and the phone's Bluetooth off, Home Assistant paired with the strap through the proxy. After a restart it reconnected with that pairing, with no pairing mode |
| Standalone mode: commands | Firmware `50.44.1.0`. All 13 commands of two sessions were accepted: opening the session, setting the clock, on-wrist state, PowerPack information, events, live heart rate and the buzz |
| Standalone mode: values | Live heart rate once a second (176 readings in seven minutes) and heart rate variability from the strap's own stream; battery level and voltage; on wrist, on and off; three double taps; charging and PowerPack attached, on and off; the strap reported the buzz as fired |
| One pairing at a time | Pairing with Home Assistant ended the strap's pairing with the phone: the phone's next connection failed for lack of the key, and the strap refused to pair with it outside pairing mode |
| A strap paired with a phone | Before it was paired with Home Assistant, the strap refused its own service to the unpaired connection and refused to pair while not in pairing mode. With the phone's Bluetooth on, the phone reconnected within five seconds of pairing mode starting, and pairing mode ended before Home Assistant got through |
| Standalone mode: stored records | Home Assistant read the strap's stored records through the proxy and acknowledged them, batch by batch, until the strap said it had none left: 977 records in 41 batches in the last twenty minutes of the session. The first read brought the twelve minutes before Home Assistant had first connected. A batch sent at the pace a phone takes it did not get through the proxy whole; what the integration does about that is in [the protocol notes](docs/protocol.md#through-a-bluetooth-proxy) |
| Standalone mode: the time away | The wearer walked out of the proxy's reach for twelve minutes, took the strap off for a minute and a half on the way and ran a stretch. Two minutes after the strap was back, the history of those twelve minutes held a heart rate every ten seconds (66 to 150 bpm), off wrist and on wrist at the times the strap stored, a minute of `run` among the walking, a skin temperature every minute, and the step count rising to 397, starting again when the strap was put back on and reaching 650. That was 809 records in 19 batches; two batches came up short, by two frames and by one, and were whole after a second sending |
| Diagnostics download | Taken from that standalone session: none of the identifiers of the strap, the PowerPack or the proxy is in it |

**Recorded from hardware, replayed in the tests**

The repository contains fifteen sanitized files from twelve recordings
(`tests/fixtures/`). The tests feed them to the integration as if a strap
were connected.

| What | Recording |
| --- | --- |
| Opening a session, battery, on-wrist state, PowerPack information, live heart rate stream | A session with the strap before it was paired with anything |
| Setting the clock, reading and acknowledging stored records, the wrist buzz | A session between the strap and the WHOOP app. Fed the strap's side of that session, the integration sends the same 40 acknowledgements the app sent, in the same order |
| Stored records: heart rate, skin temperature, steps, activity, gravity | 330 one-second records from that session. In each of its 41 batches the number of frames the strap announces equals the number it sent |
| Events pushed as they happen: on wrist, battery level with voltage | The same session |
| Heart rate and battery next to the app | Ten heart rate notifications read over a second connection |
| Beat intervals, heart rate variability and a strap without a reading | Heart rate notifications from the sessions through Home Assistant listed above |
| Double tap, on wrist, charging and PowerPack attached, each pushed by the strap the moment it happened, and stored as a copy that comes back when the stored records are next read | A session between the strap (firmware `50.44.1.0`) and the WHOOP app, with the wearer tapping the strap, taking it off, and attaching the PowerPack at noted times |
| Beat intervals in the strap's own stream and stored records | The same session: the numbers are identical to those of the standard heart rate service for the same seconds |
| The session opening of firmware `50.44.1.0` | The same session |
| The strap's sleep state, blood oxygen, and a burst of the pulse waveform it stores | Stored records from a night's session between the strap and the WHOOP app: the seconds around each change of the sleep state, three blood oxygen measurements, and one forty-second burst |
| The estimate of sleep stages and of a night's figures | All 27,989 records of that night, and 27,844 records of the next one from 01:14 on, as plain numbers, each with the stage timeline and the figures the WHOOP app showed for it. The same for two nights of a second wearer, 31,979 and 25,799 records, in files that do not give the date or the time of day |
| Heart rate through a workout, against the app's heart rate zones | All 6,678 records of a second wearer's strength workout as plain numbers, with the figures the WHOOP app showed for the activity it detected. See [A workout on the wrist](#a-workout-on-the-wrist) |

**Not checked on hardware yet**

- **A night read by Home Assistant.** The records Home Assistant has read
  from a strap were made in the daytime. The sleep state and blood oxygen
  were decoded from a night's recording of the strap with the WHOOP app, and
  are replayed in the tests.
- **A long time away.** The longest stretch read back from a strap was a
  quarter of an hour. Through the proxy a batch of sixty records took about
  two seconds, which makes a night away about a quarter of an hour of
  reading.
- **The hourly statistics, from a strap.** The session with the strap was
  shorter than the full hour they need. The tests run them against Home
  Assistant's recorder: the records of a time away go in, and what the
  recorder kept of each entity is read back.
- **Standalone mode with the live heart rate switched off.**
- **Blood oxygen against another device.** The readings have not been compared
  with anything: the WHOOP app showed no blood oxygen figure for the nights
  compared.
- **WHOOP MG.** According to protocol research it uses the same Bluetooth
  service as the 5.0. Not tested.
- **WHOOP 4.0.** Broadcast mode only, and not tested: it reads the standard
  Bluetooth heart rate and battery services and sends the strap no commands.
  Standalone mode is not available for it. Its commands are known from protocol
  research only, and none has been confirmed on a WHOOP 4.0.
- **Battery life** of a strap that Home Assistant stays connected to.

The test suite runs on Home Assistant 2026.10.4 and 2026.12.3.

## A night on the wrist

The strap was worn through the night of 2026-12-23 to 2026-12-24, on
firmware `50.44.1.0`, with the WHOOP app connected. It wrote one record a
second; the 27,989 records the app read from it that night, none missing,
were compared with what the app showed in the morning. The estimate further
down was also compared on the night after, and on two nights of a second
wearer. What follows is what was seen, not a promise.

**What the strap itself records**

- **Sleep state.** Every record carries one of four states. The strap's own
  diagnostic text names them `wake`, `still`, `sleep` and `up`, and logs each
  change. It went from `wake` to `still` when the wearer lay down, on to
  `sleep`, to `up` when the wearer stirred or got out of bed, and back. It is
  coarser than the app's sleep stages. The app counted 5 h 28 min of sleep
  from 01:10; the strap went to `sleep` 43 minutes after that, said `sleep`
  for 69 % of the time the app counted as sleep, and stayed on `up` for about
  80 minutes that the app showed as awake and then REM. When the strap said
  `sleep`, the app agreed 91 % of the time.
- **Blood oxygen.** While its state is `sleep`, the strap measures for half a
  minute every twenty minutes. Ten of that night's eleven measurements ended
  on a reading, between 94 and 98 %. The app showed no blood oxygen figure
  for the night to compare them with.
- **A pulse waveform.** Every twenty minutes or so, asleep or not, the strap
  stores forty seconds of its optical signal at 25 samples a second. The
  pulse counted from each of the night's 24 bursts is within 3 bpm of the
  stored heart rate in 18 of them, with a median difference of 1 bpm. The
  integration does not use these records.

The sleep state and blood oxygen are sensors of standalone mode, see
[Entities](#entities).

**What the app shows that the strap does not send**

Sleep stages, and the night's heart rate variability, resting heart rate and
respiratory rate, are in none of the strap's records. What they can be
worked out from is: heart rate, beat intervals, movement and the direction of
gravity, second by second. In standalone mode with the stored records read
here, the integration makes its own estimate from them, in Home Assistant:
a stage (awake, light, deep, REM) for every half minute of a sleep, and the
figures of the night. Two nights of one wearer, fed to it as a strap would
send them. Of the second, the records begin at 01:14, two hours into the
sleep:

| | Estimated here, first night | WHOOP app | Estimated here, second night | WHOOP app |
| --- | --- | --- | --- | --- |
| Asleep | 01:07 to 07:55 | 01:10 to 07:55 | from 01:14, to 08:55 | 23:10 to 08:55 |
| Hours of sleep | 5 h 40 min | 5 h 28 min | 6 h 59 min from 01:14 | 6 h 48 min from 01:14 |
| Awake, light, deep, REM | 68, 191, 56.5 and 92.5 min | 77, 189, 56 and 83 min | 42, 219.5, 56.5 and 143.5 min | 52.5, 230.5, 28.5 and 149.5 min from 01:14 |
| Resting heart rate | 55 bpm | 54 bpm | 52 bpm from 01:14 | 54 bpm |
| Heart rate variability | 48.9 ms | 49 ms | 50.4 ms from 01:14 | 46 ms |
| Respiratory rate | 15.3 a minute | 16.1 a minute | 14.9 a minute from 01:14 | 15.0 a minute |
| Efficiency | 83 % | 81 % | 91 % from 01:14 | 89 % |
| Wake events | 12 | 12 | 25 from 01:14 | 23 |

Half minute by half minute the four stages agree with the app's 80 % of the
time on the first night and 72 % on the second. On the two nights of the second
wearer they agree 70 % and 70 %, with the hours of sleep 16.5 and 7.5 minutes
under the app's. Asleep or awake agrees between 84 and 94 % on the four; on the
second wearer's two that is no better than calling every half minute asleep.
These are the nights the estimate was made with: its weights were fitted on
three of them, and the rest was settled with all four in view. The records of
all four, and the app's timelines of them, are in the repository, and the tests
replay them.

It is an estimate, and labelled as one. Two wearers are few: with its weights
fitted on the nights of one of them and tried on the other's, it agreed 55 to
71 % of the time, which is a better guide to what it does on you. A nap of
under about an hour may not be reported at all, since the strap can be late to
say `sleep`. Every stage is judged by comparison with the rest of the night, so
longer naps, a night with hardly any deep sleep, gaps in the records and lying
awake without moving can all come out differently from the app. For scale, an
Amazfit Helio Strap on the other wrist put the first two nights at 6 h 23 min
and 9 h 26 min of sleep, against the app's 5 h 28 min and 8 h 42 min.
[docs/sleep-estimate.md](docs/sleep-estimate.md) has the method, the full
comparison and what it does not show.

What the app works out on WHOOP's servers is not estimated: sleep needed,
sleep performance, sleep stress, recovery and strain. Three of the app's
figures do follow from its own stages by plain arithmetic:
its efficiency is its hours of sleep over its time in bed, its restorative
sleep is its deep and REM together, and its "hours vs. needed" is its hours
of sleep over the sleep it says was needed.

**Still open**

1. More nights, of more people. They check the estimate against the app's
   figures on nights and on wearers it was not made from, and are what it
   takes to look for how the app arrives at sleep needed, recovery and strain.
   More workouts and runs, to see what the strap records during exercise.
2. Blood oxygen against another device.
3. A night read by Home Assistant itself. It has read stored records from a
   strap in the daytime only, see
   [How well is it tested?](#how-well-is-it-tested).
4. Several fields of the stored record that change with movement or with the
   optical sensor's settings. [docs/protocol.md](docs/protocol.md) lists
   them.
5. WHOOP MG and WHOOP 4.0.

## A workout on the wrist

A second wearer took the strap to a gym: a walk there, about an hour of
lifting and the walk back. The strap stored a record for every second, and
the WHOOP app, when the strap was back, detected an activity by itself from
11:43 to 13:19. Counting the strap's own records over that time, next to what
the app showed:

| | From the strap's records | WHOOP app |
| --- | --- | --- |
| Zone 0, under 109 bpm | 2:46 | 2:46 |
| Zone 1, 109 to 135 bpm | 1:16:57 | 1:16:57 |
| Zone 2, 136 to 149 bpm | 12:31 | 12:31 |
| Zone 3, 150 to 162 bpm | 4:30 | 4:30 |
| Zone 4, 163 to 175 bpm | 0:14 | 0:14 |
| Zone 5, 176 bpm and up | 0:00 | 0:00 |
| Highest heart rate | 166 bpm | 166 bpm |
| Average heart rate | 125 bpm | 122 bpm |

- **The time in each zone is a plain count** of the stored seconds whose
  heart rate lies in the zone, over the 1:36:58 the app gives the activity.
  Nothing is estimated. It agrees with the app to the second with the
  activity taken to begin at 11:43:00, and for start times within half a
  minute of that only.
- **The zone limits are the app's**, which sets them for the account. The
  strap knows nothing of zones.
- **The average differs.** The mean of the same seconds is 125, their median
  123; the app showed 122. Which average it uses is not known.
- **Strain and calories are not here.** The app's 11.3 and 628 are worked out
  by WHOOP. One activity is not enough to work out how.
- **In motion the strap sends hardly any beat intervals:** 95 of the 5,818
  seconds had one, so there is no heart rate variability during a workout.
- **It has no class for lifting.** It called 61 % of the time still and the
  rest walking.

This is one workout of one wearer. The records and the app's figures are in
the repository and the tests count the zones from them;
[docs/protocol.md](docs/protocol.md#a-workout) has the rest. The integration
does not show zones or activities yet.

## After time away

A strap stores a record a second wherever it is. In standalone mode with
**Read them here and clear them from the strap**, Home Assistant reads those
records when the strap is back in range and fills in the time in which it
could not hear the strap. There is nothing to set up.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/history-filled-dark.png">
    <img src="docs/images/history-filled-light.png" alt="Home Assistant's history of a strap's heart rate: ninety minutes of a workout away from home, filled in from the strap's stored records, followed by the live heart rate" width="860">
  </picture>
  <br>
  <sub>A simulated strap that came back after ninety minutes away. Everything left of the last few minutes was written from its stored records.</sub>
</p>

| Entity | Filled in with |
| --- | --- |
| Heart rate | The mean of every ten seconds, wherever Home Assistant had no live heart rate of its own. Unknown where the strap stored nothing, as off the wrist |
| Heart rate variability | The value every thirty seconds end with, wherever Home Assistant had no live heart rate of its own. It stands for ten minutes after the last beat intervals, then reads unknown |
| Skin temperature, steps, movement, blood oxygen | The value every minute ends with, when it changed |
| Activity, sleep state | The value every ten seconds end with, when it changed |
| On wrist, charging, PowerPack attached | What the last session left, then each change the strap stored as an event |

- **In the history, at the time it was measured.** The values show up in each
  entity's graph and in the History panel, where the gap was.
- **Not as a change of state.** A value from the past is written into the
  history only. When the strap is back, the entities that come from its
  records read unknown while the records are read, and then show what the
  strap says now. No automation, template or anything else that reacts to a
  state runs on a reading that is hours old.
- **Through a Bluetooth proxy too.** A strap sends its records faster than
  an ESPHome proxy passes them on. With the stored records read, the
  integration asks for a slower connection (an interval of 400 ms; the live
  heart rate still arrived once a second), and asks again for a batch of
  which frames were lost until it has all of them.
- **Statistics too.** Every full hour that has passed gets its mean, minimum
  and maximum from that hour's records, for heart rate, heart rate
  variability, skin temperature, blood oxygen and movement. They are written
  once the hour has been over for ten minutes and the strap is in range.
- **As far back as the recorder keeps.** Home Assistant keeps ten days of
  history unless it is set otherwise. Records older than what it keeps only
  count towards the statistics, and records older than ten days are left out.
- **Entities the recorder is told to leave out** are left out here too.

What is not filled in: the Sleep stage sensor, the Double tap event, the
battery and the R-R interval. Steps taken while away are in the history, but
Home Assistant makes the steps' statistics when the count changes, which puts
them in the hour the strap came back. If Home Assistant is restarted during
an hour, that hour's statistics stay as Home Assistant made them. On wrist,
charging and PowerPack attached are filled in between two connections of one
run of Home Assistant, not for a time in which it was restarted.

Broadcast mode cannot do this, and neither can standalone mode with the
records left on the strap: a strap gives its stored records to one device,
the one it is paired with, and there that is the phone.

[How it works](#how-it-works) says how the values get into the history.

## Screenshots

All of these are from a simulated strap and PowerPack.

**Discovery.** Straps and PowerPacks in range appear under *Discovered*.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/discovery-dark.png">
    <img src="docs/images/discovery-light.png" alt="Three discovered devices: two WHOOP straps and a WHOOP PowerPack" width="760">
  </picture>
</p>

**A strap in standalone mode**, with its stored records read, on a night
after one that was recorded.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/device-strap-standalone-dark.png">
    <img src="docs/images/device-strap-standalone-light.png" alt="Device page of a WHOOP strap in standalone mode with its controls, its sensors including the sleep state, blood oxygen and the estimate of the last sleep, its event and its diagnostics" width="760">
  </picture>
</p>

**A strap in broadcast mode** and **a PowerPack.**

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/device-strap-broadcast-dark.png">
    <img src="docs/images/device-strap-broadcast-light.png" alt="Device page of a WHOOP strap in broadcast mode with heart rate, heart rate variability and battery" width="760">
  </picture>
</p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/device-powerpack-dark.png">
    <img src="docs/images/device-powerpack-light.png" alt="Device page of a WHOOP Wireless PowerPack with its battery level" width="760">
  </picture>
</p>

## Requirements

- Home Assistant 2026.10 or newer.
- An [ESPHome Bluetooth proxy](https://esphome.io/components/bluetooth_proxy.html)
  with `active: true`, or a Bluetooth adapter Home Assistant can connect
  with (it should work, but only a proxy has been tried). A strap takes one of
  the proxy's connections for as long as it is in range.
- A WHOOP 5.0 strap. A WHOOP MG should work and is untested. A WHOOP 4.0 can
  only be used in broadcast mode, which is untested on it too, see
  [How well is it tested?](#how-well-is-it-tested)
- For broadcast mode: *Heart Rate Broadcast* turned on for the strap in the
  WHOOP app.

## Installation

### Marketplace or HACS

[![Open your Home Assistant instance and open this repository in HACS.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=ciaran-png&repository=ha-whoop-ble&category=integration)

On Home Assistant 2026.11 and newer, with the built-in Marketplace:

1. Go to **Settings > Marketplace**, choose **Add from link** and enter
   `https://github.com/ciaran-png/ha-whoop-ble`. Home Assistant asks you to
   connect a GitHub account for repositories outside the catalog.
2. Install **WHOOP BLE**. If Home Assistant asks for a restart, restart it.

On Home Assistant 2026.10, with HACS:

1. In HACS, open the menu, choose **Custom repositories** and add
   `https://github.com/ciaran-png/ha-whoop-ble` as an **Integration**.
2. Install **WHOOP BLE** and restart Home Assistant.

The integration has been proposed for the HACS default list
(`hacs/default#17184`). Until that is merged it is added by its address, in
the Marketplace as in HACS.

### Manual

Copy `custom_components/whoop_ble` into the `custom_components` folder of your
Home Assistant configuration and restart Home Assistant.

## Setup

Straps and PowerPacks in range show up under **Settings > Devices & services
> Discovered**. You can also choose **Add integration > WHOOP BLE** and pick
one from a list, strongest signal first.

### Is it yours?

A strap advertises its name to every Bluetooth receiver in range, so Home
Assistant also finds the straps of neighbors and guests. Each device is named
by the last four characters of its serial number, and the first step shows
the signal strength, the adapter or proxy that received it and its Bluetooth
address. Use **Ignore** for devices that are not yours.

### Choosing the mode

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/setup-mode-dark.png">
    <img src="docs/images/setup-mode-light.png" alt="Setup step asking whether Home Assistant should work next to the WHOOP app or in place of it" width="520">
  </picture>
</p>

Standalone mode is not available for a WHOOP 4.0. A strap recognized as one is
not asked and is used in broadcast mode. A strap may not say which model it is
until it is connected: if you are asked, choose broadcast mode for a WHOOP 4.0.
One that is set up in standalone mode all the same, or was with version 0.5.3 or
earlier, is used in broadcast mode too, and a repair notice says so.

Standalone mode then asks what to do with the records the strap has stored,
and whether to ask for a live heart rate.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/setup-standalone-dark.png">
    <img src="docs/images/setup-standalone-light.png" alt="Setup step for standalone mode with the stored records choice and the live heart rate switch" width="520">
  </picture>
</p>

- **Leave them on the strap** (the default). Nothing is removed from the
  strap. You get everything except what comes from those records: skin
  temperature, steps, activity, movement, sleep state, blood oxygen, the
  estimate of sleep, and the history of the time the strap was away.
- **Read them here and clear them from the strap.** The strap stores one
  record a second. Home Assistant reads them every two minutes and
  acknowledges each batch it could read, which makes the strap discard it. Those records
  then never reach the WHOOP app, and this cannot be undone. Choose it only
  for a strap you no longer use with the app.
- **Live heart rate** (on by default) asks the strap for a reading every
  second while it is connected. With it off, the heart rate comes from the
  stored records every two minutes, or not at all if those stay on the
  strap, and the heart rate variability sensor reads unknown. With the
  stored records read, its history is still filled in from them.

**Pairing.** A strap that has never been paired with a phone lets any
connection use its own service. One that has been paired lets only a paired
connection do so, so Home Assistant has to pair with it:

1. Turn Bluetooth off on the phone the strap is paired with, or take the
   phone out of range. A phone that is paired reconnects within seconds and
   ends pairing mode before Home Assistant gets through.
2. Tap the top of the strap rapidly until the LED on its side pulses blue.
3. Home Assistant asks the strap to pair every ten seconds for the first ten
   minutes, then every five minutes, and shows a repair notice until the
   strap accepts. Reload the integration to start over.

A strap keeps one pairing at a time. Pairing with Home Assistant ends its
pairing with the phone: the WHOOP app cannot connect until the strap is
paired with the phone again, which in turn ends the pairing with
Home Assistant. Broadcast mode needs no pairing and works next to the app.

The pairing is kept by the Bluetooth adapter or proxy that made it. After a
restart Home Assistant reconnects through it without pairing mode.

## Entities

Names are given as Home Assistant shows them. *Disabled* means the entity
exists but has to be enabled on the device page.

### Strap, both modes

| Entity | Type | Notes |
| --- | --- | --- |
| Heart rate | Sensor, bpm | Once a second while connected (in standalone mode: with *Live heart rate* on). Unknown while the strap has no reading, for example off the wrist |
| Heart rate variability | Sensor, ms | RMSSD over the last two minutes of beat intervals, computed here. The strap sends intervals while the wearer keeps still; the sensor keeps its last value in between, for up to ten minutes |
| R-R interval | Sensor, ms | The latest beat interval between 300 and 2000 ms. Disabled |
| Battery | Sensor, % | Whole percent; one decimal on a 5.0 or MG in standalone mode. Diagnostic |
| Connectivity | Binary sensor | Whether a session with the strap is open, which also tells whether the strap is in range. Diagnostic |
| Signal strength | Sensor, dBm | Diagnostic, disabled |

### Strap, standalone mode

| Entity | Type | Notes |
| --- | --- | --- |
| On wrist | Binary sensor | From the strap's own wear detection, read when the session opens and updated when the strap reports a change |
| Charging | Binary sensor | Diagnostic. Unknown until the strap reports a change |
| PowerPack attached | Binary sensor | Diagnostic. Unknown until the strap reports a change |
| Battery voltage | Sensor, V | Diagnostic. Arrives with the strap's battery reports |
| Double tap | Event | Fires `double_tap`. Always available, also while the strap is away. See [How well is it tested?](#how-well-is-it-tested) |
| Buzz | Button | Buzzes the strap twice. The [action](#actions) takes a pulse count |

With **Read them here and clear them from the strap**:

| Entity | Type | Notes |
| --- | --- | --- |
| Skin temperature | Sensor, °C | From the newest stored record, once per read |
| Steps | Sensor | The strap's running step count. It starts over shortly after the strap is put on |
| Activity | Sensor | Still, walking or running |
| Movement | Sensor, g | Acceleration with gravity removed. Disabled |
| Sleep state | Sensor | The strap's own state: awake, still, asleep, or up (moving again after sleep). Coarser than the app's sleep stages, see [A night on the wrist](#a-night-on-the-wrist) |
| Blood oxygen | Sensor, % | The newest reading. The strap measures for half a minute every twenty minutes while its sleep state is asleep; a reading it has not repeated within 25 minutes reads unknown |
| Last sync | Sensor, time | When the stored records were last read to the end. Diagnostic |

The history of these, and of the heart rate, is filled in for the time the
strap was away: see [After time away](#after-time-away).

Estimated here from those records, see
[docs/sleep-estimate.md](docs/sleep-estimate.md). The values of the last
sleep appear 20 minutes after the strap's sleep state has gone back to awake,
or about an hour after getting up if it does not stay there. They stay while
the strap is away and across restarts. A wearer who was up in the night for no
more than an hour and slept on has had one sleep.

| Entity | Type | Notes |
| --- | --- | --- |
| Sleep stage | Sensor | Awake, light, deep or REM, three and a half minutes back. Unknown outside a sleep, and until the strap has said asleep for 20 minutes |
| Last sleep start | Sensor, time | When the wearer settled to sleep, by movement and heart rate. The stages can read awake for a while after it |
| Last sleep end | Sensor, time | When the wearer woke for the last time |
| Last sleep duration | Sensor, min | Light, deep and REM together |
| Last sleep awake | Sensor, min | Between falling asleep and the end |
| Last sleep light | Sensor, min | |
| Last sleep deep | Sensor, min | |
| Last sleep REM | Sensor, min | |
| Last sleep time in bed | Sensor, min | From the start to the end |
| Last sleep restorative | Sensor, min | Deep and REM together |
| Last sleep efficiency | Sensor, % | The share of the recorded time in bed spent asleep |
| Last sleep wake events | Sensor | How often the wearer woke in between, or stirred for at least a minute and a half |
| Resting heart rate | Sensor, bpm | The median heart rate over the sleep, rounded down |
| Sleep heart rate variability | Sensor, ms | The median five-minute RMSSD of the last two hours of light and deep sleep |
| Respiratory rate | Sensor, breaths/min | From the rhythm of the beat intervals through the sleep |
| Sleep blood oxygen | Sensor, % | The mean of the strap's readings during the sleep |
| Sleep skin temperature | Sensor, °C | The mean during the sleep |

### PowerPack

| Entity | Type | Notes |
| --- | --- | --- |
| Battery | Sensor, % | Read every half hour while the PowerPack is in range. Diagnostic |
| Last sync | Sensor, time | When it was last read. Diagnostic |
| Signal strength | Sensor, dBm | Diagnostic, disabled |

## Actions

`whoop_ble.buzz` buzzes a strap on the wrist. It works in standalone mode.

```yaml
action: whoop_ble.buzz
data:
  device_id: 0123456789abcdef0123456789abcdef
  pulses: 3
```

`pulses` is 1 to 8 on a WHOOP 5.0 or MG (two is what was recorded; other
counts are untested). A WHOOP 4.0 cannot be buzzed.

## Example automations

Toggle a lamp with a double tap on the strap:

```yaml
automation:
  - alias: Double tap toggles the bedside lamp
    triggers:
      - trigger: state
        entity_id: event.whoop_0001_double_tap
        not_from: unavailable
        not_to: unavailable
    actions:
      - action: light.toggle
        target:
          entity_id: light.bedside
```

Say when the PowerPack needs charging:

```yaml
automation:
  - alias: PowerPack is low
    triggers:
      - trigger: numeric_state
        entity_id: sensor.whoop_powerpack_0001_battery
        below: 20
    actions:
      - action: notify.notify
        data:
          message: The WHOOP PowerPack is below 20 %.
```

Buzz the strap when the washing machine is done:

```yaml
automation:
  - alias: Laundry done, buzz the wrist
    triggers:
      - trigger: state
        entity_id: sensor.washer_status
        to: finished
    actions:
      - action: button.press
        target:
          entity_id: button.whoop_0001_buzz
```

## What is sent to the strap

**Broadcast mode: no commands.** Home Assistant subscribes to the standard
Heart Rate Measurement and Battery Level characteristics, which is the only
thing it writes, and reads the Device Information service. If the strap does not
offer the heart rate service, Home Assistant reads the battery, raises a
repair notice, disconnects and tries again every five minutes, so that it
does not hold a connection the WHOOP app may need.

**Standalone mode** is for the WHOOP 5.0 and MG. It sends only these, and the
code cannot build any other command, nor any command at all for a WHOOP 4.0:

| Purpose | When |
| --- | --- |
| Open the session and read battery, serial number and firmware, with the newest revision of the command the strap accepts | On connecting |
| Set the strap's clock to the current time | On connecting, and again if Home Assistant's own clock has jumped by more than two minutes since |
| Read the on-wrist state and what the strap knows about its PowerPack | On connecting |
| Ask for events to be pushed | On connecting |
| Start and stop the live heart rate stream | With *Live heart rate* on: on connecting, and off again before disconnecting |
| Read the battery level | Every ten minutes |
| Buzz the wrist | When you press the button or call the action |
| Read the range of stored records, start and stop their transfer, acknowledge a batch | Only with *Read them here and clear them from the strap* |

Commands that restart or lock the strap, forget its pairings, rename it,
discard or reposition its stored records, reset its sensors, or transfer
firmware or certificates are refused by the code that builds frames, whatever
asks for them. The tests check this for every command number.

An acknowledgement is only sent for a batch that arrived whole, as many
frames as its end marker announces, and has been taken in, with the token of
that batch. In the first fifteen minutes after a start, records that lie ahead
of Home Assistant's clock are left on the strap: the clock may not be set yet.
A batch that came up short is asked for again, up to eight sendings in
all, and put together from what each brought. A batch in which every stored
record is of a version or length this integration does not know, as another
firmware could send, is left on the strap: the read stops there, and the log
says so. What the strap stored after it is not read either, until a version of
this integration that knows those records is installed. A
batch that was still not acknowledged is sent again by the strap the next time.

What the records say is shown once per read, from the newest record: a strap
that comes back after hours does not run the sensors through everything it
stored. A read that stops with its newest record more than about twenty
minutes old changes none of them: they wait until a later read has caught up.
Only the figures of the last sleep, which are about the past, may change.

If the strap refuses a command until the link is encrypted, Home Assistant
asks its Bluetooth stack to pair with the strap, as it did with a WHOOP 5.0
in pairing mode through an ESPHome proxy.

## Limitations

- **A silent strap reads unknown.** On its charger or PowerPack the strap
  stops reporting its heart rate while the connection stays open. A heart
  rate that has not been repeated for ten seconds is no longer shown.
- **In range only, but for what the strap stores.** Values arrive while the
  strap is connected to a Bluetooth adapter or proxy of Home Assistant. In
  broadcast mode, and with the stored records left on the strap, nothing is
  filled in afterwards for the time it was away. With the stored records
  read here, that time is filled in from them: see
  [After time away](#after-time-away).
- **One connection, held open.** A strap occupies one connection of the
  adapter or proxy for as long as it is in range. A PowerPack is connected for
  a few seconds every half hour.
- **Not WHOOP's numbers.** Heart rate variability is computed here from beat
  intervals over two minutes. It is not the figure the WHOOP app shows.
- **Sleep state and blood oxygen come with the stored records.** They are
  read every two minutes, in standalone mode, and only with the stored
  records read here. They are what the strap decides by itself, not the
  sleep stages of the WHOOP app.
- **Sleep stages and a night's figures are estimates made here.** They are
  not the WHOOP app's, and have been compared with it on four nights of two
  wearers. Records the strap gave to the WHOOP app, because it was paired with
  the phone that night, never reach the estimate.
- **Steps** are the strap's own running count, which starts over shortly
  after the strap is put on and when it restarts. Home Assistant treats it as
  a counter that can start over. On two walks of 100 counted steps the strap
  counted 138 and 163, and called part of the second walk running.
- **Stored records are cleared for good.** See [Setup](#choosing-the-mode).
- **One pairing at a time.** Standalone mode takes the strap's pairing away
  from the phone, and through one adapter or proxy only: the one that paired.
- **Battery.** How much a permanent connection, or the live heart rate
  stream, costs the strap has not been measured.
- **Anyone in range can see it too.** A strap advertises its name, which
  contains its serial number, and with Heart Rate Broadcast on it serves its
  heart rate to any device that connects, as heart rate monitors do.

## How it works

A WHOOP strap is a Bluetooth LE peripheral. With Heart Rate Broadcast on it
offers the standard Heart Rate service (`0x180D`) and accepts a second
connection next to the WHOOP app: that is all broadcast mode uses.

Standalone mode uses the strap's own service. Commands and responses are
frames with a length, a header checksum and a CRC-32; events the strap
pushes, the live heart rate stream and the stored records arrive on separate
characteristics. Stored records come in batches that end with a token, and
acknowledging the token makes the strap discard the batch. The layouts are
written down in [docs/protocol.md](docs/protocol.md), each marked with whether
it has been seen on hardware.

What the strap stored of a time away is written into the history in two
ways. Home Assistant lets an integration add the statistics of a past hour,
and the hourly figures are added that way. For a past state it offers
nothing, so each one is handed to the recorder the way the state machine
hands it a new state, with the time of the record in place of now. That
relies on how the recorder works inside, which a release may change: the
tests check it on both supported releases, and if it stops working the
integration logs one error, writes no more past states, and carries on with
everything else.

The integration is implemented from protocol research and from recordings of
the author's own hardware. It contains no code, firmware or keys from WHOOP.

## Troubleshooting

- **The strap is not discovered.** A strap that is connected to the phone
  with Heart Rate Broadcast off may not advertise at all. Turn Heart Rate
  Broadcast on in the WHOOP app, or move the phone out of range. An ESPHome
  proxy without `active: true` never reports the strap as something to set
  up, because Home Assistant has to be able to connect to it.
- **"Heart Rate Broadcast is off" repair notice.** The strap accepted the
  connection but does not offer the heart rate service. Turn Heart Rate
  Broadcast on for the strap in the WHOOP app; Home Assistant tries again
  every five minutes.
- **Entities are unavailable.** They are while no session is open. Check the
  *Connectivity* sensor and the signal strength shown during setup: below
  about -85 dBm connections become unreliable. An ESPHome proxy needs
  `active: true` and a free connection.
- **"Has to be put in pairing mode" repair notice.** In standalone mode a
  strap that has been paired with a phone refused to pair with
  Home Assistant. Turn Bluetooth off on that phone, then tap the top of the
  strap rapidly until the LED on its side pulses blue; Home Assistant asks
  again within ten seconds. See [Choosing the mode](#choosing-the-mode).
- **The WHOOP app no longer connects.** The strap is paired with
  Home Assistant. Pair it with the phone again from the app, with the strap
  in pairing mode; standalone mode then stops working until Home Assistant
  pairs once more. Use broadcast mode to have both.
- **Heart rate variability stays unknown.** It needs beat intervals, and the
  strap sends hardly any while the wrist moves. Keep still for a minute.
- **Skin temperature, steps, activity, blood oxygen or the sleep sensors are
  missing.** They exist only in standalone mode with the stored records read,
  on a 5.0 or MG.
- **The sensors of the stored records stay unknown.** After time away they
  read unknown until Home Assistant has caught up with what the strap stored.
  With a very large backlog, or a link that keeps failing, that can take many
  reads. Up to 0.4.0 they showed old values in the meantime.
- **Something else.** Download the diagnostics from the device page and open
  an [issue](https://github.com/ciaran-png/ha-whoop-ble/issues/new/choose).
  What the download holds, and what is taken out of it, is listed under
  [Help verify your strap](#help-verify-your-strap).

## Help verify your strap

One WHOOP 5.0 and one Wireless PowerPack have been checked. A report from any
other strap, firmware or adapter is useful, whether everything works or
nothing does: a WHOOP MG, a WHOOP 4.0 in broadcast mode, and standalone mode on
any WHOOP 5.0 or MG in particular.

1. Add the strap and let it run for a few minutes in the mode you use. If
   something only goes wrong now and then, wait until it has.
2. On the device page, select **Download diagnostics**.
3. Open a [device report](https://github.com/ciaran-png/ha-whoop-ble/issues/new?template=device_report.yml)
   and attach the file. The form asks for the model, the firmware shown on the
   device page, the mode and how Bluetooth reaches Home Assistant.

**What the download holds**

- The settings of the entry, the value of everything the entities show
  except the last sleep, and counters of the session.
- The Bluetooth services the device offers.
- The last packet of each kind the device sent, as raw bytes. That is what
  lets a layout nobody has looked at be worked out. Raw packets hold the same
  kind of readings the entities show.
- What Home Assistant adds to every diagnostics download: its version, how it
  is installed and the custom integrations in use.

**What is taken out**

- The Bluetooth address of the device, in every byte order a strap has been
  seen to write it, and the address of the adapter or proxy that received it.
- Serial numbers and device names, also inside raw packets, and every piece
  of text of eight or more characters in a packet, whatever it says. The
  strap's answer when a session opens holds its serial number and a second
  identifier, both as text.
- The address and serial number of a PowerPack the strap names, and those of
  every other WHOOP device set up in Home Assistant.
- The last sleep and its figures. The download says only whether there is
  one.
- Packets of the kinds known to carry an address, a serial number or free
  text are counted and not kept: the strap's console text, PowerPack events,
  the strap's answer about its PowerPack, the event with what it reads from
  an attached PowerPack, and the events a strap stores when it starts.

A packet of a kind nobody has decoded could still hold something specific to
your strap in a form that is not known here. The download is a text file:
look through it before you attach it.

## Development

Python 3.14 is needed.

```bash
python -m venv .venv
.venv/bin/pip install -r requirements_test.txt
.venv/bin/python -m pytest
.venv/bin/ruff check . && .venv/bin/ruff format --check .
.venv/bin/python scripts/audit_no_secrets.py
```

`requirements_test.txt` installs Home Assistant 2026.12.3 and
`requirements_test_min.txt` Home Assistant 2026.10.4; CI runs the tests on
both. `tests/sim.py` holds simulated devices, including one that answers with
the frames of a recorded session. `scripts/audit_no_secrets.py` fails if a
file contains a hardware address, a serial number or another identifier of a
real device; the recordings in `tests/fixtures/` have theirs replaced.

## Where this stands

Both modes have been run from Home Assistant on a real WHOOP 5.0 through an
ESPHome Bluetooth proxy: broadcast mode next to the WHOOP app, and standalone
mode with the strap paired with Home Assistant, its stored records read and
cleared, and a walk out of reach filled in afterwards. The sleep state and
blood oxygen, which come from those records, were decoded from a night's
recording of the same strap with the WHOOP app, and the estimate of sleep
was checked against the app on four nights of two wearers; a night has not yet
been read by Home Assistant itself. WHOOP MG and WHOOP 4.0 are untested.
[How well is it tested?](#how-well-is-it-tested) has the details.

## Credits

This is not the first project to talk to a WHOOP strap without the WHOOP
app. [NOOP](https://github.com/muftiarfan/noop), an offline companion app
for WHOOP 4.0 and 5.0 straps on macOS and Android, was there before it and
keeps its protocol notes in the open. This integration's early protocol
research built on that public work. NOOP in turn names the projects it
builds on in its
[attribution](https://github.com/muftiarfan/noop/blob/main/ATTRIBUTION.md).

NOOP is an app for a phone or a Mac. This project is the Home Assistant
side: the two modes, the entities, the history of the time away, and what
was checked on a strap through a Bluetooth proxy. Thank you to the people
behind NOOP and behind the work it builds on.

## License and disclaimer

MIT, see [LICENSE](LICENSE).

This project is not affiliated with, endorsed by or supported by WHOOP, Inc.
WHOOP is a trademark of its owner and is used here only to say what the
integration works with. It is not a medical device and its values are not
medical information. Use it at your own risk.
