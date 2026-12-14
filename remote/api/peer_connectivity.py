"""Explicit, signed Remote connectivity probes over known LAN routes."""
from __future__ import annotations

from typing import Any

import asyncio
import ipaddress
import json
from uuid import UUID, uuid4

import httpx
from fastapi import APIRouter, Request

from .. import relay_session
from fastapi.responses import JSONResponse

from remote.security import auth

from remote.local_http import is_local_http_host
from remote import relay_session
from remote.peer.base import normalize_instance_id
from remote.security.shared_token import (
    HEADER_NONCE,
    build_auth_headers,
    verify_response_auth,
)

PROBE_PATH = "/protocol/lan-connectivity"
LOCAL_PATH = "/lan-readiness/verify-peer"
MAX_MESSAGE_BYTES = 4096
LAN_NETWORKS = tuple(ipaddress.ip_network(block) for block in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
))

LISTENER_FAULTS = {
    "remote_process_down", "loopback_only_bind", "listening_port_mismatch",
    "port_owned_by_other_process",
}


def lan_host(value: str) -> str:
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return ""
    if any(address in network for network in LAN_NETWORKS) and not is_local_http_host(str(address)):
        return str(address)
    return ""


def observation(source: str, target: str, reason: str, *,
                address: str = "", port: int | None = None) -> dict:
    result = {"source": source, "target": target, "state": "failed", "reason_code": reason,
              "fault_instance": None}
    if address:
        result["address"] = address
    if port:
        result["port"] = port
    if reason == "connected":
        result["state"] = "ok"
    elif reason in {"peer_route_unknown", "reverse_not_tested", "peer_probe_unavailable",
                    "shared_credential_required", "reverse_probe_not_observed"}:
        result["state"] = "unverified"
    elif reason in LISTENER_FAULTS or reason == "firewall_explicitly_blocked":
        result["fault_instance"] = target
    if reason in {"identity_mismatch", "authentication_rejected"}:
        result["next_step"] = "Check the discovered Remote instance and the shared credential on both devices."
    elif reason in {"peer_route_unknown", "reverse_not_tested", "peer_probe_unavailable",
                    "reverse_probe_not_observed"}:
        result["next_step"] = "Check discovery and run the diagnostic from the opposite device."
    elif reason == "shared_credential_required":
        result["next_step"] = "Configure the existing Remote shared credential on both devices."
    elif reason in LISTENER_FAULTS:
        result["next_step"] = f"Check the Remote process, bind address and configured port on {target}."
    elif reason == "firewall_explicitly_blocked":
        result["next_step"] = f"Review the effective inbound firewall policy on {target}."
    elif result["state"] == "failed":
        result["next_step"] = "Check the destination listener and effective firewall policy, then the LAN route."
    return result


def attribute_destination_fault(result: dict, readiness: dict | None) -> dict:
    """Use only fresh, destination-owned evidence to assign a device."""
    if result["reason_code"] not in {"tcp_connection_timeout", "tcp_connection_refused",
                                     "network_unreachable"}:
        return result
    if not readiness or readiness.get("stale") is not False:
        return result
    if normalize_instance_id(readiness.get("instance_id")) != result["target"]:
        return result
    listener = readiness.get("listener") or {}
    if listener.get("port") and result.get("port") and listener["port"] != result["port"]:
        return {**result, "reason_code": "peer_route_port_mismatch", "expected_port": listener["port"],
                "next_step": "Refresh the destination's advertised Remote port and retry the probe."}
    firewall = readiness.get("firewall") or {}
    route = {"address": result.get("address", ""), "port": result.get("port")}
    reason_codes = readiness.get("reason_codes") or ()
    reason = listener.get("reason_code")
    if listener.get("state") == "degraded" and reason in LISTENER_FAULTS:
        return observation(result["source"], result["target"], reason, **route)
    if (listener.get("state") == "degraded"
            and any(code in reason_codes for code in LISTENER_FAULTS)):
        code = next(code for code in reason_codes if code in LISTENER_FAULTS)
        return observation(result["source"], result["target"], code, **route)
    if (firewall.get("effective_policy_checked") is True
            and firewall.get("reason_code") == "firewall_explicitly_blocked"):
        return observation(result["source"], result["target"], "firewall_explicitly_blocked", **route)
    return result


_ROUTE_PROVIDERS: dict[str, object] = {}


def register_route_provider(peer: str, provider) -> None:
    """Let the session that owns a peer publish its route in the status payload.

    The projection is keyed by peer: two peers of this instance route
    independently, and a payload for one never borrows the other's route.
    """
    _ROUTE_PROVIDERS[str(peer or "")] = provider


def _route_projection(peer: str) -> dict | None:
    key = str(peer or "")
    try:
        projection = relay_session.peer_route(key)
        if projection is None:
            provider = _ROUTE_PROVIDERS.get(key)
            projection = provider() if callable(provider) else None
    except Exception:
        return None
    return dict(projection) if isinstance(projection, dict) else None


_RELAY_HEALTH: dict[str, str] = {}


