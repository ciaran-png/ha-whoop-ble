# Changelog

## 0.5.5, 2026-12-30

- When Home Assistant can't write to its storage folder, a strap can still be reloaded, disabled and removed without a restart. Home Assistant 2027.1 raises this error; earlier releases only log it. It concerned standalone mode with the stored records being read.
- README: WHOOP BLE is in the catalog of the Marketplace and HACS, so the installation starts with a search for its name.

## 0.5.4, 2026-12-29

- A WHOOP 4.0 is used in broadcast mode only, and is sent no commands. Standalone mode could send it three: the live heart rate switch, the battery request and the wrist buzz. They were known from protocol research, and nobody had confirmed them on a WHOOP 4.0 with this integration. Standalone mode is no longer offered for one, in the setup or in the options. Where the strap turns out to be a WHOOP 4.0 only once it is connected, it is used in broadcast mode from that connection on. The code that builds commands refuses every one for a WHOOP 4.0.
- A WHOOP 4.0 that was set up in standalone mode goes over to broadcast mode with the update, and a repair notice says so. It loses the buzz button, the double tap and the on-wrist, charging, PowerPack and battery voltage sensors, and its heart rate then needs Heart Rate Broadcast turned on in the WHOOP app. For a WHOOP 5.0 or MG nothing changes.
- With *Read them here and clear them from the strap*, records of an unknown kind stay on the strap. A batch in which every stored record was of a version or length this integration does not know, as another firmware could send, used to be acknowledged, and the strap discarded what had not been read. Now the reading stops there and the log says so. What the strap stored after such a batch is not read either, until a version that knows those records is installed. The records a WHOOP 5.0 has been seen to send, of versions 18 and 26, are handled as before.

Tested on Home Assistant 2026.10.4 and 2026.12.3 with a simulated strap and the recordings of a WHOOP 5.0. Not run on a strap.

## 0.5.3, 2026-12-28

- The beat intervals are read as what they are, milliseconds. Until now they were taken for 1/1024 s, the unit of the Bluetooth heart rate service, and every interval came out 2.3 % too short. A run of 39 seconds had pointed to that unit; it was too short to tell. In four recorded nights there are 38 runs of ten minutes and more without a gap: in milliseconds each adds up to the strap's clock within 0.2 %, and all of them together within 0.02 %. Heart Rate Broadcast of a WHOOP 5.0 adds up to the clock as well, over two whole nights. The strap's own live stream was compared over seventeen seconds only: it carries the same numbers as the stored records.
- With the update the numbers take a step. Heart rate variability, live and of the sleep, goes up by about 2.4 %; the respiratory rate goes down by about 2 %. On a single night it can be more or less, where a stage changes too: on one of the four, variability stayed as it was. Nothing about the wearer has changed. An automation with a limit on one of them may need a new one.
- This is a correction by the clock, not a better match with the WHOOP app. Variability of the sleep is now within 4.5 ms of the app's on the four nights, where it was within 3.5. The respiratory rate lies a little further from the app's than before: 0.4 a minute on average, where it was 0.3, and 0.8 below it on the first night, where it was 0.4.
- Sleep stages hardly change: 29 half minutes of the four nights have another one. They agree with the app in 80, 72, 70 and 70 % of half minutes, where 0.5.2 had 81, 72, 71 and 68 %. The method and its weights are the same. [docs/sleep-estimate.md](docs/sleep-estimate.md) has the new numbers.
- What is already in the history and the long-term statistics stays as it was recorded, and so does the last sleep until the next one ends. A sleep that is going on during the update has intervals of both kinds in it.
- Heart Rate Broadcast of a WHOOP 4.0 has not been seen. It is read in milliseconds too, as its live stream already was.

Tested by replay on Home Assistant 2026.10.4 and 2026.12.3. Not run on a strap.

## 0.5.2, 2026-12-27

- Reading the stored records goes on when the strap repeats the end of a batch that has just been acknowledged. A strap that has no acknowledgement yet repeats it every two and a half seconds, up to four times. Over a connection slow enough for that, the repeat was taken for the end of a batch that had never begun: the reading stopped, and went on two minutes later. No records were lost, but a strap with hours of them to hand over would not have caught up for as long as the connection stayed that slow. The repeat is now passed over.
- The agreement with the app on the fourth night in [docs/sleep-estimate.md](docs/sleep-estimate.md) is 68 %, not 70 %. The numbers there had been worked out from records that were not rounded the way the integration reads them, and a few others move in the last digit. The estimate itself is unchanged. The records of all four nights are in the repository now, and the tests work the main numbers out from them.

