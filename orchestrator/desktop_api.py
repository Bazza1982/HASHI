"""Opt-in, client-neutral manual desktop API. No Agent runs or model inference."""
from __future__ import annotations

import asyncio
import base64
import hmac
import json
import logging
import os
import tempfile
import time
from dataclasses import dataclass, field
from uuid import uuid4

from aiohttp import web
from orchestrator.desktop_contract import SESSION_TTL, MAX_FRAME_BYTES, DesktopError, fields, identifier, preview_options, view_options, validate_input
from orchestrator.desktop_video import ENGINE_GPU_VIDEO, FALLBACK_ENGINE, negotiate_engine
from orchestrator.desktop_contract import CLIPBOARD_CHUNK_BYTES, MAX_CLIPBOARD_FILE_BYTES, clipboard_image, clipboard_name, clipboard_text
from orchestrator.desktop_lan_direct import (
    DIRECT_CHALLENGE_HEADER, DIRECT_READY_HEADER, LAN_DIRECT_ENGINE_MODES, STREAM_PATH,
    LanDirectError, LanDirectPolicy, admit as admit_lan_direct, binding_key,
    direct_ready_proof, negotiate as negotiate_lan_direct, probe_direct_endpoint, target_endpoint, target_identity,
    verify as verify_lan_direct,
)

logger = logging.getLogger(__name__)


@dataclass
class DesktopSession:
    owner: str
    client: str
    binding: dict
    expires: float
    last_touch: float
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


def _is_loopback(request) -> bool:
    return (getattr(request, "remote", None) or "") in {"127.0.0.1", "::1", "localhost"}


def _forwarded_for_values(headers) -> list[str]:
    """`for=` targets from the RFC 7239 Forwarded header, in header order."""
    out: list[str] = []
    for entry in str(headers.get("Forwarded") or "").split(","):
        for part in entry.split(";"):
            key, _, value = part.strip().partition("=")
            if key.strip().lower() != "for":
                continue
            value = value.strip().strip('"')
            if value.startswith("["):            # [::1]:443 / [2001:db8::1]
                value = value[1:].split("]")[0]
            elif value.count(":") == 1:          # 192.0.2.7:4431
                value = value.split(":")[0]
            if value:
                out.append(value)
    return out


def _forwarded_chain(request) -> list[str]:
    """The proxy-reported chain, or ``[]`` when it cannot be trusted as one.

    Exactly one header format is honoured per request - ``X-Forwarded-For``,
    else ``Forwarded``, else ``X-Real-IP``.  Concatenating the three (the
    previous behaviour) let a caller prepend a private address into one format
    while the proxy appended its own into another, and "take the last" then
    depended on which format happened to be parsed last.  When two formats are
    present and their last hop disagrees, the source is *unknown*: neither a
    guess nor a merge is safe, so the caller is refused instead.
    """
    headers = getattr(request, "headers", None) or {}
    formats = {
        "x-forwarded-for": [
            part.strip()
            for part in str(headers.get("X-Forwarded-For") or "").split(",")
            if part.strip()
        ],
        "forwarded": _forwarded_for_values(headers),
        "x-real-ip": (
            [str(headers.get("X-Real-IP") or "").strip()]
            if str(headers.get("X-Real-IP") or "").strip()
            else []
        ),
    }
    present = {name: chain for name, chain in formats.items() if chain}
    if not present:
        return []
    if len({chain[-1] for chain in present.values()}) > 1:
        return []
    return max(present.values(), key=len)


def _trusted_proxies(api) -> set[str]:
    """Configured addresses that are allowed to speak for a forwarded client."""
    raw = str(
        getattr(api, "lan_direct_trusted_proxies", "")
        or os.environ.get("HASHI_LAN_DIRECT_TRUSTED_PROXIES", "")
        or ""
    )
    return {item.strip() for item in raw.split(",") if item.strip()}


def _lan_endpoints(api) -> dict:
    """Per-target TLS endpoint table.

    An endpoint is announced only for the target it is configured for; a target
    without its own entry (or a table that is not a mapping) stays on the relay
    rather than borrowing another target's address.
    """

    table = getattr(api, "lan_direct_endpoints", None)
    if not isinstance(table, dict):
        raw = os.environ.get("HASHI_LAN_DIRECT_TARGETS", "")
        try:
            loaded = json.loads(raw) if str(raw).strip() else {}
        except ValueError:
            loaded = {}
        table = loaded if isinstance(loaded, dict) else {}
    return {str(key): str(value) for key, value in table.items() if str(key).strip()}


