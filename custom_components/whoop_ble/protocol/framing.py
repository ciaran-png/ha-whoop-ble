"""Frame envelopes, checksums, command building and stream reassembly.

Both strap generations carry the same content. Only the envelope differs:

Generation 5::

    AA 01 | length:u16 | field:u16 | crc16(first 6 bytes) | content | crc32(content)

    ``length`` is the content length plus 4. The content is padded with zero
    bytes to a multiple of 4. All integers are little-endian.

Generation 4::

    AA | length:u16 | crc8(length) | content | crc32(content)

    ``length`` is the content length plus 4. The content is not padded.

The content starts with the packet type and a sequence byte.
"""

from dataclasses import dataclass
import struct
import zlib

from .const import (
    BLOCKED_COMMANDS,
    GEN4_ALLOWED_COMMANDS,
    GEN4_MIN_FRAME,
    GEN5_ALLOWED_COMMANDS,
    GEN5_FORMAT,
    GEN5_HAPTIC_EFFECTS,
    GEN5_MIN_FRAME,
    GEN5_TX_HEADER_FIELD,
    MAX_BUZZ_PULSES,
    MAX_FRAME,
    START_OF_FRAME,
    Command,
    Generation,
    PacketType,
)


class CommandNotAllowedError(Exception):
    """Raised when a command must not be sent to the strap."""


def crc16_modbus(data: bytes) -> int:
    """Return the reflected CRC-16 with polynomial 0xA001 and initial value 0xFFFF."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc & 0xFFFF


def crc8(data: bytes) -> int:
    """Return the CRC-8 with polynomial 0x07 and initial value 0."""
    crc = 0
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = ((crc << 1) ^ 0x07) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
    return crc


def crc32(data: bytes) -> int:
    """Return the IEEE CRC-32."""
    return zlib.crc32(data) & 0xFFFFFFFF


@dataclass(frozen=True, slots=True)
class Packet:
    """The content of one verified frame.

    ``content`` starts at the packet type. For generation 5 it can end with up
    to three zero bytes of padding.
    """

    generation: Generation
    content: bytes

    @property
    def packet_type(self) -> int:
        """Return the packet type."""
        return self.content[0]

    @property
    def sequence(self) -> int:
        """Return the byte after the packet type: a sequence or a version."""
        return self.content[1]


def wrap_content(
    generation: Generation, content: bytes, *, field: int = 0x0001
) -> bytes:
    """Return a complete frame around ``content``.

    ``field`` is the generation 5 header field. Generation 4 has none.
    """
    if generation is Generation.GEN5:
        padded = content + bytes(-len(content) % 4)
        header = struct.pack(
            "<BBHH", START_OF_FRAME, GEN5_FORMAT, len(padded) + 4, field & 0xFFFF
        )
        return (
            header
            + struct.pack("<H", crc16_modbus(header))
            + padded
            + struct.pack("<I", crc32(padded))
        )
    length = struct.pack("<H", len(content) + 4)
    return (
        bytes([START_OF_FRAME])
        + length
        + bytes([crc8(length)])
        + content
        + struct.pack("<I", crc32(content))
    )


def parse_frame(generation: Generation, frame: bytes) -> Packet | None:
    """Return the content of a complete frame, or None if it does not verify."""
    if generation is Generation.GEN5:
        return _parse_gen5(frame)
    return _parse_gen4(frame)


def _parse_gen5(frame: bytes) -> Packet | None:
    if len(frame) < GEN5_MIN_FRAME or frame[0] != START_OF_FRAME:
        return None
    if frame[1] != GEN5_FORMAT:
        return None
    length, _field, header_crc = struct.unpack_from("<HHH", frame, 2)
    if len(frame) != length + 8 or length <= 4 or (length - 4) % 4:
        return None
    if crc16_modbus(frame[:6]) != header_crc:
        return None
    content = frame[8:-4]
    if crc32(content) != struct.unpack_from("<I", frame, len(frame) - 4)[0]:
        return None
    return Packet(Generation.GEN5, bytes(content))


def _parse_gen4(frame: bytes) -> Packet | None:
    if len(frame) < GEN4_MIN_FRAME or frame[0] != START_OF_FRAME:
        return None
    (length,) = struct.unpack_from("<H", frame, 1)
    if len(frame) != length + 4 or length < 6:
        return None
    if crc8(frame[1:3]) != frame[3]:
        return None
    content = frame[4:-4]
    if crc32(content) != struct.unpack_from("<I", frame, len(frame) - 4)[0]:
        return None
    return Packet(Generation.GEN4, bytes(content))


def build_command(
    generation: Generation,
    command: int,
    sequence: int,
    payload: bytes = b"",
    *,
    allow_history_acknowledge: bool = False,
) -> bytes:
    """Return the frame for a command, or raise if it must not be sent.

    Only the commands listed for the generation can be built. Acknowledging
    stored records makes the strap discard them, so that command needs
    ``allow_history_acknowledge`` as well.
    """
    command &= 0xFF
    if command in BLOCKED_COMMANDS:
        raise CommandNotAllowedError(
            f"Command {command} is never sent: it {BLOCKED_COMMANDS[command]}"
        )
    allowed = (
        GEN5_ALLOWED_COMMANDS
        if generation is Generation.GEN5
        else GEN4_ALLOWED_COMMANDS
    )
    if command not in allowed:
        raise CommandNotAllowedError(
            f"Command {command} is not one this integration sends to a "
            f"generation {int(generation)} strap"
        )
    if command == Command.ACKNOWLEDGE_HISTORY and not allow_history_acknowledge:
        raise CommandNotAllowedError(
            "Stored records are only acknowledged when the strap is set up to "
            "have them read and cleared"
        )
    content = bytes([PacketType.COMMAND, sequence & 0xFF, command]) + payload
    return wrap_content(generation, content, field=GEN5_TX_HEADER_FIELD)


# Revisions of the command that opens a session. Firmware 50.44 answers the
# newer one; firmware 50.38 rejects it and answers the older one.
HELLO_REVISIONS = (3, 1)


def hello_payload(revision: int = HELLO_REVISIONS[0]) -> bytes:
    """Return the payload that opens a generation 5 session."""
    return bytes([revision])


def realtime_heart_rate_payload(enabled: bool) -> bytes:
    """Return the payload that starts or stops the live heart rate stream."""
    return b"\x01" if enabled else b"\x00"


def set_clock_payload(unix_seconds: int) -> bytes:
    """Return the payload that sets the strap's clock."""
    return struct.pack("<IH", unix_seconds & 0xFFFFFFFF, 0) + bytes(3)


