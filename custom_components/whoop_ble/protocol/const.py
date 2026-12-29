"""Wire constants for WHOOP straps and the Wireless PowerPack.

"Generation 5" is the WHOOP 5.0 and MG strap family, "generation 4" is the
WHOOP 4.0. What has been checked against hardware, and what has not, is listed
in the README.
"""

from enum import IntEnum, StrEnum

# --- GATT ------------------------------------------------------------------

# WHOOP 5.0 / MG strap
UUID_GEN5_SERVICE = "fd4b0001-cce1-4033-93ce-002d5875f58a"
UUID_GEN5_COMMAND = "fd4b0002-cce1-4033-93ce-002d5875f58a"
UUID_GEN5_REPLIES = "fd4b0003-cce1-4033-93ce-002d5875f58a"
UUID_GEN5_EVENTS = "fd4b0004-cce1-4033-93ce-002d5875f58a"
UUID_GEN5_DATA = "fd4b0005-cce1-4033-93ce-002d5875f58a"

# WHOOP 4.0 strap
UUID_GEN4_SERVICE = "61080001-8d6d-82b8-614a-1c8cb0f8dcc6"
UUID_GEN4_COMMAND = "61080002-8d6d-82b8-614a-1c8cb0f8dcc6"
UUID_GEN4_REPLIES = "61080003-8d6d-82b8-614a-1c8cb0f8dcc6"
UUID_GEN4_EVENTS = "61080004-8d6d-82b8-614a-1c8cb0f8dcc6"
UUID_GEN4_DATA = "61080005-8d6d-82b8-614a-1c8cb0f8dcc6"

# Wireless PowerPack
UUID_POWERPACK_SERVICE = "11500001-6215-11ee-8c99-0242ac120002"

# Bluetooth SIG services and characteristics
UUID_HEART_RATE_SERVICE = "0000180d-0000-1000-8000-00805f9b34fb"
UUID_HEART_RATE_MEASUREMENT = "00002a37-0000-1000-8000-00805f9b34fb"
UUID_BATTERY_SERVICE = "0000180f-0000-1000-8000-00805f9b34fb"
UUID_BATTERY_LEVEL = "00002a19-0000-1000-8000-00805f9b34fb"
UUID_DEVICE_INFORMATION_SERVICE = "0000180a-0000-1000-8000-00805f9b34fb"
UUID_MODEL_NUMBER = "00002a24-0000-1000-8000-00805f9b34fb"
UUID_SERIAL_NUMBER = "00002a25-0000-1000-8000-00805f9b34fb"
UUID_FIRMWARE_REVISION = "00002a26-0000-1000-8000-00805f9b34fb"
UUID_HARDWARE_REVISION = "00002a27-0000-1000-8000-00805f9b34fb"
UUID_MANUFACTURER_NAME = "00002a29-0000-1000-8000-00805f9b34fb"

STRAP_NAME_PREFIX = "WHOOP"
POWERPACK_NAME_PREFIX = "WB"


class Generation(IntEnum):
    """Strap family. It decides the frame envelope and a few units."""

    GEN4 = 4
    GEN5 = 5


class Channel(StrEnum):
    """Which notify characteristic a frame arrived on.

    The strap pushes events as they happen on ``EVENTS``. Events it stored
    earlier come back on ``DATA``, inside a history transfer.
    """

    REPLIES = "replies"
    EVENTS = "events"
    DATA = "data"


GEN5_CHANNELS: dict[str, Channel] = {
    UUID_GEN5_REPLIES: Channel.REPLIES,
    UUID_GEN5_EVENTS: Channel.EVENTS,
    UUID_GEN5_DATA: Channel.DATA,
}
GEN4_CHANNELS: dict[str, Channel] = {
    UUID_GEN4_REPLIES: Channel.REPLIES,
    UUID_GEN4_EVENTS: Channel.EVENTS,
    UUID_GEN4_DATA: Channel.DATA,
}

# --- Frames ----------------------------------------------------------------

START_OF_FRAME = 0xAA
GEN5_FORMAT = 0x01
GEN5_MIN_FRAME = 16
GEN4_MIN_FRAME = 11
MAX_FRAME = 8192

# Header field of a frame sent to a generation 5 strap.
GEN5_TX_HEADER_FIELD = 0x0100


class PacketType(IntEnum):
    """First byte of a frame's content."""

    COMMAND = 35
    COMMAND_RESPONSE = 36
    REALTIME_DATA = 40
    HISTORICAL_DATA = 47
    EVENT = 48
    METADATA = 49
    CONSOLE_LOG = 50
    PACK_EVENT = 54