The trouble with the repeat was found by holding up the tests on purpose, not in a session of Home Assistant. In a recorded session of the WHOOP app it happened once: the end of a batch arrived twice, the app acknowledged it once, and the strap went on with the next batch. Tested on Home Assistant 2026.10.4 and 2026.12.3. Not run on a strap.

## 0.5.1, 2026-12-27

- No more "Heart Rate Broadcast is off" when the strap has only left. Through a Bluetooth proxy, a strap whose connection drops right after it was made looks for a moment as if it offered no services at all, and that was read as the broadcast being off: a notice under Repairs, and five minutes until the next attempt. It is now taken for what it is, a lost connection, and tried again as one. In standalone mode the same moment could log that the strap offers neither WHOOP service.

Seen on a WHOOP 5.0 whose wearer walked out of the house. Tested on Home Assistant 2026.10.4 and 2026.12.3.

## 0.5.0, 2026-12-27

- Sleep stages are worked out a new way. Until now twenty limits decided them, and where a sleep began and ended. They were chosen on two nights of one wearer, and on two nights of a second wearer they did not hold: the four stages agreed with the app in 53 % and 54 % of half minutes, and far too much was called light sleep. Now each half minute is placed by its rank within the night, so a heart that is faster all night, or a sleeper who moves more all night, does not shift the stages. They agree with the app in 71 % and 68 % of half minutes on the second wearer's nights, and in 81 % and 72 % on the first's, where 0.4.1 had 78 % and 74 %. These are the nights it was made with. Asleep or awake agrees on average as often as before.
- What to expect on someone else: with the weights fitted on one wearer's nights and tried on the other's, the method agreed 55 to 71 % of the time. On the second wearer's nights that is 66 % and 55 %, where 0.4.1, made from the same two nights of the first, had 53 % and 54 %. [docs/sleep-estimate.md](docs/sleep-estimate.md) has the method, all the numbers and what they do not show.
- A wearer who is up in the night for no more than an hour and sleeps on has had one sleep. Before, twenty minutes up, or with the strap off, ended it, and only the part after that was shown as the last sleep. If the time up is longer than the sleep before it, that was a doze and stays a sleep of its own.
- Restarting Home Assistant in the night no longer loses the part before the restart. A sleep that is going on is kept in Home Assistant's storage.
- The last sleep appears about an hour after getting up when the strap's state does not stay on awake, as when the wearer sits down with a coffee. Before, that state had to last twenty minutes first: on made-up mornings it took 101 to 231 minutes.
- A sleep goes on past the last time the strap said asleep, for as long as the records look like it. The strap can say up through more than an hour of sleep, and getting up in such a stretch cut off what was slept in it, up to 80 minutes on the first wearer's nights.
- Sleep heart rate variability is the median five-minute RMSSD of the last two hours of light and deep sleep. On the four nights it is within 3.5 ms of the app's. The old rule, the last five minutes of deep sleep, was within 0.5 ms on the first wearer's nights and 16 and 13 ms off on the second's.
- A sleep starts at the first five minutes without much movement in which the heart rate is a tenth below that of lying down, at most 45 minutes before the heart is as slow as in nearly all of the sleep, and ends where the movement of getting up begins. The start is within 8 minutes of the app's on the three nights that were recorded whole, the end within 2.5. The times are no longer moved to a five-minute mark: the app's were on one on the first two nights only.
- Wake events count stirring for a minute and a half too, not only what is long enough to be a stage. On the first wearer's nights they are 12 and 25 against the app's 12 and 23, where 0.4.1 had 12 and 13; on the second night the 25 and the 13 are from 01:14 on, and the app's 23 are for the whole night. On the second wearer's they are 3 and 4 fewer than the app's.
- Short sleeps, and a sleep that is still going on, are judged partly by what is usual on a whole night: a nap can be nearly all deep sleep, which ranks alone would miss. No real nap has been compared.
- A last sleep stamped with a time that has not come yet, from a strap whose clock was ahead, gives way to the next one.
- A computer without a battery for its clock, such as most Raspberry Pis, can start Home Assistant with an old time. In the first fifteen minutes, records that seem to be from the future now stay on the strap until the clock is right, and the strap is given the time again once it is. Before, they were taken off the strap and dropped.
- The figures of a sleep are not those 0.4.1 would have given for it. The last sleep already shown stays as it is until the next one ends.

