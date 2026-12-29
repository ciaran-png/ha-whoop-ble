"""Simulated WHOOP devices that stand in for the Bluetooth connection.

``SimStrap`` behaves like a generation 5 strap as far as the captures show
it. ``TranscriptStrap`` answers with the frames of a captured session.
``SimPowerPack`` serves the services read from a real PowerPack.
"""

import asyncio
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
import json
from pathlib import Path
import struct
from typing import Any

from bleak.exc import BleakError

from custom_components.whoop_ble.protocol import (
    Command,
    CommandResult,
    EventId,
    Generation,
    MetadataKind,
    PacketType,
    parse_frame,
    wrap_content,
)
from custom_components.whoop_ble.protocol.const import (
    UUID_BATTERY_LEVEL,
    UUID_BATTERY_SERVICE,
    UUID_DEVICE_INFORMATION_SERVICE,
    UUID_FIRMWARE_REVISION,
    UUID_GEN4_COMMAND,
    UUID_GEN4_DATA,
    UUID_GEN4_EVENTS,
    UUID_GEN4_REPLIES,
    UUID_GEN4_SERVICE,
    UUID_GEN5_COMMAND,
    UUID_GEN5_DATA,
    UUID_GEN5_EVENTS,
    UUID_GEN5_REPLIES,
    UUID_GEN5_SERVICE,
    UUID_HARDWARE_REVISION,
    UUID_HEART_RATE_MEASUREMENT,
    UUID_HEART_RATE_SERVICE,
    UUID_MANUFACTURER_NAME,
    UUID_MODEL_NUMBER,
    UUID_SERIAL_NUMBER,
)

FIXTURES = Path(__file__).parent / "fixtures"

G5 = Generation.GEN5
G4 = Generation.GEN4


def load_fixture(name: str) -> Any:
    """Return a capture fixture."""
    return json.loads((FIXTURES / name).read_text())


# --- Content builders ------------------------------------------------------


def reply_content(
    command: int,
    origin_sequence: int,
    result: int = CommandResult.SUCCESS,
    body: bytes = b"",
) -> bytes:
    """Return the content of a command response."""
    return (
        bytes([PacketType.COMMAND_RESPONSE, 0, command, origin_sequence, result]) + body
    )


def hello_body(
    battery_tenths: int = 871,
    serial: str = "5C00000001",
    *,
    revision: int = 1,
    firmware: str = "50.38.1.0",
) -> bytes:
    """Return the body of the response that opens a session.

    Revision 1 is 107 bytes long, revision 3 is 111; the fields this
    integration reads sit at the same offsets in both.
    """
    body = bytearray(111 if revision == 3 else 107)
    body[0] = revision
    struct.pack_into("<I", body, 1, battery_tenths)
    struct.pack_into("<I", body, 6, 946684924)
    body[14 : 14 + len(serial)] = serial.encode()
    major, minor, patch, build = (int(part) for part in firmware.split("."))
    body[91:94] = bytes([major, minor, patch])
    struct.pack_into("<I", body, 94, build)
    return bytes(body)


def live_heart_rate_content(
    heart_rate: int, intervals: tuple[int, ...] = (), timestamp: int = 1798065000
) -> bytes:
    """Return the content of a live heart rate sample.

    ``intervals`` are in milliseconds, on either generation.
    """
    return struct.pack(
        "<BBIHBB", PacketType.REALTIME_DATA, 2, timestamp, 0, heart_rate, len(intervals)
    ) + b"".join(struct.pack("<H", interval) for interval in intervals)


def event_content(
    event_id: int,
    timestamp: int,
    *,
    battery_tenths: int | None = None,
    millivolts: int = 4124,
) -> bytes:
    """Return the content of a strap event."""
    content = bytearray(
        struct.pack("<BBBBI", PacketType.EVENT, 0, event_id, 0, timestamp)
    )
    if battery_tenths is not None:
        content.extend(bytes(16))
        struct.pack_into("<H", content, 13, battery_tenths)
        struct.pack_into("<H", content, 17, millivolts)
    return bytes(content)


