#!/usr/bin/env python3
"""Pre-publish privacy audit for ha-whoop-ble.

Exits with status 1 if any file in this repository contains:

1. A raw capture, firmware or key file (.jsonl, .pcap, .pklg, .bin, .pem, ...).
2. An image with metadata (JPEG EXIF/XMP/IPTC/comment, PNG text/EXIF/time/ICC).
3. A home directory path, a PEM header, a latitude/longitude pair, a private
   LAN or Tailscale IPv4 address, or a .local / .ts.net host name.
4. A Bluetooth or Wi-Fi hardware address outside the placeholder ranges, in
   colon or hyphen notation.
5. A strap or PowerPack serial number that is not a placeholder, written out
   or as the hex of its characters inside a captured frame, and a strap or
   PowerPack address inside a captured frame that is not a placeholder: the
   PowerPack's next to its name, the strap's in the two events it stores when
   it starts, where the bytes are in another order. Captured frames carry the
   identifiers of the devices they were recorded from, so fixtures must have
   them replaced.
6. A device identifier in UUID form other than a Bluetooth base UUID or one
   of the WHOOP service families (macOS reports one per peripheral in place
   of its address).
7. Any value listed in the file given with --private-values.
"""

import argparse
import os
from pathlib import Path
import re
import struct
import sys

ROOT = Path(__file__).resolve().parent.parent

FORBIDDEN_SUFFIXES = {
    ".bin", ".elf", ".hex", ".pem", ".crt", ".key", ".der", ".p12", ".pfx",
    ".pklg", ".pcap", ".pcapng", ".btsnoop", ".token", ".nfc", ".jsonl",
    ".cfile", ".iq", ".sigmf-data",
}  # fmt: skip
UNSUPPORTED_IMAGE_SUFFIXES = {".webp", ".gif", ".bmp", ".tiff", ".heic"}

# Placeholder addresses used by the tests, fixtures and documentation.
ALLOWED_ADDRESSES = {
    "00:00:00:00:00:00",
    "00:00:00:00:00:01",
    "a4:b5:c6:d7:e8:f9",
}
ALLOWED_ADDRESS_PREFIXES = ("aa:bb:cc:", "c0:ff:ee:")

TEXT_PATTERNS = [
    (
        "Local user home path",
        re.compile(
            r"(/Users/[A-Za-z0-9._-]+|/home/[A-Za-z0-9._-]+|[A-Za-z]:\\Users\\[A-Za-z0-9._-]+)"
        ),
    ),
    ("PEM certificate or private key", re.compile(r"-----BEGIN [A-Z0-9 ]+-----")),
    (
        "Latitude/longitude pair",
        re.compile(r"[-+]?\d{1,2}\.\d{4,}\s*,\s*[-+]?\d{1,3}\.\d{4,}"),
    ),
    (
        "Private LAN or Tailscale IPv4 address",
        re.compile(
            r"\b(?:192\.168\.\d{1,3}\.\d{1,3}|10\.\d{1,3}\.\d{1,3}\.\d{1,3}"
            r"|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}"
            r"|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3})\b"
        ),
    ),
    (
        "Local mDNS or Tailscale host name",
        re.compile(r"\b[a-z0-9][a-z0-9-]{1,40}\.(?:local|ts\.net)\b", re.IGNORECASE),
    ),
]

ADDRESS_RE = re.compile(r"\b(?:[0-9a-f]{2}[:-]){5}[0-9a-f]{2}\b", re.IGNORECASE)
UUID_RE = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE
)
BLUETOOTH_BASE_UUID_SUFFIX = "-0000-1000-8000-00805f9b34fb"
# The service families of the strap generations and the PowerPack. Their
# characteristics differ in the first group only.
WHOOP_UUID_RE = re.compile(
    r"^(?:fd4b000[0-9a-f]-cce1-4033-93ce-002d5875f58a"
    r"|6108000[0-9a-f]-8d6d-82b8-614a-1c8cb0f8dcc6"
    r"|1150000[0-9a-f]-6215-11ee-8c99-0242ac120002)$"
)
# A strap serial number is a 4 or a 5, one or two letters and digits; a
# PowerPack's is four characters and seven digits, advertised after "WB".
# Placeholders are all zeros with a last digit.
_SERIAL = r"(?:[45][A-Z]{1,2}\d{7,9}|(?:WB)?[A-Z]\d[A-Z]{2}\d{7})"
SERIAL_RE = re.compile(rf"(?<![0-9A-Za-z]){_SERIAL}(?![0-9A-Za-z])")
# In the bytes of a frame anything can stand next to a serial number, also a
# byte that reads as a letter or a digit.
FRAME_SERIAL_RE = re.compile(_SERIAL)
PLACEHOLDER_SERIAL_RE = re.compile(r"^[0-9A-Z]*?0{6,}\d$")
STRAP_FRAME_START = b"\xaa\x01"
# Long enough to hold a serial number written as the hex of its characters.
HEX_RUN_RE = re.compile(r"(?<![0-9a-f])[0-9a-f]{18,}(?![0-9a-f])", re.IGNORECASE)
# Where a frame names a PowerPack, the six bytes before the name are the
# PowerPack's address: in the answer to the PowerPack information command and
# in the stored events about the PowerPack.
POWERPACK_NAME_IN_FRAME_RE = re.compile(rb"WB[A-Z]\d[A-Z]{2}\d{7}")
# Packet types and event numbers of the frames that carry an address.
PACKET_EVENT = 48
PACKET_POWERPACK_EVENT = 54
BOOT_EVENTS = (61, 62)

