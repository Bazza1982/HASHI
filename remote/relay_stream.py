"""Client side of the Exchange relay stream (protocol v1).

The Exchange server advertises ``relay_stream_v1`` in HELLO, forwards opaque
bytes between two opted-in instances over their existing authenticated
WebSocket, and does nothing else: it never dials, listens, or runs a command.
End-to-end protection therefore belongs to the endpoints, and this module is the
HASHI endpoint of that channel.

It owns no socket. The transport hands in ``send_frame``; its receive loop hands
in every inbound relay frame. Keeping the socket out of this module is what
makes the protocol testable without a live Exchange, and it leaves one writer
for the health the route coordinator reads.
"""

from __future__ import annotations

import asyncio

import base64
from typing import Any, Awaitable, Callable, Mapping

from . import relay_route

#: The capability the Exchange server advertises for opaque relay streams.
EXCHANGE_RELAY_PROTOCOL = "relay_stream_v1"

#: One JSON envelope plus its Base64 body has to fit inside the wire limit.
ENVELOPE_OVERHEAD_BYTES = 256

#: Server refusals that keep the frame's sequence usable for a retry. The
#: Exchange server answers ``RELAY_BACKPRESSURE`` for its own window, and
#: ``relay_backlog_budget`` when the per-stream backlog bound is hit.
BACKPRESSURE_CODES = frozenset({"RELAY_BACKPRESSURE", relay_route.REASON_RELAY_BACKLOG})

#: The peer answers this when a data frame arrives out of order. While a
#: backpressure refusal is waiting to be replayed it means "I still wait for
#: the frame you refused", not a protocol fault.
CODE_INVALID_SEQUENCE = "INVALID_RELAY_SEQUENCE"

STATE_IDLE = "idle"
STATE_OPENING = "opening"
STATE_OPEN = "open"
STATE_CLOSED = "closed"

HEALTH_OK = "ok"
HEALTH_UNAVAILABLE = "unavailable"


class RelayStreamError(RuntimeError):
    """A relay frame was refused. ``code`` names the ceiling that was hit."""

    def __init__(self, code: str, *, retryable: bool = False):
        super().__init__(code)
        self.code = code
        self.retryable = retryable


def protocol_advertised(capabilities: Any) -> bool:
    """True when the peer advertises a relay stream capability we understand.

    Both the Exchange spelling (``relay_stream_v1``) and the name HASHI used
    before the server stream landed (``encrypted_relay_v1``) are accepted, so a
    peer that negotiated the older name keeps working.
    """
    if isinstance(capabilities, str):
        candidates = [capabilities]
    elif isinstance(capabilities, Mapping):
        candidates = list(capabilities.keys())
    elif isinstance(capabilities, (list, tuple, set, frozenset)):
        candidates = list(capabilities)
    else:
        return False
    return any(
        isinstance(item, str) and item.strip() in relay_route.RELAY_PROTOCOL_ALIASES
        for item in candidates
    )


def _decode_data(raw: Any) -> bytes:
    if raw in (None, ""):
        return b""
    if not isinstance(raw, str):
        raise RelayStreamError("relay_stream_payload_invalid")
    try:
        return base64.b64decode(raw.encode("ascii"), validate=True)
    except Exception as exc:  # noqa: BLE001 - any decode failure is the same refusal
        raise RelayStreamError("relay_stream_payload_invalid") from exc


