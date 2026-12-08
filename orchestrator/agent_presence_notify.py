"""AgentPresence Frontend Connector adapter and bounded local transport.

The companion (AgentPresence.exe) exposes a token-authenticated local API at
http://127.0.0.1:7740.  This module is the single HASHI-side integration
surface for FC.  The adapter consumes standard ``hashi.frontend-event``
envelopes; call and voice producers never import this module directly.

Mirroring is admitted by the owner-scoped ``/agentpresence on|off`` preference
(default off), stored through the connector-neutral preference service
(``orchestrator.connector_delivery_preferences``).  The standard FC route or
call subscriber list freezes that decision before this adapter runs.  A missing
token or unreachable companion is fail-open for the originating operation.
"""

from __future__ import annotations

import asyncio
import errno
import hmac
import json
import os
import socket
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from collections.abc import Callable, Mapping
from typing import Any

BASE_URL_ENV = "AGENT_PRESENCE_URL"
DEFAULT_BASE_URL = "http://127.0.0.1:7740"
TIMEOUT_SECONDS = 2.0
CONNECTOR_ID = "agentpresence"
PREFERENCE_KEY = "mirror"
VOICE_MAX_BYTES = 25 * 1024 * 1024


def _base_url() -> str:
    return str(os.environ.get(BASE_URL_ENV) or DEFAULT_BASE_URL).rstrip("/")


def _token() -> str:
    app_data = os.environ.get("APPDATA")
    if not app_data:
        return ""
    token_path = Path(app_data) / "AgentPresence" / "ap-token"
    try:
        return token_path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def token_matches(candidate: Any) -> bool:
    """Authenticate an AP-labelled ingress without exposing the local token."""
    expected = _token()
    supplied = str(candidate or "").strip()
    return bool(expected and supplied and hmac.compare_digest(expected, supplied))


