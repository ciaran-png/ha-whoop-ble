"""Decoders for the content of strap frames.

Offsets count from the packet type, the first byte of the content. They are
the same for both generations.
"""

from dataclasses import dataclass, field
import math
import struct

from .const import (
    ACTIVITY_LABELS,
    BLOOD_OXYGEN_MAX,
    BLOOD_OXYGEN_MIN,
    HISTORY_RECORD_FRAME_LENGTH_GEN5,
    HISTORY_RECORD_VERSION_GEN5,
    HISTORY_WAVEFORM_VERSION_GEN5,
    REST_STATE_LABELS,
    Command,
    CommandResult,
    EventId,
    Generation,
    MetadataKind,
    PacketType,
)
from .framing import Packet

# A generation 5 history record is 124 bytes on the wire: 8 of header, 112 of
# content and 4 of checksum.
_HISTORY_RECORD_CONTENT_GEN5 = HISTORY_RECORD_FRAME_LENGTH_GEN5 - 12


@dataclass(frozen=True, slots=True)
class CommandReply:
    """A response to a command."""

    command: int
    origin_sequence: int
    result: int
    body: bytes

    @property
    def pending(self) -> bool:
        """Return whether the strap will send another response."""
        return self.result == CommandResult.PENDING

    @property
    def ok(self) -> bool:
        """Return whether the command succeeded."""
        return self.result == CommandResult.SUCCESS


@dataclass(frozen=True, slots=True)
class Hello:
    """What a generation 5 strap reports when a session opens."""

    battery_percent: float
    strap_time: int
    serial: str
    firmware: str


@dataclass(frozen=True, slots=True)
class PowerPackInfo:
    """What the strap remembers about the PowerPack it last met."""

    present: bool
    address: str
    serial: str
    raw_charge: int


@dataclass(frozen=True, slots=True)
class DataRange:
    """Where the strap's stored records start and end."""

    read_page: int
    write_page: int
    trim_page: int
    capacity_pages: int
    estimated_records: int
    last_written: int

    @property
    def pending_pages(self) -> int:
        """Return how many pages are stored and not yet acknowledged.

        The strap sends from the trim page: what it has sent but not had
        acknowledged, it sends again.
        """
        if not self.capacity_pages:
            return max(0, self.write_page - self.trim_page)
        return (self.write_page - self.trim_page) % self.capacity_pages


@dataclass(frozen=True, slots=True)
class LiveHeartRate:
    """One sample of the live heart rate stream."""

    timestamp: int
    heart_rate: int
    rr_intervals_ms: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class StrapEvent:
    """Something the strap reports happened."""

    event_id: int
    timestamp: int
    battery_percent: float | None = None
    battery_millivolts: int | None = None
    charging: bool | None = None


@dataclass(frozen=True, slots=True)
class HistoryMarker:
    """A marker that frames a history transfer."""

    kind: int
    timestamp: int
    # Sent back to the strap to acknowledge the batch this marker ends.
    token: bytes = b""
    # How many frames the strap sent in the batch this marker ends.
    count: int = 0


@dataclass(frozen=True, slots=True)
class HistoryRecord:
    """One second of stored measurements from a generation 5 strap."""

    index: int
    timestamp: int
    heart_rate: int
    rr_intervals_ms: tuple[int, ...]
    movement_g: float | None
    gravity_g: tuple[float, float, float]
    steps: int
    activity: str | None
    skin_temperature_c: float | None
    rest_state: str | None
    # Percent. The strap measures it for half a minute every twenty minutes
    # while its rest state is "sleep"; every other record has none.
    blood_oxygen: int | None = None
    raw_flags: dict[str, int] = field(default_factory=dict)


def _ascii(raw: bytes) -> str:
    return raw.split(b"\x00", 1)[0].decode("ascii", errors="replace").strip()


def parse_reply(packet: Packet) -> CommandReply | None:
    """Return the command response in a packet, if it is one."""
    content = packet.content
    if packet.packet_type != PacketType.COMMAND_RESPONSE or len(content) < 5:
        return None
    return CommandReply(
        command=content[2],
        origin_sequence=content[3],
        result=content[4],
        body=content[5:],
    )