Tested by replay on Home Assistant 2026.10.4 and 2026.12.3. Not run on a strap.

## 0.4.1, 2026-12-26

- The last sleep no longer gets shorter a day and a half after it began. Its first records had left memory by then and the sleep was worked out again from what was left: in the test night 380 minutes of sleep fell to 350, 303, 243 and 183 over the next hours, and the shorter value was saved. It happened when no newer sleep had ended by then, as after a night without the strap. A sleep with a stretch of missing records or of waking in it is covered too.
- A sleep ends when the strap is taken off on waking. A strap stores nothing off the wrist, so the sleep stayed open and Sleep stage kept its last value until the strap was worn again. It now ends after twenty minutes without records.
- The filled-in history shows no heart rate for a time in which the strap stored nothing, as off the wrist. Before, the last heart rate stood until the next record: 80 bpm for four hours in the test. Heart rate reads unknown after ten seconds without a record, heart rate variability after ten minutes.
- When reading the stored records stops before it has caught up (after fifteen minutes, or a batch that failed eight times), the sensors no longer show values that are hours old as the state of now: a record more than about twenty minutes old waits until the strap has caught up. With a very large backlog, or a link that keeps failing, those sensors read unknown until it has, where 0.4.0 showed the old values.
- Sleep stage reads unknown when a strap comes back, until its records are read. Before, it showed for a moment the stage from before the strap left. An expired blood oxygen reading no longer appears for a moment when live heart rate is off.
- README, setup text and protocol notes brought up to date with 0.4.0. The screenshots of the setup steps and the device pages are retaken: the standalone device page now shows the whole page, with the sensors 0.4.0 added.
- Not changed: in the filled-in history, blood oxygen, activity, sleep state, skin temperature and steps still hold their last value through a stretch with no records.

Tested by replay on Home Assistant 2026.10.4 and 2026.12.3. Not run on a strap.

## 0.4.0, 2026-12-25

- A second night against the WHOOP app. The settings of the sleep estimate came from one night; on the next they agreed with the app on the four stages in 62 % of half minutes (71 % on the first) and called an hour too much of the night awake. Both nights' records and the app's timelines are in the repository, and the tests replay both.
- The estimate, changed with both nights in view. Awake needs movement in seven of eleven half minutes, not six, and a turn of 0.15 g, not 0.10 g; or movement in five of them with the heart rate three tenths above the night's low. Deep sleep also needs a steady heart rate, second by second, a body that has been still for three minutes longer, and a wrist that has warmed by 0.08 °C over the ten minutes before. The four stages now agree with the app in 78 % and 74 % of half minutes on the two nights, asleep or awake in 91 % and 89 %. Nothing was held back to test it on.
- A sleep that is over runs from one five-minute mark to another, as the app's do: the first after it began and the last before it ended. The first night now starts and ends on the app's minutes, and the second ends on the app's.
- Sleep heart rate variability is taken over the last five minutes that are mostly deep sleep, where it was over all the deep sleep: 49.3 and 45.6 ms against the app's 49 and 46. Respiratory rate leaves REM out: 16.1 and 15.3 a minute against 16.1 and 15.0.
- Resting heart rate is given as a whole number, rounded down: over the app's own sleep the median is 54.8 on both nights, and the app shows 54. The first night's is now 54, the app's.
- Four new sensors of the last sleep: time in bed, efficiency, restorative sleep (deep and REM together) and wake events. The app's own figures follow from its own stages the same way on both nights. The first night's time in bed and wake events are the app's: 6 h 45 min and 12.
- The first night's hours of sleep are 7.5 minutes under the app's, where they were 4 under; the second night's are 11 under, where they were 65 under. [docs/sleep-estimate.md](docs/sleep-estimate.md) has all of it, and what was tried and not taken.
- Not estimated: sleep needed, sleep performance, sleep stress, recovery and strain, which the app gets from WHOOP's servers. The app's figures for both nights are in the fixtures.

## 0.3.2, 2026-12-24