def _json_request(
    method: str,
    path: str,
    payload: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """One bounded localhost AP settings request; never raises."""
    token = _token()
    data = None
    headers = {
        "User-Agent": "hashi-agent-presence/1",
        "Accept": "application/json",
    }
    if token:
        headers["X-AP-Token"] = token
    if payload is not None:
        try:
            data = json.dumps(dict(payload)).encode("utf-8")
        except (TypeError, ValueError):
            return None
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(
        _base_url() + path,
        data=data,
        headers=headers,
        method=str(method or "GET").upper(),
    )
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            if not 200 <= int(response.status) < 300:
                return None
            decoded = json.loads(response.read().decode("utf-8"))
            return dict(decoded) if isinstance(decoded, Mapping) else None
    except (
        OSError,
        ValueError,
        json.JSONDecodeError,
        urllib.error.HTTPError,
        urllib.error.URLError,
    ):
        return None


async def call_video_output(bridge_home, owner_id, binding, *, instance_id, generation):
    """Negotiate the scoped AV port using this Connector's local endpoint."""
    if not mirror_enabled(bridge_home, owner_id):
        return None
    from orchestrator.agent_presence_call_video import AgentPresenceCallVideo
    import hashlib

    material = "\n".join((str(instance_id), str(generation), str(binding["call_id"])))
    call_id = "hashi-" + hashlib.sha256(material.encode("utf-8")).hexdigest()
    port = AgentPresenceCallVideo(_base_url(), _token(), str(instance_id), call_id)
    return port if await port.probe() else None


def get_hashi_instance_binding() -> dict[str, Any] | None:
    """Read the singular HASHI instance selected in AP."""
    return _json_request("GET", "/v1/hashi")


def mirror_enabled(bridge_home: Any, owner_id: Any) -> bool:
    """Owner-scoped mirror switch; default off (fail closed for the optional sink)."""
    if bridge_home is None:
        return False
    owner = str(owner_id or "").strip()
    if not owner:
        return False
    try:
        from orchestrator.connector_delivery_preferences import (
            get_connector_preference,
        )

        return bool(
            get_connector_preference(
                bridge_home,
                owner,
                CONNECTOR_ID,
                PREFERENCE_KEY,
                default=False,
            )
        )
    except Exception:
        return False


# Transport outcomes.  The mirror has to tell an explicit refusal apart from a
# delivery whose result it never learned: a refused request was not played and
# may be retried, while a timed-out one may already be playing and must not be
# replayed.
DELIVERY_DELIVERED = "delivered"
DELIVERY_REFUSED = "refused"
DELIVERY_UNREACHED = "unreached"
DELIVERY_UNKNOWN = "unknown"

# Failure codes that prove the request never reached the companion.
_UNREACHED_ERRNOS = frozenset(
    code
    for code in (
        getattr(errno, "ECONNREFUSED", None),
        getattr(errno, "EHOSTUNREACH", None),
        getattr(errno, "ENETUNREACH", None),
        getattr(errno, "WSAECONNREFUSED", None),
    )
    if code is not None
)


def _transport_outcome(error: BaseException) -> str:
    """Classify one transport failure.  Only a proven miss may be retried."""
    if isinstance(error, (ConnectionRefusedError, socket.gaierror)):
        return DELIVERY_UNREACHED
    if isinstance(error, OSError) and getattr(error, "errno", None) in _UNREACHED_ERRNOS:
        return DELIVERY_UNREACHED
    # A timeout, a reset, or anything else raised after the request left the
    # process: the companion may have received it, so the result is unknown.
    return DELIVERY_UNKNOWN


def _status_outcome(status: int) -> str:
    """Classify one companion answer.

    Only a 4xx is a considered refusal that proves nothing was played.  A 5xx
    failed after receiving the request, so the audio may already be playing and
    the outcome is unknown; a replay must not send it again.
    """
    if 200 <= status < 300:
        return DELIVERY_DELIVERED
    if status >= 500:
        return DELIVERY_UNKNOWN
    return DELIVERY_REFUSED


def _post_outcome(path: str, *, data: bytes | None = None, content_type: str = "",
                  caption_id: str = "", caption_producer: str = "") -> str:
    """POST to the companion and classify the outcome.  Never raises."""
    token = _token()
    headers = {
        "User-Agent": "hashi-agent-presence/1",
    }
    if token:
        headers["X-AP-Token"] = token
    if content_type:
        headers["Content-Type"] = content_type
    if caption_id and caption_producer:
        headers["X-AP-Caption-Id"] = caption_id
        headers["X-AP-Caption-Producer"] = caption_producer
    request = urllib.request.Request(
        _base_url() + path, data=data, headers=headers, method="POST"
    )
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            return _status_outcome(int(response.status))
    except urllib.error.HTTPError as error:
        # The companion answered the request; whether it played the audio depends
        # on the status (see _status_outcome), not on the fact that it answered.
        return _status_outcome(int(getattr(error, "code", 0) or 0))
    except urllib.error.URLError as error:
        return _transport_outcome(getattr(error, "reason", error))
    except ValueError:
        # Nothing was sent (bad URL or header material), so a retry is safe.
        return DELIVERY_UNREACHED
    except OSError as error:
        return _transport_outcome(error)


def _post(path: str, *, data: bytes | None = None, content_type: str = "",
          caption_id: str = "", caption_producer: str = "") -> bool:
    """POST to the companion; True only when it accepted the request."""
    return (
        _post_outcome(
            path,
            data=data,
            content_type=content_type,
            caption_id=caption_id,
            caption_producer=caption_producer,
        )
        == DELIVERY_DELIVERED
    )


def _post_json_outcome(path: str, payload: dict[str, Any]) -> str:
    try:
        body = json.dumps(payload).encode("utf-8")
    except (TypeError, ValueError):
        return DELIVERY_UNREACHED
    return _post_outcome(path, data=body, content_type="application/json")


def _post_json(path: str, payload: dict[str, Any]) -> bool:
    return _post_json_outcome(path, payload) == DELIVERY_DELIVERED


def call_started(bridge_home: Any, owner_id: Any) -> bool:
    """Companion: an incoming call began (character leaves the desk to answer)."""
    if not mirror_enabled(bridge_home, owner_id):
        return False
    return _post_json("/v1/call/incoming", {})


def call_ended(bridge_home: Any, owner_id: Any) -> bool:
    """Companion: the call ended (character returns to the desk)."""
    if not mirror_enabled(bridge_home, owner_id):
        return False
    return _post_json("/v1/call/ended", {})


def voice_bytes(bridge_home: Any, owner_id: Any, data: bytes, mime_type: str) -> bool:
    """Mirror one reply audio asset so the companion plays it as speech."""
    if not mirror_enabled(bridge_home, owner_id):
        return False
    if not isinstance(data, (bytes, bytearray)) or not data:
        return False
    content_type = str(mime_type or "audio/ogg").strip() or "audio/ogg"
    return _post("/v1/voice/speak", data=bytes(data), content_type=content_type)


def message_received(instance_id: str, request_id: str) -> bool:
    """Notify AP of one validated, owner-routed user admission without its body."""
    return _post_json(
        "/v1/hashi/message-received",
        {"instance_id": instance_id, "request_id": request_id},
    )


def _receipt(
    event: Mapping[str, Any],
    endpoint_id: str,
    status: str,
) -> dict[str, Any]:
    from orchestrator.frontend_contracts import normalize_delivery_receipt

    return normalize_delivery_receipt(
        {
            "type": "hashi.delivery-receipt",
            "version": 1,
            "event_id": str(event.get("event_id") or ""),
            "endpoint_id": str(endpoint_id),
            "status": status,
            "proof": None,
        }
    )


class AgentPresenceConnectorAdapter:
    """Render relevant standard FC events to the local companion API."""

    connector_id = CONNECTOR_ID

    def __init__(
        self,
        bridge_home: Any,
        owner_id: Any,
        *,
        enabled: bool,
        media_resolver: Callable[
            [Mapping[str, Any], Mapping[str, Any]], Mapping[str, Any]
        ]
        | None = None,
        caption_resolver: Callable[[Mapping[str, Any]], Mapping[str, Any] | None] | None = None,
    ) -> None:
        self.bridge_home = bridge_home
        self.owner_id = str(owner_id or "").strip()
        self.enabled = bool(enabled)
        self.media_resolver = media_resolver
        self.caption_resolver = caption_resolver

    async def dispatch(
        self,
        event: Mapping[str, Any],
        *,
        endpoint_id: str,
    ) -> dict[str, Any]:
        from orchestrator.frontend_connector_registry import require_connector_event

        require_connector_event(self.connector_id, event)
        if not self.enabled:
            return _receipt(event, endpoint_id, "skipped")

        semantic_kind = str(event.get("semantic_kind") or "").strip().casefold()
        if semantic_kind in {"call.started", "call.ended"}:
            facts = {
                str(item.get("key")): item.get("value")
                for block in event.get("content_blocks") or ()
                if isinstance(block, Mapping) and block.get("type") == "key_value"
                for item in block.get("items") or ()
                if isinstance(item, Mapping)
            }
            # Only /phone owns departure. /call negotiates its scoped AV sink.
            if facts.get("mode") != "phone" or not facts.get("call_id") or not facts.get("instance_id"):
                return _receipt(event, endpoint_id, "skipped")
            path = "/v1/phone/start" if semantic_kind == "call.started" else "/v1/phone/end"
            accepted = await asyncio.to_thread(
                _post_json, path,
                {"call_id": facts["call_id"], "instance_id": facts["instance_id"]},
            )
            return _receipt(event, endpoint_id, "accepted" if accepted else "unknown")

        # The active call Connector owns call audio.  AgentPresence consumes
        # only the call lifecycle so its away/hold animation cannot be
        # displaced by the ordinary phone-reply animation, and one machine
        # never plays the same synthesized turn through two local frontends.
        if str(event.get("presentation_channel") or "").strip().casefold() == "call":
            return _receipt(event, endpoint_id, "skipped")

        caption_accepted = False
        caption = None
        if callable(self.caption_resolver):
            try:
                caption = await asyncio.to_thread(self.caption_resolver, event)
                if caption:
                    caption_accepted = await asyncio.to_thread(
                        _post_json, "/v1/captions/project",
                        {"producer_id": "hashi:" + str(caption["target"]["instance_id"]) + ":" + str(caption["target"]["agent_id"]),
                         "caption": dict(caption)},
                    )
            except Exception:
                pass  # Optional captions cannot disrupt delivery or expose diagnostic text.

        media_refs = [
            block
            for block in event.get("content_blocks") or ()
            if isinstance(block, Mapping)
            and str(block.get("type") or "").casefold() == "media_ref"
            and str(block.get("role") or "").casefold() in {"voice", "voice_message"}
        ]
        if not media_refs or not callable(self.media_resolver):
            return _receipt(event, endpoint_id, "accepted" if caption_accepted else "skipped")

        outcomes: list[str] = []
        for media_ref in media_refs:
            try:
                resolved = self.media_resolver(event, media_ref)
                declared_size = (
                    int(resolved.get("size_bytes") or 0)
                    if isinstance(resolved, Mapping)
                    else 0
                )
                if declared_size > VOICE_MAX_BYTES:
                    outcomes.append("skipped")
                    continue
                payload = (
                    resolved.get("data") if isinstance(resolved, Mapping) else None
                )
                mime_type = (
                    str(resolved.get("mime_type") or "audio/ogg")
                    if isinstance(resolved, Mapping)
                    else "audio/ogg"
                )
            except Exception:
                outcomes.append("failed")
                continue
            if not isinstance(payload, (bytes, bytearray)) or not payload:
                outcomes.append("skipped")
                continue
            if len(payload) > VOICE_MAX_BYTES:
                outcomes.append("skipped")
                continue
            caption_headers = {}
            if caption and caption.get("source") == "voice":
                caption_headers = {"caption_id": caption["caption_id"],
                                   "caption_producer": "hashi:" + str(caption["target"]["instance_id"]) + ":" + str(caption["target"]["agent_id"])}
            accepted = await asyncio.to_thread(
                _post,
                "/v1/voice/speak",
                data=bytes(payload),
                content_type=mime_type,
                **caption_headers,
            )
            outcomes.append("accepted" if accepted else "unknown")

        if "unknown" in outcomes:
            status = "unknown"
        elif "failed" in outcomes:
            status = "failed"
        elif "accepted" in outcomes:
            status = "accepted"
        else:
            status = "skipped"
        return _receipt(event, endpoint_id, status)


# --- owner-requested admin-notice mirror -----------------------------------
#
# The mirror is optional, so its receipt must never hold the Workbench delivery
# for longer than the bounded wait the handler applies.  One attempt is tracked
# per publication (``caption_id`` derives from the published message id, which
# is stable across retries of the same ``publication_id``) so a replayed
# request cannot play the same audio twice.
MIRROR_ACCEPTED = "accepted"
MIRROR_PROCESSING = "processing"
MIRROR_DELIVERED = "delivered"
MIRROR_PARTIAL = "partial"
MIRROR_FAILED = "failed"
MIRROR_SKIPPED = "skipped"
# The companion may have played it; never replayed.
MIRROR_UNKNOWN = "unknown"

MIRROR_LEDGER_LIMIT = 256
_MIRROR_LEDGER: dict[str, dict[str, Any]] = {}
_MIRROR_LEDGER_LOCK = threading.Lock()


def _receipt_of(entry: Mapping[str, Any], **extra: Any) -> dict[str, Any]:
    receipt = {key: value for key, value in entry.items() if key != "event"}
    receipt.update(extra)
    return receipt


def _sink_state(outcome: str) -> str:
    """Map one transport outcome onto the state reported for that sink.

    A refused or unreachable request was not played, so it is a plain ``failed``
    that a later attempt may retry.  An unknown outcome may already be playing,
    so it is reported as ``unknown`` and the ledger never replays it.
    """
    if outcome == DELIVERY_DELIVERED:
        return "delivered"
    if outcome in (DELIVERY_REFUSED, DELIVERY_UNREACHED):
        return "failed"
    return MIRROR_UNKNOWN


def _mirror_status(requested: list[str]) -> str:
    """Settle the attempt from the sinks this call actually asked for.

    A sink the request never asked for cannot demote it: a pure-audio mirror
    (``caption: not_requested, speech: delivered``) is a full success, while a
    caption that was asked for and refused still makes the attempt ``partial``.
    """
    delivered = sum(1 for state in requested if state == "delivered")
    if requested and delivered == len(requested):
        return MIRROR_DELIVERED
    if delivered:
        return MIRROR_PARTIAL
    if MIRROR_UNKNOWN in requested:
        return MIRROR_UNKNOWN
    return MIRROR_FAILED


def _record_mirror(
    caption_id: str,
    state: str,
    *,
    caption: str | None = None,
    speech: str | None = None,
    reason: str = "",
) -> dict[str, Any]:
    """Record one attempt state and release the waiter once it is final."""
    with _MIRROR_LEDGER_LOCK:
        entry = _MIRROR_LEDGER.get(caption_id)
        if entry is None:
            entry = {"caption": "pending", "speech": "pending", "event": threading.Event()}
            _MIRROR_LEDGER[caption_id] = entry
        entry["status"] = state
        if caption is not None:
            entry["caption"] = caption
        if speech is not None:
            entry["speech"] = speech
        if reason:
            entry["reason"] = reason
        entry["updated_at"] = time.time()
        if state not in (MIRROR_ACCEPTED, MIRROR_PROCESSING):
            entry["event"].set()
        _prune_ledger_locked()
        return _receipt_of(entry)


def _prune_ledger_locked(reserve: int = 0) -> None:
    """Free ``reserve`` slots by dropping settled attempts; holds the ledger lock.

    The claim path asks for one free slot.  Pruning only when the ledger already
    *exceeded* the limit meant a ledger sitting exactly at the limit with every
    record settled pruned nothing and then refused every new publication
    forever, so no new audio was ever mirrored again.  Settled records have to be
    reclaimed for a new key, oldest first.

    An attempt still ``accepted`` or ``processing`` is the de-duplication record a
    retry of the same publication reads, so it is never evicted to make room: a
    replay would otherwise send the audio a second time.  ``failed`` records go
    first, because a retry of a failed publication starts a fresh attempt anyway
    and that record therefore protects nothing; ``delivered`` / ``unknown`` are
    the ones that must keep a replay silent for as long as the ledger allows.
    """
    overflow = len(_MIRROR_LEDGER) + max(0, reserve) - MIRROR_LEDGER_LIMIT
    if overflow <= 0:
        return
    settled = [
        key
        for key, entry in _MIRROR_LEDGER.items()
        if entry.get("status") not in (MIRROR_ACCEPTED, MIRROR_PROCESSING)
    ]
    settled.sort(key=lambda key: _MIRROR_LEDGER[key].get("status") != MIRROR_FAILED)
    for stale in settled[:overflow]:
        _MIRROR_LEDGER.pop(stale, None)


def _claim_mirror_locked(key: str) -> dict[str, Any] | None:
    """Take this publication for a new attempt; caller holds the ledger lock.

    Returns ``None`` when every slot still belongs to an attempt in flight: those
    placeholders are not evictable, so the new attempt is refused instead.  It is
    reported as ``failed`` because nothing was sent, so a later retry is safe.
    A settled record is reclaimed for the new key, otherwise a ledger that
    reached the limit would refuse new publications for the rest of the process.
    """
    entry = _MIRROR_LEDGER.get(key)
    if entry is None:
        _prune_ledger_locked(reserve=1)
        if len(_MIRROR_LEDGER) >= MIRROR_LEDGER_LIMIT:
            return None
        entry = {"event": threading.Event()}
        _MIRROR_LEDGER[key] = entry
    entry["event"].clear()  # a retry waits for its own outcome, not the old one
    entry["status"] = MIRROR_ACCEPTED
    entry["caption"] = "pending"
    entry["speech"] = "pending"
    entry.pop("reason", None)
    entry["updated_at"] = time.time()
    _prune_ledger_locked()
    return _receipt_of(entry)


def mirror_receipt(caption_id: str) -> dict[str, Any] | None:
    """Read the recorded receipt for one publication, or None when unknown."""
    with _MIRROR_LEDGER_LOCK:
        entry = _MIRROR_LEDGER.get(str(caption_id))
        return None if entry is None else _receipt_of(entry)


def await_mirror_receipt(caption_id: str, timeout: float) -> dict[str, Any] | None:
    """Block at most ``timeout`` until the attempt is finished (bounded wait)."""
    with _MIRROR_LEDGER_LOCK:
        entry = _MIRROR_LEDGER.get(str(caption_id))
    if entry is None:
        return None
    entry["event"].wait(max(0.0, float(timeout)))
    return mirror_receipt(caption_id)


def start_mirror_notice(
    caption_key: str,
    bridge_home: Any,
    owner_id: Any,
    **notice: Any,
) -> dict[str, Any]:
    """Begin one mirror attempt for this publication and return its receipt.

    Returns ``skipped`` when the owner switch is off, the receipt of the earlier
    attempt (``deduplicated: true``) when this publication was already mirrored,
    otherwise ``accepted`` and the attempt runs on a daemon thread.  A previous
    ``failed`` attempt is retried because nothing reached the companion.
    """
    key = str(caption_key)
    if not mirror_enabled(bridge_home, owner_id):
        return {"status": MIRROR_SKIPPED, "reason": "disabled"}
    with _MIRROR_LEDGER_LOCK:
        prior = _MIRROR_LEDGER.get(key)
        if prior is not None and prior.get("status") != MIRROR_FAILED:
            # A replay of the same publication must not play the audio again.
            # That includes an attempt whose delivery outcome is unknown: the
            # companion may already be playing it, so only a confirmed failure
            # (`failed` = refused or unreachable) is retried.
            return _receipt_of(prior, deduplicated=True)
        # Claim the publication in the same critical section as the lookup, so
        # two replays racing on one publication cannot both start an attempt.
        receipt = _claim_mirror_locked(key)
    if receipt is None:
        return {"status": MIRROR_FAILED, "reason": "mirror_ledger_full"}
    threading.Thread(
        target=_run_mirror,
        args=(key, bridge_home, owner_id),
        kwargs=dict(notice),
        name="ap-mirror",
        daemon=True,
    ).start()
    return receipt


def _run_mirror(caption_key: str, bridge_home: Any, owner_id: Any, **notice: Any) -> None:
    _record_mirror(caption_key, MIRROR_PROCESSING)
    try:
        outcome = mirror_notice(bridge_home, owner_id, **notice)
    except Exception:  # the worker must never surface an exception
        outcome = {"status": MIRROR_FAILED, "reason": "mirror_error"}
    _record_mirror(
        caption_key,
        str(outcome.get("status") or MIRROR_FAILED),
        caption=str(outcome.get("caption") or "pending"),
        speech=str(outcome.get("speech") or "pending"),
        reason=str(outcome.get("reason") or ""),
    )


def mirror_notice(
    bridge_home: Any,
    owner_id: Any,
    *,
    instance_id: str,
    agent_id: str,
    session_id: str,
    context_generation: int,
    text: str,
    caption_id: str,
    sequence: int,
    route_revision: int,
    audio: bytes | None = None,
    mime_type: str = "",
) -> dict[str, Any]:
    """Mirror one owner-approved admin notice as a caption and optional speech.

    Admin notices reach the companion outside the standard Frontend Event
    route, so this is the one direct caller.  Every sink stays best effort and
    this function never raises; the returned mapping reports each sink
    separately so a rejected caption with an accepted speech is ``partial``
    rather than a full success, and only the sinks this call asked for decide
    the overall state.
    """
    if not mirror_enabled(bridge_home, owner_id):
        return {"status": MIRROR_SKIPPED, "reason": "disabled"}
    body = str(text or "").strip()
    payload = bytes(audio or b"")
    if not body and not payload:
        return {"status": MIRROR_SKIPPED, "reason": "empty"}
    if len(payload) > VOICE_MAX_BYTES:
        return {"status": MIRROR_SKIPPED, "reason": "audio_too_large"}
    producer = "hashi:" + str(instance_id) + ":" + str(agent_id)
    caption: dict[str, Any] | None = None
    captioned = "not_requested"
    if body:
        caption = {
            "target": {
                "instance_id": str(instance_id),
                "agent_id": str(agent_id),
                "session_id": str(session_id),
                "context_generation": int(context_generation),
                "route_revision": int(route_revision),
            },
            "caption_id": str(caption_id),
            "sequence": int(sequence),
            "speaker": "assistant",
            "text": body,
            "phase": "preparing" if payload else "final",
            "source": "voice" if payload else "text",
            "call_id": "",
            "speech_id": "",
        }
        # The caption is the subtitle record: post it even when speech follows,
        # so a companion that drops the audio still shows the text.
        captioned = _sink_state(
            _post_json_outcome(
                "/v1/captions/project", {"producer_id": producer, "caption": caption}
            )
        )
    spoken = "not_requested"
    if payload:
        headers = (
            {"caption_id": str(caption["caption_id"]), "caption_producer": producer}
            if caption
            else {}
        )
        spoken = _sink_state(
            _post_outcome(
                "/v1/voice/speak",
                data=payload,
                content_type=str(mime_type or "audio/ogg").strip() or "audio/ogg",
                **headers,
            )
        )
    requested = [state for state in (captioned, spoken) if state != "not_requested"]
    return {
        "status": _mirror_status(requested),
        "caption": captioned,
        "speech": spoken,
    }


__all__ = [
    "BASE_URL_ENV",
    "AgentPresenceConnectorAdapter",
    "CONNECTOR_ID",
    "DELIVERY_DELIVERED",
    "DELIVERY_REFUSED",
    "DELIVERY_UNKNOWN",
    "DELIVERY_UNREACHED",
    "DEFAULT_BASE_URL",
    "PREFERENCE_KEY",
    "TIMEOUT_SECONDS",
    "VOICE_MAX_BYTES",
    "call_ended",
    "call_started",
    "get_hashi_instance_binding",
    "mirror_enabled",
    "message_received",
    "await_mirror_receipt",
    "mirror_notice",
    "mirror_receipt",
    "MIRROR_UNKNOWN",
    "start_mirror_notice",
    "token_matches",
    "voice_bytes",
]