PRIVATE_VALUES: set[str] = set()
PNG_FORBIDDEN_CHUNKS = {b"tEXt", b"zTXt", b"iTXt", b"eXIf", b"tIME", b"iCCP"}
SKIPPED_DIRS = {
    ".git", "__pycache__", ".pytest_cache", ".ruff_cache", "venv", "env", "htmlcov",
}  # fmt: skip
# Virtual environments: .venv, and others kept beside it such as .venv-min.
SKIPPED_DIR_PREFIX = ".venv"
SKIPPED_NAMES = {".DS_Store", ".coverage"}


def _name(path: Path) -> str:
    """Return the path relative to the repository for messages."""
    return str(path.relative_to(ROOT))


def _is_placeholder(address: str) -> bool:
    """Return whether a colon-separated lower-case address is a placeholder."""
    return address in ALLOWED_ADDRESSES or address.startswith(ALLOWED_ADDRESS_PREFIXES)


def _is_skipped(parts: tuple[str, ...]) -> bool:
    """Return whether a path lies in a folder that is not audited."""
    return any(
        part in SKIPPED_DIRS or part.startswith(SKIPPED_DIR_PREFIX) for part in parts
    )


def check_jpeg_clean(path: Path) -> list[str]:
    """Return the metadata segments found in a JPEG file."""
    data = path.read_bytes()
    if not data.startswith(b"\xff\xd8"):
        return [f"{_name(path)}: invalid JPEG header"]
    issues = []
    pos = 2
    while pos + 4 <= len(data) and data[pos] == 0xFF:
        marker = data[pos + 1]
        if marker in (0xD9, 0xDA):
            break
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            pos += 2
            continue
        length = struct.unpack(">H", data[pos + 2 : pos + 4])[0]
        payload = data[pos + 4 : pos + 2 + length]
        if marker == 0xE1 and (
            payload.startswith(b"Exif") or b"ns.adobe.com" in payload
        ):
            issues.append(f"{_name(path)}: contains JPEG APP1 EXIF/XMP metadata")
        elif marker == 0xED:
            issues.append(f"{_name(path)}: contains JPEG APP13 IPTC metadata")
        elif marker == 0xFE:
            issues.append(f"{_name(path)}: contains JPEG COM comment segment")
        pos += 2 + length
    return issues


def check_png_clean(path: Path) -> list[str]:
    """Return the metadata chunks found in a PNG file."""
    data = path.read_bytes()
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        return [f"{_name(path)}: invalid PNG header"]
    issues = []
    pos = 8
    while pos + 8 <= len(data):
        length = struct.unpack(">I", data[pos : pos + 4])[0]
        chunk = data[pos + 4 : pos + 8]
        if chunk in PNG_FORBIDDEN_CHUNKS:
            issues.append(
                f"{_name(path)}: contains PNG {chunk.decode('ascii')} metadata chunk"
            )
        pos += 12 + length
        if chunk == b"IEND":
            break
    return issues


def _check_line(line: str) -> list[str]:
    """Return the generic findings for one line of text."""
    found = [
        f"{label} -> '{match.group(0)}'"
        for label, pattern in TEXT_PATTERNS
        if (match := pattern.search(line))
    ]
    found.extend(
        f"Hardware address -> '{match.group(0)}'"
        for match in ADDRESS_RE.finditer(line)
        if not _is_placeholder(match.group(0).lower().replace("-", ":"))
    )
    found.extend(
        f"Serial number -> '{match.group(0)}'"
        for match in SERIAL_RE.finditer(line)
        if not PLACEHOLDER_SERIAL_RE.match(match.group(0))
    )
    # Frames are also written as spaced or colon-separated bytes.
    compact = re.sub(r"(?<=[0-9a-fA-F]{2})[ :](?=[0-9a-fA-F]{2})", "", line)
    for match in HEX_RUN_RE.finditer(compact):
        run = match.group(0)
        # A run can have a stray digit at either end, or at both.
        for digits in (run, run[1:-1]) if len(run) % 2 == 0 else (run[:-1], run[1:]):
            for issue in _check_frame(bytes.fromhex(digits)):
                if issue not in found:
                    found.append(issue)
    found.extend(
        f"Device identifier (UUID) -> '{match.group(0)}'"
        for match in UUID_RE.finditer(line)
        if not match.group(0).lower().endswith(BLUETOOTH_BASE_UUID_SUFFIX)
        and not WHOOP_UUID_RE.match(match.group(0).lower())
    )
    return found