- Stored records through an ESPHome Bluetooth proxy. Run on a WHOOP 5.0, firmware `50.44.1.0`: the strap sends a batch of some sixty frames at once, and the proxy passed on a third of them. Such a batch was never acknowledged, so through a proxy no stored record arrived and nothing was filled in. Three changes. In standalone mode with the stored records read, the integration asks for a connection interval of 400 ms, at which most batches arrive whole. A batch that came up short is asked for again once the strap has stopped repeating its end marker, and the frames of its sendings are put together, since other frames were missing each time. A batch is acknowledged when as many different frames are in hand as its end marker announces; after eight sendings it is left for the next transfer.
- Filling in the time away, run on a strap. The wearer walked out of the proxy's reach for twelve minutes, took the strap off on the way and ran a stretch. Two minutes after the strap was back, the history of those minutes held the heart rate every ten seconds, off wrist and on wrist, the activity, the skin temperature and the steps: 809 records in 19 batches, two of them whole only after a second sending.
- When a strap is back, the entities that come from its records read unknown until it has caught up. Before, they showed for a moment what they had shown before it left, which then stood in the history after the values of the time away: a step count that fell and rose again. Where the strap brings nothing newer, what they showed is shown again.
- A new diagnostic counter, `history_pieced_batches`, next to `history_incomplete_batches`.
- Protocol notes: what a strap does with a batch that is not acknowledged, and what a proxy passed on.

## 0.3.1, 2026-12-24

- A strength workout, against the WHOOP app. A second wearer took the strap to a gym, and the app detected an activity by itself. Counting the strap's stored heart rate, second by second, over the activity gives the app's time in each of its six heart rate zones to the second, and its highest heart rate. The app's average is three beats below the mean of the same seconds. Its strain and calories are worked out by WHOOP and are not reproduced. The workout's 6,678 records and the app's figures are in the repository and the tests count the zones from them. Nothing in the integration's code changes.
- Protocol notes: what the strap stores in motion (hardly any beat intervals, no class for lifting), the step count against the app's for a day, and a second count next to it that is not decoded.

## 0.3.0, 2026-12-24

- After time away, the history is filled in. A strap stores a record a second wherever it is. In standalone mode with the stored records read by Home Assistant, the records of a time in which Home Assistant could not hear the strap are now written into the history of the entities, at the time they were measured: heart rate (the mean of every ten seconds), heart rate variability, skin temperature, steps, movement, blood oxygen, activity and sleep state. Until now only the newest record was used, and the time away stayed empty.
- On wrist, charging and PowerPack attached are filled in from the events the strap stored while it was away.
- The values go into the history only, not through the entity's state: no automation runs on a reading that is hours old.
- Every full hour that has passed gets its long-term statistics (mean, minimum, maximum) from that hour's records, for heart rate, heart rate variability, skin temperature, blood oxygen and movement.
- Nothing to set up. Entities the recorder leaves out are left out, and records older than the recorder keeps only count towards the statistics.
- Statistics are added the way Home Assistant offers for it. For a past state it offers none, so those are handed to the recorder directly; if a release changes how the recorder takes them, one error is logged and everything else carries on. Checked against the recorder of Home Assistant 2026.10.4 and 2026.12.3 in the tests.
- Not run on a strap: like everything that comes from the stored records, it is tested by replay.
- Broadcast mode is unchanged. A strap gives its stored records only to the device it is paired with, which there is the phone.

## 0.2.0, 2026-12-24

