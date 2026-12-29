# Protocol notes

What this integration knows about how WHOOP straps and the Wireless PowerPack
talk over Bluetooth LE, and how sure it is of each part.

- **Seen** means recorded from one retail WHOOP 5.0 (hardware `WG50_r45`,
  firmware `50.38.1.0` and, after it updated itself that evening,
  `50.44.1.0`) or one Wireless PowerPack (hardware revision `16`, firmware
  `3.30.7.0`) between 2026-12-23 and 2026-12-25. The sanitized recordings
  these notes rest on are in `tests/fixtures/`.
- **Unseen** means taken from protocol research and not yet recorded from a
  device.

"Generation 5" is the WHOOP 5.0 and MG, "generation 4" the WHOOP 4.0. No
generation 4 strap and no MG has been recorded: everything said about them is
unseen. This integration sends no commands to a generation 4 strap: it reads,
and subscribes to, its standard Bluetooth services.

All integers are little-endian.

## Devices and services

| Device | Service | Characteristics |
| --- | --- | --- |
| Strap, generation 5 | `fd4b0001-cce1-4033-93ce-002d5875f58a` | `...0002` commands (write), `...0003` responses, `...0004` events, `...0005` data (all notify) |
| Strap, generation 4 | `61080001-8d6d-82b8-614a-1c8cb0f8dcc6` | `...0002` commands, `...0003` responses, `...0004` events, `...0005` data |
| Wireless PowerPack | `11500001-6215-11ee-8c99-0242ac120002` | Not used by this integration |
| All | Battery `0x180F`, Device Information `0x180A` | Battery Level `0x2A19`; model, serial, firmware, hardware, manufacturer |
| Strap with Heart Rate Broadcast on | Heart Rate `0x180D` | Heart Rate Measurement `0x2A37` (notify) |

Seen: the generation 5 strap, the PowerPack, and the standard services on
both.

## Pairing

Seen on a WHOOP 5.0, firmware `50.44.1.0`, through an ESPHome Bluetooth proxy.

- A strap that has never been paired serves its own service to any
  connection. The first recording was made that way.
- Once it has been paired with a phone, subscribing to its own
  characteristics over a link that is not encrypted fails with
  "insufficient authentication". The standard heart rate, battery and device
  information services stay open.
- It accepts a pairing request only in pairing mode, which its wearer starts
  by tapping the top rapidly until the LED on its side pulses blue. Outside
  it the request is refused. The strap stores event 18 when pairing mode
  starts and event 23 when it has bonded.
- Entering pairing mode drops the connections the strap has. A phone that is
  paired reconnects within five seconds, and pairing mode then ends.
- It keeps one pairing. After it paired with the proxy, the phone's next
  connection failed to encrypt for lack of the key.
- With the pairing in place the proxy reconnects and encrypts without
  pairing mode.

## Advertisements

| Device | What it advertises | Status |
| --- | --- | --- |
| Strap, not connected to a phone | Flags, name `WHOOP <serial>`, the strap service UUID | Seen |
| Strap with Heart Rate Broadcast on | Flags, the 16-bit UUID `0x180D`, name `WHOOP <serial>`. It keeps advertising while the phone is connected | Seen |
| PowerPack | Flags, the PowerPack service UUID, name `WB<serial>`; some advertisements leave the name out | Seen |

A scanner can hand over the raw advertisement in a buffer with zero bytes
after the data. A structure of length 0 ends the data.

A strap with Heart Rate Broadcast on accepts a second connection while it is
connected to the phone, and serves the standard services on it. Seen:
sessions of two to five minutes through an ESPHome Bluetooth proxy.

## The standard heart rate service

Seen on the second connection, in short sessions and through two whole nights:

- One Heart Rate Measurement a second, with flags `0x00` (rate only) or
  `0x10` (rate and beat intervals), the rate as one byte.
- Beat intervals come as `u16` values in milliseconds, one or two in most
  notifications and never more than four. The Bluetooth specification gives
  1/1024 s for them, but a strap of generation 5 sends milliseconds. Added up
  wherever they run on without a gap, 644 minutes over the two nights, they are
  within 0.1 % of the clock of the computer that received them on either night.
  Read as 1/1024 s they would be 2.3 % short. The heart rate beside them agrees:
  it is 60,000 divided by the interval. A run of 39 seconds had pointed to
  1/1024 s before; that is too short to tell the two apart. The broadcast of
  generation 4 has not been seen and is read the same way.
