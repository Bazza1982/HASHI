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

import base64
from typing import Any, Awaitable, Callable, Mapping

from . import relay_route

#: The capability the Exchange server advertises for opaque relay streams.
EXCHANGE_RELAY_PROTOCOL = "relay_stream_v1"

#: One JSON envelope plus its Base64 body has to fit inside the wire limit.
ENVELOPE_OVERHEAD_BYTES = 256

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

    # -- health ---------------------------------------------------------

    def health_state(self) -> str:
        if self.state == STATE_OPEN and self.stream_id:
            return HEALTH_OK
        return HEALTH_UNAVAILABLE

    def healthy(self) -> bool:
        return self.health_state() == HEALTH_OK

    def route_sample(self) -> str:
        """The value to hand to ``note_route_sample(relay_state=...)``."""
        return self.health_state()

    def _notify(self) -> None:
        if self._on_health is not None:
            self._on_health(self.health_state())

    # -- outbound -------------------------------------------------------

    async def open(self, request_id: str) -> None:
        if self.state in (STATE_OPENING, STATE_OPEN):
            return
        self.state = STATE_OPENING
        await self._send(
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
        await self._send(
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

    async def close(self, reason: str = "closed") -> None:
        """Close the stream. Health drops to ``unavailable`` immediately."""
        was_open = self.state == STATE_OPEN and bool(self.stream_id)
        self.state = STATE_CLOSED
        if was_open:
            try:
                await self._send(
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

    async def handle_frame(self, frame: Mapping[str, Any]) -> dict[str, Any]:
        """Apply one inbound relay frame and answer what it did.

        Raises :class:`RelayStreamError` for a refusal; a refusal that ends the
        stream also drops health to ``unavailable`` before it is raised.
        """
        kind = str(frame.get("type") or "")
        if kind == "relay_open":
            self.stream_id = str(frame.get("stream_id") or "") or None
            self.window = frame.get("window")
            self.state = STATE_OPEN if self.stream_id else STATE_CLOSED
            self._notify()
            return {"action": "opened", "stream_id": self.stream_id}
        if kind == "relay_data":
            sid = str(frame.get("stream_id") or "")
            if sid and self.stream_id and sid != self.stream_id:
                raise RelayStreamError("relay_stream_mismatch")
            payload = _decode_data(frame.get("data"))
            self._inbound.append(payload)
            self.stats["received"] += 1
            self.stats["bytes_received"] += len(payload)
            sequence = frame.get("sequence")
            if isinstance(sequence, int) and self.stream_id:
                await self._send(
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
            return {"action": "acked", "sequence": sequence}
        if kind == "relay_close":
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
            if code == "RELAY_BACKPRESSURE":
                # The server kept the sequence usable; nothing is lost, only
                # refused for now.
                raise RelayStreamError(
                    relay_route.REASON_RELAY_BACKLOG, retryable=True
                )
            self.state = STATE_CLOSED
            self._notify()
            raise RelayStreamError(code)
        raise RelayStreamError("relay_stream_frame_unknown")

    def drain_inbound(self) -> list[bytes]:
        payloads, self._inbound = self._inbound, []
        return payloads


__all__ = [
    "EXCHANGE_RELAY_PROTOCOL",
    "ENVELOPE_OVERHEAD_BYTES",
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