def marker_content(
    kind: int, timestamp: int = 1798065000, token: bytes = b"", count: int = 1
) -> bytes:
    """Return the content of a history transfer marker.

    ``count`` is the number of frames an end marker says its batch held.
    """
    content = bytearray(
        struct.pack("<BBBIH", PacketType.METADATA, 0, kind, timestamp, 0)
    )
    if kind == MetadataKind.BATCH_END:
        content.extend(struct.pack("<I", count))
        content.extend(token)
    return bytes(content)


def record_content(
    timestamp: int,
    *,
    index: int = 1,
    heart_rate: int = 62,
    steps: int = 100,
    skin_raw: int = 3310,
    activity: int = 0,
    rest_state: int = 0,
    movement: float = 0.05,
    intervals: tuple[int, ...] = (),
    oxygen: int = 0,
    gravity: tuple[float, float, float] = (0.0, 0.0, 1.0),
) -> bytes:
    """Return the content of a stored generation 5 record."""
    content = bytearray(112)
    content[0] = PacketType.HISTORICAL_DATA
    content[1] = 18
    struct.pack_into("<II", content, 3, index, timestamp)
    content[14] = heart_rate
    content[15] = len(intervals)
    for position, interval in enumerate(intervals[:4]):
        struct.pack_into("<H", content, 16 + 2 * position, interval)
    struct.pack_into("<ffff", content, 33, movement, *gravity)
    struct.pack_into("<H", content, 49, steps)
    content[55] = activity
    struct.pack_into("<H", content, 65, skin_raw)
    content[73] = rest_state << 4
    content[74] = oxygen
    return bytes(content)


def token(page: int) -> bytes:
    """Return the token that ends the batch up to ``page``."""
    return struct.pack("<II", page, 0)


# --- The connection --------------------------------------------------------


class _Characteristic:
    def __init__(self, uuid: str) -> None:
        self.uuid = uuid
        self.properties = ["read"]


class _Service:
    def __init__(self, uuid: str, characteristics: list[str]) -> None:
        self.uuid = uuid
        self.characteristics = [_Characteristic(c) for c in characteristics]


class _Services:
    """The part of a service table the integration reads."""

    def __init__(self, table: dict[str, list[str]]) -> None:
        self._table = table

    def __iter__(self) -> Iterator[_Service]:
        return iter(_Service(uuid, chars) for uuid, chars in self._table.items())

    def get_service(self, uuid: str) -> object | None:
        return object() if uuid in self._table else None

    def get_characteristic(self, uuid: str) -> _Characteristic | None:
        for characteristics in self._table.values():
            if uuid in characteristics:
                return _Characteristic(uuid)
        return None


class FakeClient:
    """Stands in for a connected BleakClient."""

    def __init__(
        self, device: SimDevice, on_disconnect: Callable[[Any], None] | None
    ) -> None:
        self._device = device
        self._on_disconnect = on_disconnect
        self.is_connected = True
        self.services = _Services(device.service_table())
        self.subscriptions: dict[str, Callable[[Any, bytearray], None]] = {}
        self.paired = False

    async def set_connection_params(
        self, min_interval: int, max_interval: int, latency: int, timeout: int
    ) -> None:
        self._require_connection()
        self._device.connection_params.append(
            (min_interval, max_interval, latency, timeout)
        )
        if self._device.refuses_connection_params:
            raise BleakError("Setting the connection parameters failed")

    async def read_gatt_char(self, uuid: str) -> bytearray:
        if self._device.drops_while_reading == uuid:
            self._device.drops_while_reading = None
            self._device.drop()
        self._require_connection()
        return bytearray(self._device.read(uuid))

    async def start_notify(
        self, uuid: str, callback: Callable[[Any, bytearray], None], **_: Any
    ) -> None:
        self._require_connection()
        if self.services.get_characteristic(uuid) is None:
            raise BleakError(f"Characteristic {uuid} was not found")
        if not self.paired and uuid in self._device.paired_only:
            # As a WHOOP 5.0 that is paired with a phone answered.
            raise BleakError(
                "Bluetooth GATT Error handle=2462 error=5 "
                "description=Insufficient authentication"
            )
        self.subscriptions[uuid] = callback

    async def write_gatt_char(
        self, uuid: str, data: bytes, response: bool = False
    ) -> None:
        self._require_connection()
        self._device.raw_writes.append((uuid, bytes(data)))
        await self._device.written(self, uuid, bytes(data))

    async def pair(self) -> None:
        if not self._device.accepts_pairing:
            # As a WHOOP 5.0 that was not in pairing mode answered a proxy.
            self._device.pairing_refusals += 1
            raise BleakError("Pairing failed due to error: 82")
        self.paired = True

    async def clear_cache(self) -> bool:
        self._device.caches_cleared += 1
        return True

    async def disconnect(self) -> None:
        self._closed()

    def _require_connection(self) -> None:
        if not self.is_connected:
            raise BleakError("Not connected")

    def _closed(self) -> None:
        if self.is_connected:
            self.is_connected = False
            # As a proxy's client does.
            self.services = _Services({})
            if self in self._device.clients:
                self._device.clients.remove(self)
            if self._on_disconnect is not None:
                self._on_disconnect(self)