def _check_frame(frame: bytes) -> list[str]:
    """Return the identifiers found in the bytes of a captured frame."""
    found = [
        f"Serial number inside a frame -> '{match.group(0)}'"
        for match in FRAME_SERIAL_RE.finditer(frame.decode("latin-1"))
        if not PLACEHOLDER_SERIAL_RE.match(match.group(0))
    ]
    # A strap frame starts with AA 01. It may follow other bytes, as in a
    # dump that keeps the Bluetooth header in front of it.
    start = frame.find(STRAP_FRAME_START)
    while start != -1:
        for issue in _check_strap_frame(frame[start:]):
            if issue not in found:
                found.append(issue)
        start = frame.find(STRAP_FRAME_START, start + 1)
    return found


def _check_strap_frame(frame: bytes) -> list[str]:
    """Return the addresses found in one strap frame."""
    found: list[str] = []
    # An advertisement names the PowerPack too, next to bytes that are not an
    # address, so only a strap frame is read this way.
    if len(frame) < 16:
        return found
    for match in POWERPACK_NAME_IN_FRAME_RE.finditer(frame):
        if frame[8] == PACKET_POWERPACK_EVENT:
            # Here the address follows the name, which is padded to 16 bytes.
            where = match.start() + 16
        else:
            where = match.start() - 6
        if where < 0 or where + 6 > len(frame):
            continue
        address = ":".join(f"{byte:02x}" for byte in frame[where : where + 6])
        if not _is_placeholder(address):
            found.append(f"PowerPack address inside a frame -> '{address}'")
    if frame[8] == PACKET_EVENT and frame[10] in BOOT_EVENTS and len(frame) >= 39:
        # The two events a strap stores when it starts carry its own address:
        # the first two bytes in order, the other four reversed.
        scrambled = frame[33:39]
        address = ":".join(f"{byte:02x}" for byte in scrambled[:2] + scrambled[:1:-1])
        if not _is_placeholder(address):
            found.append(f"Strap address inside a boot event -> '{address}'")
    return found


def check_text_file(path: Path, check_generic: bool = True) -> list[str]:
    """Return the findings for a text file."""
    issues = []
    text = path.read_text(encoding="utf-8", errors="replace")
    for number, line in enumerate(text.splitlines(), start=1):
        where = f"{_name(path)}:{number}"
        if check_generic:
            issues.extend(f"{where}: {found}" for found in _check_line(line))
        lowered = line.lower()
        compact = re.sub(r"[\s:-]", "", lowered)
        if any(
            value in lowered or (len(value) >= 8 and value in compact)
            for value in PRIVATE_VALUES
        ):
            issues.append(f"{where}: matched a private value")
    return issues


def audit() -> tuple[list[str], int]:
    """Check every file in the repository and return the findings."""
    failures: list[str] = []
    checked = 0
    for path in sorted(ROOT.rglob("*")):
        if (
            path.is_dir()
            or path.name in SKIPPED_NAMES
            or _is_skipped(path.relative_to(ROOT).parts)
        ):
            continue
        checked += 1
        suffix = path.suffix.lower()
        if path.name.startswith(".local-"):
            failures.append(f"{_name(path)}: local scratch file")
        elif suffix in FORBIDDEN_SUFFIXES:
            failures.append(f"{_name(path)}: forbidden file extension '{suffix}'")
        elif suffix in UNSUPPORTED_IMAGE_SUFFIXES:
            failures.append(f"{_name(path)}: use a metadata-free PNG or JPEG instead")
        elif "secret" in path.name.lower() and path.name != Path(__file__).name:
            failures.append(f"{_name(path)}: file name contains 'secret'")
        elif suffix in (".jpg", ".jpeg"):
            failures.extend(check_jpeg_clean(path))
        elif suffix == ".png":
            failures.extend(check_png_clean(path))
        else:
            is_self = path.resolve() == Path(__file__).resolve()
            failures.extend(check_text_file(path, check_generic=not is_self))
    return failures, checked


def main() -> int:
    """Run the audit from the command line."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument(
        "--private-values",
        default=os.environ.get("AUDIT_PRIVATE_VALUES"),
        help="file kept OUTSIDE the repository, one private value per line",
    )
    args = parser.parse_args()
    if args.private_values:
        values = Path(args.private_values).expanduser().resolve()
        if ROOT in values.parents:
            print(
                "the private-values file must live outside the repository",
                file=sys.stderr,
            )
            return 2
        PRIVATE_VALUES.update(
            value.strip().lower()
            for value in values.read_text(encoding="utf-8").splitlines()
            if len(value.strip()) >= 4
        )
    else:
        print(
            "note: no --private-values file given; only generic patterns are checked",
            file=sys.stderr,
        )

    failures, checked = audit()
    if failures:
        print(
            f"AUDIT FAILED ({len(failures)} issue(s) across {checked} files):",
            file=sys.stderr,
        )
        for failure in failures:
            print(f"  [FAIL] {failure}", file=sys.stderr)
        return 1
    print(
        f"AUDIT PASSED: {checked} files, {len(PRIVATE_VALUES)} private values checked."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