def parse_hello(reply: CommandReply) -> Hello | None:
    """Decode the response that opens a generation 5 session."""
    body = reply.body
    if reply.command != Command.GET_HELLO or not reply.ok or len(body) < 98:
        return None
    (battery_tenths,) = struct.unpack_from("<I", body, 1)
    (strap_time,) = struct.unpack_from("<I", body, 6)
    (build,) = struct.unpack_from("<I", body, 94)
    if not 0 <= battery_tenths <= 1000:
        return None
    return Hello(
        battery_percent=battery_tenths / 10.0,
        strap_time=strap_time,
        serial=_ascii(body[14:25]),
        firmware=f"{body[91]}.{body[92]}.{body[93]}.{build}",
    )


def parse_battery_level(generation: Generation, reply: CommandReply) -> float | None:
    """Decode the battery level, in percent."""
    body = reply.body
    if reply.command != Command.GET_BATTERY_LEVEL or not reply.ok:
        return None
    if generation is Generation.GEN5:
        if len(body) < 4:
            return None
        percent = float(struct.unpack_from("<I", body, 0)[0])
    else:
        if len(body) < 2:
            return None
        percent = struct.unpack_from("<H", body, 0)[0] / 10.0
    return percent if 0 <= percent <= 100 else None


def parse_body_status(reply: CommandReply) -> bool | None:
    """Decode whether the strap is on the wrist."""
    if reply.command != Command.GET_BODY_STATUS or not reply.ok or len(reply.body) < 4:
        return None
    return bool(reply.body[3])


def parse_clock(reply: CommandReply) -> int | None:
    """Decode the strap's clock, in seconds since the Unix epoch."""
    if reply.command != Command.GET_CLOCK or not reply.ok or len(reply.body) < 5:
        return None
    return struct.unpack_from("<I", reply.body, 1)[0]


def parse_powerpack_info(reply: CommandReply) -> PowerPackInfo | None:
    """Decode what the strap remembers about a PowerPack."""
    body = reply.body
    if reply.command != Command.GET_POWERPACK_INFO or not reply.ok or len(body) < 26:
        return None
    return PowerPackInfo(
        present=bool(body[1]),
        address=":".join(f"{byte:02X}" for byte in body[2:8]),
        serial=_ascii(body[8:24]),
        raw_charge=struct.unpack_from("<H", body, 24)[0],
    )


def parse_data_range(reply: CommandReply) -> DataRange | None:
    """Decode where the strap's stored records start and end."""
    body = reply.body
    if reply.command != Command.GET_DATA_RANGE or not reply.ok or len(body) < 61:
        return None
    read_page, write_page, trim_page = struct.unpack_from("<III", body, 5)
    capacity, estimated = struct.unpack_from("<II", body, 21)
    (last_written,) = struct.unpack_from("<I", body, 57)
    return DataRange(
        read_page, write_page, trim_page, capacity, estimated, last_written
    )


def parse_live_heart_rate(packet: Packet) -> LiveHeartRate | None:
    """Decode one sample of the live heart rate stream."""
    content = packet.content
    if packet.packet_type != PacketType.REALTIME_DATA or len(content) < 10:
        return None
    (timestamp,) = struct.unpack_from("<I", content, 2)
    # A sample has room for four intervals.
    count = min(4, content[9])
    intervals: list[int] = []
    for index in range(count):
        offset = 10 + 2 * index
        if offset + 2 > len(content):
            break
        (raw,) = struct.unpack_from("<H", content, offset)
        if raw:
            intervals.append(raw)
    return LiveHeartRate(timestamp, content[8], tuple(intervals))


def parse_event(packet: Packet) -> StrapEvent | None:
    """Decode a strap event."""
    content = packet.content
    if packet.packet_type != PacketType.EVENT or len(content) < 8:
        return None
    event_id = content[2]
    (timestamp,) = struct.unpack_from("<I", content, 4)
    percent: float | None = None
    millivolts: int | None = None
    charging: bool | None = None
    if event_id == EventId.BATTERY_LEVEL and len(content) >= 19:
        (tenths,) = struct.unpack_from("<H", content, 13)
        (raw_mv,) = struct.unpack_from("<H", content, 17)
        if 0 <= tenths <= 1000:
            percent = tenths / 10.0
        if 2500 <= raw_mv <= 4600:
            millivolts = raw_mv
        if packet.generation is Generation.GEN4 and len(content) >= 23:
            charging = bool(content[22] & 1)
    return StrapEvent(event_id, timestamp, percent, millivolts, charging)