- The strap sends intervals while the wearer keeps still: in most
  notifications when seated at rest, in almost none while walking or during
  forced breathing. No interval above 2400 was seen; longer ones appear to be
  cut off there.
- Off the wrist the rate is 0.
- While the PowerPack was attached the strap sent no measurement at all for
  143 seconds, with the connection still open, and resumed with two
  measurements of 0 once it was back on the wrist. Taking the strap off was
  followed by about 60 seconds of silence once.

## Frames

Everything on the strap service is a frame. Both generations carry the same
content in different envelopes.

Generation 5 (seen):

```text
AA 01 | length:u16 | field:u16 | crc16 | content, zero-padded to 4 bytes | crc32
```

- `length` is the padded content length plus 4. A whole frame is
  `length + 8` bytes.
- `field` is `0x0100` in frames sent to the strap and `0x0001` in most frames
  from it. It is not checked on receipt.
- `crc16` is the reflected CRC-16 with polynomial `0xA001` and initial value
  `0xFFFF` over the first 6 bytes.
- `crc32` is the IEEE CRC-32 over the padded content.

Generation 4 (unseen):

```text
AA | length:u16 | crc8 | content | crc32
```

- `length` is the content length plus 4. A whole frame is `length + 4` bytes.
- `crc8` has polynomial `0x07` and covers the two length bytes.
- `crc32` is the IEEE CRC-32 over the content.

A frame longer than one notification arrives in pieces on the same
characteristic.

### Content

The first content byte is the packet type. Offsets below count from it; add 8
for the offset in a generation 5 frame, 4 in a generation 4 frame.

| Type | Meaning | Characteristic |
| --- | --- | --- |
| 35 | Command | commands |
| 36 | Command response | responses |
| 40 | Live heart rate sample | data |
| 47 | Stored record | data |
| 48 | Event | events when pushed as it happens, data when read back from storage |
| 49 | Marker of a stored-records transfer | data |
| 50, 54 | Console text, PowerPack events | data. Ignored |

### Commands and responses

A command is `35 | sequence | command | payload`. The response is
`36 | sequence | command | sequence of the command | result | body`, with
result 0 failure, 1 success, 2 pending (another response follows) and
3 unsupported.

Example, seen: opening a session with sequence 1.

```text
AA 01 08 00 00 01 E6 71 | 23 01 91 01 | 36 3E 5C 8D
```

## Commands this integration sends

To a generation 5 strap in standalone mode only. None is sent to a generation 4
strap, and the code that builds frames refuses every one for it: neither the
generation 4 frame nor the effect of a command has been confirmed on a WHOOP 4.0.

A response body is given without the zero padding of its frame. Offsets in a
body count from its first byte, the one after the result.

| No. | Purpose | Payload | Response body | Status |
| ---: | --- | --- | --- | --- |
| 145 | Open the session | A revision: `03`, or `01` | Battery in tenths of a percent `u32@1`, serial as text `@14..25`, firmware as three bytes `@91` and a `u32@94`. A pending response comes first. Firmware `50.38.1.0` rejects revision 3 and answers revision 1 with 107 bytes; firmware `50.44.1.0` answers revision 3 with 111 bytes. The WHOOP app asks for 3 first, then 1, and so does this integration | Seen |
| 10 | Set the clock | Unix seconds `u32`, sub-seconds `u16`, three zero bytes | None | Seen, as sent by the WHOOP app |
| 84 | On-wrist state | `01` | 4 bytes, the last one 1 on the wrist | Seen |
| 151 | PowerPack the strap knows | `01` | Present `u8@1`, address 6 bytes `@2`, serial 16 bytes `@8`, raw charge `u16@24` | Seen |
| 48 | Push events | `01` | None | Seen |
| 3 | Live heart rate on or off | `01` or `00` | None | Seen |
| 26 | Battery level | `00` | Whole percent `u32`. According to protocol research generation 4 answers in tenths of a percent, `u16`; the code can read that answer and never asks for it | Seen on generation 5 |
| 19 | Buzz | `01`, eight effect bytes `2F 98 00 00 00 00 00 00`, `u16` zero, pulses minus one | A pending response, then success | Seen, as sent by the WHOOP app |
| 34 | Range of stored records | `00` | Read page `u32@5`, write page `u32@9`, trim page `u32@13`, capacity in pages `u32@21`. A pending response comes first. The strap sends from the trim page | Seen |
| 22 | Send stored records | `00` | One byte, `0B` | Seen |
| 23 | Acknowledge a batch | `01` and the 8-byte token of the batch | None | Seen, as sent by the WHOOP app |
| 20 | Stop sending stored records | `00` | None | Seen |