def buzz_payload(generation: Generation, pulses: int) -> bytes:
    """Return the payload for a wrist buzz of 1 to 8 pulses.

    Generation 4 runs a fixed pattern once; the pulse count applies to
    generation 5 only.
    """
    if generation is Generation.GEN4:
        return bytes([1, 1, 0, 0, 0])
    pulses = min(max(int(pulses), 1), MAX_BUZZ_PULSES)
    return b"\x01" + GEN5_HAPTIC_EFFECTS + struct.pack("<HB", 0, pulses - 1)


def history_acknowledge_payload(token: bytes) -> bytes:
    """Return the payload that acknowledges the batch that ended with ``token``."""
    if len(token) != 8:
        raise ValueError("A history batch token is 8 bytes")
    return b"\x01" + token


class FrameReassembler:
    """Rebuilds frames from the notifications of one characteristic.

    A frame longer than one notification arrives in pieces. Bytes that do not
    start a valid frame are skipped, so a damaged piece costs one frame, not
    the stream.
    """

    def __init__(self, generation: Generation, max_frame: int = MAX_FRAME) -> None:
        """Initialize the reassembler."""
        self._generation = generation
        self._max = max_frame
        self._buffer = bytearray()
        self.dropped_bytes = 0
        self.rejected_frames = 0

    def reset(self) -> None:
        """Forget a partly received frame."""
        self._buffer.clear()

    def feed(self, chunk: bytes) -> list[Packet]:
        """Add a notification and return the packets it completed."""
        self._buffer.extend(chunk)
        packets: list[Packet] = []
        while True:
            start = self._buffer.find(START_OF_FRAME)
            if start < 0:
                self.dropped_bytes += len(self._buffer)
                self._buffer.clear()
                break
            if start:
                self.dropped_bytes += start
                del self._buffer[:start]
            total = self._expected_length()
            if total is None:
                # Not enough bytes yet to know the length.
                break
            if total == 0:
                # Not the start of a frame after all.
                self.dropped_bytes += 1
                del self._buffer[:1]
                continue
            if len(self._buffer) < total:
                break
            packet = parse_frame(self._generation, bytes(self._buffer[:total]))
            if packet is None:
                self.rejected_frames += 1
                del self._buffer[:1]
                continue
            del self._buffer[:total]
            packets.append(packet)
        return packets

    def _expected_length(self) -> int | None:
        """Return the frame length the header announces.

        None means more bytes are needed, 0 means the header is not valid.
        """
        buffer = self._buffer
        if self._generation is Generation.GEN5:
            if len(buffer) < 8:
                return None
            if buffer[1] != GEN5_FORMAT:
                return 0
            (length,) = struct.unpack_from("<H", buffer, 2)
            total = length + 8
            if total < GEN5_MIN_FRAME or total > self._max or (length - 4) % 4:
                return 0
            # Checked before waiting for the rest, so that a stray AA 01 does
            # not hold the stream until kilobytes have arrived.
            if (
                crc16_modbus(bytes(buffer[:6]))
                != struct.unpack_from("<H", buffer, 6)[0]
            ):
                return 0
            return total
        if len(buffer) < 4:
            return None
        (length,) = struct.unpack_from("<H", buffer, 1)
        total = length + 4
        if total < GEN4_MIN_FRAME or total > self._max:
            return 0
        if crc8(bytes(buffer[1:3])) != buffer[3]:
            return 0
        return total
