"""Commands and responses over a connected strap.

Used in standalone mode only. Broadcast mode reads the standard heart rate
and battery services and never writes to the strap.
"""

import asyncio
from collections.abc import Awaitable, Callable
import logging

from bleak import BleakClient
from bleak.exc import BleakError

from .const import COMMAND_TIMEOUT
from .protocol import (
    Channel,
    Command,
    CommandReply,
    FrameReassembler,
    Generation,
    Packet,
    PacketType,
    build_command,
    parse_reply,
)
from .protocol.const import (
    GEN4_CHANNELS,
    GEN5_CHANNELS,
    UUID_GEN4_COMMAND,
    UUID_GEN5_COMMAND,
)

_LOGGER = logging.getLogger(__name__)

# Fragments of the error a Bluetooth stack raises when the strap wants the
# link encrypted before it accepts a write.
_PAIRING_HINTS = (
    "insufficient auth",
    "insufficient enc",
    "authentication",
    "encryption",
)


class CommandError(Exception):
    """Raised when the strap rejects a command or does not answer it."""


class CommandTimeoutError(CommandError):
    """Raised when the strap does not answer a command."""


class PairingRefusedError(CommandError):
    """Raised when the strap wants a paired link and refuses to pair.

    A strap pairs only while it is in pairing mode.
    """


class StrapLink:
    """Sends commands to a strap and hands on what the strap sends."""

    def __init__(
        self,
        client: BleakClient,
        generation: Generation,
        on_packet: Callable[[Channel, Packet], None],
        *,
        allow_history_acknowledge: bool = False,
        on_any_packet: Callable[[Channel, Packet], None] | None = None,
    ) -> None:
        """Initialize the link.

        ``on_packet`` gets what is not a response to a command. ``on_any_packet``
        gets every packet first, responses too.
        """
        self._client = client
        self.generation = generation
        self._on_packet = on_packet
        self._on_any_packet = on_any_packet
        self._allow_history_acknowledge = allow_history_acknowledge
        gen5 = generation is Generation.GEN5
        self._command_uuid = UUID_GEN5_COMMAND if gen5 else UUID_GEN4_COMMAND
        self._channels = GEN5_CHANNELS if gen5 else GEN4_CHANNELS
        # One per characteristic: a long frame arrives in pieces, and pieces
        # from two characteristics can interleave.
        self._reassemblers = {
            channel: FrameReassembler(generation) for channel in self._channels.values()
        }
        self._sequence = 0
        # By sequence: the command that was sent and where its response goes.
        self._pending: dict[int, tuple[int, asyncio.Future[CommandReply]]] = {}
        self._write_lock = asyncio.Lock()
        self._paired = False
        self.unmatched_replies = 0
        # Commands in a row that the strap did not answer at all.
        self.unanswered = 0

    @property
    def statistics(self) -> dict[str, int]:
        """Return counters for diagnostics.

        Counters only: nothing of what was refused as a frame is kept, since
        any part of it can be part of an address.
        """
        return {
            "dropped_bytes": sum(r.dropped_bytes for r in self._reassemblers.values()),
            "rejected_frames": sum(
                r.rejected_frames for r in self._reassemblers.values()
            ),
            "unmatched_replies": self.unmatched_replies,
        }

    def fail_pending(self, reason: str) -> None:
        """Stop waiting for responses: the strap is gone and none will come."""
        for _command, future in self._pending.values():
            if not future.done():
                future.set_exception(CommandError(reason))

    async def start(self) -> None:
        """Subscribe to everything the strap sends.

        A strap that has been paired with a phone refuses this to a link that
        is not encrypted: seen on a WHOOP 5.0.
        """
        for uuid, channel in self._channels.items():
            handler = self._notify_handler(channel)
            await self._with_pairing(
                lambda uuid=uuid, handler=handler: self._client.start_notify(
                    uuid, handler
                )
            )

    async def _with_pairing(self, action: Callable[[], Awaitable[None]]) -> None:
        """Do something the strap may refuse until the link is encrypted.

        If it does, pair once and do it again.
        """
        try:
            await action()
        except BleakError as err:
            if self._paired or not _wants_pairing(err):
                raise
            self._paired = True
            _LOGGER.debug("The strap asked for an encrypted link; pairing")
            try:
                paired = await self._client.pair()
            except NotImplementedError:
                raise err from None
            except BleakError as refused:
                raise PairingRefusedError(str(refused)) from refused
            if paired is False:
                raise PairingRefusedError("The strap did not pair") from err
            await action()

    def _notify_handler(self, channel: Channel) -> Callable[[object, bytearray], None]:
        reassembler = self._reassemblers[channel]

        def _handle(_characteristic: object, data: bytearray) -> None:
            for packet in reassembler.feed(bytes(data)):
                if self._on_any_packet is not None:
                    self._on_any_packet(channel, packet)
                if packet.packet_type == PacketType.COMMAND_RESPONSE:
                    self._handle_reply(packet)
                else:
                    self._on_packet(channel, packet)

        return _handle

    def _handle_reply(self, packet: Packet) -> None:
        reply = parse_reply(packet)
        if reply is None:
            return
        command, future = self._pending.get(reply.origin_sequence, (None, None))
        if future is None or future.done() or command != reply.command:
            # Not an answer to what this session sent: another host may be
            # talking to the strap too.
            self.unmatched_replies += 1
            return
        # Any response, also a rejection, shows that the strap is listening.
        self.unanswered = 0
        if reply.pending:
            # The strap is working on it and will answer again.
            return
        future.set_result(reply)

    def _next_sequence(self) -> int:
        self._sequence = self._sequence % 255 + 1
        return self._sequence

    async def request(
        self,
        command: Command,
        payload: bytes = b"",
        *,
        timeout: float | None = None,
    ) -> CommandReply:
        """Send a command and return the strap's final response.

        Raises CommandError if the strap rejects the command or stays silent,
        and CommandNotAllowedError if the command must not be sent.
        """
        async with self._write_lock:
            sequence = self._next_sequence()
            frame = build_command(
                self.generation,
                command,
                sequence,
                payload,
                allow_history_acknowledge=self._allow_history_acknowledge,
            )
            future: asyncio.Future[CommandReply] = (
                asyncio.get_running_loop().create_future()
            )
            self._pending[sequence] = (int(command), future)
            try:
                await self._write(frame)
                async with asyncio.timeout(
                    COMMAND_TIMEOUT if timeout is None else timeout
                ):
                    reply = await future
            except TimeoutError as err:
                self.unanswered += 1
                raise CommandTimeoutError(
                    f"No response to command {command.name}"
                ) from err
            finally:
                self._pending.pop(sequence, None)
        if not reply.ok:
            raise CommandError(
                f"The strap answered command {command.name} with result {reply.result}"
            )
        return reply

    async def _write(self, frame: bytes) -> None:
        await self._with_pairing(
            lambda: self._client.write_gatt_char(
                self._command_uuid, frame, response=True
            )
        )


def _wants_pairing(err: BleakError) -> bool:
    text = str(err).lower()
    return any(hint in text for hint in _PAIRING_HINTS)
