"""LAN Direct Ultra (Tier 3) control plane.

The whole point of Tier 3 is to remove two relay hops for callers that sit on
the *same trusted LAN* as this host.  Nothing about authorisation changes: the
control plane (admin token, lease, target check) stays exactly where it is, and
this module only decides whether a short-lived, single-use direct token may be
handed out -- and what to fall back to when it may not.

Design rules kept deliberately small:

* The decision is a pure function of (peer address, our LAN addresses, policy).
  No network probe is required to say "no".
* Every failure inside ``negotiate`` degrades to the relay path instead of
  raising: a broken LAN hint must never make remote desktop unusable.
* Tokens are HMAC-signed, short lived, bound to one session+target and consumed
  once, so a leaked URL cannot be replayed or pointed at another session.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import os
import socket
import time
import asyncio
import ssl
from dataclasses import dataclass, field
from urllib.parse import urlsplit, urlunsplit
from typing import Callable, Sequence

from aiohttp import ClientError, ClientSession, ClientTimeout

LAN_DIRECT = "lan_direct"
RELAY = "relay"

#: Engine modes a direct data plane may reuse.  Both already exist server side;
#: nothing new is encoded for Tier 3.
LAN_DIRECT_ENGINE_MODES = ("gpu_video", "turbo_tiles")

DEFAULT_TTL_SECONDS = 20
MAX_TTL_SECONDS = 60
MAX_TRACKED_TOKENS = 512
TOKEN_PREFIX = "hld1"
STREAM_PATH = "/api/v1/desktop/lan-direct/stream"
DIRECT_READY_HEADER = "X-HASHI-LAN-Direct"
DIRECT_CHALLENGE_HEADER = "X-HASHI-LAN-Direct-Challenge"
DIRECT_CHALLENGE_BYTES = 16


class LanDirectError(Exception):
    """Admission failure for a direct token; ``code`` is wire-visible."""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code
        self.message = message


def _encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _is_private(text: str) -> bool:
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        return False
    if address.version != 4:
        return False
    return bool(address.is_private and not address.is_loopback and not address.is_unspecified)


def _is_loopback(text: str) -> bool:
    try:
        return bool(ipaddress.ip_address(text).is_loopback)
    except ValueError:
        return False


def private_addresses(host: str | None = None) -> list[str]:
    """Local IPv4 addresses that could serve a LAN data plane.

    Best effort: resolution of the hostname plus the address of the interface
    the kernel would use for an outbound route (no packet is sent for a UDP
    ``connect``).  Failures yield an empty list, which simply means "no LAN
    candidate" rather than an error.
    """

    found: set[str] = set()
    try:
        for info in socket.getaddrinfo(host or socket.gethostname(), None, socket.AF_INET):
            found.add(str(info[4][0]))
    except OSError:
        pass
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            probe.connect(("192.0.2.1", 9))  # TEST-NET-1: routes, sends nothing.
            found.add(str(probe.getsockname()[0]))
        finally:
            probe.close()
    except OSError:
        pass
    return sorted(address for address in found if _is_private(address))


def _prefix24(text: str) -> str | None:
    try:
        network = ipaddress.ip_network(f"{text}/24", strict=False)
    except ValueError:
        return None
    return str(network)


def same_lan(peer: str, addresses: Sequence[str], *, allow_loopback: bool = True) -> bool:
    """True when ``peer`` may use the direct data plane on this LAN.

    Loopback counts as the same machine.  Anything public, link-local or on a
    different /24 is treated as "not the same LAN" so the caller keeps using the
    relay path -- this is the rule that also keeps Cloudflare-fronted callers
    off the direct path.
    """

    if not peer:
        return False
    if _is_loopback(peer):
        return bool(allow_loopback and addresses)
    if not _is_private(peer):
        return False
    networks = {network for network in (_prefix24(a) for a in addresses) if network}
    return _prefix24(peer) in networks


def lan_endpoint(addresses: Sequence[str], port: int) -> str:
    for address in addresses:
        return f"wss://{address}:{int(port)}{STREAM_PATH}"
    raise LanDirectError("lan_direct_no_address", "no private IPv4 address to advertise")


def target_identity(binding: dict | None = None) -> str:
    """Identity of the desktop target a session is bound to.

    Two different Broker/Sidecar targets must never receive the same advertised
    address, so the endpoint table is keyed by this identity and nothing else.
    """

    if not isinstance(binding, dict):
        return ""
    # Most specific first: a binding that names both an instance and a device
    # must be keyed by the device, otherwise every desktop target of one
    # instance resolves to the same endpoint entry and shares its address.
    for key in ("device_id", "instance_id", "host", "address"):
        value = binding.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _literal_host(url: str) -> str:
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        parsed = None
        port = None
    if (
        parsed is None or parsed.scheme != "wss" or not parsed.hostname
        or parsed.path != STREAM_PATH or parsed.username is not None
        or parsed.netloc.endswith(":") or port == 0
        or any(char in url for char in "?#\\%")
        or not url.isascii() or any(ord(char) <= 32 or ord(char) == 127 for char in url)
    ):
        raise LanDirectError(
            "lan_direct_wss_unconfigured",
            "no TLS endpoint is configured for direct desktop",
        )
    return parsed.hostname


def target_endpoint(endpoints, target_id: str) -> tuple[str, str]:
    """The verified endpoint of *this* target, plus the address it lives on.

    An endpoint is only announced when it belongs to the target the session
    actually opened: one instance-wide address would send two different targets
    to the same listener, and a hostname cannot be confirmed to sit on this LAN.
    Anything unconfirmed falls back to the relay.
    """

    if not target_id:
        raise LanDirectError(
            "lan_direct_target_unidentified",
            "the session does not name a target to connect to directly",
        )
    table = endpoints if isinstance(endpoints, dict) else {}
    text = str(table.get(target_id) or "").strip()
    if not text:
        raise LanDirectError(
            "lan_direct_target_unconfigured",
            "this target has no TLS endpoint for direct desktop",
        )
    host = _literal_host(text)
    if not (_is_private(host) or _is_loopback(host)):
        raise LanDirectError(
            "lan_direct_target_unconfirmed",
            "the advertised host is not an address on this LAN",
        )
    return text, host


@dataclass
class LanDirectPolicy:
    """Runtime knobs for the direct path; all injectable so tests stay pure."""

    secret: str = ""
    enabled: bool = True
    ttl_seconds: int = DEFAULT_TTL_SECONDS
    clock: Callable[[], float] = time.monotonic
    #: token id -> expiry (monotonic seconds); bounded, pruned on write.
    spent: dict[str, float] = field(default_factory=dict)

    def effective_ttl(self) -> int:
        return max(1, min(int(self.ttl_seconds), MAX_TTL_SECONDS))

    def _sign(self, body: bytes) -> bytes:
        return hmac.new(self.secret.encode("utf-8"), body, hashlib.sha256).digest()[:16]

    def mint(self, *, session_id: str, target: str, owner: str = "") -> tuple[str, int]:
        if not self.secret:
            raise LanDirectError("lan_direct_unconfigured", "no signing secret")
        ttl = self.effective_ttl()
        claims = {
            "s": session_id,
            "t": target,
            "e": int(self.clock() + ttl),
            "o": owner,
            "n": _encode(os.urandom(9)),
        }
        body = json.dumps(claims, separators=(",", ":"), sort_keys=True).encode("utf-8")
        token = ".".join((TOKEN_PREFIX, _encode(body), _encode(self._sign(body))))
        return token, ttl

    def _prune(self, now: float) -> None:
        if len(self.spent) < MAX_TRACKED_TOKENS:
            return
        for ident, expiry in list(self.spent.items()):
            if expiry <= now:
                self.spent.pop(ident, None)
        # Never evict an unexpired id: dropping it would re-admit a token
        # that was already spent.  ``redeem`` refuses at the cap instead.

    def verify(self, token: str, *, session_id: str, target: str) -> tuple[dict, str]:
        """Validate a direct token without spending it.

        The data plane resolves the session's owner and client before it
        spends anything, so a refused caller cannot burn a good token; the
        spend happens in :meth:`redeem` once those checks have passed.
        """

        if not self.secret:
            raise LanDirectError("lan_direct_unconfigured", "no signing secret")
        parts = (token or "").split(".")
        if len(parts) != 3 or parts[0] != TOKEN_PREFIX:
            raise LanDirectError("lan_direct_token_invalid", "malformed token")
        try:
            body = _decode(parts[1])
            signature = _decode(parts[2])
        except (ValueError, TypeError):
            raise LanDirectError("lan_direct_token_invalid", "undecodable token")
        if not hmac.compare_digest(signature, self._sign(body)):
            raise LanDirectError("lan_direct_token_invalid", "bad signature")
        try:
            claims = json.loads(body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise LanDirectError("lan_direct_token_invalid", "unreadable claims")
        now = self.clock()
        if float(claims.get("e") or 0) <= now:
            raise LanDirectError("lan_direct_token_expired", "token expired")
        if claims.get("s") != session_id or claims.get("t") != target:
            raise LanDirectError("lan_direct_token_mismatch", "token bound to another session")
        # Keyed by the signed body, not the outer text: padding or a stray
        # character gives a second presentation that decodes to the same
        # authorization, and keying on the text let that spend twice.
        return claims, hashlib.sha256(body).hexdigest()

    def redeem(self, token: str, *, session_id: str, target: str) -> dict:
        """Validate and consume a direct token exactly once."""

        claims, ident = self.verify(token, session_id=session_id, target=target)
        now = self.clock()
        self._prune(now)
        if ident in self.spent:
            raise LanDirectError("lan_direct_token_replayed", "token already used")
        if len(self.spent) >= MAX_TRACKED_TOKENS:
            raise LanDirectError(
                "lan_direct_capacity", "too many live direct tokens; use the relay"
            )
        self.spent[ident] = float(claims["e"])
        return claims


def relay_result(reason: str) -> dict:
    return {"mode": RELAY, "reason": reason, "engine_modes": list(LAN_DIRECT_ENGINE_MODES)}


def binding_key(binding: dict | None = None) -> str:
    """Stable identity of the desktop target a session is bound to.

    The callers of ``negotiate`` used to name a target themselves; the token
    now carries the identity of the session's own binding instead, so a
    direct socket can only ever serve the desktop that session opened.
    """
    try:
        body = json.dumps(
            binding or {}, sort_keys=True, separators=(",", ":"), default=str
        )
    except (TypeError, ValueError):  # pragma: no cover - exotic binding
        body = repr(binding)
    return "b1:" + hashlib.sha256(body.encode("utf-8")).hexdigest()[:24]


def negotiate(
    policy: LanDirectPolicy,
    *,
    peer: str,
    session_id: str,
    target: str,
    port: int = 0,
    owner: str = "",
    probe_ok: bool = True,
    endpoints=None,
    endpoint_unreachable: str = "",
    target_id: str = "",
    addresses: Sequence[str] | None = None,
) -> dict:
    """Decide the transport for one caller.  Never raises: falls back to relay."""

    if not policy.enabled:
        return relay_result("disabled")
    if not probe_ok:
        return relay_result("probe_failed")
    try:
        endpoint, host = target_endpoint(endpoints, target_id)
    except LanDirectError as failure:
        return relay_result(failure.code)
    if not same_lan(peer, [host]):
        return relay_result("not_same_lan")
    if endpoint_unreachable:
        return relay_result(endpoint_unreachable)
    try:
        token, ttl = policy.mint(session_id=session_id, target=target, owner=owner)
    except LanDirectError as failure:
        return relay_result(failure.code)
    except Exception:  # noqa: BLE001 - a broken hint must not break remote desktop
        return relay_result("lan_direct_unavailable")
    return {
        "mode": LAN_DIRECT,
        "reason": "ok",
        "endpoint": endpoint,
        "token": token,
        "expires_in_seconds": ttl,
        "engine_modes": list(LAN_DIRECT_ENGINE_MODES),
    }


def verify(
    policy: LanDirectPolicy,
    *,
    token: str,
    session_id: str,
    target: str,
    peer: str = "",
    addresses: Sequence[str] | None = None,
) -> dict:
    """Validate the token and the caller's network *without* spending it.

    The data plane still has to resolve the session's owner and client; a
    refusal there must leave the token usable, so it verifies first and
    only calls :func:`admit` once those checks have passed.
    """

    if peer:
        local = list(addresses) if addresses is not None else private_addresses()
        if not same_lan(peer, local):
            raise LanDirectError(
                "not_same_lan", "the direct client is no longer on this LAN"
            )
    claims, _ident = policy.verify(token, session_id=session_id, target=target)
    return claims


def admit(
    policy: LanDirectPolicy,
    *,
    token: str,
    session_id: str,
    target: str,
    peer: str = "",
    addresses: Sequence[str] | None = None,
) -> dict:
    """Admission gate for the data plane (raises :class:`LanDirectError`).

    The token is checked *and* the caller has to still be on this LAN: a
    token minted for a peer that later moved off-LAN must not open a socket.
    ``peer`` is optional so pure tests can exercise redeem alone.
    """

    if peer:
        local = list(addresses) if addresses is not None else private_addresses()
        if not same_lan(peer, local):
            # Checked before the token is consumed: an off-LAN caller must not be
            # able to burn a good token by presenting it from the wrong network.
            raise LanDirectError(
                "not_same_lan", "the direct client is no longer on this LAN"
            )
    return policy.redeem(token, session_id=session_id, target=target)


DIRECT_PROBE_TIMEOUT_SECONDS = 0.4


def direct_ready_proof(readiness_key: bytes, challenge: str) -> str:
    """Answer a fresh readiness challenge with this service's private key."""
    if len(challenge) != 2 * DIRECT_CHALLENGE_BYTES or any(char not in "0123456789abcdef" for char in challenge):
        return ""
    return hmac.digest(readiness_key, challenge.encode("ascii"), "sha256").hex()


