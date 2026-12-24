"""Hides what identifies one device in bytes a strap sent.

The diagnostics download holds raw packets, because raw packets are what lets
a layout nobody has seen be worked out. They must not carry a Bluetooth
address, a serial number or a device name on the way.
"""

from collections.abc import Iterable
import re

from .const import Command, PacketType

# What a hidden byte reads as in the hex of a packet.
HIDDEN = "**"

# Shorter values are not looked for: they would match by chance.
MIN_SECRET_LENGTH = 4

# A strap serial number is a 4 or a 5, one or two letters and digits. A
# PowerPack's is four characters and seven digits, advertised after "WB".
_SERIAL_RE = re.compile(rb"[45][A-Z]{1,2}\d{7,9}|(?:WB)?[A-Z]\d[A-Z]{2}\d{7}")
# Text of this length or more is hidden whatever it says: a serial number, a
# device name, an address written out, and the second identifier a strap
# gives when a session opens are all text, and no reading is.
_TEXT_RE = re.compile(rb"[0-9A-Za-z_.:\-]{8,}")
# Where a strap names a PowerPack, the address of that PowerPack stands in the
# six bytes before the name or in the six bytes after the sixteen the name is
# padded to.
_POWERPACK_NAME_RE = re.compile(rb"WB[A-Z]\d[A-Z]{2}\d{7}")
_NAME_FIELD = 16
_ADDRESS_LENGTH = 6

# Events that carry the address of the strap or of a PowerPack, or a
# description of the strap's hardware.
IDENTITY_EVENTS = frozenset({61, 62, 109, 112})


def carries_identity(content: bytes) -> bool:
    """Return whether a packet is of a kind that is counted but not kept.

    These carry free text, or an address or a serial number in a place that
    differs from one packet to the next.
    """
    if not content:
        return False
    packet_type = content[0]
    if packet_type in (PacketType.CONSOLE_LOG, PacketType.PACK_EVENT):
        return True
    if len(content) < 3:
        return False
    if packet_type == PacketType.EVENT:
        return content[2] in IDENTITY_EVENTS
    if packet_type == PacketType.COMMAND_RESPONSE:
        return content[2] == Command.GET_POWERPACK_INFO
    return False


def address_forms(address: str) -> tuple[bytes, ...]:
    """Return every way a Bluetooth address has been seen written in a packet.

    In order, reversed, and the first two bytes in order with the other four
    reversed, which is how a strap stores its own; and as text.
    """
    compact = re.sub(r"[^0-9A-Fa-f]", "", address)
    if len(compact) != 2 * _ADDRESS_LENGTH:
        return ()
    raw = bytes.fromhex(compact)
    pairs = [compact[i : i + 2] for i in range(0, len(compact), 2)]
    texts = [compact, ":".join(pairs), "-".join(pairs)]
    return (
        raw,
        raw[::-1],
        raw[:2] + raw[:1:-1],
        *(text.upper().encode() for text in texts),
        *(text.lower().encode() for text in texts),
    )


def redact(data: bytes, secrets: Iterable[bytes] = ()) -> str:
    """Return bytes as hex, with what identifies a device replaced by ``**``.

    Hidden are every occurrence of a value in ``secrets``, every run of
    eight or more characters of text, anything that has the form of a serial
    number, and the bytes next to the name of a PowerPack where its address
    stands.
    """
    hidden = bytearray(len(data))

    def hide(start: int, end: int) -> None:
        for index in range(max(start, 0), min(end, len(data))):
            hidden[index] = 1

    for secret in secrets:
        if len(secret) < MIN_SECRET_LENGTH:
            continue
        start = data.find(secret)
        while start != -1:
            hide(start, start + len(secret))
            start = data.find(secret, start + 1)
    for pattern in (_TEXT_RE, _SERIAL_RE):
        for match in pattern.finditer(data):
            hide(match.start(), match.end())
    for match in _POWERPACK_NAME_RE.finditer(data):
        hide(match.start() - _ADDRESS_LENGTH, match.start())
        hide(match.start() + _NAME_FIELD, match.start() + _NAME_FIELD + _ADDRESS_LENGTH)
    return "".join(
        HIDDEN if hidden[index] else f"{byte:02x}" for index, byte in enumerate(data)
    )


def packet_kind(content: bytes) -> str:
    """Return a name for the kind of a packet: its type and what tells kinds apart.

    For a response that is the command, for an event its number, for a marker
    its kind, and for a stored record its version.
    """
    if not content:
        return "empty"
    packet_type = content[0]
    if packet_type == PacketType.HISTORICAL_DATA and len(content) > 1:
        return f"{packet_type}/{content[1]}"
    if (
        packet_type
        in (PacketType.COMMAND_RESPONSE, PacketType.EVENT, PacketType.METADATA)
        and len(content) > 2
    ):
        return f"{packet_type}/{content[2]}"
    return str(packet_type)