def parse_history_marker(packet: Packet) -> HistoryMarker | None:
    """Decode a marker of a history transfer."""
    content = packet.content
    if packet.packet_type != PacketType.METADATA or len(content) < 7:
        return None
    kind = content[2]
    (timestamp,) = struct.unpack_from("<I", content, 3)
    token = b""
    count = 0
    if kind == MetadataKind.BATCH_END:
        if len(content) < 21:
            return None
        (count,) = struct.unpack_from("<I", content, 9)
        token = bytes(content[13:21])
    return HistoryMarker(kind, timestamp, token, count)


def is_known_history_record(packet: Packet) -> bool:
    """Return whether a stored record is of a kind this integration knows.

    That is one it decodes, or the pulse waveform, which it reads past.
    """
    content = packet.content
    if (
        packet.generation is not Generation.GEN5
        or packet.packet_type != PacketType.HISTORICAL_DATA
        or len(content) < 2
    ):
        return False
    if content[1] == HISTORY_RECORD_VERSION_GEN5:
        return len(content) == _HISTORY_RECORD_CONTENT_GEN5
    return content[1] == HISTORY_WAVEFORM_VERSION_GEN5


def parse_history_record(packet: Packet) -> HistoryRecord | None:
    """Decode a stored record of a generation 5 strap.

    Other record versions, and the records of a generation 4 strap, are not
    decoded.
    """
    content = packet.content
    if (
        packet.generation is not Generation.GEN5
        or packet.packet_type != PacketType.HISTORICAL_DATA
        or len(content) != _HISTORY_RECORD_CONTENT_GEN5
        or content[1] != HISTORY_RECORD_VERSION_GEN5
    ):
        return None
    index, timestamp = struct.unpack_from("<II", content, 3)
    intervals = tuple(
        raw
        for raw in struct.unpack_from("<4H", content, 16)[: min(4, content[15])]
        if raw
    )
    (movement,) = struct.unpack_from("<f", content, 33)
    gravity = struct.unpack_from("<fff", content, 37)
    (steps,) = struct.unpack_from("<H", content, 49)
    (skin_raw,) = struct.unpack_from("<H", content, 65)
    flags = content[73]
    oxygen = content[74]
    return HistoryRecord(
        index=index,
        timestamp=timestamp,
        heart_rate=content[14],
        rr_intervals_ms=intervals,
        movement_g=(
            round(movement, 4)
            if math.isfinite(movement) and 0 <= movement <= 8
            else None
        ),
        gravity_g=tuple(
            round(axis, 4) if math.isfinite(axis) else 0.0 for axis in gravity
        ),  # type: ignore[arg-type]
        steps=steps,
        activity=ACTIVITY_LABELS.get(content[55]),
        skin_temperature_c=skin_raw / 100.0 if 500 <= skin_raw <= 4500 else None,
        rest_state=REST_STATE_LABELS.get((flags >> 4) & 0x03),
        blood_oxygen=(
            oxygen if BLOOD_OXYGEN_MIN <= oxygen <= BLOOD_OXYGEN_MAX else None
        ),
        raw_flags={
            "activity": content[55],
            "state": flags,
            "quality": content[28],
            "oxygen": oxygen,
        },
    )


def parse_heart_rate_measurement(data: bytes) -> tuple[int, tuple[int, ...]] | None:
    """Decode a Bluetooth Heart Rate Measurement (characteristic 0x2A37).

    Returns the heart rate and the beat-to-beat intervals in milliseconds. The
    Bluetooth specification has them in 1/1024 s, but a generation 5 strap
    sends milliseconds: they add up to the clock, and its heart rate is 60,000
    divided by them. Generation 4 is unseen and read the same way.
    """
    if len(data) < 2:
        return None
    flags = data[0]
    offset = 1
    if flags & 0x01:
        if len(data) < 3:
            return None
        (heart_rate,) = struct.unpack_from("<H", data, offset)
        offset += 2
    else:
        heart_rate = data[offset]
        offset += 1
    if flags & 0x08:
        offset += 2
    intervals: list[int] = []
    if flags & 0x10:
        while offset + 2 <= len(data):
            (raw,) = struct.unpack_from("<H", data, offset)
            offset += 2
            if raw:
                intervals.append(raw)
    return heart_rate, tuple(intervals)