class RelayStream:
    """One opened relay stream to one paired peer.

    Health is ``ok`` only while the server has confirmed the open and has not
    closed the stream. Everything else -- not opened yet, closed, revoked,
    errored -- answers ``unavailable``, so the coordinator never routes onto a
    channel that is not demonstrably carrying traffic.
    """

    def __init__(
        self,
        *,
        peer: str,
        send_frame: Callable[[dict[str, Any]], Awaitable[None]],
        max_frame_bytes: int = relay_route.MAX_RELAY_FRAME_BYTES,
        max_queue: int = relay_route.MAX_RELAY_QUEUE,
        on_health: Callable[[str], None] | None = None,
    ):
        self.peer = str(peer)
        self.stream_id: str | None = None
        self.state = STATE_IDLE
        self.window: Any = None
        self.stats: dict[str, Any] = {
            "sent": 0,
            "received": 0,
            "acked": 0,
            "bytes_sent": 0,
            "bytes_received": 0,
        }
        self._send = send_frame
        self._max_frame_bytes = int(max_frame_bytes)
        self._max_queue = int(max_queue)
        self._on_health = on_health
        self._sequence = 0
        self._pending: dict[int, bytes] = {}
        self._inbound: list[bytes] = []
        #: The sequence a backpressure refusal kept usable for a retry.
        self._refused_sequence: int | None = None
        #: Sequences the peer refused for backpressure. A frame is refused only
        #: when the peer says so: one it already received and has not yet
        #: acknowledged must never be replayed, or the peer reports an
        #: out-of-order sequence and drops the stream.
        self._refused: set[int] = set()
        #: Frames replayed while a backpressure window was open. Their earlier
        #: transmission may still draw one late INVALID_RELAY_SEQUENCE: that
        #: answer belongs to the window already repaired, not to a new fault.
        self._stale_refusals: set[int] = set()
        self._replaying = False
        self._open_request_id: str | None = None
        self._generation = 0

    # -- health ---------------------------------------------------------

    def health_state(self) -> str:
        if self.state == STATE_OPEN and self.stream_id:
            return HEALTH_OK
        return HEALTH_UNAVAILABLE

    def healthy(self) -> bool:
        return self.health_state() == HEALTH_OK

    def _forget_refusal(self, sequence: int) -> None:
        """Drop a refused sequence once the peer has it, or never will."""
        self._refused.discard(sequence)
        self._stale_refusals.discard(sequence)
        self._refused_sequence = min(self._refused) if self._refused else None

    def route_sample(self) -> str:
        """The value to hand to ``note_route_sample(relay_state=...)``."""
        return self.health_state()

    def _notify(self) -> None:
        if self._on_health is not None:
            self._on_health(self.health_state())

    # -- outbound -------------------------------------------------------

    def _advance_generation(self) -> int:
        # Every stream generation gets its own identity, so a write that belongs
        # to a stream we already left can never close the stream that replaced it.
        self._generation += 1
        self._replaying = False
        return self._generation

    def _refuse_open_attempt(self) -> None:
        """Leave an open attempt that a refusal ended.

        ``open()`` returns early while the stream is still ``opening``, so the
        caller's retry would never reach the peer: the attempt has to end
        before the retryable error leaves the handler.
        """
        self.state = STATE_CLOSED
        self._open_request_id = None
        self._advance_generation()

    async def _emit(self, frame: Mapping[str, Any]) -> None:
        # The generation is captured before the await: a write that lands after
        # this stream was closed or replaced must not touch the new stream.
        expected = self._generation
        try:
            await self._send(frame)
        except BaseException as error:
            if self._generation == expected:
                self.state = STATE_CLOSED
                self._open_request_id = None
                self._refused.clear()
                self._refused_sequence = None
                self._stale_refusals.clear()
                self._replaying = False
                self._notify()
            if isinstance(error, (asyncio.CancelledError, RelayStreamError)):
                raise
            raise RelayStreamError("relay_stream_unavailable", retryable=True) from error

    async def open(self, request_id: str) -> None:
        if self.state in (STATE_OPENING, STATE_OPEN):
            return
        self._advance_generation()
        # A new stream has its own sequence space: the peer expects frame 1, and
        # neither the unacknowledged frames nor the received queue of the stream
        # we just left may be carried into it.
        self._sequence = 0
        self._pending.clear()
        self._inbound.clear()
        self._refused_sequence = None
        self._refused.clear()
        self._stale_refusals.clear()
        self.stream_id = None
        self._open_request_id = str(request_id)
        self.state = STATE_OPENING
        await self._emit(
            {
                "v": 1,
                "type": "relay_open",
                "request_id": str(request_id),
                "to_instance": self.peer,
            }
        )

    async def send(self, data: bytes) -> int:
        """Send one Base64 data frame and return its sequence number."""
        if self.state != STATE_OPEN or not self.stream_id:
            raise RelayStreamError("relay_stream_not_open", retryable=True)
        if self._replaying:
            # A refused batch is being replayed in order; a fresh frame
            # here would land between it and the frames on the wire.
            raise RelayStreamError("relay_replay_in_progress", retryable=True)
        if self._refused_sequence is not None:
            # The peer refused the last frame for backpressure and kept its
            # sequence usable: retry that frame before claiming a new number,
            # otherwise the retry would skip forward on the peer.
            raise RelayStreamError(
                relay_route.REASON_RELAY_BACKLOG, retryable=True
            )
        payload = bytes(data)
        encoded = base64.b64encode(payload).decode("ascii")
        frame_bytes = len(encoded) + ENVELOPE_OVERHEAD_BYTES
        budget = relay_route.relay_admission(
            sessions=1,
            frame_bytes=frame_bytes,
            queued=len(self._pending),
            max_frame_bytes=self._max_frame_bytes,
            max_queue=self._max_queue,
        )
        if not budget["admitted"]:
            reason = str(budget["reason"])
            # Backpressure is retryable once the window drains; a frame that can
            # never fit is not.
            raise RelayStreamError(
                reason, retryable=reason == relay_route.REASON_RELAY_BACKLOG
            )
        self._sequence += 1
        sequence = self._sequence
        self._pending[sequence] = payload
        await self._emit(
            {
                "v": 1,
                "type": "relay_data",
                "stream_id": self.stream_id,
                "sequence": sequence,
                "data": encoded,
            }
        )
        self.stats["sent"] += 1
        self.stats["bytes_sent"] += len(payload)
        return sequence

    async def retry_refused(self) -> int:
        # Replay the refused frames in order. _replaying is held for the
        # whole batch so a concurrent send cannot slip a fresh frame
        # between them, and a failed write leaves the stream unusable
        # instead of reporting a healthy relay that can no longer send.
        # Only the first task may hold the batch: a second one would clear the
        # flag while the first is still on the wire and let a frame slip in.
        if self._replaying:
            raise RelayStreamError("relay_replay_in_progress", retryable=True)
        self._replaying = True
        generation = self._generation
        try:
            return await self._retry_refused_impl()
        except RelayStreamError:
            raise
        except Exception as error:
            self._refused.clear()
            self._refused_sequence = None
            self._stale_refusals.clear()
            self.state = STATE_CLOSED
            self._notify()
            raise RelayStreamError("relay_stream_unavailable", retryable=True) from error
        finally:
            if self._generation == generation:
                self._replaying = False

    async def _retry_refused_impl(self) -> int:
        """Re-send the frame a backpressure refusal kept, original sequence.

        The peer refused the frame without consuming its number, so the same
        bytes must go out under the same sequence instead of a fresh one.
        """
        if self.state != STATE_OPEN or not self.stream_id:
            # Nothing may go out once the stream is gone: a data frame under
            # a dead stream id is exactly what the peer has to refuse.
            self._refused_sequence = None
            raise RelayStreamError(
                "relay_stream_closed"
                if self.state == STATE_CLOSED
                else "relay_stream_not_open"
            )
        sequence = self._refused_sequence
        if sequence is None or sequence not in self._pending:
            self._refused_sequence = None
            raise RelayStreamError("relay_stream_nothing_refused", retryable=True)
        self._refused_sequence = None
        self._refused.clear()
        # Every frame replayed behind the refused one may still draw one late
        # INVALID_RELAY_SEQUENCE for the copy that was in flight before the
        # window opened. Record them so that answer is consumed, not fatal.
        self._stale_refusals.update(n for n in self._pending if n > sequence)
        # Hand the refused frame over first, then everything already in flight
        # behind it: the peer refuses out-of-order data, so a later frame only
        # lands after the one it is still waiting for has gone out.
        replay_stream_id = self.stream_id
        for pending_sequence in [n for n in sorted(self._pending) if n >= sequence]:
            if self.state != STATE_OPEN or self.stream_id != replay_stream_id:
                # close() (or a fresh stream) landed mid-batch: the frames
                # still queued must not go out after the close.
                break
            payload = self._pending[pending_sequence]
            await self._emit(
                {
                    "v": 1,
                    "type": "relay_data",
                    "stream_id": replay_stream_id,
                    "sequence": pending_sequence,
                    "data": base64.b64encode(payload).decode("ascii"),
                }
            )
            self.stats["sent"] += 1
            self.stats["bytes_sent"] += len(payload)
        return sequence

    async def close(self, reason: str = "closed") -> None:
        """Close the stream. Health drops to ``unavailable`` immediately."""
        # Exactly one generation change, and it happens before the close frame is
        # written: a passive stream adopted while that write is still out keeps
        # its own identity, and nothing after the await touches this state again.
        self._advance_generation()
        was_open = self.state == STATE_OPEN and bool(self.stream_id)
        self.state = STATE_CLOSED
        self._open_request_id = None
        self._refused_sequence = None
        self._refused.clear()
        self._stale_refusals.clear()
        if was_open:
            try:
                await self._emit(
                    {
                        "v": 1,
                        "type": "relay_close",
                        "stream_id": self.stream_id,
                        "reason": str(reason),
                    }
                )
            finally:
                self._notify()
        else:
            self._notify()

    # -- inbound --------------------------------------------------------

    def _adopt_open(self, frame: Mapping[str, Any]) -> dict[str, Any]:
        """Start carrying the stream a relay_open frame describes."""
        # Every adopted stream gets its own generation; the stream it replaces
        # may still have a write in flight that must not close this one.
        self._advance_generation()
        self.stream_id = str(frame.get("stream_id") or "") or None
        self.window = frame.get("window")
        self._open_request_id = None
        self.state = STATE_OPEN if self.stream_id else STATE_CLOSED
        self._notify()
        return {"action": "opened", "stream_id": self.stream_id}

    async def handle_frame(self, frame: Mapping[str, Any]) -> dict[str, Any]:
        """Apply one inbound relay frame and answer what it did.

        Raises :class:`RelayStreamError` for a refusal; a refusal that ends the
        stream also drops health to ``unavailable`` before it is raised.
        """
        kind = str(frame.get("type") or "")
        if kind == "relay_open":
            request_id = str(frame.get("request_id") or "")
            if bool(frame.get("incoming")):
                # A passive notification: the peer hands over a stream this
                # side never asked for. It carries no request id, so it may
                # only be taken while this side is idle: a client still
                # waiting for its own receipt must not mistake it for that
                # receipt, and a live stream is never replaced under it.
                if self.state in (STATE_OPEN, STATE_OPENING):
                    return {"action": "ignored", "stream_id": self.stream_id}
                self._sequence = 0
                self._pending.clear()
                self._inbound.clear()
                self._refused_sequence = None
                return self._adopt_open(frame)
            # An active receipt: only the confirmation of the open this side
            # is still waiting for may start the stream, and it has to name
            # that request. A reply that lands after close(), after a
            # refusal or after a newer open belongs to a request already
            # given up on: honouring it would revive a dead stream and put
            # health back to ok.
            if (
                self.state != STATE_OPENING
                or request_id != (self._open_request_id or "")
            ):
                return {"action": "ignored", "stream_id": self.stream_id}
            return self._adopt_open(frame)
        # Every other frame belongs to the stream it names. One that names a
        # stream this side has already left must not touch the live one: a late
        # acknowledgement would clear the pending frame of the new stream and a
        # late close would mark it unavailable.
        named = str(frame.get("stream_id") or "")
        if named and named != self.stream_id:
            return {"action": "ignored", "stream_id": self.stream_id}
        if kind == "relay_data":
            payload = _decode_data(frame.get("data"))
            self._inbound.append(payload)
            self.stats["received"] += 1
            self.stats["bytes_received"] += len(payload)
            sequence = frame.get("sequence")
            if isinstance(sequence, int) and self.stream_id:
                await self._emit(
                    {
                        "v": 1,
                        "type": "relay_ack",
                        "stream_id": self.stream_id,
                        "sequence": sequence,
                    }
                )
            return {"action": "delivered", "sequence": sequence, "size": len(payload)}
        if kind == "relay_ack":
            sequence = frame.get("sequence")
            if isinstance(sequence, int):
                if self._pending.pop(sequence, None) is not None:
                    self.stats["acked"] += 1
                self._forget_refusal(sequence)
            return {"action": "acked", "sequence": sequence}
        if kind == "relay_close":
            # The peer closed this stream; the next one needs its own identity so
            # that a late write of this stream cannot mark it unavailable.
            self._advance_generation()
            self.state = STATE_CLOSED
            self._notify()
            return {
                "action": "closed",
                "reason": frame.get("reason"),
                "stats": dict(frame.get("stats") or {}),
            }
        if kind == "relay_status":
            return {"action": "status", "stats": dict(frame.get("stats") or {})}
        if kind == "error":
            code = str(frame.get("code") or "relay_stream_error")
            # An error without a stream id refuses the open request it names.
            # While this side waits for a different request, a late refusal of
            # an abandoned one must not end the attempt that is still running.
            named_request = str(frame.get("request_id") or "")
            if named_request and not str(frame.get("stream_id") or ""):
                if self.state != STATE_OPENING or named_request != (
                    self._open_request_id or ""
                ):
                    return {"action": "ignored", "request_id": named_request}
            if code in BACKPRESSURE_CODES:
                # The server kept the sequence usable; nothing is lost, only
                # refused for now, so the stream stays open and the frame is
                # retried under the same sequence once the window drains.
                sequence = frame.get("sequence")
                if isinstance(sequence, int):
                    # Only the frame the peer names is refused. An earlier
                    # frame it has already received is merely waiting for its
                    # ack: replaying it would break the peer's ordering.
                    if sequence in self._pending:
                        self._refused.add(sequence)
                    elif self._pending:
                        self._refused.add(min(self._pending))
                    # A refusal that names no frame we still hold leaves the
                    # retry point where it was: there is nothing to replay.
                    if self._refused:
                        self._refused_sequence = min(self._refused)
                if self.state == STATE_OPENING:
                    # The open frame itself was refused: end the attempt so
                    # the retry can actually send a new request.
                    self._refuse_open_attempt()
                raise RelayStreamError(
                    relay_route.REASON_RELAY_BACKLOG, retryable=True
                )
            sequence = frame.get("sequence")
            if (
                code == CODE_INVALID_SEQUENCE
                and self._refused_sequence is not None
                and isinstance(sequence, int)
                and sequence > self._refused_sequence
            ):
                # The peer still waits for the frame we are about to replay, so
                # the frames sent behind it come back as out of order. That is
                # the same backpressure window, not a fault: keep the stream and
                # replay the refused frame first, then these in order.
                if sequence in self._pending:
                    self._refused.add(sequence)
                raise RelayStreamError(
                    relay_route.REASON_RELAY_BACKLOG, retryable=True
                )
            if (
                code == CODE_INVALID_SEQUENCE
                and isinstance(sequence, int)
                and sequence in self._stale_refusals
            ):
                # Already replayed after the refusal that overtook it: the
                # peer is answering the older copy. Swallow one report; a
                # second one is a real fault.
                self._stale_refusals.discard(sequence)
                return {
                    "action": "ignored",
                    "code": code,
                    "sequence": sequence,
                }
            opening = self.state == STATE_OPENING
            if opening:
                self._refuse_open_attempt()
            self.state = STATE_CLOSED
            self._notify()
            raise RelayStreamError(code, retryable=opening)
        raise RelayStreamError("relay_stream_frame_unknown")

    def drain_inbound(self) -> list[bytes]:
        payloads, self._inbound = self._inbound, []
        return payloads


__all__ = [
    "EXCHANGE_RELAY_PROTOCOL",
    "ENVELOPE_OVERHEAD_BYTES",
    "BACKPRESSURE_CODES",
    "HEALTH_OK",
    "HEALTH_UNAVAILABLE",
    "RelayStream",
    "RelayStreamError",
    "STATE_CLOSED",
    "STATE_IDLE",
    "STATE_OPEN",
    "STATE_OPENING",
    "protocol_advertised",
]
