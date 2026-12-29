"""Outbound-only client for the independent HASHI Exchange service."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import random
import time
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import aiohttp

from orchestrator.exchange_config import (
    ExchangeConfig,
    load_exchange_config,
    load_exchange_credential,
    published_agent_records,
)
from orchestrator.exchange_ingress import (
    build_exchange_ingress_claims,
    render_exchange_hchat_prompt,
)
from orchestrator.message_context import seal_connector_evidence
from remote.exchange_outbox import (
    ExchangeOutbox,
    ExchangeOutboxConflict,
    OutboxRecord,
)
from remote import exchange_relay, relay_stream
from remote.exchange_protocol import (
    AUTHORIZED_ROUTES_CAPABILITY,
    CAPABILITIES,
    CONNECTIVITY_CAPABILITY,
    RELAY_CAPABILITY,
    RELAY_CAPABILITY_ALIASES,
    REQUIRED_CAPABILITIES,
    MAX_FRAME_BYTES,
    SUBPROTOCOL,
    ack_frame,
    canonical_json,
    decode_server_frame,
    hello_frame,
    parse_timestamp,
    publish_frame,
    resolve_frame,
    routes_frame,
    send_frame,
    utc_timestamp,
    validate_delivery_deadline,
)
from remote.internet_address import ExchangeAddress, PublicAddress
from remote.local_http import local_http_hosts, local_http_url
from remote.security.shared_token import load_shared_token


logger = logging.getLogger(__name__)

# aiohttp only answers pings unless `heartbeat` is set; through a
# Cloudflare tunnel an idle socket is dropped with 1006 after a few
# silent minutes, so ping well inside that idle window.
WSS_HEARTBEAT_SECONDS = 25
# Grace granted to callers that arrive during a 1006 reconnect.
RECONNECT_GRACE_SECONDS = 5.0
# Keep the number of detached tasks bounded as well as their HTTP requests.
# Work above the cap stays in `accepted` for the periodic recovery loop.
SCHEDULE_CONCURRENCY = 4
# The accept call is one cheap transaction; the schedule call walks several
# serialised storage transactions and each one may have to wait out a SQLite
# lock.  Giving both the same 10s total budget aborted a schedule that would
# have finished, and the cancelled claim rolled the row back to 'accepted'.
LOCAL_INGRESS_TIMEOUT_SECONDS = 10.0
SCHEDULE_INGRESS_TIMEOUT_SECONDS = 30.0

# One relay data frame carries this many raw bytes: Base64 plus the JSON
# envelope stays well inside the 64 KiB Exchange wire limit.
RELAY_FRAME_CHUNK_BYTES = 32 * 1024

# Detached schedule tasks are kept referenced until they finish; otherwise the
# event loop may garbage-collect a task mid-flight.
_SCHEDULE_TASKS: set = set()
_SCHEDULE_SLOTS: asyncio.Semaphore | None = None


def _consume_future_result(future: asyncio.Future) -> None:
    """Mark a finished relay waiter's exception as observed."""
    if not future.cancelled():
        with contextlib.suppress(Exception):
            future.exception()


def _schedule_slots() -> asyncio.Semaphore:
    """Bounded gate for background PAO scheduling, created once."""

    global _SCHEDULE_SLOTS
    if _SCHEDULE_SLOTS is None:
        _SCHEDULE_SLOTS = asyncio.Semaphore(SCHEDULE_CONCURRENCY)
    return _SCHEDULE_SLOTS



class ExchangeTransportError(RuntimeError):
    def __init__(self, code: str, *, retryable: bool = False):
        self.code = str(code or "EXCHANGE_UNAVAILABLE")
        self.retryable = bool(retryable)
        super().__init__(self.code)


