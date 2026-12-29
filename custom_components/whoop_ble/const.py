"""Constants for WHOOP BLE."""

from enum import StrEnum

DOMAIN = "whoop_ble"
MANUFACTURER = "WHOOP"

# Config entry data
CONF_KIND = "kind"
CONF_GENERATION = "generation"
CONF_SERIAL_TAIL = "serial_tail"

# Config entry options
CONF_MODE = "mode"
CONF_STORED_RECORDS = "stored_records"
CONF_LIVE_HEART_RATE = "live_heart_rate"


class Mode(StrEnum):
    """How Home Assistant talks to a strap."""

    # Reads the standard heart rate and battery services next to the WHOOP
    # app. Nothing is written to the strap.
    BROADCAST = "broadcast"
    # Talks to the strap directly, in place of the WHOOP app. Not for a
    # generation 4 strap, on which its commands have not been tested.
    STANDALONE = "standalone"


class StoredRecords(StrEnum):
    """What a standalone strap's stored records are used for."""

    # They stay on the strap, for the WHOOP app to collect.
    KEEP = "keep"
    # They are read here. The strap discards what has been read.
    READ_AND_CLEAR = "read_and_clear"


DEFAULT_MODE = Mode.BROADCAST
DEFAULT_STORED_RECORDS = StoredRecords.KEEP
DEFAULT_LIVE_HEART_RATE = True

# Seconds between two reads of the stored records.
HISTORY_INTERVAL = 120.0
# Seconds a history transfer may stay silent before it is abandoned.
HISTORY_IDLE_TIMEOUT = 20.0
# Seconds one history transfer may take. A longer one is stopped and picked
# up again at the next interval.
HISTORY_MAX_DURATION = 900.0
# Seconds to wait for a command's response.
COMMAND_TIMEOUT = 8.0
# Seconds between connection attempts: the first, and the longest.
RECONNECT_MIN = 5.0
RECONNECT_MAX = 120.0
# Seconds between two reads of a PowerPack.
POWERPACK_POLL_INTERVAL = 1800.0
# A stored double tap still fires the event when it is at most this old.
DOUBLE_TAP_MAX_AGE = 2 * HISTORY_INTERVAL + 30.0
# A stored charging or wrist event still says something about now when it is
# at most this old. The strap keeps events for months.
STORED_EVENT_MAX_AGE = DOUBLE_TAP_MAX_AGE
# Where a transfer stops before the strap has nothing left, what its newest
# record says is shown as the state of now when it is at most this old: a
# transfer may take a quarter of an hour. An older one waits for the rest.
RECORD_MAX_AGE = HISTORY_MAX_DURATION + STORED_EVENT_MAX_AGE
# Seconds after which a heart rate that has not been repeated is no longer
# shown. The strap reports once a second, and stops while it charges.
HEART_RATE_MAX_AGE = 10.0
# The strap measures blood oxygen every twenty minutes while it takes the
# wearer to be asleep. A reading it has not repeated by then is not current.
BLOOD_OXYGEN_MAX_AGE = 25 * 60.0
# Seconds after which a heart rate variability that no new beat intervals
# have confirmed is no longer shown.
HRV_MAX_AGE = 600.0
# A session that lasted this many seconds was a working one: after it, the
# next connection attempt does not wait long.
STABLE_SESSION = 60.0

DEFAULT_BUZZ_PULSES = 2

SERVICE_BUZZ = "buzz"
ATTR_PULSES = "pulses"


def device_title(powerpack: bool, serial_tail: str | None) -> str:
    """Return the name of a device: its kind and the end of its serial number."""
    name = "WHOOP PowerPack" if powerpack else "WHOOP"
    return f"{name} ({serial_tail})" if serial_tail else name