def set_peer_relay_health(peer: str, state: str | None) -> None:
    """Record the relay channel health the transport actually observed.

    Only a live relay connection can report ``"ok"``. Clearing the entry puts
    the peer back to unknown, so a stale sample never keeps the relay
    selected after the channel stopped carrying the session.
    """
    key = str(peer or "")
    if state is None:
        _RELAY_HEALTH.pop(key, None)
    else:
        _RELAY_HEALTH[key] = str(state)


def peer_relay_health(peer: str) -> str | None:
    return _RELAY_HEALTH.get(str(peer or ""))

def note_route_sample(
    peer: str, forward: dict, reverse: dict, *, relay_state: Any = None
) -> dict | None:
    """Fold this request's own LAN sample into the peer's route decision.

    The route is derived from the sample just taken, so the payload never
    reports a route the connector did not observe for this peer. Relay
    admission (encrypted_relay_v1 capability plus an independent relay
    credential) is decided inside the same entry, never assumed.

    ``relay_state`` is the peer's *channel* health, which only a live relay
    transport can report. Absent it the relay stays unknown, so capability
    plus a credential never stand in for a working relay.
    """
    # The relay stays unknown until the transport measures this peer's
    # channel; a registered capability plus a credential is not a channel.
    if relay_state is None:
        relay_state = peer_relay_health(peer)
    lan_state = (
        "ok"
        if forward.get("state") == "ok" and reverse.get("state") == "ok"
        else "unavailable"
    )
    provisioned = relay_session.configured_relay_token()
    extra = {"relay_token": provisioned} if provisioned else {}
    return relay_session.observe_peer(
        peer,
        lan_state=lan_state,
        relay_state=relay_state,
        hchat_token=auth.get_shared_token(),
        **extra,
    )

def summarize(forward: dict, reverse: dict, route: dict | None = None) -> dict:
    good = sum(direction["state"] == "ok" for direction in (forward, reverse))
    failed = any(direction["state"] == "failed" for direction in (forward, reverse))
    status = "connected" if good == 2 else "one_way" if good and failed else "unverified"
    payload = {"status": status, "forward": forward, "reverse": reverse,
               "peer_verified": reverse["state"] == "ok"}
    if route is not None:
        payload["route"] = dict(route)
    return payload


def _transport_reason(exc: httpx.RequestError) -> str:
    if isinstance(exc, httpx.ConnectTimeout):
        return "tcp_connection_timeout"
    if isinstance(exc, httpx.TimeoutException):
        return "remote_response_timeout"
    detail = str(exc).lower()
    if "refused" in detail or "10061" in detail:
        return "tcp_connection_refused"
    if "unreachable" in detail or "10051" in detail or "10065" in detail:
        return "network_unreachable"
    if "ssl" in detail or "tls" in detail:
        return "tls_handshake_failed"
    return "remote_transport_failed"


async def probe(routes, source: str, target: str, token: str | None, *,
                reverse: bool, probe_id: str) -> tuple[dict, dict]:
    """Connect directly with a new nonce. Replay, proxy and redirects can't prove success."""
    if not token:
        return observation(source, target, "shared_credential_required"), {}
    if not routes:
        return observation(source, target, "peer_route_unknown"), {}
    body = json.dumps({"from_instance": source, "reverse": reverse, "probe_id": probe_id}).encode()
    timeout = httpx.Timeout(4 if reverse else 1.5, connect=1.0)
    best_failure = None
    async with httpx.AsyncClient(verify=False, trust_env=False, follow_redirects=False,
                                 timeout=timeout) as client:
        for url in routes:
            headers = build_auth_headers(shared_token=token, method="POST", path=PROBE_PATH,
                                         from_instance=source, body_bytes=body)
            headers["Content-Type"] = "application/json"
            endpoint = httpx.URL(url)
            route = {"address": endpoint.host, "port": endpoint.port or (443 if endpoint.scheme == "https" else 80)}
            try:
                async with client.stream("POST", url, headers=headers, content=body) as response:
                    if response.status_code in {401, 403}:
                        reason = "authentication_rejected"
                    elif response.status_code == 404:
                        reason = "peer_probe_unavailable"
                    elif response.status_code != 200:
                        reason = "remote_response_failed"
                    else:
                        raw = bytearray()
                        async for chunk in response.aiter_bytes(chunk_size=MAX_MESSAGE_BYTES):
                            raw.extend(chunk)
                            if len(raw) > MAX_MESSAGE_BYTES:
                                break
                        value = json.loads(raw) if len(raw) <= MAX_MESSAGE_BYTES else None
                        if not isinstance(value, dict):
                            reason = "remote_response_failed"
                        else:
                            signature = value.pop("response_auth", None)
                            if (not verify_response_auth(
                                shared_token=token, request_nonce=headers[HEADER_NONCE],
                                payload=value, response_auth=signature,
                            ) or normalize_instance_id(value.get("instance_id")) != target
                                    or value.get("probe_id") != probe_id):
                                return observation(source, target, "identity_mismatch", **route), {}
                            return observation(source, target, "connected", **route), value
            except httpx.RequestError as exc:
                reason = _transport_reason(exc)
            except (ValueError, UnicodeError):
                reason = "remote_response_failed"
            result = observation(source, target, reason, **route)
            if reason in {"authentication_rejected", "peer_probe_unavailable"}:
                return result, {}
            if best_failure is None or reason not in {
                "remote_transport_failed", "tls_handshake_failed", "remote_response_timeout"
            }:
                best_failure = result
    return best_failure, {}