class ExchangeTransport:
    """One bounded WSS connection per registered HASHI instance."""

    def __init__(
        self,
        *,
        hashi_root: Path | str,
        instance_info: Mapping[str, Any],
        workbench_port: int,
        clock=time.time,
        random_source: random.Random | None = None,
        connectivity=None,
    ):
        self.hashi_root = Path(hashi_root)
        self.instance_info = dict(instance_info)
        self.workbench_port = int(workbench_port)
        self.clock = clock
        self._random = random_source or random.Random()
        self.connectivity = connectivity
        self._coordination_waiters: dict[str, asyncio.Future] = {}
        self._hchat_available = True
        self.outbox = ExchangeOutbox(
            self.hashi_root / "state" / "exchange_outbox.sqlite3"
        )
        self._task: asyncio.Task | None = None
        self._stop_event = asyncio.Event()
        # Schedule tasks belong to one run: ``start()`` bumps this counter so
        # a waiter queued before a stop cannot resume on the next run, even
        # though the same ``_stop_event`` is cleared again.
        self._run_generation = 0
        self._schedule_tasks: set = set()
        self._ready_event = asyncio.Event()
        # The socket whose hello/welcome/publish handshake actually completed.
        # Readiness has to belong to that socket: a freshly opened one becomes
        # visible in self._ws long before its sender publish is confirmed.
        self._ready_ws = None
        self._write_lock = asyncio.Lock()
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._welcome: dict[str, Any] | None = None
        self._config: ExchangeConfig | None = None
        self._credential_digest = ""
        self._published_records: list[dict[str, Any]] = []
        self._published_agents: set[str] = set()
        self._publication_revision = 0
        self._request_waiters: dict[str, asyncio.Future] = {}
        self._receipt_waiters: dict[str, asyncio.Future] = {}
        self._last_error_code: str | None = None
        self._connection_phase = "configuration"
        self._connected_at: float | None = None
        self._last_outbox_purge = 0.0
        self._negotiated_capabilities: set[str] = set()
        self._authorized_routes: list[dict[str, Any]] = []
        self._routes_grant_revision: int | None = None
        self._routes_refreshed_at: str | None = None
        self._routes_observed_at: float | None = None
        self._routes_stale = False
        self._routes_supported: bool | None = None
        # Exchange relay streams: what we open to a peer, and the passive
        # streams a peer opens to us. One outbound stream per peer is reused
        # through a lock, never shared concurrently.
        self._relay_supported = False
        self._relay_request_handler = None
        self._relay_stream_state: dict[Any, dict[str, Any]] = {}
        self._relay_by_stream_id: dict[str, Any] = {}
        self._relay_open_requests: dict[str, Any] = {}
        self._relay_locks: dict[str, asyncio.Lock] = {}
        self._relay_tasks: set = set()
        self._relay_denied_peers: set[str] = set()

    @property
    def enabled(self) -> bool:
        try:
            return load_exchange_config(self.hashi_root).enabled
        except (OSError, ValueError):
            return False

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        try:
            config = load_exchange_config(self.hashi_root)
        except (OSError, ValueError) as exc:
            raise ExchangeTransportError("INVALID_CONFIGURATION") from exc
        self._config = config
        if not config.enabled:
            return
        if not load_shared_token(self.hashi_root):
            raise ExchangeTransportError("LOCAL_INGRESS_AUTH_UNAVAILABLE")
        # Resolve once before backgrounding so an enabled-but-broken
        # credential reference fails closed and is visible at startup.
        load_exchange_credential(self.hashi_root, config)
        self._run_generation += 1
        self._stop_event.clear()
        self._task = asyncio.create_task(
            self._run_forever(),
            name="hashi-exchange-transport",
        )

    async def stop(self) -> None:
        self._stop_event.set()
        self._ready_event.clear()
        # Reclaim the scheduling tasks this run spawned.  A waiter still
        # queued on the slot semaphore would otherwise resume after a later
        # start(); the inbox rows stay durable and recovery retries them.
        for pending in list(self._schedule_tasks):
            pending.cancel()
        self._schedule_tasks.clear()
        ws = self._ws
        if ws is not None and not ws.closed:
            await ws.close()
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        self._fail_waiters("EXCHANGE_STOPPED")
        self._relay_reset()
        if self._routes_supported:
            self._routes_stale = True

    def status(self) -> dict[str, Any]:
        config = self._config
        connected = bool(self._ready_event.is_set())
        return {
            "ok": True,
            "enabled": bool(config and config.enabled),
            "connected": connected,
            "state": (
                "ready"
                if connected
                else ("disconnected" if config and config.enabled else "disabled")
            ),
            "authority_id": config.authority_id if config else None,
            "registered_instance_id": (
                config.registered_instance_id if config else None
            ),
            "instance_alias": config.instance_alias if config else None,
            "published_agents": sorted(self._published_agents),
            "endpoint": str(config.url) if config and config.url else None,
            "instance_address": str(
                (self._welcome or {}).get("instance_address") or ""
            ) or None,
            "connection_epoch": (
                str((self._welcome or {}).get("epoch") or "") or None
            ),
            "connected_at": self._connected_at,
            "last_error_code": self._last_error_code,
            "capabilities": sorted(self._negotiated_capabilities),
            "client_capabilities": list(CAPABILITIES),
            "authorized_routes_supported": self._routes_supported,
            "authorized_routes": [
                {
                    "to": dict(item["to"]),
                    "message_kinds": list(item["message_kinds"]),
                    "available": bool(item["available"]),
                }
                for item in self._authorized_routes
            ],
            "routes_grant_revision": self._routes_grant_revision,
            "routes_refreshed_at": self._routes_refreshed_at,
            "routes_observed_at": self._routes_observed_at,
            "routes_stale": bool(self._routes_stale or (
                not connected and self._authorized_routes
            )),
            "relay_stream_supported": bool(self._relay_supported),
        }

    async def _run_forever(self) -> None:
        delay = 0.5
        while not self._stop_event.is_set():
            try:
                await self._connect_once()
                delay = 0.5
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._last_error_code = self._safe_error_code(exc)
                cause = exc.__cause__ or exc
                socket_error = getattr(cause, "os_error", None) or cause
                logger.warning(
                    "Exchange connection ended (%s) phase=%s error_type=%s cause_type=%s "
                    "errno=%s winerror=%s http_status=%s ws_close_code=%s",
                    self._last_error_code, self._connection_phase, type(exc).__name__,
                    type(cause).__name__, getattr(socket_error, "errno", None),
                    getattr(socket_error, "winerror", None), getattr(cause, "status", None),
                    getattr(self._ws, "close_code", None),
                )
            finally:
                self._ready_ws = None
                self._ready_event.clear()
                self._ws = None
                self._welcome = None
                self._connected_at = None
                self._published_agents.clear()
                self._negotiated_capabilities.clear()
                self._relay_reset()
                if self.connectivity is not None:
                    self.connectivity.disconnect()
                for waiter in self._coordination_waiters.values():
                    if not waiter.done():
                        waiter.set_result(None)
                self._coordination_waiters.clear()
                if self._routes_supported:
                    self._routes_stale = True
                self._fail_waiters("EXCHANGE_RECONNECTING")
            if self._stop_event.is_set():
                break
            jitter = self._random.uniform(0.0, min(1.0, delay / 2))
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=min(300.0, delay + jitter),
                )
            except asyncio.TimeoutError:
                pass
            delay = min(300.0, delay * 2)

    @staticmethod
    def _safe_error_code(exc: Exception) -> str:
        code = getattr(exc, "code", None)
        if isinstance(code, str) and code:
            return code[:64]
        if isinstance(exc, asyncio.TimeoutError):
            return "TIMEOUT"
        if isinstance(exc, aiohttp.ClientConnectorCertificateError):
            return "TLS_CERTIFICATE_REJECTED"
        if isinstance(exc, aiohttp.ClientError):
            return "CONNECTION_FAILED"
        return type(exc).__name__.upper()[:64]

    def _current_config_and_token(self) -> tuple[ExchangeConfig, str]:
        config = load_exchange_config(self.hashi_root)
        if not config.enabled:
            raise ExchangeTransportError("EXCHANGE_DISABLED")
        token = load_exchange_credential(self.hashi_root, config)
        return config, token

    @staticmethod
    async def _reject_redirect(_session, _context, _params) -> None:
        raise ExchangeTransportError("REDIRECT_REJECTED")

    async def _connect_once(self) -> None:
        self._connection_phase = "configuration"
        config, credential = self._current_config_and_token()
        if (
            self._config is not None
            and config.connection_fingerprint()
            != self._config.connection_fingerprint()
        ):
            self._clear_authorized_routes()
            if self.connectivity is not None:
                self.connectivity.configure(())
        self._config = config
        if self.connectivity is not None:
            self.connectivity.configure(config.connectivity_peers)
        wants_coordination = bool(self.connectivity is not None and self.connectivity.peers)
        credential_digest = hashlib.sha256(credential.encode("utf-8")).hexdigest()
        timeout = aiohttp.ClientTimeout(total=None, connect=10, sock_connect=10)
        headers = {"Authorization": f"Bearer {credential}"}
        trace_config = aiohttp.TraceConfig()
        trace_config.on_request_redirect.append(self._reject_redirect)
        async with aiohttp.ClientSession(
            timeout=timeout,
            trace_configs=[trace_config],
        ) as session:
            self._connection_phase = "websocket_upgrade"
            async with session.ws_connect(
                str(config.url),
                headers=headers,
                protocols=(SUBPROTOCOL,),
                autoping=True,
                heartbeat=WSS_HEARTBEAT_SECONDS,
                autoclose=True,
                max_msg_size=65536,
            ) as ws:
                self._connection_phase = "hello"
                if ws.protocol != SUBPROTOCOL:
                    raise ExchangeTransportError("SUBPROTOCOL_REJECTED")
                self._ws = ws
                await self._send_frame(
                    ws,
                    hello_frame(
                        connectivity=wants_coordination,
                        relay=bool(config.connectivity_peers),
                    ),
                )
                welcome = await asyncio.wait_for(self._receive_frame(ws), timeout=5)
                if welcome.get("type") != "welcome":
                    raise ExchangeTransportError("WELCOME_REQUIRED")
                self._validate_welcome(config, welcome)
                negotiated = {
                    str(value) for value in welcome.get("capabilities") or []
                }
                self._negotiated_capabilities = negotiated
                # The server may advertise either spelling of the relay
                # capability; both negotiate the same channel.
                self._relay_supported = bool(
                    RELAY_CAPABILITY_ALIASES & negotiated
                ) and bool(config.connectivity_peers)
                self._relay_denied_peers.clear()
                if AUTHORIZED_ROUTES_CAPABILITY in negotiated:
                    self._routes_supported = True
                    self._routes_stale = True
                else:
                    self._clear_authorized_routes(supported=False)
                records = published_agent_records(self.hashi_root, config)
                coordinating = wants_coordination and CONNECTIVITY_CAPABILITY in negotiated
                self._hchat_available = set(REQUIRED_CAPABILITIES) <= negotiated and (
                    bool(records) or not coordinating
                )
                if not self._hchat_available and not coordinating:
                    raise ExchangeTransportError("UNSUPPORTED_CAPABILITY")
                early_connectivity = []
                if self._hchat_available:
                    max_agents = int(
                        (welcome.get("limits") or {}).get(
                            "max_published_agents",
                            0,
                        )
                    )
                    if len(records) > max_agents:
                        raise ExchangeTransportError("PUBLISH_LIMIT_EXCEEDED")
                    self._connection_phase = "publish"
                    self._publication_revision = 1
                    request_id = self._new_id("pub")
                    await self._send_frame(
                        ws,
                        publish_frame(
                            request_id=request_id,
                            revision=self._publication_revision,
                            agents=records,
                        ),
                    )
                    async with asyncio.timeout(5):
                        while True:
                            published = await self._receive_frame(ws)
                            if not coordinating or published.get("type") != "connectivity_delivery":
                                break
                            if len(early_connectivity) >= 8:
                                raise ExchangeTransportError("LOCAL_BACKPRESSURE")
                            early_connectivity.append(published)
                    if (
                        published.get("type") != "published"
                        or published.get("request_id") != request_id
                        or published.get("revision") != self._publication_revision
                    ):
                        raise ExchangeTransportError("PUBLISH_REJECTED")
                else:
                    records = []
                    self._clear_authorized_routes(supported=False)
                self._connection_phase = "stream"
                self._welcome = welcome
                self._config = config
                self._credential_digest = credential_digest
                self._published_records = records
                self._published_agents = {
                    str(item["agent_id"]) for item in records
                }
                self._connected_at = self.clock()
                self._last_error_code = None
                if self._hchat_available:
                    self._ready_ws = ws
                    self._ready_event.set()

                delivery_queue: asyncio.Queue = asyncio.Queue(maxsize=100)
                connectivity_queue = asyncio.Queue(maxsize=32) if coordinating else None
                if connectivity_queue is not None:
                    self.connectivity.connected = True
                    for frame in early_connectivity:
                        connectivity_queue.put_nowait(frame)
                reader = asyncio.create_task(
                    self._reader_loop(ws, delivery_queue, connectivity_queue),
                    name="hashi-exchange-reader",
                )
                worker = asyncio.create_task(
                    self._delivery_loop(ws, delivery_queue),
                    name="hashi-exchange-delivery",
                )
                watcher = asyncio.create_task(
                    self._publication_loop(ws),
                    name="hashi-exchange-publication",
                )
                recovery = None
                tasks = {reader, worker, watcher}
                if self._hchat_available:
                    recovery = asyncio.create_task(self._recover_outbox(ws), name="hashi-exchange-outbox-recovery")
                    tasks.add(recovery)
                if connectivity_queue is not None:
                    async def transmit(peer, event, content, *, in_reply_to=None):
                        return await self._send_connectivity(ws, peer, event, content, in_reply_to=in_reply_to)

                    tasks.add(asyncio.create_task(self._connectivity_loop(ws, connectivity_queue, transmit)))
                    tasks.add(asyncio.create_task(self.connectivity.announce(transmit)))
                if self._hchat_available and AUTHORIZED_ROUTES_CAPABILITY in negotiated:
                    tasks.add(asyncio.create_task(
                        self._authorized_routes_loop(ws),
                        name="hashi-exchange-authorized-routes",
                    ))
                try:
                    watched = set(tasks)
                    while watched:
                        done, watched = await asyncio.wait(
                            watched,
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        recovery_finished = recovery in done
                        if recovery_finished:
                            recovery.result()
                            done.remove(recovery)
                            if not done:
                                continue
                        for task in done:
                            task.result()
                        raise ExchangeTransportError(
                            "CONNECTION_CLOSED",
                            retryable=True,
                        )
                finally:
                    if coordinating:
                        self.connectivity.disconnect()
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(
                        *tasks, return_exceptions=True
                    )

    def _validate_welcome(
        self,
        config: ExchangeConfig,
        welcome: Mapping[str, Any],
    ) -> None:
        try:
            instance = PublicAddress.parse(
                f"x@{str(welcome.get('instance_address') or '')}"
            )
        except ValueError as exc:
            raise ExchangeTransportError("WELCOME_IDENTITY_MISMATCH") from exc
        if (
            welcome.get("authority_id") != config.authority_id
            or welcome.get("registered_instance_id")
            != config.registered_instance_id
            or instance.instance_alias != config.instance_alias
            or parse_timestamp(welcome.get("lease_expires_at")) <= self.clock()
        ):
            raise ExchangeTransportError("WELCOME_IDENTITY_MISMATCH")

    @staticmethod
    def _new_id(prefix: str) -> str:
        return f"{prefix}_{uuid.uuid4().hex}"

    async def _receive_frame(
        self,
        ws: aiohttp.ClientWebSocketResponse,
    ) -> dict[str, Any]:
        message = await ws.receive()
        if message.type == aiohttp.WSMsgType.TEXT:
            return decode_server_frame(
                message.data, allow_coordination_only=bool(
                    self.connectivity is not None and self.connectivity.peers
                ),
            )
        if message.type in {
            aiohttp.WSMsgType.CLOSE,
            aiohttp.WSMsgType.CLOSED,
            aiohttp.WSMsgType.CLOSING,
        }:
            raise ExchangeTransportError("CONNECTION_CLOSED", retryable=True)
        if message.type == aiohttp.WSMsgType.ERROR:
            raise ExchangeTransportError("CONNECTION_FAILED", retryable=True) from ws.exception()
        raise ExchangeTransportError("BINARY_FRAME_REJECTED")

    async def _send_frame(
        self,
        ws: aiohttp.ClientWebSocketResponse,
        frame: Mapping[str, Any],
    ) -> None:
        if ws.closed or ws is not self._ws:
            raise ExchangeTransportError("STALE_CONNECTION", retryable=True)
        raw = canonical_json(dict(frame)).decode("ascii")
        async with self._write_lock:
            await ws.send_str(raw)

    async def _reader_loop(
        self,
        ws: aiohttp.ClientWebSocketResponse,
        delivery_queue: asyncio.Queue,
        connectivity_queue: asyncio.Queue | None = None,
    ) -> None:
        while not ws.closed:
            frame = await self._receive_frame(ws)
            kind = frame["type"]
            if kind.startswith("relay_") or (
                kind == "error"
                and (
                    str(frame.get("stream_id") or "")
                    or str(frame.get("request_id") or "") in self._relay_open_requests
                )
            ):
                await self._handle_relay_frame(frame)
                continue
            if kind == "connectivity_delivery":
                if connectivity_queue is None:
                    raise ExchangeTransportError("UNEXPECTED_SERVER_FRAME")
                try:
                    connectivity_queue.put_nowait(frame)
                except asyncio.QueueFull as exc:
                    raise ExchangeTransportError("LOCAL_BACKPRESSURE") from exc
                continue
            if kind == "connectivity_receipt":
                waiter = self._coordination_waiters.get(frame["message_id"])
                if waiter is not None and not waiter.done():
                    waiter.set_result(frame)
                continue
            if kind == "delivery":
                if not self._hchat_available:
                    raise ExchangeTransportError("UNEXPECTED_SERVER_FRAME")
                self._validate_delivery_binding(frame)
                try:
                    delivery_queue.put_nowait(frame)
                except asyncio.QueueFull as exc:
                    await ws.close(code=1013)
                    raise ExchangeTransportError("LOCAL_BACKPRESSURE") from exc
                continue
            if kind in {"resolved", "published", "authorized_routes"}:
                request_id = str(frame.get("request_id") or "")
                waiter = self._request_waiters.pop(request_id, None)
                if waiter is not None and not waiter.done():
                    waiter.set_result(frame)
                continue
            if kind == "receipt":
                message_id = str(frame.get("message_id") or "")
                status = str(frame.get("status") or "")
                code = str(frame.get("code") or "") or None
                if self.outbox.get(message_id) is not None:
                    self.outbox.set_state(message_id, status, code=code)
                request_id = str(frame.get("request_id") or "")
                waiter = (
                    self._request_waiters.pop(request_id, None)
                    if request_id
                    else self._receipt_waiters.pop(message_id, None)
                )
                if waiter is not None and not waiter.done():
                    waiter.set_result(frame)
                continue
            if kind == "error":
                error = ExchangeTransportError(
                    str(frame.get("code") or "EXCHANGE_ERROR"),
                    retryable=bool(frame.get("retryable")),
                )
                request_id = str(frame.get("request_id") or "")
                message_id = str(frame.get("message_id") or "")
                waiter = self._coordination_waiters.get(message_id)
                if waiter is not None:
                    if not waiter.done():
                        waiter.set_result(None)
                    continue
                if request_id:
                    waiter = self._request_waiters.pop(request_id, None)
                if waiter is None and message_id:
                    waiter = self._receipt_waiters.pop(message_id, None)
                if waiter is not None and not waiter.done():
                    waiter.set_exception(error)
                    continue
                if error.code in {
                    "AUTH_FAILED",
                    "LEASE_EXPIRED",
                    "UNSUPPORTED_VERSION",
                    "UNSUPPORTED_CAPABILITY",
                }:
                    raise error
                logger.warning("Exchange rejected an uncorrelated frame (%s)", error.code)
                continue
            raise ExchangeTransportError("UNEXPECTED_SERVER_FRAME")

    def coordination_configuration_matches(self, config):
        return bool(self.connectivity and self.connectivity.connected and self._config
                    and config.connection_fingerprint() == self._config.connection_fingerprint())

    async def _send_connectivity(self, ws, peer, event, content, *, in_reply_to=None):
        if not self.connectivity.connected or ws is not self._ws:
            return None
        message_id = self._new_id("conn")
        now = self.clock()
        waiter = asyncio.get_running_loop().create_future()
        self._coordination_waiters[message_id] = waiter
        try:
            await self._send_frame(ws, {
                "v": 1, "type": "connectivity_send", "message_id": message_id,
                "to_instance": peer.registered_instance_id,
                "created_at": utc_timestamp(now), "expires_at": utc_timestamp(now + 120),
                "event": event, "in_reply_to": in_reply_to, "content": content,
            })
            receipt = await asyncio.wait_for(waiter, timeout=5)
            if receipt and receipt.get("status") in {"accepted", "delivered"}:
                return message_id
            return None
        except (TimeoutError, ExchangeTransportError):
            return None
        finally:
            self._coordination_waiters.pop(message_id, None)

    async def _connectivity_loop(self, ws, queue, transmit):
        while not ws.closed:
            frame = await queue.get()
            welcome = self._welcome
            admitted = self.connectivity.admit(frame, welcome) if welcome else None
            ack = {"v": 1, "type": "connectivity_ack", "message_id": frame["message_id"],
                   "delivery_id": frame["delivery_id"]}
            if admitted is None:
                await self._send_frame(ws, {**ack, "status": "rejected", "code": "PERMISSION_DENIED"})
                continue
            state, fresh = admitted
            await self._send_frame(ws, {**ack, "status": "delivered"})
            if fresh:
                try:
                    await self.connectivity.handle(state, frame, transmit)
                except (OSError, ValueError, RuntimeError, TimeoutError) as exc:
                    state.recovery = "unverified"
                    logger.warning("Exchange coordination failed (%s)", type(exc).__name__)

    def _validate_delivery_binding(self, delivery: Mapping[str, Any]) -> None:
        config = self._config
        welcome = self._welcome
        if config is None or welcome is None:
            raise ExchangeTransportError("STALE_CONNECTION")
        validate_delivery_deadline(delivery, now=self.clock())
        sender = ExchangeAddress.from_mapping(delivery["sender"])
        recipient = ExchangeAddress.from_mapping(delivery["recipient"])
        welcome_instance = PublicAddress.parse(
            f"x@{welcome['instance_address']}"
        )
        if (
            sender.authority_id != config.authority_id
            or recipient.authority_id != config.authority_id
            or recipient.actor_id != welcome["actor_id"]
            or recipient.registered_instance_id
            != config.registered_instance_id
            or recipient.public_address.instance_address
            != welcome_instance.instance_address
            or delivery["recipient_epoch"] != welcome["epoch"]
            or recipient.agent_id not in self._published_agents
        ):
            raise ExchangeTransportError("RECIPIENT_BINDING_MISMATCH")

    async def _delivery_loop(
        self,
        ws: aiohttp.ClientWebSocketResponse,
        queue: asyncio.Queue,
    ) -> None:
        while not ws.closed:
            delivery = await queue.get()
            try:
                await self._accept_ack_schedule(ws, delivery)
            finally:
                queue.task_done()

    async def _accept_ack_schedule(
        self,
        ws: aiohttp.ClientWebSocketResponse,
        delivery: Mapping[str, Any],
    ) -> None:
        generation = self._run_generation
        welcome = self._welcome
        if welcome is None:
            raise ExchangeTransportError("STALE_CONNECTION")
        prompt = render_exchange_hchat_prompt(delivery)
        claims = build_exchange_ingress_claims(
            delivery=delivery,
            welcome=welcome,
        )
        evidence = seal_connector_evidence(
            self.hashi_root,
            claims=claims,
            prompt=prompt,
        )
        if evidence is None:
            raise ExchangeTransportError("LOCAL_INGRESS_AUTH_UNAVAILABLE")
        status, result = await self._post_ingress(
            "/api/bridge/exchange/accept",
            prompt=prompt,
            evidence=evidence,
        )
        if status >= 500:
            await ws.close(code=1011)
            raise ExchangeTransportError("LOCAL_INGRESS_UNAVAILABLE", retryable=True)
        if status >= 400 or not result.get("ok"):
            remote_code = str(result.get("code") or "")
            ack_code = (
                "PRIVATE_AUTH_FAILED"
                if remote_code == "PRIVATE_AUTH_FAILED"
                else (
                    "PERMISSION_DENIED"
                    if status in {401, 403, 404}
                    else "INVALID_MESSAGE"
                )
            )
            await self._send_frame(
                ws,
                ack_frame(
                    delivery_id=str(delivery["delivery_id"]),
                    message_id=str(delivery["message_id"]),
                    status="rejected",
                    code=ack_code,
                ),
            )
            return
        # The inbox transaction is durable at this point.  ACK precedes PAO
        # scheduling by contract.
        await self._send_frame(
            ws,
            ack_frame(
                delivery_id=str(delivery["delivery_id"]),
                message_id=str(delivery["message_id"]),
                status="delivered",
            ),
        )
        # Scheduling is detached from the receive loop.  The inbox row is
        # durable and ACKed at this point, so a slow (or hung) schedule answer
        # must not delay the accept and ACK of the next delivery queued on this
        # same connection; Workbench owns recovery for an ACKed-unscheduled row.
        if (
            generation != self._run_generation
            or self._stop_event.is_set()
            or len(_SCHEDULE_TASKS) >= SCHEDULE_CONCURRENCY
        ):
            return
        task = asyncio.create_task(
            self._schedule_acked(
                prompt=prompt,
                evidence=evidence,
                generation=generation,
            )
        )
        _SCHEDULE_TASKS.add(task)
        self._schedule_tasks.add(task)
        task.add_done_callback(_SCHEDULE_TASKS.discard)
        task.add_done_callback(self._schedule_tasks.discard)

    async def _schedule_acked(
        self,
        *,
        prompt: str,
        evidence: Mapping[str, Any],
        generation: int | None = None,
    ) -> None:
        # A task queued on the slot semaphore must not start work after the
        # transport was stopped: the row is durable and ACKed, so leaving it
        # ``accepted`` is correct and recovery will retry it on the next run.
        # The run generation separates a real stop from a later start(), which
        # clears the same event; the flag alone would let stale waiters resume.
        wanted = self._run_generation if generation is None else generation
        if self._stop_event.is_set() or wanted != self._run_generation:
            return
        async with _schedule_slots():
            if self._stop_event.is_set() or wanted != self._run_generation:
                return
            await self._schedule_acked_slot(prompt=prompt, evidence=evidence)

    async def _schedule_acked_slot(
        self,
        *,
        prompt: str,
        evidence: Mapping[str, Any],
    ) -> None:
        try:
            schedule_status, schedule = await self._post_ingress(
                "/api/bridge/exchange/schedule",
                prompt=prompt,
                evidence=evidence,
                timeout_total=SCHEDULE_INGRESS_TIMEOUT_SECONDS,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # transport went away mid-restart
            logger.warning(
                "Exchange inbox scheduling deferred (%s)", type(exc).__name__
            )
            return
        if schedule_status >= 400 or not schedule.get("ok"):
            # Workbench owns a periodic recovery loop for this already-ACKed
            # accepted row.  Never ask Exchange to create a second delivery.
            logger.warning(
                "Exchange inbox scheduling deferred (%s)",
                str(schedule.get("code") or f"HTTP_{schedule_status}")[:64],
            )

    async def _post_ingress(
        self,
        path: str,
        *,
        prompt: str,
        evidence: Mapping[str, Any],
        timeout_total: float = LOCAL_INGRESS_TIMEOUT_SECONDS,
    ) -> tuple[int, dict[str, Any]]:
        payload = {
            "prompt": prompt,
            "connector_evidence": dict(evidence),
        }
        timeout = aiohttp.ClientTimeout(total=timeout_total)
        last_status = 503
        async with aiohttp.ClientSession(timeout=timeout) as session:
            for host in local_http_hosts():
                url = local_http_url(self.workbench_port, path, host=host)
                try:
                    async with session.post(url, json=payload) as response:
                        last_status = int(response.status)
                        value = await response.json(content_type=None)
                        if isinstance(value, dict):
                            return last_status, value
                        return 502, {
                            "ok": False,
                            "code": "INVALID_WORKBENCH_RESPONSE",
                        }
                except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
                    continue
        return last_status, {
            "ok": False,
            "code": "LOCAL_INGRESS_UNAVAILABLE",
        }

    async def _publication_loop(
        self,
        ws: aiohttp.ClientWebSocketResponse,
    ) -> None:
        while not ws.closed:
            await asyncio.sleep(1)
            now = self.clock()
            if now - self._last_outbox_purge >= 60:
                await asyncio.to_thread(self.outbox.purge, now=now)
                self._last_outbox_purge = now
            config, credential = self._current_config_and_token()
            if (
                self._config is None
                or config.connection_fingerprint()
                != self._config.connection_fingerprint()
                or hashlib.sha256(credential.encode("utf-8")).hexdigest()
                != self._credential_digest
            ):
                await ws.close(code=1000)
                return
            records = published_agent_records(self.hashi_root, config)
            if not self._hchat_available:
                if records and set(REQUIRED_CAPABILITIES) <= self._negotiated_capabilities:
                    await ws.close(code=1000)
                    return
                continue
            if records == self._published_records:
                continue
            self._publication_revision += 1
            request_id = self._new_id("pub")
            waiter = self._new_request_waiter(request_id)
            try:
                await self._send_frame(
                    ws,
                    publish_frame(
                        request_id=request_id,
                        revision=self._publication_revision,
                        agents=records,
                    ),
                )
                response = await asyncio.wait_for(waiter, timeout=5)
            finally:
                if self._request_waiters.get(request_id) is waiter:
                    self._request_waiters.pop(request_id, None)
            if (
                response.get("type") != "published"
                or response.get("revision") != self._publication_revision
            ):
                raise ExchangeTransportError("PUBLISH_REJECTED")
            self._published_records = records
            self._published_agents = {
                str(item["agent_id"]) for item in records
            }
            if AUTHORIZED_ROUTES_CAPABILITY in self._negotiated_capabilities:
                await self._refresh_authorized_routes(ws)

    def _clear_authorized_routes(self, *, supported: bool | None = None) -> None:
        self._authorized_routes = []
        self._routes_grant_revision = None
        self._routes_refreshed_at = None
        self._routes_observed_at = None
        self._routes_stale = False
        self._routes_supported = supported

    async def _refresh_authorized_routes(
        self, ws: aiohttp.ClientWebSocketResponse
    ) -> None:
        if AUTHORIZED_ROUTES_CAPABILITY not in self._negotiated_capabilities:
            return
        request_id = self._new_id("routes")
        waiter = self._new_request_waiter(request_id)
        try:
            await self._send_frame(ws, routes_frame(request_id=request_id))
            response = await asyncio.wait_for(waiter, timeout=5)
        finally:
            if self._request_waiters.get(request_id) is waiter:
                self._request_waiters.pop(request_id, None)
        if response.get("type") != "authorized_routes":
            raise ExchangeTransportError("AUTHORIZED_ROUTES_REJECTED")
        self._authorized_routes = [
            {
                "to": dict(item["to"]),
                "message_kinds": list(item["message_kinds"]),
                "available": bool(item["available"]),
            }
            for item in response["routes"]
        ]
        self._routes_grant_revision = int(response["grant_revision"])
        self._routes_refreshed_at = str(response["refreshed_at"])
        self._routes_observed_at = self.clock()
        self._routes_stale = False
        self._routes_supported = True

    async def _authorized_routes_loop(
        self, ws: aiohttp.ClientWebSocketResponse
    ) -> None:
        while not ws.closed:
            await self._refresh_authorized_routes(ws)
            await asyncio.sleep(5)

    def _new_request_waiter(self, request_id: str) -> asyncio.Future:
        if request_id in self._request_waiters:
            raise ExchangeTransportError(
                "REQUEST_IN_FLIGHT",
                retryable=True,
            )
        loop = asyncio.get_running_loop()
        waiter = loop.create_future()
        self._request_waiters[request_id] = waiter
        return waiter

    def _new_receipt_waiter(self, message_id: str) -> asyncio.Future:
        if message_id in self._receipt_waiters:
            raise ExchangeTransportError(
                "MESSAGE_IN_FLIGHT",
                retryable=True,
            )
        loop = asyncio.get_running_loop()
        waiter = loop.create_future()
        self._receipt_waiters[message_id] = waiter
        return waiter

    def _socket_published(self, ws) -> bool:
        """True only for an open socket whose own publish confirmation landed."""
        return (
            ws is not None
            and not getattr(ws, "closed", True)
            and self._ready_ws is ws
            and self._ready_event.is_set()
        )

    async def _wait_published(self, timeout: float):
        """Wait for the current connection to finish hello/welcome/publish."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(timeout, 0.0)
        while True:
            if self._socket_published(self._ws):
                return self._ws
            if loop.time() >= deadline:
                return None
            await asyncio.sleep(0.05)

    async def _ws_for_send(self, timeout: float | None = None):
        """Return a socket that finished its handshake and publish confirmation.

        A 1006 close leaves the ready flag set until the disconnect handler runs,
        and a freshly upgraded socket is visible before hello/welcome/publish
        complete.  Both are settled here: the caller only gets a socket whose
        readiness belongs to it, and an Exchange that is not enabled keeps its
        own EXCHANGE_DISABLED answer instead of a retryable outage.
        """
        if self._socket_published(self._ws):
            return self._ws
        config = self._config or load_exchange_config(self.hashi_root)
        if not config.enabled:
            raise ExchangeTransportError("EXCHANGE_DISABLED")
        return await self._wait_published(
            RECONNECT_GRACE_SECONDS if timeout is None else timeout
        )

    async def _wait_ready(self, timeout: float = 10) -> None:
        if self._config is None or not self._config.enabled:
            raise ExchangeTransportError("EXCHANGE_DISABLED")
        try:
            await asyncio.wait_for(self._ready_event.wait(), timeout=timeout)
        except asyncio.TimeoutError as exc:
            raise ExchangeTransportError(
                "EXCHANGE_UNAVAILABLE", retryable=True
            ) from exc

    async def send_message(
        self,
        *,
        from_agent: str,
        to_address: str,
        text: str,
        message_id: str | None = None,
        originated_at: str | None = None,
        idempotency_key: str | None = None,
        conversation_id: str | None = None,
        message_type: str = "agent_message",
        in_reply_to: str | None = None,
        expires_in_seconds: int = 600,
        authorization_resources: list[str] | None = None,
        private_authorization_proofs: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        if not self._hchat_available:
            raise ExchangeTransportError("UNSUPPORTED_CAPABILITY")
        if authorization_resources or private_authorization_proofs:
            raise ExchangeTransportError("UNSUPPORTED_CAPABILITY")
        destination = PublicAddress.parse(to_address)
        ws = await self._ws_for_send()
        if ws is None or ws.closed:
            raise ExchangeTransportError("EXCHANGE_UNAVAILABLE", retryable=True)
        normalized_sender = str(from_agent or "").strip().lower()
        if normalized_sender not in self._published_agents:
            raise ExchangeTransportError("SENDER_NOT_PUBLISHED")
        stable_message_id = str(message_id or self._new_id("msg"))
        stable_idempotency_key = str(
            idempotency_key or f"hchat:{stable_message_id}"
        )
        if stable_idempotency_key != f"hchat:{stable_message_id}":
            raise ExchangeTransportError("INVALID_MESSAGE")
        origin_timestamp = None
        normalized_originated_at = None
        if originated_at:
            try:
                origin_timestamp = parse_timestamp(originated_at)
            except ValueError as exc:
                raise ExchangeTransportError("INVALID_MESSAGE") from exc
            normalized_originated_at = utc_timestamp(origin_timestamp)
        if message_id:
            existing = self.outbox.get(stable_message_id)
            if existing is not None:
                self._validate_exact_retry(
                    existing,
                    from_agent=normalized_sender,
                    destination=destination,
                    text=str(text),
                    conversation_id=conversation_id,
                    message_type=message_type,
                    in_reply_to=in_reply_to,
                    originated_at=normalized_originated_at,
                )
                return await self._transmit_record(
                    ws,
                    existing,
                    replayed=True,
                )
        if origin_timestamp is None or normalized_originated_at is None:
            raise ExchangeTransportError("INVALID_MESSAGE")
        resolve_id = self._new_id("resolve")
        resolve_waiter = self._new_request_waiter(resolve_id)
        try:
            await self._send_frame(
                ws,
                resolve_frame(
                    request_id=resolve_id,
                    from_agent=normalized_sender,
                    address=destination.canonical,
                ),
            )
            resolved = await asyncio.wait_for(resolve_waiter, timeout=10)
        finally:
            if self._request_waiters.get(resolve_id) is resolve_waiter:
                self._request_waiters.pop(resolve_id, None)
        target = resolved.get("to")
        if not isinstance(target, Mapping):
            raise ExchangeTransportError("RESOLVE_REJECTED")
        now = self.clock()
        lifetime = max(1, min(int(expires_in_seconds), 600))
        if now >= origin_timestamp + lifetime:
            raise ExchangeTransportError("MESSAGE_EXPIRED")
        outbound = send_frame(
            message_id=stable_message_id,
            conversation_id=conversation_id or self._new_id("conv"),
            from_agent=normalized_sender,
            to=target,
            created_at=normalized_originated_at,
            expires_at=utc_timestamp(origin_timestamp + lifetime),
            message_type=message_type,
            in_reply_to=in_reply_to,
            text=str(text),
        )
        try:
            record = self.outbox.put(outbound)
        except ExchangeOutboxConflict as exc:
            raise ExchangeTransportError("IDEMPOTENCY_CONFLICT") from exc
        return await self._transmit_record(
            ws,
            record,
            replayed=record.replayed,
        )

    @staticmethod
    def _validate_exact_retry(
        record: OutboxRecord,
        *,
        from_agent: str,
        destination: PublicAddress,
        text: str,
        conversation_id: str | None,
        message_type: str,
        in_reply_to: str | None,
        originated_at: str | None,
    ) -> None:
        frame = record.frame
        content = frame.get("content")
        if (
            record.from_agent != from_agent
            or record.to_address != destination.canonical
            or (
                conversation_id is not None
                and record.conversation_id != str(conversation_id)
            )
            or frame.get("message_type") != message_type
            or frame.get("in_reply_to") != in_reply_to
            or frame.get("created_at") != originated_at
            or not isinstance(content, Mapping)
            or content.get("text") != text
        ):
            raise ExchangeTransportError("IDEMPOTENCY_CONFLICT")

    async def _transmit_record(
        self,
        ws: aiohttp.ClientWebSocketResponse,
        record: OutboxRecord,
        *,
        replayed: bool,
    ) -> dict[str, Any]:
        if record.state in {"delivered", "rejected"}:
            return {
                "ok": record.state == "delivered",
                "state": record.state,
                "message_id": record.message_id,
                "conversation_id": record.conversation_id,
                "replayed": replayed,
                "code": record.code,
            }
        if record.expires_at <= self.clock() or record.state == "expired":
            self.outbox.set_state(
                record.message_id,
                "expired",
                code="MESSAGE_EXPIRED",
            )
            return {
                "ok": False,
                "state": "expired",
                "message_id": record.message_id,
                "conversation_id": record.conversation_id,
                "replayed": replayed,
                "code": "MESSAGE_EXPIRED",
            }
        negotiated_limit = int(
            ((self._welcome or {}).get("limits") or {}).get(
                "max_message_bytes",
                MAX_FRAME_BYTES,
            )
        )
        if len(canonical_json(record.frame)) > negotiated_limit:
            self.outbox.set_state(
                record.message_id,
                "rejected",
                code="PAYLOAD_TOO_LARGE",
            )
            return {
                "ok": False,
                "state": "rejected",
                "message_id": record.message_id,
                "conversation_id": record.conversation_id,
                "replayed": replayed,
                "code": "PAYLOAD_TOO_LARGE",
            }
        receipt_waiter = self._new_receipt_waiter(record.message_id)
        try:
            self.outbox.set_state(record.message_id, "sending")
            await self._send_frame(ws, record.frame)
            receipt = await asyncio.wait_for(receipt_waiter, timeout=10)
        except asyncio.TimeoutError:
            self.outbox.set_state(
                record.message_id,
                "delivery_unknown",
                code="RECEIPT_TIMEOUT",
            )
            return {
                "ok": False,
                "state": "delivery_unknown",
                "message_id": record.message_id,
                "conversation_id": record.conversation_id,
                "replayed": replayed,
                "retryable": True,
            }
        except ExchangeTransportError as exc:
            self.outbox.set_state(
                record.message_id,
                "delivery_unknown" if exc.retryable else "rejected",
                code=exc.code,
            )
            raise
        except Exception:
            self.outbox.set_state(
                record.message_id,
                "delivery_unknown",
                code="CONNECTION_FAILED",
            )
            raise
        finally:
            if self._receipt_waiters.get(record.message_id) is receipt_waiter:
                self._receipt_waiters.pop(record.message_id, None)
        state = str(receipt.get("status") or "unknown")
        return {
            "ok": state in {"accepted", "delivered"},
            "state": state,
            "message_id": record.message_id,
            "conversation_id": record.conversation_id,
            "replayed": replayed,
            "code": receipt.get("code"),
            "retryable": state in {"delivery_unknown", "unknown"},
        }

    async def _recover_outbox(
        self,
        ws: aiohttp.ClientWebSocketResponse,
    ) -> None:
        for record in await asyncio.to_thread(self.outbox.pending, now=self.clock()):
            if ws.closed:
                return
            if record.from_agent not in self._published_agents:
                self.outbox.set_state(
                    record.message_id,
                    "rejected",
                    code="SENDER_NOT_PUBLISHED",
                )
                continue
            try:
                await self._transmit_record(
                    ws,
                    record,
                    replayed=True,
                )
            except ExchangeTransportError as exc:
                if exc.retryable:
                    raise
                logger.warning(
                    "Exchange outbox retry rejected (%s)",
                    exc.code,
                )
        await asyncio.to_thread(self.outbox.purge, now=self.clock())

    # -- Exchange relay streams -----------------------------------------

    def set_relay_request_handler(self, handler) -> None:
        """Register what answers an inbound relayed gateway request."""
        self._relay_request_handler = handler if callable(handler) else None

    def _relay_peer(self, target_instance: str):
        config = self._config
        if config is None:
            return None
        wanted = str(target_instance or "").strip().upper()
        for peer in config.connectivity_peers:
            if peer.remote_instance_id.upper() == wanted:
                return peer
        return None

    def relay_state_for(self, peer_instance_id: str) -> str:
        """Whether the Exchange relay channel can carry this peer right now.

        The connectivity directory exposes this to Workbench as ``peer.route``.
        Positive evidence only: an open Exchange socket, the negotiated relay
        capability, a configured peer and no observed grant refusal.
        """
        if not self._relay_supported:
            return "unavailable"
        ws = self._ws
        if ws is None or ws.closed:
            return "unavailable"
        peer = self._relay_peer(peer_instance_id)
        if peer is None:
            return "unavailable"
        if peer.registered_instance_id in self._relay_denied_peers:
            return "unavailable"
        return "ok"

    @staticmethod
    def _relay_wire_frame(frame: Mapping[str, Any]) -> dict[str, Any]:
        # Exchange v1 validates relay_close strictly as {stream_id}; the local
        # diagnostic reason must not make the server reject the close frame.
        if frame.get("type") == "relay_close":
            return {key: value for key, value in frame.items() if key != "reason"}
        return dict(frame)

    async def _relay_send_frame(self, frame: Mapping[str, Any]) -> None:
        ws = self._ws
        if ws is None or ws.closed or not self._relay_supported:
            raise ExchangeTransportError("STALE_CONNECTION", retryable=True)
        await self._send_frame(ws, self._relay_wire_frame(frame))

    async def relay_forward(
        self,
        *,
        target_instance: str,
        request_bytes: bytes,
        timeout: float = 30.0,
    ) -> bytes:
        """Carry one encoded request to a paired instance and return its answer.

        Only a configured connectivity peer with a negotiated relay capability
        is reachable; everything else is refused before any frame is sent.
        """
        if not self._relay_supported:
            raise ExchangeTransportError("RELAY_NOT_SUPPORTED")
        peer = self._relay_peer(target_instance)
        if peer is None:
            raise ExchangeTransportError("RELAY_TARGET_UNKNOWN")
        ws = self._ws
        if ws is None or ws.closed:
            raise ExchangeTransportError("EXCHANGE_UNAVAILABLE", retryable=True)
        lock = self._relay_locks.setdefault(peer.registered_instance_id, asyncio.Lock())
        try:
            async with lock:
                try:
                    async with asyncio.timeout(max(1.0, float(timeout))):
                        return await self._relay_round_trip(
                            peer.registered_instance_id, request_bytes
                        )
                except TimeoutError as exc:
                    raise ExchangeTransportError("RELAY_TIMEOUT", retryable=True) from exc
        except ExchangeTransportError as exc:
            code = str(exc.code or "").upper()
            if any(marker in code for marker in (
                "PERMISSION_DENIED", "FORBIDDEN", "NOT_AUTHORIZED", "GRANT_REQUIRED", "REVOKED",
            )):
                self._relay_denied_peers.add(peer.registered_instance_id)
            raise

    async def _relay_round_trip(self, peer: str, request_bytes: bytes) -> bytes:
        loop = asyncio.get_running_loop()
        opened = asyncio.Event()
        stream = relay_stream.RelayStream(
            peer=peer,
            send_frame=self._relay_send_frame,
            on_health=lambda state: opened.set()
            if state == relay_stream.HEALTH_OK
            else None,
        )
        response: asyncio.Future = loop.create_future()
        response.add_done_callback(_consume_future_result)
        self._relay_stream_state[stream] = {
            "peer": peer,
            "incoming": False,
            "assembler": exchange_relay.MessageAssembler(),
            "response": response,
        }
        request_id = self._new_id("relay")
        self._relay_open_requests[request_id] = stream
        try:
            await stream.open(request_id)
            opened_wait = asyncio.create_task(opened.wait())
            try:
                # A refusal of the open lands on ``response`` before any stream
                # exists, so wait for either: waiting only for health would
                # turn an immediate PERMISSION_DENIED into a five-second stall.
                await asyncio.wait(
                    {opened_wait, response},
                    timeout=5.0,
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                opened_wait.cancel()
            if response.done():
                return await response
            if (
                not opened.is_set()
                or stream.state != relay_stream.STATE_OPEN
                or not stream.stream_id
            ):
                raise ExchangeTransportError("RELAY_OPEN_REFUSED")
            self._relay_by_stream_id[stream.stream_id] = stream
            await self._relay_send_payload(stream, request_bytes)
            return await response
        except relay_stream.RelayStreamError as exc:
            raise ExchangeTransportError(str(exc.code), retryable=exc.retryable) from exc
        finally:
            self._relay_open_requests.pop(request_id, None)
            self._relay_drop(stream)
            with contextlib.suppress(Exception):
                await stream.close("done")

    async def _handle_relay_frame(self, frame: Mapping[str, Any]) -> None:
        kind = str(frame.get("type") or "")
        if kind == "relay_open":
            request_id = str(frame.get("request_id") or "")
            if frame.get("incoming"):
                peer = str((frame.get("peer") or {}).get("registered_instance_id") or "")
                stream = relay_stream.RelayStream(
                    peer=peer, send_frame=self._relay_send_frame
                )
                self._relay_stream_state[stream] = {
                    "peer": peer,
                    "incoming": True,
                    "assembler": exchange_relay.MessageAssembler(),
                    "response": None,
                }
                try:
                    await stream.handle_frame(frame)
                except relay_stream.RelayStreamError:
                    self._relay_drop(stream)
                    return
                if stream.stream_id:
                    self._relay_by_stream_id[stream.stream_id] = stream
                return
            stream = self._relay_open_requests.get(request_id)
            if stream is None:
                return
            try:
                await stream.handle_frame(frame)
            except relay_stream.RelayStreamError as exc:
                self._relay_fail(stream, str(exc.code))
                return
            if stream.stream_id:
                self._relay_by_stream_id[stream.stream_id] = stream
            return
        stream_id = str(frame.get("stream_id") or "")
        stream = self._relay_by_stream_id.get(stream_id)
        if stream is None:
            request_id = str(frame.get("request_id") or "")
            stream = self._relay_open_requests.get(request_id)
        if stream is None:
            return
        try:
            await stream.handle_frame(frame)
        except relay_stream.RelayStreamError as exc:
            self._relay_fail(stream, str(exc.code))
            if stream.state == relay_stream.STATE_CLOSED:
                self._relay_drop(stream)
            return
        if kind == "relay_data":
            self._relay_consume_inbound(stream)
        elif kind == "relay_close":
            self._relay_drop(stream)

    def _relay_consume_inbound(self, stream) -> None:
        state = self._relay_stream_state.get(stream)
        if state is None:
            stream.drain_inbound()
            return
        try:
            messages: list[bytes] = []
            for chunk in stream.drain_inbound():
                messages.extend(state["assembler"].feed(chunk))
        except exchange_relay.RelayForwardError as exc:
            self._relay_fail(stream, exc.code)
            return
        for message in messages:
            if state["incoming"]:
                task = asyncio.create_task(
                    self._relay_serve(stream, str(state["peer"]), message)
                )
                self._relay_tasks.add(task)
                task.add_done_callback(self._relay_tasks.discard)
            else:
                future = state.get("response")
                if future is not None and not future.done():
                    future.set_result(message)

    async def _relay_serve(self, stream, peer: str, payload: bytes) -> None:
        handler = self._relay_request_handler
        if handler is None:
            response = exchange_relay.encode_relay_error(
                request_id="", code="relay_forward_unsupported"
            )
        else:
            try:
                response = await handler(peer, payload)
            except Exception:  # noqa: BLE001 - a refused answer must still reach the peer
                response = exchange_relay.encode_relay_error(
                    request_id="", code="relay_forward_failed"
                )
        with contextlib.suppress(ExchangeTransportError, relay_stream.RelayStreamError):
            await self._relay_send_payload(stream, bytes(response or b""))

    async def _relay_send_payload(self, stream, payload: bytes) -> None:
        framed = exchange_relay.frame_relay_message(payload)
        for offset in range(0, len(framed), RELAY_FRAME_CHUNK_BYTES):
            await self._relay_send_chunk(
                stream, framed[offset : offset + RELAY_FRAME_CHUNK_BYTES]
            )

    async def _relay_send_chunk(self, stream, chunk: bytes) -> None:
        while True:
            if stream.state != relay_stream.STATE_OPEN:
                raise ExchangeTransportError("RELAY_STREAM_CLOSED", retryable=True)
            if getattr(stream, "_refused_sequence", None) is not None:
                try:
                    await stream.retry_refused()
                except relay_stream.RelayStreamError as exc:
                    raise ExchangeTransportError(
                        str(exc.code), retryable=True
                    ) from exc
                continue
            try:
                await stream.send(chunk)
                return
            except relay_stream.RelayStreamError as exc:
                if exc.retryable and stream.state == relay_stream.STATE_OPEN:
                    # The Exchange window is full (or a refusal is being
                    # repaired): wait for acknowledgements instead of skipping
                    # the chunk, which would break the peer's ordering.
                    await asyncio.sleep(0.02)
                    continue
                raise ExchangeTransportError(
                    str(exc.code), retryable=exc.retryable
                ) from exc

    def _relay_fail(self, stream, code: str) -> None:
        state = self._relay_stream_state.get(stream)
        if state is None:
            return
        future = state.get("response")
        if future is not None and not future.done():
            future.set_exception(
                ExchangeTransportError(str(code or "RELAY_FORWARD_FAILED"))
            )

    def _relay_drop(self, stream) -> None:
        state = self._relay_stream_state.pop(stream, None)
        if state is not None:
            future = state.get("response")
            if future is not None and not future.done():
                future.set_exception(ExchangeTransportError("RELAY_STREAM_CLOSED"))
        stream_id = getattr(stream, "stream_id", None) or ""
        if stream_id and self._relay_by_stream_id.get(stream_id) is stream:
            self._relay_by_stream_id.pop(stream_id, None)
        for key, value in list(self._relay_open_requests.items()):
            if value is stream:
                self._relay_open_requests.pop(key, None)

    def _relay_reset(self) -> None:
        # ``stop()`` may run on a partially built instance in tests, so every
        # relay map is optional here.
        self._relay_supported = False
        denied = getattr(self, "_relay_denied_peers", None)
        if denied is not None:
            denied.clear()
        states = getattr(self, "_relay_stream_state", {})
        for state in list(states.values()):
            future = state.get("response")
            if future is not None and not future.done():
                future.set_exception(
                    ExchangeTransportError("EXCHANGE_RECONNECTING", retryable=True)
                )
        states.clear()
        for name in ("_relay_by_stream_id", "_relay_open_requests"):
            mapping = getattr(self, name, None)
            if mapping is not None:
                mapping.clear()
        tasks = getattr(self, "_relay_tasks", None)
        if tasks is not None:
            for task in list(tasks):
                task.cancel()
            tasks.clear()

    def _fail_waiters(self, code: str) -> None:
        error = ExchangeTransportError(code, retryable=True)
        for mapping in (self._request_waiters, self._receipt_waiters):
            values = list(mapping.values())
            mapping.clear()
            for waiter in values:
                if not waiter.done():
                    waiter.set_exception(error)


__all__ = [
    "ExchangeTransport",
    "ExchangeTransportError",
]
