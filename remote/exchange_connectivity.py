"""Instance-pinned coordination over Exchange. LAN identity remains Remote-owned."""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from ipaddress import IPv4Address, IPv4Network
from typing import Any

from orchestrator.exchange_config import ConnectivityPeer
from remote.api.peer_connectivity import lan_host
from remote import relay_route
from remote.exchange_protocol import (
    ExchangeProtocolError, _identifier, _keys, _require, _text, parse_timestamp,
)
from remote.internet_address import AddressError, PublicAddress

HEALTH = ("unknown", "connected", "one_way", "unreachable", "unverified")
RECOVERY = ("diagnosed", "policy_declined", "recheck_required", "repair_failed")
TRANSPORT_FAILURES = {
    "tcp_connection_timeout", "tcp_connection_refused", "network_unreachable",
    "remote_response_timeout", "remote_transport_failed", "loopback_only_bind",
    "firewall_explicitly_blocked", "remote_process_down", "listening_port_mismatch",
    "port_owned_by_other_process", "peer_route_port_mismatch",
}
WIRE_REASONS = TRANSPORT_FAILURES | {
    "unknown", "connected", "authentication_rejected", "identity_mismatch",
    "shared_credential_required", "peer_route_unknown", "reverse_not_tested",
    "reverse_probe_not_observed", "peer_probe_unavailable", "tls_handshake_failed",
}
LAN_NETWORKS = tuple(IPv4Network(value) for value in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
ANNOUNCE_SECONDS = 40
RECOVERY_SECONDS = 90


def is_lan_ipv4(host) -> bool:
    if not isinstance(host, str) or len(host) > 15:
        return False
    try:
        address = IPv4Address(host)
    except ValueError:
        return False
    return any(address in network for network in LAN_NETWORKS)


def validate_delivery(frame: dict[str, Any]) -> None:
    _keys(frame, required={"v", "type", "delivery_id", "recipient_epoch", "sender", "recipient",
                           "grant_revision", "authorization_expires_at", "message_id", "created_at",
                           "expires_at", "event", "in_reply_to", "content"})
    for key in ("delivery_id", "recipient_epoch", "message_id"):
        _identifier(frame[key], field=key)
    _require(type(frame["grant_revision"]) is int and frame["grant_revision"] > 0)
    for key in ("sender", "recipient"):
        identity = _keys(frame[key], required={
            "authority_id", "actor_id", "registered_instance_id", "instance_address",
        })
        for field_name in ("authority_id", "actor_id", "registered_instance_id"):
            _identifier(identity[field_name], field=field_name)
        try:
            parsed = PublicAddress.parse("x@" + _text(identity["instance_address"]))
        except AddressError as exc:
            raise ExchangeProtocolError("INVALID_ADDRESS") from exc
        _require(parsed.instance_address == identity["instance_address"])
    created = parse_timestamp(frame["created_at"])
    expires = parse_timestamp(frame["expires_at"])
    _require(0 < expires - created <= 120 and parse_timestamp(frame["authorization_expires_at"]) <= expires)
    event, content = frame["event"], frame["content"]
    _require(event in ("endpoint", "diagnose_requested", "diagnosis"))
    if event == "diagnosis":
        _identifier(frame["in_reply_to"], field="in_reply_to")
        _keys(content, required={"health", "reason_code", "recovery"})
        _identifier(content["reason_code"], field="reason_code")
        _require(content["reason_code"] in WIRE_REASONS and content["health"] in HEALTH
                 and content["recovery"] in RECOVERY)
        return
    _require(frame["in_reply_to"] is None)
    if event == "diagnose_requested":
        _keys(content, required=set())
        return
    _keys(content, required={"hosts", "remote_port", "tls", "health"})
    hosts = content["hosts"]
    _require(isinstance(hosts, list) and len(hosts) <= 4)
    _require(type(content["remote_port"]) is int and 0 < content["remote_port"] < 65536)
    _require(type(content["tls"]) is bool and content["health"] in HEALTH)
    _require(bool(hosts) or content["health"] not in ("connected", "one_way"))
    _require(all(is_lan_ipv4(host) for host in hosts), "INVALID_ADDRESS")
    _require(len(set(hosts)) == len(hosts))


@dataclass
class PeerState:
    peer: ConnectivityPeer
    endpoint: tuple[tuple[str, ...], int, bool] | None = None
    outcome: dict = field(default_factory=dict)
    verified: tuple[str, int, bool] | None = None
    reported_health: str = "unknown"
    last_advertised: float = 0
    expires_at: float = 0
    outcome_expires_at: float = 0
    last_recovery: float = 0
    last_repair: float = 0
    pending: tuple[str, float] | None = None
    recovery: str = "idle"
    reported_recovery: str | None = None
    local_recovery: str | None = None


class ExchangeConnectivity:
    """Consume only the dedicated channel and keep scoped, expiring LAN hints."""

    def __init__(self, *, local_id, endpoint, diagnose, maintain, clock=time.time, relay_state=None):
        self.local_id = str(local_id).upper()
        self.endpoint = endpoint
        self.diagnose = diagnose
        self.maintain = maintain
        self.clock = clock
        # The transport owns the relay channel; the directory only asks it
        # whether the channel can carry this peer right now.
        self.relay_state = relay_state if callable(relay_state) else None
        self.connected = False
        self.peers: dict[str, PeerState] = {}
        self.seen: dict[tuple[str, str], float] = {}

    def configure(self, peers):
        previous = self.peers
        self.peers = {
            peer.registered_instance_id: previous[peer.registered_instance_id]
            if peer.registered_instance_id in previous and previous[peer.registered_instance_id].peer == peer
            else PeerState(peer)
            for peer in peers if peer.remote_instance_id != self.local_id
        }

    def disconnect(self) -> None:
        self.connected = False
        for state in self.peers.values():
            state.verified = None
            state.endpoint = None
            state.expires_at = 0
            state.outcome = {}
            state.outcome_expires_at = 0
            state.pending = None
            if state.recovery != "idle":
                state.recovery = "unverified"

    def routes_for(self, remote_id, *, verified=False):
        if not self.connected:
            return ()
        for state in self.peers.values():
            if state.peer.remote_instance_id != remote_id or self.clock() >= state.expires_at:
                continue
            if verified:
                return (state.verified,) if state.verified else ()
            if state.endpoint:
                hosts, port, tls = state.endpoint
                return tuple((host, port, tls) for host in hosts)
        return ()

    def _relay_ok(self, peer_id):
        if not self.connected or self.relay_state is None:
            return False
        try:
            return str(self.relay_state(peer_id) or "") == "ok"
        except Exception:  # noqa: BLE001 - a failed check is never "available"
            return False

    def _route_for(self, state, evidence):
        """The Workbench-facing per-peer route contract (route, relay_state, quality)."""
        lan_ok = bool(evidence) and evidence.get("status") == "connected"
        relay_ok = self._relay_ok(state.peer.remote_instance_id)
        decision = relay_route.select_route(
            direct_state="ok" if lan_ok else "unavailable",
            relay_state="ok" if relay_ok else "unavailable",
        )
        route = str(decision.get("route") or relay_route.NO_ROUTE)
        return {
            "schema_version": 1,
            "route": route,
            "relay_state": "ok" if relay_ok else "unavailable",
            "quality": "nominal" if route != relay_route.NO_ROUTE else "degraded",
            "switch_back_pending": bool(decision.get("switch_back_pending")),
            "samples_remaining": int(decision.get("samples_remaining") or 0),
            "reason": str(decision.get("reason") or ""),
        }

    def status(self):
        now = self.clock()
        peers = []
        for state in self.peers.values():
            evidence = state.outcome if self.connected and now < state.outcome_expires_at else {}
            peers.append({
                "instance_id": state.peer.remote_instance_id,
                "status": evidence.get("status", "unverified"),
                "recovery": state.recovery if not state.pending or state.pending[1] > now else "unverified",
                "reported_health": state.reported_health if self.connected and now < state.expires_at else "unknown",
                "reported_recovery": state.reported_recovery,
                "local_recovery": state.local_recovery,
                "forward": evidence.get("forward"),
                "reverse": evidence.get("reverse"),
                "route": self._route_for(state, evidence),
            })
        return {"schema_version": 1, "available": self.connected, "peers": peers}

    async def announce(self, transmit):
        while self.connected:
            try:
                local_endpoint = await asyncio.to_thread(self.endpoint)
            except (OSError, ValueError):
                await asyncio.sleep(ANNOUNCE_SECONDS)
                continue
            for state in self.peers.values():
                content = {**local_endpoint, "health": (
                    state.outcome.get("status", "unknown")
                    if local_endpoint["hosts"] and self.clock() < state.outcome_expires_at else "unknown"
                )}
                await transmit(state.peer, "endpoint", content)
            await asyncio.sleep(ANNOUNCE_SECONDS)

    def admit(self, frame, welcome) -> tuple[PeerState, bool] | None:
        sender, recipient = frame["sender"], frame["recipient"]
        state = self.peers.get(sender["registered_instance_id"])
        if (not self.connected or state is None or sender["actor_id"] != state.peer.actor_id
                or sender["authority_id"] != welcome["authority_id"]
                or any(recipient[k] != welcome[k] for k in recipient)
                or frame["recipient_epoch"] != welcome["epoch"]):
            return None
        now = self.clock()
        if (parse_timestamp(frame["created_at"]) > now + 30
                or now >= parse_timestamp(frame["authorization_expires_at"])):
            return None
        if frame["event"] == "diagnosis" and (
            not state.pending or state.pending[0] != frame["in_reply_to"] or state.pending[1] <= now
        ):
            return None
        self.seen = {key: expiry for key, expiry in self.seen.items() if expiry > now}
        key = state.peer.registered_instance_id, frame["message_id"]
        if key in self.seen:
            return state, False
        if len(self.seen) >= 512:
            return None
        self.seen[key] = parse_timestamp(frame["expires_at"])
        return state, True

    async def verify(self, state):
        outcome = await self.diagnose(state.peer.remote_instance_id)
        forward = outcome.get("forward") or {}
        reverse = outcome.get("reverse") or {}
        matched = (forward.get("source"), forward.get("target")) == (
            self.local_id, state.peer.remote_instance_id)
        endpoint = state.endpoint
        state.verified = None
        if (matched and endpoint and forward.get("state") == "ok"
                and forward.get("address") in endpoint[0] and forward.get("port") == endpoint[1]):
            state.verified = forward["address"], endpoint[1], endpoint[2]
        two_way = (matched and forward.get("state") == "ok" and outcome.get("peer_verified") is True
                   and (reverse.get("source"), reverse.get("target"), reverse.get("state"))
                   == (state.peer.remote_instance_id, self.local_id, "ok"))
        one_way = matched and forward.get("state") == "ok" and reverse.get("state") == "failed"
        state.outcome = {**outcome, "status": "connected" if two_way else ("one_way" if one_way else "unverified")}
        state.outcome_expires_at = min(self.clock() + 60, state.expires_at) if endpoint else self.clock() + 60
        return two_way

    async def handle(self, state, frame, transmit):
        now = self.clock()
        event, content = frame["event"], frame["content"]
        if event == "endpoint":
            created = parse_timestamp(frame["created_at"])
            if created <= state.last_advertised:
                return
            endpoint = (tuple(host for host in content["hosts"] if lan_host(host)),
                        content["remote_port"], content["tls"])
            if endpoint != state.endpoint:
                state.verified = None
                state.outcome = {}
            state.endpoint, state.last_advertised = endpoint, created
            state.expires_at = min(parse_timestamp(frame[key]) for key in ("expires_at", "authorization_expires_at"))
            state.reported_health = content["health"]
            if not endpoint[0]:
                state.verified = None
                state.outcome = {}
                return
            if await self.verify(state):
                state.recovery = "verified" if state.pending else "idle"
                state.pending = None
            elif (now - state.last_recovery >= RECOVERY_SECONDS
                  and self._transport_failure(state)):
                state.last_recovery = now
                state.recovery = "requesting_peer_diagnosis"
                request_id = await transmit(state.peer, "diagnose_requested", {})
                state.pending = (request_id, now + 120) if request_id else None
                state.recovery = "waiting_for_peer" if request_id else "unverified"
            return

        if event == "diagnosis":
            state.pending = None
            state.reported_recovery = content["recovery"]
            state.recovery = "rechecking"
            state.recovery = "verified" if await self.verify(state) else "unverified"
            return

        state.recovery = "diagnosing"
        two_way = await self.verify(state)
        result = "diagnosed"
        if (not two_way and self._transport_failure(state)
                and self.clock() < parse_timestamp(frame["authorization_expires_at"])
                and now - state.last_repair >= RECOVERY_SECONDS):
            state.last_repair = now
            state.recovery = "checking_local_policy"
            try:
                maintenance = await self.maintain(state.peer)
            except (OSError, RuntimeError, ValueError):
                maintenance = {"action": "apply", "result": "failed"}
            if maintenance.get("action") == "apply":
                result = "recheck_required" if maintenance.get("result") == "ok" else "repair_failed"
                state.recovery = "rechecking"
                two_way = await self.verify(state)
            else:
                result = "policy_declined"
        state.recovery = "verified" if two_way else "unverified"
        state.local_recovery = result
        await transmit(state.peer, "diagnosis", {
            "health": state.outcome["status"], "reason_code": self._reason(state),
            "recovery": result,
        }, in_reply_to=frame["message_id"])

    @staticmethod
    def _transport_failure(state):
        reasons = {(state.outcome.get(direction) or {}).get("reason_code")
                   for direction in ("reverse", "forward")}
        return bool(reasons & TRANSPORT_FAILURES) and not (
            reasons & {"identity_mismatch", "authentication_rejected", "shared_credential_required"}
        )

    @staticmethod
    def _reason(state):
        for direction in ("reverse", "forward"):
            reason = (state.outcome.get(direction) or {}).get("reason_code")
            if reason in WIRE_REASONS and reason != "connected":
                return reason
        return "connected" if state.outcome.get("status") == "connected" else "unknown"