class SimDevice:
    """A simulated device: a service table, readable values and notifications."""

    address: str

    def __init__(self, address: str) -> None:
        self.address = address
        self.clients: list[FakeClient] = []
        # Everything written to a characteristic, before it is looked at.
        self.raw_writes: list[tuple[str, bytes]] = []
        self.connections = 0
        # How often a client was told to forget the services it remembers.
        self.caches_cleared = 0
        self.refuse_connections = False
        # A strap pairs only while it is in pairing mode.
        self.accepts_pairing = True
        self.pairing_refusals = 0
        # The connection parameters a client asked for, and whether asking
        # fails.
        self.connection_params: list[tuple[int, int, int, int]] = []
        self.refuses_connection_params = False
        self.values: dict[str, bytes] = {}
        # The characteristic whose next read ends with the connection dropping.
        self.drops_while_reading: str | None = None

    @property
    def paired_only(self) -> tuple[str, ...]:
        """Return the characteristics only a paired link may subscribe to."""
        return ()

    def service_table(self) -> dict[str, list[str]]:
        raise NotImplementedError

    def read(self, uuid: str) -> bytes:
        if uuid not in self.values:
            raise BleakError(f"Characteristic {uuid} was not found")
        return self.values[uuid]

    async def written(self, client: FakeClient, uuid: str, data: bytes) -> None:
        raise BleakError(f"Characteristic {uuid} cannot be written")

    def connect(self, on_disconnect: Callable[[Any], None] | None) -> FakeClient:
        if self.refuse_connections:
            raise BleakError("The device did not answer")
        self.connections += 1
        client = FakeClient(self, on_disconnect)
        self.clients.append(client)
        return client

    @property
    def connected(self) -> bool:
        """Return whether a client is connected."""
        return bool(self.clients)

    def notify(self, uuid: str, data: bytes) -> None:
        """Send a notification to every subscribed client."""
        for client in list(self.clients):
            if (callback := client.subscriptions.get(uuid)) is not None:
                callback(None, bytearray(data))

    def drop(self) -> None:
        """Break the connection, as when the device goes out of reach."""
        for client in list(self.clients):
            client._closed()


class SimNetwork:
    """The devices a test can connect to."""

    def __init__(self) -> None:
        self.devices: dict[str, SimDevice] = {}
        self.attempts = 0

    def add(self, device: SimDevice) -> SimDevice:
        self.devices[device.address] = device
        return device

    async def establish_connection(
        self,
        client_class: type,
        device: Any,
        name: str,
        disconnected_callback: Callable[[Any], None] | None = None,
        **_: Any,
    ) -> FakeClient:
        self.attempts += 1
        simulated = self.devices.get(device.address)
        if simulated is None:
            raise BleakError("The device was not found")
        await asyncio.sleep(0)
        return simulated.connect(disconnected_callback)


