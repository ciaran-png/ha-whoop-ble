# Changelog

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