def _lan_peer(request, api=None) -> str:
    """The address the direct-plane decision is made on, or ``""`` (unknown).

    ``""`` means the source could not be established: a forwarding chain that
    arrived from something other than a configured trusted proxy, no trusted
    proxy configured at all, or two header formats that disagree.  Negotiate
    turns that into a relay; the stream refuses it outright.  A request that
    carries no forwarding headers is judged on its transport address, so a
    loopback caller (this machine) is a LAN peer.
    """
    peer = str(getattr(request, "remote", "") or "")
    headers = getattr(request, "headers", None) or {}
    forwarded = any(
        str(headers.get(name) or "").strip()
        for name in ("X-Forwarded-For", "X-Real-IP", "Forwarded")
    )
    chain = _forwarded_chain(request)
    if not chain:
        # Headers arrived but could not be reconciled into one chain: that is
        # an unknown source, not a request that carried no headers at all.
        return "" if forwarded else peer
    trusted = _trusted_proxies(api)
    if not trusted or peer not in trusted:
        # Unconfigured or unrecognised forwarder: the chain says nothing we can
        # verify, so the source stays unknown rather than being assumed LAN.
        return ""
    return chain[-1]


def _admit_and_resolve_owner(api, request) -> str:
    """Admit a desktop caller and resolve its authenticated owner.

    Trust boundary (host-level model, reviewed 2026-11-19):

    * Loopback callers (the local Workbench on 127.0.0.1/::1) are exempt from
      the HASHI admin token. Loopback reachability is a host-level boundary,
      not a Windows-session boundary: on a multi-user Windows host, a process
      in ANY OS user session can reach a service bound to 127.0.0.1, so
      reachability alone does not prove the caller belongs to the interactive
      user's own session. The supported deployment assumes a single trusted
      OS user on this workstation; under that assumption the token only binds
      the local entry to a rotatable HASHI secret and the exemption removes a
      false gate, not a real one. Multi-user hosts need a per-session boundary
      (see docs/HASHI_MANUAL_DESKTOP.md, "Multi-user hosts").
    * Remote callers keep the existing admin-token requirement. A remote hop
      with no configured admin token is always rejected.
    * A loopback caller whose owner cannot be resolved falls back to the
      reserved "workbench-local" identity; the resolved owner is pinned for
      the lifetime of the session and is never derived from the client.
    """
    if not _is_loopback(request) and (not api.admin_token or not api._check_admin_auth(request)):
        raise DesktopError("desktop_auth_required", 403)
    owner = api._v1_owner_id(request)
    if owner:
        return owner
    if _is_loopback(request):
        return "workbench-local"
    raise DesktopError("desktop_auth_required", 403)


_VIDEO_TYPES = {"h264": "video/h264", "hevc": "video/h265", "h265": "video/h265"}


def _frame_matches_grant(video, engine):
    """A worker frame may only leave when the grant actually covered it.

    The response headers are derived from the negotiation while the body comes
    from the worker, so a frame in another codec (or with a keyframe flag that
    is not a boolean) would describe one stream and deliver another.
    """

    if not isinstance(video, dict) or not isinstance(engine, dict):
        return False
    if engine.get("engine") != ENGINE_GPU_VIDEO:
        return False
    flag = video.get("keyframe")
    if not isinstance(flag, bool):
        return False
    codec = str(video.get("codec") or "").lower()
    granted = str(engine.get("codec") or "").lower()
    if codec in {"h265", "hevc"}:
        codec = "hevc"
    if granted in {"h265", "hevc"}:
        granted = "hevc"
    return bool(codec) and codec == granted and codec in {"h264", "hevc"}


def _video_frame(video, headers):
    """One encoded frame from the capture side, as a response.

    Worker contract: ``{"data_b64": str, "codec": "h264"|"hevc", "keyframe": bool}``.
    Anything else is a protocol error rather than a silently empty frame.
    """

    if not isinstance(video, dict):
        raise DesktopError("desktop_invalid_frame", 502)
    payload = video.get("data_b64")
    codec = str(video.get("codec") or "").lower()
    if not isinstance(payload, str) or codec not in _VIDEO_TYPES:
        raise DesktopError("desktop_invalid_frame", 502)
    if len(payload) > MAX_FRAME_BYTES * 4 // 3 + 8:
        raise DesktopError("desktop_frame_too_large", 502)
    data = base64.b64decode(payload, validate=True)
    if not data or len(data) > MAX_FRAME_BYTES:
        raise DesktopError("desktop_frame_too_large", 502)
    headers["X-Desktop-Keyframe"] = "1" if video.get("keyframe") is True else "0"
    return web.Response(body=data, content_type=_VIDEO_TYPES[codec], headers=headers)