_DEVICE_INFORMATION = [
    UUID_MODEL_NUMBER,
    UUID_SERIAL_NUMBER,
    UUID_FIRMWARE_REVISION,
    UUID_HARDWARE_REVISION,
    UUID_MANUFACTURER_NAME,
]


class SimPowerPack(SimDevice):
    """A Wireless PowerPack, with the services read from a real one."""

    def __init__(self, address: str) -> None:
        super().__init__(address)
        self._table: dict[str, list[str]] = {}
        for service in load_fixture("whoop5_powerpack_gatt.json"):
            self._table[service["service"]] = [
                char["uuid"] for char in service["chars"]
            ]
            for char in service["chars"]:
                if char["val_hex"] is not None:
                    self.values[char["uuid"]] = bytes.fromhex(char["val_hex"])

    def service_table(self) -> dict[str, list[str]]:
        return self._table


@dataclass
class Batch:
    """One batch of stored frames, and the token that ends it."""

    token: bytes
    contents: list[bytes] = field(default_factory=list)
    # What the end marker announces, where that is not the number of frames
    # sent: a strap whose frame was lost on the way.
    announced: int | None = None
    # The frames that get lost on the way, by their place in ``contents``,
    # for each sending of the batch in turn. A sending past the end of the
    # list loses none. The end marker announces all of ``contents``.
    lost: list[set[int]] = field(default_factory=list)