def checked_reverse(reply: dict, source: str, target: str) -> dict:
    result = reply.get("reverse")
    if not isinstance(result, dict) or (result.get("source"), result.get("target")) != (source, target):
        return observation(source, target, "reverse_not_tested")
    if result.get("state") not in {"ok", "unverified", "failed"}:
        return observation(source, target, "reverse_not_tested")
    if result["state"] == "ok" and result.get("reason_code") != "connected":
        return observation(source, target, "reverse_not_tested")
    return result


def create_router(*, instance_id, protocol_manager, readiness_cache, read_body, signed_response):
    """Expose the local diagnostic entry and the signed LAN-only peer exchange."""
    router = APIRouter()
    local_id = instance_id
    connectivity_gate = asyncio.Lock()
    pending_echo = None

    @router.post(PROBE_PATH)
    async def protocol_lan_connectivity(request: Request):
        try:
            body = await read_body(request, limit=MAX_MESSAGE_BYTES)
            payload = json.loads(body)
            probe_id = str(UUID(payload["probe_id"])).replace("-", "")
        except (ValueError, KeyError, TypeError, AttributeError):
            return JSONResponse({"error": "invalid_connectivity_probe"}, status_code=400)
        if not isinstance(payload, dict) or type(payload.get("reverse")) is not bool:
            return JSONResponse({"error": "invalid_connectivity_probe"}, status_code=400)
        requester = str(payload.get("from_instance") or "").strip().upper()
        allowed, _, _ = auth.verify_protocol_request(request, body_bytes=body, from_instance=requester)
        if not allowed or not requester or not local_id or requester == local_id:
            return JSONResponse({"error": "authentication_required"}, status_code=401)
        source_host = lan_host(request.client.host if request.client else "")
        if not source_host:
            return JSONResponse({"error": "lan_source_required"}, status_code=403)
        result = {"instance_id": local_id, "probe_id": probe_id}
        if not payload["reverse"]:
            if (not pending_echo or pending_echo["probe_id"] != probe_id
                    or pending_echo["peer_id"] != requester
                    or source_host not in pending_echo["hosts"]):
                return JSONResponse({"error": "unexpected_peer_echo"}, status_code=409)
            pending_echo["received"] = True
            return signed_response(request, result)
        routes = protocol_manager.lan_connectivity_urls(
            requester, PROBE_PATH, sender_host=source_host,
        ) if protocol_manager else []
        try:
            async with asyncio.timeout(3):
                reverse, _ = await probe(
                    routes, local_id, requester, auth.get_shared_token(),
                    reverse=False, probe_id=probe_id,
                )
        except TimeoutError:
            reverse = observation(local_id, requester, "remote_response_timeout")
        result["reverse"] = reverse
        return signed_response(request, result)

    @router.post(LOCAL_PATH + "/{peer_id}")
    async def verify_peer_connectivity(peer_id: str, request: Request):
        nonlocal pending_echo
        # The local controller starts diagnostics. The peer protocol
        # can only probe back to its authenticated caller's known LAN route.
        if not request.client or request.client.host not in {"127.0.0.1", "::1"}:
            return JSONResponse({"error": "loopback_required"}, status_code=403)
        peer_id = peer_id.strip().upper()
        if not peer_id or peer_id == local_id or len(peer_id) > 100:
            return JSONResponse({"error": "invalid_peer"}, status_code=400)
        if connectivity_gate.locked():
            return JSONResponse({"error": "diagnostics_busy"}, status_code=409)
        async with connectivity_gate:
            routes = protocol_manager.lan_connectivity_urls(
                peer_id, PROBE_PATH,
            ) if protocol_manager else []
            probe_id = uuid4().hex
            pending_echo = {"probe_id": probe_id, "peer_id": peer_id,
                            "hosts": {httpx.URL(url).host for url in routes}, "received": False}
            try:
                async with asyncio.timeout(7):
                    forward, reply = await probe(
                        routes, local_id, peer_id, auth.get_shared_token(),
                        reverse=True, probe_id=probe_id,
                    )
            except TimeoutError:
                forward = observation(local_id, peer_id, "remote_response_timeout")
                reply = {}
            finally:
                echoed = pending_echo["received"]
                pending_echo = None
            reverse = checked_reverse(reply, peer_id, local_id)
            if reverse["state"] == "ok" and not echoed:
                reverse = observation(peer_id, local_id, "reverse_probe_not_observed")
            if readiness_cache:
                reverse = attribute_destination_fault(
                    reverse, readiness_cache.projection(),
                )
            # The sample this request just took is also the route sample: the
            # same observations that answer "is the LAN usable" move the peer's
            # route, so the payload never reports a route the connector did not
            # derive from real evidence for this peer.
            route = note_route_sample(peer_id, forward, reverse)
            return summarize(forward, reverse, route=route)

    return router