Reading the clock (command 147, payload `01`, answered with the seconds as
`u32@1`) was seen in the first session. This integration decodes the answer
and does not send the command.

## Live heart rate (type 40)

| Offset | Field |
| ---: | --- |
| 2 | Strap time, `u32` |
| 8 | Heart rate, `u8`; 0 while the strap has no reading |
| 9 | Number of beat intervals |
| 10 | Beat intervals in milliseconds, `u16` each |

Seen at one sample a second, with room for four intervals. While the wearer
keeps still the samples carry intervals: the same numbers, for the same
seconds, as the stored records and as the standard heart rate service a
second or two later. That was compared over seventeen seconds; the unit itself
was measured on the other two. Generation 4 is unseen.

## Events (type 48)

| Offset | Field |
| ---: | --- |
| 2 | Event number |
| 4 | Strap time, `u32` |

| No. | Event | Status |
| ---: | --- | --- |
| 3 | Battery level: tenths of a percent `u16@13`, millivolts `u16@17` | Seen pushed, and stored |
| 7, 8 | Charging started, stopped | Seen pushed, and stored |
| 9, 10 | On the wrist, off the wrist | Seen pushed, and stored |
| 14 | Double tap | Seen pushed, each time the wearer tapped the strap twice, and stored |
| 21, 22 | PowerPack connected, removed | Seen pushed, and stored |
| 109 | What the strap reads from an attached PowerPack: its address, serial and charge | Seen pushed, and stored. Not used |

The strap stores its events and sends them again with its stored records. An
event that arrives on the events characteristic was pushed as it happened;
one that arrives on the data characteristic comes from storage.

A pushed event comes back as a stored copy, byte for byte, when the stored
records are next read: between one and a half seconds and about two minutes
later in the recording. The first recordings also hold 146
events of number 14 and 11 charging events stamped 2026-10-03, before this
strap was first set up, which came out of storage on 2026-12-23. This
integration acts on a stored charging, wrist, PowerPack or tap event only
when it is a few minutes old at most, and never on the copy of an event it
has already acted on. Older charging, wrist and PowerPack events from a time
the strap was away go into the history only.

## Stored records

The strap writes one record a second and keeps them until they are
acknowledged. A transfer, seen in a session with the WHOOP app:

```text
host   34  range of stored records
host   22  send stored records
strap  marker 1 (batch start)
strap  records, stored events, other frames
strap  marker 2 (batch end) with a token
host   23  acknowledge, with that token
strap  marker 1 ... marker 2          the next batch
host   23
strap  marker 3 (complete)
```

The WHOOP app repeated this every few minutes. A batch that is not
acknowledged is sent again in the next transfer.

A strap that is not acknowledged for a batch repeats the end marker of it
every two and a half seconds, two to four times in the recordings. Until it
has stopped it answers a request for its records and sends nothing; after
that, a request makes it send the batch again from its start marker, with the
same token. Seen in sessions with Home Assistant on a WHOOP 5.0, firmware
`50.44.1.0`. In a session of the app an end marker and its repeat once arrived
together: the app acknowledged the batch once, and the strap went on with the
next one.

A batch held 9 to 93 frames in the recordings, most often 60, and the strap
sent 60 to a phone in a fifth of a second. While the strap was off the wrist
its batches held console text and events and no records.

### Through a Bluetooth proxy

An ESPHome Bluetooth proxy on an ESP32 did not pass on a batch sent at that
pace: of 52 frames the first 17 to 24 arrived, with no error on the link and
a negotiated packet size of 247 bytes. Asked for a connection interval of
400 ms, the proxy passed on most batches whole. One that came up short was
missing other frames each time the strap sent it: four sendings of a batch of
83 frames brought 67, 63, 77 and 65 of them, and together all 83. That held
for every batch that was sent more than once.