class SimStrap(SimDevice):
    """A strap that answers commands the way the captures show."""

    def __init__(
        self,
        address: str,
        *,
        generation: Generation = G5,
        heart_rate_broadcast: bool = True,
        battery: int = 87,
        serial: str = "5C00000001",
        firmware: str = "50.38.1.0",
    ) -> None:
        super().__init__(address)
        # Firmware 50.38 rejects revision 3 of the command that opens a
        # session and answers revision 1. Firmware 50.44 answers revision 3.
        self.firmware = firmware
        self.generation = generation
        self.heart_rate_broadcast = heart_rate_broadcast
        self.battery_tenths = battery * 10 + 1
        self.worn = True
        self.commands: list[tuple[int, bytes]] = []
        self.batches: list[Batch] = []
        self.acknowledged: list[bytes] = []
        self.live_heart_rate = False
        # Commands the strap rejects or ignores.
        self.failing: set[int] = set()
        self.silent: set[int] = set()
        self.wants_pairing = False
        # A strap that is paired with a phone lets only a paired link
        # subscribe to its own characteristics.
        self.refuses_unpaired_subscriptions = False
        # How often the end marker of a batch that is not acknowledged is
        # repeated, how far apart, and the token of the one being repeated.
        self.end_repeats = 0
        self.end_repeat_interval = 0.02
        self.repeating: bytes | None = None
        self._repeat_timer: asyncio.TimerHandle | None = None
        self.ignored_requests = 0
        self._sending: list[Batch] = []
        self.values.update(
            {
                UUID_BATTERY_LEVEL: bytes([battery]),
                UUID_MODEL_NUMBER: b"5.0" if generation is G5 else b"4.0",
                UUID_SERIAL_NUMBER: serial.encode(),
                UUID_FIRMWARE_REVISION: firmware.encode(),
                UUID_HARDWARE_REVISION: b"WG50_r45",
                UUID_MANUFACTURER_NAME: b"WHOOP Inc.",
            }
        )
        self.serial = serial

    @property
    def _uuids(self) -> tuple[str, str, str, str, str]:
        if self.generation is G5:
            return (
                UUID_GEN5_SERVICE,
                UUID_GEN5_COMMAND,
                UUID_GEN5_REPLIES,
                UUID_GEN5_EVENTS,
                UUID_GEN5_DATA,
            )
        return (
            UUID_GEN4_SERVICE,
            UUID_GEN4_COMMAND,
            UUID_GEN4_REPLIES,
            UUID_GEN4_EVENTS,
            UUID_GEN4_DATA,
        )

    @property
    def paired_only(self) -> tuple[str, ...]:
        if not self.refuses_unpaired_subscriptions:
            return ()
        return self._uuids[2:]

    def service_table(self) -> dict[str, list[str]]:
        service, command, replies, events, data = self._uuids
        table = {
            service: [command, replies, events, data],
            UUID_BATTERY_SERVICE: [UUID_BATTERY_LEVEL],
            UUID_DEVICE_INFORMATION_SERVICE: _DEVICE_INFORMATION,
        }
        if self.heart_rate_broadcast:
            table[UUID_HEART_RATE_SERVICE] = [UUID_HEART_RATE_MEASUREMENT]
        return table

    # What a test makes the strap do.

    def send_heart_rate_measurement(
        self, heart_rate: int, intervals: tuple[int, ...] = ()
    ) -> None:
        """Notify a standard Heart Rate Measurement."""
        data = bytes([0x10 if intervals else 0x00, heart_rate])
        data += b"".join(struct.pack("<H", interval) for interval in intervals)
        self.notify(UUID_HEART_RATE_MEASUREMENT, data)

    def send_battery_level(self, percent: int) -> None:
        """Notify the standard Battery Level."""
        self.values[UUID_BATTERY_LEVEL] = bytes([percent])
        self.notify(UUID_BATTERY_LEVEL, bytes([percent]))

    def send(self, channel_uuid: str, content: bytes) -> None:
        """Notify a frame around ``content``."""
        self.notify(channel_uuid, wrap_content(self.generation, content))

    def send_live_heart_rate(
        self, heart_rate: int, intervals: tuple[int, ...] = ()
    ) -> None:
        """Send a sample of the live heart rate stream."""
        self.send(self._uuids[4], live_heart_rate_content(heart_rate, intervals))

    def send_event(self, event_id: int, timestamp: int, **kwargs: Any) -> None:
        """Push an event as it happens."""
        self.send(self._uuids[3], event_content(event_id, timestamp, **kwargs))

    # What the strap does when it is written to.

    async def written(self, client: FakeClient, uuid: str, data: bytes) -> None:
        if uuid != self._uuids[1]:
            raise BleakError(f"Characteristic {uuid} cannot be written")
        if self.wants_pairing and not client.paired:
            raise BleakError("Insufficient authentication")
        packet = parse_frame(self.generation, data)
        assert packet is not None, "the integration sent a frame that does not verify"
        assert packet.packet_type == PacketType.COMMAND
        sequence, command = packet.content[1], packet.content[2]
        payload = packet.content[3:]
        self.commands.append((command, payload))
        if command in self.silent:
            return
        replies = self._uuids[2]
        if command in self.failing:
            self.send(replies, reply_content(command, sequence, CommandResult.FAILURE))
            return
        if (
            command == Command.GET_HELLO
            and payload[:1] == b"\x03"
            and not self.firmware.startswith("50.44")
        ):
            # As recorded from firmware 50.38: one rejection with an empty body.
            self.send(
                replies,
                reply_content(command, sequence, CommandResult.FAILURE, bytes(107)),
            )
            return
        body = self._answer(command, payload)
        if command in (
            Command.GET_HELLO,
            Command.GET_DATA_RANGE,
            Command.RUN_HAPTICS_GEN5,
        ):
            self.send(
                replies,
                reply_content(
                    command, sequence, CommandResult.PENDING, bytes(len(body))
                ),
            )
        self.send(
            replies, reply_content(command, sequence, CommandResult.SUCCESS, body)
        )
        self._after(command, payload)

    def _answer(self, command: int, payload: bytes) -> bytes:
        if command == Command.GET_HELLO:
            return hello_body(
                self.battery_tenths,
                self.serial,
                revision=payload[0],
                firmware=self.firmware,
            )
        if command == Command.GET_BATTERY_LEVEL:
            if self.generation is G5:
                return struct.pack("<I", self.battery_tenths // 10)
            return struct.pack("<H", self.battery_tenths)
        if command == Command.GET_BODY_STATUS:
            return bytes([1, 0, 255, int(self.worn)])
        if command == Command.GET_POWERPACK_INFO:
            return (
                bytes([1, 1])
                + bytes.fromhex("aabbcc500002")
                + b"WBB5CP0000001".ljust(16, b"\x00")
                + struct.pack("<H", 33)
                + bytes(2)
            )
        if command == Command.GET_DATA_RANGE:
            body = bytearray(65)
            body[0] = 1
            struct.pack_into("<III", body, 5, 313, 313 + len(self.batches), 313)
            struct.pack_into("<II", body, 21, 131072, len(self.batches))
            return bytes(body)
        if command == Command.SEND_HISTORY:
            return bytes([11, 0, 0])
        return bytes(3)

    def _after(self, command: int, payload: bytes) -> None:
        if command == Command.TOGGLE_REALTIME_HR:
            self.live_heart_rate = bool(payload[0])
        elif command == Command.SEND_HISTORY:
            if self.repeating is not None:
                # Still repeating the end of a batch: the request is answered
                # and nothing is sent.
                self.ignored_requests += 1
                return
            self._sending = list(self.batches)
            self._send_next_batch()
        elif command == Command.ACKNOWLEDGE_HISTORY:
            acknowledged = payload[1:9]
            self.stop_repeating()
            self.acknowledged.append(acknowledged)
            self.batches = [
                batch for batch in self.batches if batch.token != acknowledged
            ]
            self._send_next_batch()
        elif command == Command.ABORT_HISTORY:
            self._sending = []

    def _send_next_batch(self) -> None:
        data = self._uuids[4]
        if not self._sending:
            self.send(data, marker_content(MetadataKind.COMPLETE))
            return
        batch = self._sending.pop(0)
        missing = batch.lost.pop(0) if batch.lost else set()
        self.send(data, marker_content(MetadataKind.BATCH_START))
        for place, content in enumerate(batch.contents):
            if place not in missing:
                self.send(data, content)
        # As recorded: a live sample that falls into a batch is not counted.
        frames = [c for c in batch.contents if c[0] != PacketType.REALTIME_DATA]
        count = len(frames) if batch.announced is None else batch.announced
        end = marker_content(MetadataKind.BATCH_END, token=batch.token, count=count)
        self.send(data, end)
        if self.end_repeats:
            self._repeat_end(batch.token, end, self.end_repeats)

    def _repeat_end(self, batch_token: bytes, end: bytes, left: int) -> None:
        """Repeat the end marker of a batch that is not acknowledged.

        As a strap did through a proxy: every two and a half seconds, a few
        times, and until it had stopped it took no request for the batch.
        """
        self.repeating = batch_token

        def _again() -> None:
            self._repeat_timer = None
            if self.repeating != batch_token or not self.connected:
                return
            if not left:
                self.repeating = None
                return
            self.send(self._uuids[4], end)
            self._repeat_end(batch_token, end, left - 1)

        self._repeat_timer = asyncio.get_running_loop().call_later(
            self.end_repeat_interval, _again
        )

    def stop_repeating(self) -> None:
        """Stop repeating the end of a batch: it was acknowledged."""
        self.repeating = None
        if self._repeat_timer is not None:
            self._repeat_timer.cancel()
            self._repeat_timer = None


@dataclass
class _Segment:
    command: int
    payload: bytes
    frames: list[tuple[str, bytes]]
    used: bool = False


def _segments(frames: list[tuple[str, bytes]]) -> list[_Segment]:
    segments: list[_Segment] = []
    for channel, frame in frames:
        if channel == "command":
            packet = parse_frame(G5, frame)
            assert packet is not None
            segments.append(_Segment(packet.content[2], _unpadded(packet.content), []))
        elif segments:
            segments[-1].frames.append((channel, frame))
    return segments


def _unpadded(content: bytes) -> bytes:
    """Return a command's payload without the padding of its frame."""
    payload = content[3:]
    lengths = {
        Command.ACKNOWLEDGE_HISTORY: 9,
        Command.SET_CLOCK: 9,
        Command.RUN_HAPTICS_GEN5: 12,
    }
    return payload[: lengths.get(content[2], 1)]


class TranscriptStrap(SimStrap):
    """A strap that answers with the frames of a captured session.

    The commands that move through the stored records are followed through
    the capture in order: each is answered with everything the strap sent
    before the app's next command. Any other command is answered with the
    responses the capture holds for it, from this session or from the session
    with the unpaired strap.
    """

    def __init__(self, address: str) -> None:
        super().__init__(address)
        session = load_fixture("whoop5_app_session.json")["frames"]
        self._session = _segments(
            [(frame["ch"], bytes.fromhex(frame["hex"])) for frame in session]
        )
        unpaired = load_fixture("whoop5_first_session.json")["frames"]
        self._other = _segments(
            [
                (
                    "command" if frame["dir"] == "TX" else "replies",
                    bytes.fromhex(frame["hex"]),
                )
                for frame in unpaired
            ]
        )
        self._cursor = 0
        self.unanswered: list[tuple[int, bytes]] = []
        # The live heart rate samples of the session, outside the stored records.
        self.live_samples = [
            frame
            for segment in self._session
            if segment.command == Command.TOGGLE_REALTIME_HR
            for channel, frame in segment.frames
            if channel == "data" and frame[8] == PacketType.REALTIME_DATA
        ]

    @property
    def app_acknowledgements(self) -> list[bytes]:
        """Return the tokens the app acknowledged, in order."""
        return [
            segment.payload[1:9]
            for segment in self._session
            if segment.command == Command.ACKNOWLEDGE_HISTORY
        ]

    async def written(self, client: FakeClient, uuid: str, data: bytes) -> None:
        packet = parse_frame(G5, data)
        assert packet is not None, "the integration sent a frame that does not verify"
        sequence, command = packet.content[1], packet.content[2]
        payload = _unpadded(packet.content)
        self.commands.append((command, payload))
        if command == Command.ACKNOWLEDGE_HISTORY:
            self.acknowledged.append(payload[1:9])
        if command in (Command.SEND_HISTORY, Command.ACKNOWLEDGE_HISTORY):
            segment = self._next_in_order(command, payload)
            frames = segment.frames if segment else None
        else:
            frames = self._responses(command, payload)
        if frames is None:
            self.unanswered.append((command, payload))
            return
        channels = {
            "replies": UUID_GEN5_REPLIES,
            "events": UUID_GEN5_EVENTS,
            "data": UUID_GEN5_DATA,
        }
        for channel, frame in frames:
            if channel == "replies":
                content = bytearray(frame[8:-4])
                # The response names the command it answers by its sequence.
                content[3] = sequence
                frame = wrap_content(G5, bytes(content))
            self.notify(channels[channel], frame)

    def _next_in_order(self, command: int, payload: bytes) -> _Segment | None:
        for index in range(self._cursor, len(self._session)):
            segment = self._session[index]
            if segment.command == command and (
                command != Command.ACKNOWLEDGE_HISTORY or segment.payload == payload
            ):
                self._cursor = index + 1
                return segment
        return None

    def _responses(
        self, command: int, payload: bytes
    ) -> list[tuple[str, bytes]] | None:
        for segments in (self._session, self._other):
            for segment in segments:
                if segment.command != command:
                    continue
                if command != Command.SET_CLOCK and segment.payload != payload:
                    continue
                replies = [
                    (channel, frame)
                    for channel, frame in segment.frames
                    if channel == "replies" and frame[10] == command
                ]
                if replies:
                    return replies
        return None

    def play_live_heart_rate(self) -> int:
        """Send the session's live heart rate samples; return how many."""
        for frame in self.live_samples:
            self.notify(UUID_GEN5_DATA, frame)
        return len(self.live_samples)


__all__ = [
    "Batch",
    "EventId",
    "FakeClient",
    "SimDevice",
    "SimNetwork",
    "SimPowerPack",
    "SimStrap",
    "TranscriptStrap",
    "event_content",
    "live_heart_rate_content",
    "load_fixture",
    "marker_content",
    "record_content",
    "reply_content",
    "token",
]