class CommandResult(IntEnum):
    """Result byte of a command response."""

    FAILURE = 0
    SUCCESS = 1
    PENDING = 2
    UNSUPPORTED = 3


class Command(IntEnum):
    """Commands this integration knows.

    Which of them can be built for a strap is decided by the allow-lists
    below. Reading the clock is decoded but never sent.
    """

    TOGGLE_REALTIME_HR = 3
    SET_CLOCK = 10
    RUN_HAPTICS_GEN5 = 19
    ABORT_HISTORY = 20
    SEND_HISTORY = 22
    ACKNOWLEDGE_HISTORY = 23
    GET_BATTERY_LEVEL = 26
    GET_DATA_RANGE = 34
    SEND_EVENTS = 48
    GET_BODY_STATUS = 84
    GET_HELLO = 145
    GET_CLOCK = 147
    GET_POWERPACK_INFO = 151


# Commands each generation accepts from this integration. A command outside
# its generation's set is refused before a frame is built.
GEN5_ALLOWED_COMMANDS: frozenset[int] = frozenset(
    {
        Command.TOGGLE_REALTIME_HR,
        Command.SET_CLOCK,
        Command.RUN_HAPTICS_GEN5,
        Command.ABORT_HISTORY,
        Command.SEND_HISTORY,
        Command.ACKNOWLEDGE_HISTORY,
        Command.GET_BATTERY_LEVEL,
        Command.GET_DATA_RANGE,
        Command.SEND_EVENTS,
        Command.GET_BODY_STATUS,
        Command.GET_HELLO,
        Command.GET_POWERPACK_INFO,
    }
)
# None: this integration has not been run on a generation 4 strap. A command is
# added here once its effect on one has been confirmed.
GEN4_ALLOWED_COMMANDS: frozenset[int] = frozenset()

# Commands that erase data, restart the strap, change its pairing, name or
# sensors, or load firmware or certificates. They are never built, whatever
# the caller asks for.
BLOCKED_COMMANDS: dict[int, str] = {
    15: "forgets pairings",
    25: "discards stored records",
    29: "restarts the strap",
    32: "power-cycles the strap",
    33: "moves the read position of stored records",
    36: "firmware transfer",
    37: "firmware transfer",
    38: "firmware transfer",
    45: "firmware update mode",
    51: "resets signal processing",
    83: "firmware transfer",
    85: "firmware transfer",
    99: "resets the fuel gauge",
    101: "resets the touch sensor",
    103: "turns off a Bluetooth service",
    140: "renames the strap",
    142: "firmware transfer",
    143: "firmware transfer",
    144: "firmware transfer",
    148: "overrides wear detection",
    155: "certificate transfer",
    156: "certificate transfer",
    157: "certificate transfer",
    158: "certificate transfer",
    159: "locks the strap",
}


class MetadataKind(IntEnum):
    """Markers that frame a history transfer."""

    BATCH_START = 1
    BATCH_END = 2
    COMPLETE = 3


class EventId(IntEnum):
    """Strap events this integration acts on."""

    BATTERY_LEVEL = 3
    CHARGING_ON = 7
    CHARGING_OFF = 8
    WRIST_ON = 9
    WRIST_OFF = 10
    DOUBLE_TAP = 14
    POWERPACK_CONNECTED = 21
    POWERPACK_REMOVED = 22


# Version byte of the stored record this integration decodes on generation 5.
HISTORY_RECORD_VERSION_GEN5 = 18
HISTORY_RECORD_FRAME_LENGTH_GEN5 = 124
# And of the one that holds a piece of the pulse waveform. It is known, and read
# past: nothing in it is used.
HISTORY_WAVEFORM_VERSION_GEN5 = 26

# First buzz effect, then a pause, in the haptic driver's effect numbering.
GEN5_HAPTIC_EFFECTS = bytes([47, 152, 0, 0, 0, 0, 0, 0])
MAX_BUZZ_PULSES = 8

ACTIVITY_LABELS: dict[int, str] = {0: "still", 1: "walk", 2: "run"}
# The names the strap's own diagnostic text gives its four states.
REST_STATE_LABELS: dict[int, str] = {0: "wake", 1: "still", 2: "sleep", 3: "up"}
# The byte that holds a blood oxygen reading holds status codes the rest of
# the time. Those seen were 4, 8, 16, 20, 40, 132 and 168; the readings seen
# were 92 to 98.
BLOOD_OXYGEN_MIN = 70
BLOOD_OXYGEN_MAX = 100

# Heart rate interval limits used when computing heart rate variability.
RR_MIN_MS = 300
RR_MAX_MS = 2000