class DesktopSessionService:
    def __init__(self, broker_getter, *, clock=time.monotonic):
        self.broker_getter, self.clock = broker_getter, clock
        self.sessions = {}
        self.open_lock = asyncio.Lock()

    def broker(self):
        broker = self.broker_getter()
        if broker is None: raise DesktopError("desktop_worker_unavailable", 503)
        return broker

    async def _evict_for_capacity(self):
        """Never refuse the current user: drop the least recently touched session."""
        while len(self.sessions) >= 8:
            sid = min(self.sessions, key=lambda key: self.sessions[key].last_touch)
            record = self.sessions.pop(sid)
            try:
                await self.broker().invoke_desktop(record.binding, actor_id=record.owner,
                                                   session_id=sid, operation="desktop_close", args={})
            except Exception:
                pass  # Worker-side expiry remains authoritative on lost links.

    @staticmethod
    def _refresh_target(requested, targets):
        """Resolve a requested target without ever substituting another session.

        The stable identity of a desktop target is
        (instance_id, device_id, user_session_id): one physical computer can
        run several Windows interactive sessions, each with its own worker,
        and matching by device alone can select the wrong session. A
        same-device refresh is therefore only safe when the request pins the
        same HASHI instance, device and Windows user session. A restarted
        worker may advance worker_generation and re-register under a new
        capability_id; those fields are allowed to change and are only used
        to prefer the exact re-registration. Optional physical_host_id and
        interactive_session_id identifiers are verified when both the request
        and the live target provide them.

        * An explicit request resolves to the requested session, or raises
          desktop_target_changed when it no longer exists. It never falls
          back to another user session or another HASHI instance that shares
          device_id.
        * A device-scoped request without a user session resolves only when
          the device maps to exactly one live target; an ambiguous device is
          reported as desktop_target_changed so the client re-discovers and
          sends the full identity instead of guessing a session.
        * A capability-only request resolves by unique capability identity.
        * An absent/empty request keeps the no-target discovery behaviour and
          selects the first registered target.
        """
        if not targets:
            raise DesktopError("desktop_worker_unavailable", 503)
        if not isinstance(requested, dict) or not requested:
            return targets[0]

        instance_id = requested.get("instance_id")
        device_id = requested.get("device_id")
        user_session_id = requested.get("user_session_id")
        capability_id = requested.get("capability_id")
        physical_host_id = requested.get("physical_host_id")
        interactive_session_id = requested.get("interactive_session_id")
        if not any((instance_id, device_id, user_session_id, capability_id,
                    physical_host_id, interactive_session_id)):
            return targets[0]

        if capability_id and not any((instance_id, device_id, user_session_id,
                                      physical_host_id, interactive_session_id)):
            matches = [t for t in targets if t.get("capability_id") == capability_id]
            if len(matches) == 1:
                return matches[0]
            raise DesktopError("desktop_target_changed", 409)

        def _pins_session(target):
            return (
                (not instance_id or target.get("instance_id") == instance_id)
                and (not device_id or target.get("device_id") == device_id)
                and (not user_session_id or target.get("user_session_id") == user_session_id)
                and (not physical_host_id or not target.get("physical_host_id")
                     or target.get("physical_host_id") == physical_host_id)
                and (not interactive_session_id or not target.get("interactive_session_id")
                     or target.get("interactive_session_id") == interactive_session_id)
            )

        pinned = [t for t in targets if _pins_session(t)]
        if not pinned:
            raise DesktopError("desktop_target_changed", 409)
        if capability_id:
            for target in pinned:
                if target.get("capability_id") == capability_id:
                    return target
        if len(pinned) == 1:
            return pinned[0]
        # Multiple live targets satisfy the request identity: guessing a user
        # session or an instance is exactly the substitution this guard exists
        # to prevent. The client re-discovers and sends the full identity.
        raise DesktopError("desktop_target_changed", 409)

    async def run(self, owner, body):
        b = fields(body, {"operation", "client_id", "session_id", "target", "options", "after_frame", "refresh_profile", "engine_mode", "video", "mode", "lease_id", "event"}, {"operation", "client_id"})
        client = identifier(b["client_id"], "client")
        op = b["operation"]
        for key, record in list(self.sessions.items()):
            if record.expires <= self.clock(): self.sessions.pop(key, None)
        if op == "targets":
            return {"targets": self.broker().desktop_targets(), "protocol_version": 1}
        if op == "open":
            async with self.open_lock:
                targets = self.broker().desktop_targets()
                target = self._refresh_target(b.get("target"), targets)
                sid = "desktop-"+uuid4().hex
                # Validate the target and the open operation BEFORE evicting
                # any existing session: a failed open must never disrupt an
                # active viewer. Capacity eviction only runs after the worker
                # has confirmed the new session.
                info = await self.broker().invoke_desktop(target, actor_id=owner, session_id=sid,
                                                         operation="desktop_info", args={})
                await self._evict_for_capacity()
                now = self.clock()
                record = DesktopSession(owner, client, dict(target), now+SESSION_TTL, now)
                self.sessions[sid] = record
                return {"session_id": sid, "binding": target, **info}
        sid, record = self._record(owner, client, b.get("session_id"))
        mapping = {"previews": "desktop_previews", "frame": "desktop_frame", "control": "desktop_control", "input": "desktop_input", "view": "desktop_view", "close": "desktop_close"}
        if op not in mapping: raise DesktopError("desktop_invalid_operation")
        frame_engine = None
        if op == "frame":
            args = {"after_frame": str(b.get("after_frame", ""))[:160]}
            if "refresh_profile" in b: args["refresh_profile"] = b["refresh_profile"]
            if "engine_mode" in b:
                # Tier 2 is negotiated per request: the forwarded engine is one the
                # worker can actually serve, and a refusal degrades to tiles with a
                # reason the viewer can show instead of a blank screen.
                engine = negotiate_engine(str(b["engine_mode"])[:32], video=b.get("video"))
                args["engine_mode"] = engine["engine"]
                if engine["requested"] == ENGINE_GPU_VIDEO:
                    frame_engine = engine
                    # Only useful if the worker receives it: forward the negotiated
                    # codec/encoder/settings so the capture side encodes exactly what
                    # the viewer was told to decode, instead of sending whole JPEGs.
                    if engine["engine"] == ENGINE_GPU_VIDEO:
                        args["video"] = {"codec": engine["codec"],
                                         "encoder": engine["encoder"],
                                         "settings": engine["settings"]}
        elif op == "previews": args = preview_options(b.get("options"))
        elif op == "view": args = view_options(b.get("options"))
        elif op == "input": args = {"lease_id": identifier(b.get("lease_id"), "lease"), "event": validate_input(b.get("event"))}
        elif op == "control":
            if b.get("mode") not in {"acquire", "heartbeat", "release"}: raise DesktopError("desktop_invalid_control")
            args = {"mode": b["mode"]}
            if args["mode"] != "acquire": args["lease_id"] = identifier(b.get("lease_id"), "lease")
        else: args = {}
        async def call():
            result = await self.broker().invoke_desktop(record.binding, actor_id=owner, session_id=sid,
                                                        operation=mapping[op], args=args)
            if op == "previews" and (self.sessions.get(sid) is not record or record.expires <= self.clock()):
                raise DesktopError("desktop_session_expired", 410)
            if frame_engine is not None and isinstance(result, dict):
                result = {**result, "engine": frame_engine}
            return result
        # Input is ordered separately from the frame request. Frames never hold
        # the session's mutation lock or wait behind slow keyboard rendering.
        if op in {"frame", "previews"}: return await call()
        async with record.lock:
            try:
                return await call()
            finally:
                if op == "close": self.sessions.pop(sid, None)

    def _record(self, owner, client, session_id):
        """Resolve one live session; owner and client are both pinned."""
        sid = identifier(session_id, "session")
        record = self.sessions.get(sid)
        if record is None:
            raise DesktopError("desktop_session_expired", 410)
        if not hmac.compare_digest(owner, record.owner) or not hmac.compare_digest(client, record.client):
            raise DesktopError("desktop_session_forbidden", 403)
        now = self.clock()
        record.expires = now + SESSION_TTL
        record.last_touch = now
        return sid, record

    async def clipboard_push(self, owner, body):
        """Write text or a picture through the session's active control lease."""
        b = fields(body, {"session_id", "client_id", "lease_id", "kind", "text", "image_base64", "mime", "auto_paste"},
                   {"session_id", "client_id", "lease_id", "kind"})
        sid, record = self._record(owner, identifier(b["client_id"], "client"), b["session_id"])
        lease = identifier(b["lease_id"], "lease")
        paste = b.get("auto_paste", False)
        if not isinstance(paste, bool):
            raise DesktopError("desktop_invalid_fields")
        if b["kind"] == "text":
            args = {"kind": "text", "text": clipboard_text(b.get("text")), "auto_paste": paste, "lease_id": lease}
        elif b["kind"] == "image":
            data, mime = clipboard_image(b)
            args = {"kind": "image", "image_base64": base64.b64encode(data).decode("ascii"), "mime": mime,
                    "auto_paste": paste, "lease_id": lease}
        else:
            raise DesktopError("desktop_clipboard_invalid_kind")
        async with record.lock:
            return await self.broker().invoke_desktop(record.binding, actor_id=owner, session_id=sid,
                                                      operation="desktop_clipboard_push", args=args)

    async def clipboard_file(self, owner, body, source, size: int):
        """Relay one file to the Worker in bounded chunks, then CF_HDROP it.

        ``source`` is a seekable spool, never one 50 MB bytes object: the Core
        keeps at most two chunks in memory while the Worker stages the rest.
        """
        name = clipboard_name(body.get("name", ""))
        lease = identifier(body.get("lease_id", ""), "lease")
        paste = body.get("auto_paste", False)
        if not isinstance(paste, bool):
            raise DesktopError("desktop_invalid_fields")
        sid, record = self._record(owner, identifier(body.get("client_id", ""), "client"),
                                   body.get("session_id", ""))
        if not 0 < size <= MAX_CLIPBOARD_FILE_BYTES:
            raise DesktopError("desktop_clipboard_too_large", 413)
        upload_id = "clip-" + uuid4().hex
        sent, index = 0, 0
        pending = source.read(CLIPBOARD_CHUNK_BYTES)
        if not pending:
            raise DesktopError("desktop_clipboard_invalid_file")
        while pending:
            following = source.read(CLIPBOARD_CHUNK_BYTES)
            # The session lock is taken per chunk rather than for the whole
            # file: a control heartbeat has to renew the Worker's lease between
            # chunks, or a long upload outlives the lease its chunks are
            # validated against. Order inside one upload is kept by this loop.
            async with record.lock:
                await self.broker().invoke_desktop(
                    record.binding, actor_id=owner, session_id=sid,
                    operation="desktop_clipboard_file",
                    args={"upload_id": upload_id, "name": name, "index": index,
                          "data_base64": base64.b64encode(pending).decode("ascii"),
                          "last": not following, "size": size,
                          "auto_paste": paste, "lease_id": lease})
            sent += len(pending)
            index += 1
            pending = following
        if sent != size:
            raise DesktopError("desktop_clipboard_invalid_file")
        return {"kind": "file", "name": name, "bytes": sent, "auto_paste": paste}

    async def clipboard_pull(self, owner, body):
        """Read the remote clipboard; the control lease gates it like any input."""
        b = fields(body, {"session_id", "client_id", "lease_id"},
                   {"session_id", "client_id", "lease_id"})
        sid, record = self._record(owner, identifier(b["client_id"], "client"), b["session_id"])
        return await self.broker().invoke_desktop(record.binding, actor_id=owner, session_id=sid,
                                                  operation="desktop_clipboard_pull",
                                                  args={"lease_id": identifier(b["lease_id"], "lease")})

    async def close(self):
        records, self.sessions = self.sessions, {}
        for sid, record in records.items():
            try:
                await self.broker().invoke_desktop(record.binding, actor_id=record.owner, session_id=sid,
                                                  operation="desktop_close", args={})
            except Exception:
                pass  # Worker-side expiry remains authoritative on lost links.