async def probe_direct_endpoint(
    endpoints,
    target_id: str,
    *,
    readiness_key: bytes,
    peer: str | None = None,
    timeout: float = DIRECT_PROBE_TIMEOUT_SECONDS,
    ssl_context: ssl.SSLContext | None = None,
) -> str:
    """Confirm the TLS stream route can reach the service that opened the session."""

    try:
        url, host = target_endpoint(endpoints, target_id)
    except LanDirectError:
        # Negotiation reports the configuration or network reason directly.
        return ""
    if peer is not None and not same_lan(peer, [host]):
        return ""
    parts = urlsplit(url)
    https_url = urlunsplit(("https", parts.netloc, parts.path, "", ""))
    challenge = os.urandom(DIRECT_CHALLENGE_BYTES).hex()
    expected_proof = direct_ready_proof(readiness_key, challenge)
    try:
        async with ClientSession(timeout=ClientTimeout(total=timeout)) as session:
            async with session.head(
                https_url, ssl=ssl_context or True, allow_redirects=False,
                headers={DIRECT_CHALLENGE_HEADER: challenge},
            ) as response:
                proof = response.headers.get(DIRECT_READY_HEADER)
                if response.status == 204 and proof is not None:
                    if proof.isascii() and hmac.compare_digest(proof, expected_proof):
                        return ""
                    return "lan_direct_target_unconfirmed"
    except (ClientError, OSError, asyncio.TimeoutError, ValueError):
        pass
    return "lan_direct_target_unreachable"