- Sleep state: the strap keeps a state of its own (`wake`, `still`, `sleep`, `up`) and writes it into every stored record. A night's recording of a WHOOP 5.0 shows it changing, and the strap's diagnostic text names the four states. The sensor that shows it is now called Sleep state and is enabled by default. If you added a strap with 0.1.x, enable it on the device page.
- Blood oxygen: a new sensor. While its sleep state is `sleep`, the strap measures for half a minute every twenty minutes and writes the reading into its stored records. Ten of the night's eleven measurements gave a reading, between 94 and 98 %. A reading the strap has not repeated within 25 minutes reads unknown. The readings have not been compared with another device.
- Both come from the stored records, so they need standalone mode with the stored records read by Home Assistant. They are tested by replaying records of that night.
- An estimate of sleep, made in Home Assistant from the stored records: a Sleep stage sensor (awake, light, deep, REM) while a sleep is going on, and for the last sleep its start, end, duration, minutes of each stage, resting heart rate, heart rate variability, respiratory rate, blood oxygen and skin temperature. The strap sends none of these; they are worked out from its heart rate, beat intervals, movement and sleep state. The last sleep is kept across restarts and removed with the strap.
- The estimate was checked against the WHOOP app on one night of one wearer: start and end of sleep within three minutes, the minutes of each stage within eight, resting heart rate 55 against 54 bpm, heart rate variability 45 against 49 ms, respiratory rate 15.8 against 16.1 a minute, and the four stages agreeing half minute by half minute 71 % of the time. That night's 27,989 records and the app's timeline are in the repository and replayed in the tests. `docs/sleep-estimate.md` has the method, the comparison and its limits.
- The diagnostics download says whether a last sleep is kept, not its figures.
- The second kind of stored record turned out to be forty seconds of the strap's pulse waveform, every twenty minutes. It is documented and not used.
- README and protocol notes: what the strap recorded through a night.

## 0.1.3, 2026-12-23

- Standalone mode has been run from Home Assistant on a WHOOP 5.0 (firmware `50.44.1.0`) through an ESPHome Bluetooth proxy: pairing, the session opening, live heart rate and heart rate variability, battery level and voltage, on wrist, double tap, charging, PowerPack attached and the buzz, and a reconnect after a restart. Reading and clearing the stored records has not been run on a strap yet.
- A strap keeps one pairing at a time: pairing with Home Assistant ends its pairing with the phone, and the WHOOP app cannot connect until the strap is paired with the phone again. The setup text, the repair notice and the README say so.
- To pair, the phone's Bluetooth has to be off or the phone out of range: a paired phone reconnects within seconds and ends pairing mode. The repair notice says so, and Home Assistant now asks the strap every ten seconds for the first ten minutes, then every five minutes.
- Standalone mode is no longer labelled experimental.

## 0.1.2, 2026-12-23

- Standalone mode: a strap that has been paired with a phone pairs only while it is in pairing mode, as seen on a WHOOP 5.0 that refused to pair with Home Assistant. A refusal now raises a repair notice that says how to put the strap in pairing mode (tap its top rapidly until the LED on its side pulses blue), and Home Assistant asks again every half minute for ten minutes, then every five minutes, where it used to ask every few seconds. Pairing with a strap in pairing mode has not been tried yet.

## 0.1.1, 2026-12-23

- Standalone mode: a strap that is paired with a phone lets only a paired connection subscribe to its own service, as seen on a WHOOP 5.0. The integration now asks Home Assistant's Bluetooth stack to pair when the strap refuses, where it used to give up and try again. Whether a strap accepts that pairing has not been tried yet.
- README: what was recorded from a real strap and what is still open is brought up to date.

## 0.1.0, 2026-12-23

First release.

- WHOOP straps in broadcast mode: heart rate once a second, heart rate variability from the beat intervals the strap sends while the wearer keeps still, battery, and whether the strap is connected, read from the standard Bluetooth services next to the WHOOP app. No commands are sent to the strap. Run on a WHOOP 5.0 (hardware `WG50_r45`, firmware `50.38.1.0` and `50.44.1.0`) through an ESPHome Bluetooth proxy.
- WHOOP straps in standalone mode: the same, plus on-wrist, charging, PowerPack attached, battery voltage, a double tap event, a wrist buzz, and optionally skin temperature, steps and activity from the strap's stored records. Built from sessions recorded between that strap and the WHOOP app, double taps, charging and PowerPack changes included, and replayed in the tests. Home Assistant has not yet held a standalone session with a real strap: experimental.
- WHOOP Wireless PowerPack: battery level, read every half hour. Run on one PowerPack (hardware revision `16`, firmware `3.30.7.0`).
- WHOOP MG and WHOOP 4.0 are implemented from protocol research and untested. A WHOOP 4.0's stored records are never read.
- Setup shows the signal strength and the adapter or proxy that received a device, and names it by the end of its serial number.
- The diagnostics download holds the services a device offers and the last packet of each kind it sent, with Bluetooth addresses, serial numbers and device names taken out, so that a strap or firmware nobody has checked can be reported.
- Commands that restart, lock or rename a strap, change its pairings, discard its stored records or transfer firmware cannot be built.
- Tested against Home Assistant 2026.10.4 and 2026.12.3.
