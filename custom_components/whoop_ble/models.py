"""State of one WHOOP device."""

from collections.abc import Iterable
from dataclasses import dataclass, field
import datetime as dt
from typing import Any

from .protocol import DeviceKind, Generation, carries_identity, packet_kind, redact
from .sleep import SleepSummary

# How many kinds of packet the log of one device keeps apart.
MAX_PACKET_KINDS = 64
# What the kinds beyond that are counted as.
OTHER_PACKETS = "other"


# What the newest stored record of a strap says.
RECORD_VALUES = (
    "skin_temperature",
    "steps",
    "activity",
    "movement",
    "rest_state",
    "blood_oxygen",
    "sleep_stage",
)


@dataclass
class _SeenPacket:
    count: int = 0
    last: bytes = b""


class PacketLog:
    """The last packet of each kind a device sent, for the diagnostics download.

    Someone with a strap, a firmware or a layout nobody has looked at can
    attach the download to a report. What identifies the device is taken out
    when the log is read, and kinds of packet that are known to carry an
    address, a serial number or free text are counted without being kept.
    """

    def __init__(self, limit: int = MAX_PACKET_KINDS) -> None:
        """Initialize the log."""
        self._limit = limit
        self._seen: dict[str, _SeenPacket] = {}

    def add(self, source: str, content: bytes) -> None:
        """Note a packet received on a channel of the strap."""
        self._note(
            f"{source}/{packet_kind(content)}", content, carries_identity(content)
        )

    def add_raw(self, kind: str, data: bytes) -> None:
        """Note a value read from a standard Bluetooth characteristic."""
        self._note(kind, data, False)

    def _note(self, kind: str, data: bytes, counted_only: bool) -> None:
        if kind not in self._seen and len(self._seen) >= self._limit:
            kind, counted_only = OTHER_PACKETS, True
        seen = self._seen.setdefault(kind, _SeenPacket())
        seen.count += 1
        seen.last = b"" if counted_only else bytes(data)

    def as_dict(self, secrets: Iterable[bytes] = ()) -> dict[str, dict[str, Any]]:
        """Return the log with what identifies a device taken out."""
        secrets = tuple(secrets)
        return {
            kind: {
                "count": seen.count,
                "hex": redact(seen.last, secrets) if seen.last else None,
            }
            for kind, seen in sorted(self._seen.items())
        }


@dataclass
class WhoopState:
    """Everything the entities of one device show.

    The Bluetooth address and the serial number identify one device: they are
    redacted from diagnostics.
    """

    address: str
    kind: DeviceKind
    name: str
    generation: Generation | None = None

    model: str | None = None
    serial: str | None = None
    hardware_version: str | None = None
    firmware_version: str | None = None

    rssi: int | None = None
    # Whether a scanner currently hears the device.
    in_range: bool = False
    # Whether a session with the device is open.
    connected: bool = False
    # False once a connected strap turned out not to offer the standard heart
    # rate service: its heart rate broadcast is off.
    heart_rate_service: bool | None = None

    heart_rate: int | None = None
    hrv_rmssd: float | None = None
    rr_interval: int | None = None
    battery: float | None = None
    battery_voltage: float | None = None

    worn: bool | None = None
    charging: bool | None = None
    powerpack_attached: bool | None = None

    skin_temperature: float | None = None
    steps: int | None = None
    activity: str | None = None
    movement: float | None = None
    rest_state: str | None = None
    blood_oxygen: int | None = None
    blood_oxygen_at: dt.datetime | None = None
    # Estimated here from the stored records: the stage the wearer is in, a
    # few minutes back, and the last sleep that has ended.
    sleep_stage: str | None = None
    last_sleep: SleepSummary | None = None
    last_record: dt.datetime | None = None
    last_sync: dt.datetime | None = None

    # Counters for diagnostics.
    counters: dict[str, int] = field(default_factory=dict)

    def count(self, key: str, amount: int = 1) -> None:
        """Add to a diagnostic counter."""
        self.counters[key] = self.counters.get(key, 0) + amount

    def clear_live_values(self) -> None:
        """Forget what is only true while a session is open."""
        self.connected = False
        self.heart_rate = None
        self.hrv_rmssd = None
        self.rr_interval = None
        # The strap may have been put on its charger or taken off while it
        # was away. The next session finds out.
        self.worn = None
        self.charging = None
        self.powerpack_attached = None

    def take_record_values(self) -> dict[str, Any]:
        """Forget what the newest stored record said, and return it.

        A strap that was away is asked for the records of that time when it
        is back. Until they are read, what the last record before it left
        said is old, and shown at the moment of the return it would stand in
        the history after the values of the time away.
        """
        taken: dict[str, Any] = {}
        for name in RECORD_VALUES:
            value = getattr(self, name)
            if value is not None:
                taken[name] = value
                setattr(self, name, None)
        return taken