def register_desktop_api(api):
    service = DesktopSessionService(lambda: getattr(api.orchestrator, "capability_broker", None))
    api.desktop_service = service

    def unavailable(error, *, phase, dispatched, readonly, headers):
        from orchestrator import ui_language
        from orchestrator.api_failures import operation_failure_payload
        from orchestrator.operation_failures import operation_failure

        failure = operation_failure(error, operation="desktop", phase=phase,
                                    unconfirmed=dispatched and not readonly)
        try:
            logger.error("Desktop operation failure: %s", failure.diagnostic())
        except Exception:
            pass  # A failed diagnostic sink must not replace the response.
        effect = "not_requested" if readonly else "unconfirmed" if dispatched else "not_started"
        return web.json_response(operation_failure_payload(
            failure, error_code="desktop_unavailable", effect_state=effect,
            locale=ui_language.preferred_locale(api),
        ), status=503, headers=headers)

    async def handle(request):
        headers = {"Cache-Control": "no-store, private", "Pragma": "no-cache", "X-Content-Type-Options": "nosniff"}
        authenticated, dispatched, readonly, phase = False, False, False, "scope"
        try:
            owner = _admit_and_resolve_owner(api, request)
            authenticated, phase = True, "parse"
            if request.content_type != "application/json": raise DesktopError("desktop_json_required", 415)
            raw = bytearray()
            async for chunk in request.content.iter_chunked(8192):
                raw.extend(chunk)
                if len(raw) > 32768: raise DesktopError("desktop_request_too_large", 413)
            body = json.loads(raw)
            readonly = isinstance(body, dict) and body.get("operation") in {"targets", "frame", "previews"}
            phase, dispatched = "read" if readonly else "dispatch", True
            result = await service.run(owner, body)
            phase = "presentation"
            if body["operation"] == "frame":
                video = result.get("video")
                engine = result.get("engine") if isinstance(result, dict) else None
                if video is not None and not _frame_matches_grant(video, engine):
                    # The header would claim the negotiated codec while the body is
                    # something else: serve the frame that can actually be decoded,
                    # and never ship the mismatched one.
                    video = None
                    reason = "encoder_frame_mismatch"
                else:
                    reason = "encoder_side_not_ready"
                if isinstance(engine, dict) and engine.get("engine") == ENGINE_GPU_VIDEO and video is None:
                    # Reporting a negotiated stream the worker never produced is how a
                    # viewer ends up with a blank canvas: degrade to what actually arrived.
                    engine = {**engine, "engine": FALLBACK_ENGINE, "codec": None, "encoder": None,
                              "settings": None, "fallback_reason": reason}
                meta = result.get("meta")
                if engine:
                    # The negotiation report has to leave the box with the frame: this
                    # header is the only channel a frame response has.
                    meta = {**(meta if isinstance(meta, dict) else {}), "engine": engine}
                headers["X-Desktop-Meta"] = json.dumps(meta, ensure_ascii=True, separators=(",", ":"))
                if len(headers["X-Desktop-Meta"]) > 8192: raise DesktopError("desktop_invalid_frame", 502)
                # The granted stream wins over a tile patch when the worker sends both:
                # meta already reports the negotiated codec, so the body has to be that
                # frame. Serving the patch first made the header claim H.264 while the
                # body was tiles -- a viewer cannot decode that, and the report lied.
                if video is not None:
                    return _video_frame(video, headers)
                patch_b64 = result.pop("patch_body_b64", None)
                if patch_b64 is not None:
                    return web.Response(body=base64.b64decode(patch_b64),
                                        content_type="application/octet-stream", headers=headers)
                jpeg = result.get("jpeg")
                if jpeg is None:
                    if reason == "encoder_frame_mismatch":
                        # Nothing decodable to fall back to: say so at the protocol
                        # boundary instead of returning a frame nobody can play.
                        raise DesktopError("desktop_frame_codec_mismatch", 502)
                    return web.Response(status=204, headers=headers)
                if not isinstance(jpeg, str) or len(jpeg) > MAX_FRAME_BYTES*4//3+8:
                    raise DesktopError("desktop_frame_too_large", 502)
                data = base64.b64decode(jpeg, validate=True)
                if len(data) > MAX_FRAME_BYTES or not data.startswith(b"\xff\xd8"):
                    raise DesktopError("desktop_invalid_frame", 502)
                return web.Response(body=data, content_type="image/jpeg", headers=headers)
            return web.json_response({"ok": True, **result}, headers=headers)
        except DesktopError as exc:
            return web.json_response({"ok": False, **exc.projection()}, status=exc.status, headers=headers)
        except (ValueError, TypeError, KeyError) as exc:
            if not dispatched:
                return web.json_response({"ok": False, "error_code": "desktop_invalid_request"}, status=400, headers=headers)
            return unavailable(exc, phase=phase, dispatched=dispatched, readonly=readonly, headers=headers)
        except Exception as exc:
            if not authenticated:
                return web.json_response({"ok": False, "error_code": "desktop_unavailable"}, status=503, headers=headers)
            return unavailable(exc, phase=phase, dispatched=dispatched, readonly=readonly, headers=headers)
    CLIPBOARD_JSON_BYTES = 16 * 1024 * 1024

    async def _read_json(request, limit):
        raw = bytearray()
        async for chunk in request.content.iter_chunked(65536):
            raw.extend(chunk)
            if len(raw) > limit:
                raise DesktopError("desktop_request_too_large", 413)
        try:
            body = json.loads(bytes(raw))
        except (UnicodeDecodeError, ValueError) as exc:
            raise DesktopError("desktop_invalid_request") from exc
        if not isinstance(body, dict):
            raise DesktopError("desktop_invalid_request")
        return body

    async def _read_binary(request, limit):
        spool = tempfile.SpooledTemporaryFile(max_size=4 * 1024 * 1024)
        size = 0
        try:
            async for chunk in request.content.iter_chunked(65536):
                size += len(chunk)
                if size > limit:
                    raise DesktopError("desktop_clipboard_too_large", 413)
                spool.write(chunk)
            if not size:
                raise DesktopError("desktop_clipboard_invalid_file")
            spool.seek(0)
            return spool, size
        except BaseException:
            spool.close()
            raise

    async def clipboard_push(request):
        headers = {"Cache-Control": "no-store, private", "Pragma": "no-cache", "X-Content-Type-Options": "nosniff"}
        authenticated, dispatched, phase = False, False, "scope"
        try:
            owner = _admit_and_resolve_owner(api, request)
            authenticated, phase = True, "parse"
            if request.content_type == "application/json":
                body = await _read_json(request, CLIPBOARD_JSON_BYTES)
                phase, dispatched = "dispatch", True
                result = await service.clipboard_push(owner, body)
            elif request.content_type == "application/octet-stream":
                query = request.query
                phase = "read"
                spool, size = await _read_binary(request, MAX_CLIPBOARD_FILE_BYTES)
                try:
                    phase, dispatched = "dispatch", True
                    result = await service.clipboard_file(owner, {
                        "session_id": query.get("session_id", ""),
                        "client_id": query.get("client_id", ""),
                        "lease_id": query.get("lease_id", ""),
                        "name": query.get("name", ""),
                        "auto_paste": query.get("auto_paste", "").strip().lower() in {"1", "true", "yes"},
                    }, spool, size)
                finally:
                    spool.close()
            else:
                raise DesktopError("desktop_json_required", 415)
            return web.json_response({"ok": True, **result}, headers=headers)
        except DesktopError as exc:
            return web.json_response({"ok": False, **exc.projection()}, status=exc.status, headers=headers)
        except (ValueError, TypeError, KeyError) as exc:
            if not dispatched:
                return web.json_response({"ok": False, "error_code": "desktop_invalid_request"}, status=400, headers=headers)
            return unavailable(exc, phase=phase, dispatched=dispatched, readonly=False, headers=headers)
        except Exception as exc:
            if not authenticated:
                return web.json_response({"ok": False, "error_code": "desktop_unavailable"}, status=503, headers=headers)
            return unavailable(exc, phase=phase, dispatched=dispatched, readonly=False, headers=headers)

    async def clipboard_pull(request):
        headers = {"Cache-Control": "no-store, private", "Pragma": "no-cache", "X-Content-Type-Options": "nosniff"}
        authenticated, dispatched, phase = False, False, "scope"
        try:
            owner = _admit_and_resolve_owner(api, request)
            authenticated, phase = True, "parse"
            if request.content_type != "application/json":
                raise DesktopError("desktop_json_required", 415)
            body = await _read_json(request, 32768)
            phase, dispatched = "read", True
            result = await service.clipboard_pull(owner, body)
            return web.json_response({"ok": True, **result}, headers=headers)
        except DesktopError as exc:
            return web.json_response({"ok": False, **exc.projection()}, status=exc.status, headers=headers)
        except (ValueError, TypeError, KeyError) as exc:
            if not dispatched:
                return web.json_response({"ok": False, "error_code": "desktop_invalid_request"}, status=400, headers=headers)
            return unavailable(exc, phase=phase, dispatched=dispatched, readonly=True, headers=headers)
        except Exception as exc:
            if not authenticated:
                return web.json_response({"ok": False, "error_code": "desktop_unavailable"}, status=503, headers=headers)
            return unavailable(exc, phase=phase, dispatched=dispatched, readonly=True, headers=headers)

    async def cleanup(_app):
        await service.close()
    api.app.router.add_post("/api/v1/desktop/operation", handle)
    api.app.router.add_post("/api/v1/desktop/clipboard/push", clipboard_push)
    api.app.router.add_post("/api/v1/desktop/clipboard/pull", clipboard_pull)
    lan_direct = LanDirectPolicy(secret=str(
        getattr(api, "lan_direct_secret", "") or os.environ.get("HASHI_LAN_DIRECT_SECRET", "")
    ))
    # Session records belong to this service. A shared token-signing secret
    # cannot prove that a different listener has access to those records.
    readiness_key = os.urandom(32)

    async def lan_direct_negotiate(request):
        """Hand out a short-lived direct token, or say 'keep using the relay'."""

        try:
            owner = _admit_and_resolve_owner(api, request)
            if request.content_type != "application/json":
                raise DesktopError("desktop_json_required", 415)
            body = await _read_json(request, 8192)
            args = fields(
                body, {"session_id", "target", "client_id", "probe_ok"},
                {"session_id", "client_id"},
            )
            session_id = identifier(args["session_id"], "session")
            identifier(args["client_id"], "client")
        except DesktopError as failure:
            status = getattr(failure, "status", None) or getattr(failure, "status_code", None) or 400
            return web.json_response({"ok": False, "error": failure.code}, status=status)
        # The token has to name the session's own desktop, not whatever the
        # caller typed: resolve the live record first, so issuance is bound to
        # a real session and to the target that session actually opened.
        try:
            client_id = identifier(args["client_id"], "client")
            tracked = service.sessions.get(session_id)
            # An expired session must not be revived by a renewal: refuse it
            # here, before anything is issued or consumed.
            if tracked is not None and service.clock() >= tracked.expires:
                return web.json_response(
                    {"ok": False, "error": "desktop_session_expired"}, status=410
                )
            _, record = service._record(owner, client_id, session_id)
        except DesktopError as failure:
            status = getattr(failure, "status", None) or 400
            return web.json_response({"ok": False, "error": failure.code}, status=status)
        endpoints = _lan_endpoints(api)
        target_id = target_identity(record.binding)
        peer = _lan_peer(request, api)
        probe_ok = body.get("probe_ok", True) is not False
        unreachable = ""
        if lan_direct.enabled and lan_direct.secret and probe_ok:
            unreachable = await probe_direct_endpoint(
                endpoints, target_id, peer=peer, readiness_key=readiness_key,
            )
            if service.sessions.get(session_id) is not record or service.clock() >= record.expires:
                return web.json_response(
                    {"ok": False, "error": "desktop_session_expired"}, status=410
                )
        return web.json_response(negotiate_lan_direct(
            lan_direct,
            peer=peer,
            session_id=session_id,
            target=binding_key(record.binding),
            owner=owner,
            endpoints=endpoints,
            target_id=target_id,
            probe_ok=probe_ok,
            endpoint_unreachable=unreachable,
        ))

    async def lan_direct_ready(request):
        # The probe is independent of stream credentials and does not look up sessions.
        if not lan_direct.enabled or not lan_direct.secret:
            return web.Response(status=404)
        proof = direct_ready_proof(readiness_key, request.headers.get(DIRECT_CHALLENGE_HEADER, ""))
        if not proof:
            return web.Response(status=404)
        return web.Response(status=204, headers={
            DIRECT_READY_HEADER: proof,
            "Cache-Control": "no-store",
        })

    async def lan_direct_stream(request):
        """Direct data plane: one token, one session, frames on one socket."""

        token = str(request.query.get("token") or "")
        session_id = str(request.query.get("session_id") or "")
        client_id = str(request.query.get("client_id") or "")
        # Same rule as issuance: the data plane serves the binding the named
        # session opened.  Resolving it first also keeps a dead session from
        # burning a good token.
        record = service.sessions.get(session_id)
        if record is not None and service.clock() >= record.expires:
            record = None
        if record is None:
            return web.json_response(
                {"ok": False, "error": "desktop_session_expired"}, status=410
            )
        peer = _lan_peer(request, api)
        if not peer:
            # An unverifiable source never gets a direct socket: the library's
            # LAN check is optional (it exists for pure token tests), so the
            # production entrance refuses before the token is even verified.
            return web.json_response(
                {"ok": False, "error": "lan_direct_source_unknown"}, status=403
            )
        try:
            _, host = target_endpoint(_lan_endpoints(api), target_identity(record.binding))
            target_addresses = [host]
            claims = verify_lan_direct(
                lan_direct, token=token, session_id=session_id,
                target=binding_key(record.binding),
                peer=peer,
                addresses=target_addresses,
            )
        except LanDirectError as failure:
            status = 503 if failure.code == "lan_direct_capacity" else 401
            return web.json_response({"ok": False, "error": failure.code}, status=status)
        owner = str(claims.get("o") or "")
        # The session pins its client: no synthetic id here, the caller has to
        # present the same one it opened the session with (service.run verifies).
        if not client_id:
            return web.json_response(
                {"ok": False, "error": "lan_direct_client_required"}, status=401
            )
        try:
            # The token names a session; the socket has to present the same
            # owner and client the session was opened with.  This is the one
            # gate every frame passes, so it is where the binding is proven.
            _, record = service._record(owner, client_id, session_id)
            served = binding_key(record.binding)
            if served != str(claims.get("t") or ""):
                raise DesktopError("desktop_target_mismatch", 403)
        except DesktopError as failure:
            # Nothing is upgraded yet: answer with the real status instead of
            # closing a WebSocket that does not exist (that raised
            # UnboundLocalError and turned a 410 into a 500).
            code = getattr(failure, "status", None) or 403
            return web.json_response({"ok": False, "error": failure.code}, status=code)
        # Owner and client are proven above, so only now may the one-time
        # token be spent: a caller refused by those checks keeps it.
        try:
            admit_lan_direct(
                lan_direct, token=token, session_id=session_id,
                target=served, peer=peer,
                addresses=target_addresses,
            )
        except LanDirectError as failure:
            status = 503 if failure.code == "lan_direct_capacity" else 401
            return web.json_response(
                {"ok": False, "error": failure.code}, status=status
            )
        stream = web.WebSocketResponse(heartbeat=20.0, max_msg_size=8192)
        await stream.prepare(request)
        await stream.send_json({"type": "ready", "mode": "lan_direct",
                                "engine_modes": list(LAN_DIRECT_ENGINE_MODES)})
        after = ""
        try:
            while not stream.closed:
                # ``service.run`` returns the JSON body shape the HTTP frame
                # route already speaks: {"meta": ..., "patch_body_b64"|"jpeg": ...}.
                # Reading it as a response object (.status/.headers/.body) closed
                # the socket on the first successful Broker reply.
                result = await service.run(owner, {
                    "operation": "frame",
                    "client_id": client_id,
                    "session_id": session_id,
                    "target": served,
                    "engine_mode": "turbo_tiles",
                    "after_frame": after,
                })
                frame = result if isinstance(result, dict) else {}
                meta = frame.get("meta")
                payload = str(frame.get("patch_body_b64") or frame.get("jpeg") or "")
                if not payload:
                    await stream.send_json({"type": "unchanged"})
                else:
                    data = base64.b64decode(payload)
                    if not data.startswith(b"\xff\xd8"):
                        raise DesktopError("desktop_invalid_frame", 502)
                    await stream.send_json({"type": "frame", "meta": meta})
                    await stream.send_bytes(data)
                    if isinstance(meta, dict) and meta.get("frame_id"):
                        after = str(meta["frame_id"])
                await asyncio.sleep(1 / 30)
        except (LanDirectError, DesktopError):
            pass
        except Exception:  # noqa: BLE001 - a closed stream must not kill the API
            logger.warning("LAN direct stream ended", exc_info=True)
        finally:
            await stream.close()
        return stream

    api.app.router.add_post("/api/v1/desktop/lan-direct/negotiate", lan_direct_negotiate)
    api.app.router.add_head(STREAM_PATH, lan_direct_ready)
    api.app.router.add_get(STREAM_PATH, lan_direct_stream, allow_head=False)
    api.app.on_cleanup.append(cleanup)
# HASHI-Fingerprint: hfp_a8af9118e2034e5782459ff2ccb89843