This integration therefore asks for a connection interval of 400 ms once a
session is open, where the adapter or proxy takes such a request, keeps the
frames of a batch that came up short, asks for the batch again once the strap
has stopped repeating its end marker, and acknowledges the batch when as many
different frames are in hand as the end marker announces, unless every stored
record in it is of a kind that is not known (see
[below](#version-26-a-pulse-waveform)). A batch of which
frames stay missing after eight sendings is left for the next transfer. An end
marker that the strap repeated before the acknowledgement reached it is passed
over.

Marker (type 49):

| Offset | Field |
| ---: | --- |
| 2 | Kind: 1 batch start, 2 batch end, 3 complete |
| 3 | Strap time, `u32` |
| 9 | Batch end only: the number of frames the strap sent in the batch, `u32` |
| 13 | Batch end only: the token, 8 bytes |

In the recorded session every one of the app's 40 acknowledgements carries
`01` and the 8 bytes at offset 13 of the batch end marker before it, and in
each of the 41 batches the count at offset 9 equals the number of frames
between the two markers, console and PowerPack event frames included. The
tests check both. This integration acknowledges a batch only when it has
received that many frames. A live heart rate sample that arrives between the
two markers is not one of them: in a later recording 11 of 213 batches had
one inside, and each announced the number of its other frames.

Record (type 47), generation 5, version 18, 112 content bytes. Seen in 330
records of an evening, in the 27,989 records of a night and in the 6,678
records of a strength workout, one for every second of each:

| Offset | Field |
| ---: | --- |
| 1 | Version, 18 |
| 3 | Record number, `u32` |
| 7 | Strap time, `u32` |
| 11 | Fraction of the second, `u16` in 1/32768 s. It drifts slowly through a night |
| 14 | Heart rate, `u8`; 0 while the strap has no reading |
| 15 | Number of beat intervals, up to 4 |
| 16 | Beat intervals in milliseconds, `u16` each. Four recorded nights have 38 runs of ten minutes and more without a gap; each adds up to the strap's clock within 0.2 %, and all together within 0.02 % |
| 29 | A second heart rate, `u8`: within 1 bpm of the first in 89 % of a night's records, and about a second ahead of it. Not used |
| 33 | Movement in g with gravity removed, `f32` |
| 37 | Gravity as x, y, z in g, three `f32` |
| 49 | Step count, `u16`. It starts over two seconds after the strap is put on, and when the strap restarts. From 00:19 to 13:33 of one day it rose by 4,870 in all; the WHOOP app showed 4,737 steps for that day |
| 55 | Activity: 0 still, 1 walking, 2 running. An hour of lifting was 0 for 61 % of the time and 1 for the rest: the strap has no class for it |
| 61, 63 | Two more temperatures in tenths of a degree Celsius, `i16` each. They follow the skin temperature a degree or two below it. Not used |
| 65 | Skin temperature in hundredths of a degree Celsius, `u16` |
| 67, 68 | Two bytes that change every few minutes, in steps; a version 26 record carries the same two. Not decoded |
| 69, 70 | 1 and 12. During a blood oxygen measurement: 1 and 7, or 81 and 11 |
| 73 | Bits 4 and 5: the sleep state, 0 `wake`, 1 `still`, 2 `sleep`, 3 `up`. Bit 0 is set mostly in seconds with movement |
| 74 | Blood oxygen in percent while the strap has a reading, see below; 0 otherwise |

Other bytes change too and are not decoded: 24 to 27 (their top bits follow
the sleep state), 28, 32, 51, 97 to 101 and 105 to 108.

Bytes 53 to 54 hold a second count, `u16`. It rises only in seconds of
activity class 1 or 2, by 1 to 4 a second, and by 6 to 8 in the second a
stretch of walking begins; it starts over when the step count does. Over the
day above it rose by 9,275, close to twice the step count. On the evening
before, through two walks of a hundred steps each, it stayed at 0. What it
counts is not known.

### A workout

A second wearer took the strap to a gym: a walk there, about an hour of
lifting and the walk back. The WHOOP app, when the strap was back, detected
an activity by itself from 11:43 to 13:19, 1:36:58 long.

- **Heart rate.** Every one of the 5,818 seconds has one, between 97 and 166.
  Counting the seconds whose heart rate lies in each of the app's zones gives
  the app's time in every zone to the second, with the activity taken to
  begin at 11:43:00, and its highest heart rate, 166. The count agrees for
  start times from 11:42:50 to 11:43:34 and for no other within three
  minutes. The app's time in a zone is a count of these records.
- **Average heart rate.** The mean of the same seconds is 125.4 and their
  median 123. The app showed 122. Which average that is, is not known.
- **Beat intervals.** 95 of the 5,818 seconds have any: a wrist in motion
  gives the strap almost none, so there is no heart rate variability to
  speak of.
- **Skin temperature** ran from 25.1 to 31.7 degrees, lower than on a wrist
  at rest indoors.
- The app's strain for the activity, 11.3, and its 628 calories are worked
  out by WHOOP and are not in the records.

The records and the app's figures are in `tests/fixtures/whoop5_workout.json`
and the tests count the zones from them.

### Sleep state

The strap keeps a state of its own and writes it into every record. Its
diagnostic text (type 50, sent among the stored records) logs each change by
name, for example `moving from state 'STILL' to 'SLEEP'`, with the movement
and the changes of position it counted. The times of those lines are the
times the bits change in the records, to the second or two. In one night:

| Change | When |
| --- | --- |
| `wake` to `still` | Lying down; and again a few minutes after returning to bed |
| `still` to `sleep` | 72 and 23 minutes after `still` |
| `sleep` to `up` | The wearer stirring, getting out of bed, and getting up in the morning |
| `up` to `sleep` | Lying still again, 82 minutes later |
| `up` to `wake` | Ten minutes into being out of bed |

The WHOOP app's sleep stages for the same night are not in the records. The
strap said `sleep` for 69 % of the time the app counted as sleep, and the app
agreed with 91 % of the strap's `sleep`.

### Blood oxygen

While the sleep state is `sleep`, the strap measures for 30 seconds every
20 minutes, the first time 19 and a half minutes after the state changed.
In those 30 records byte 70 changes, and byte 74 holds status codes until
the strap has a reading and the reading after that:

```text
20 20 20 20 132 20 16 95 95 95 96 96 96 96 96 96 96 96 95 95 95 95 95 96 96 96 96 96 96 96
```

The codes seen were 4, 8, 16, 20, 40, 132 and 168; the readings, 92 to 98.
Ten of a night's eleven measurements ended on a reading and one held code 8
throughout. The diagnostic text of that night has the line `generated a
valid SPO2 during sleep` twice, each time as the first measurement after a
change to `sleep` gave its reading.
This integration takes a value from 70 to 100 as a reading and shows the
newest one of a transfer. The WHOOP app showed no blood oxygen figure for
that night, so the readings have not been compared with anything.

### Version 26: a pulse waveform

A second version, 26, has 76 content bytes (88 on the wire). It comes in
bursts of forty records one second apart, every twenty minutes or so, asleep
or awake: 24 bursts in a night.

| Offset | Field |
| ---: | --- |
| 1 | Version, 26 |
| 3 | Record number, `u32`, in the same count as version 18 |
| 7 | Strap time, `u32` |
| 11 | Fraction of the second, as in version 18 |
| 13 | Number of the burst, `u16` |
| 15 | First sample, `u32` |
| 19 | 24 steps, `i16` each: every sample is the one before it plus its step |
| 67 | Movement in g, `f32` |
| 71, 72 | The two bytes at 67 and 68 of a version 18 record |
| 73, 74 | 0 and 1 almost always |

The 25 samples of a record continue those of the record before it, so a
burst is forty seconds of one signal at 25 samples a second. The pulse
counted from it is within 3 bpm of the stored heart rate in 18 of the 24
bursts, with a median difference of 1 bpm. This integration reads these
records past and uses nothing in them.

Other versions, and the stored records of a generation 4 strap, are not
decoded, and a generation 4 strap's stored records are never requested. A batch
whose stored records are all of other versions than 18 and 26, or of version 18
with another length, is not acknowledged: the transfer is stopped, and the records stay on the strap.

## Commands that are never sent

The code that builds frames refuses every command that is not in the table
above, and names these explicitly: 15, 25, 29, 32, 33, 36, 37, 38, 45, 51, 83,
85, 99, 101, 103, 140, 142, 143, 144, 148 and 155 to 159. They forget
pairings, discard or reposition stored records, restart or lock the strap,
rename it, reset sensors, or transfer firmware or certificates.

## Open questions

- Blood oxygen against another device, and what its status codes mean.
- The bytes of a version 18 record listed as not decoded, and what the second
  count at 53 counts.
- Which average of an activity's heart rate the WHOOP app shows, and how its
  strain and calories follow from the heart rate.
- Whether the movement and gravity of each second are enough to tell the
  sets of a strength workout apart, and one exercise from another.
- How well a night's sleep stages, heart rate variability, resting heart
  rate and respiratory rate, which the WHOOP app shows and the strap does not
  send, can be worked out from the records. The integration estimates them;
  [sleep-estimate.md](sleep-estimate.md) has the four nights it was checked
  against.
- Everything about generation 4 and the WHOOP MG.
