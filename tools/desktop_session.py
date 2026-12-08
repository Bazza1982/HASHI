"""Manual desktop endpoint inside the existing device worker.

Each session owns its bounded preview. An OS lock is held for the whole human
control lease, including gaps between input calls. All legacy agent mutations
use the same OS lock. Native dependencies are imported only in the Windows worker.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import math
import os
import shutil
import tempfile
import threading
import time
from collections import OrderedDict
from pathlib import Path

from orchestrator.desktop_contract import CONTROL_TTL, IDLE_RESET_SECONDS, SESSION_TTL, MAX_FRAME_BYTES, ULTRA_BYTES_PER_SECOND, ULTRA_FRAME_BYTES, DesktopError, fields, frame_interval_seconds, identifier, validate_input, view_options, preview_options, PREVIEW_MAX_BYTES, PREVIEW_INTERVAL, PREVIEW_TTL_MS
from orchestrator.desktop_contract import CLIPBOARD_UPLOAD_TTL, MAX_CLIPBOARD_FILE_BYTES, clipboard_chunk, clipboard_image, clipboard_name, clipboard_text
from tools.windows_helper.desktop_capture import fit_size, jpeg_bytes
from tools.desktop_tiles import frame_plan as tile_frame_plan, pack as tile_pack


class SessionState:
    def __init__(self, last_contact):
        self.last_contact = last_contact
        self.view = None
        self.view_revision = ""
        self.view_sequence = 0
        self.display_revision = ""
        self.frame_cache = None
        self.frame_history = OrderedDict()
        self.last_capture = -100.0
        self.last_changed = -100.0
        self.frames = 0
        self.last_profile = None
        self.last_frame_bytes = 0
        self.tile_frame_id = ""
        self.tile_view = ""
        self.last_preview = -100.0
        self.last_work_seconds = 0.0


class DesktopController:
    def __init__(self, native, lock_factory, *, clock=time.monotonic, watchdog=True, clipboard=None):
        self.native, self.lock_factory, self.clock = native, lock_factory, clock
        self.guard = threading.RLock()
        self.capture_guard = threading.Lock()
        self.last_preview = -100.0
        self.owner = None
        self.device_lock = None
        self.deadline = 0.0
        self.last_contact = 0.0
        self.sessions = {}
        self.last_input = self.clock()
        self.last_seq = 0
        self.results = OrderedDict()
        self.rate_start, self.rate_count = self.clock(), 0
        # Staged clipboard files and the clipboard itself are Worker-side only.
        self.clipboard = clipboard
        self.uploads = {}
        self.stop_event = threading.Event()
        if watchdog:
            threading.Thread(target=self._watch, name="desktop-input-watchdog", daemon=True).start()

    def _get_session(self, session_id):
        sid = identifier(session_id, "session")
        now = self.clock()
        if sid not in self.sessions:
            self.sessions[sid] = SessionState(now)
        session = self.sessions[sid]
        session.last_contact = now
        return session

    def _watch(self):
        while not self.stop_event.wait(.5):
            self.expire()

    def expire(self):
        with self.guard:
            now = self.clock()
            # Staged uploads are reclaimed here too, so an abandoned transfer
            # never waits for the next one to arrive.
            self._purge_uploads(now)
            if self.owner and now >= self.deadline:
                self._release()
            elif self.owner and now - self.last_contact > IDLE_RESET_SECONDS:
                try: self.native.reset()
                except Exception: pass
            for sid, session in list(self.sessions.items()):
                if now - session.last_contact >= SESSION_TTL:
                    if self.owner and self.owner[1] == sid:
                        self._release()
                    self.sessions.pop(sid, None)

    def close(self):
        self.stop_event.set()
        with self.guard:
            for upload_id in list(self.uploads):
                self._discard_upload(upload_id)
        with self.guard:
            self._release()
            self.sessions.clear()

    def _release(self):
        try:
            if self.owner: self.native.reset()
        except Exception:
            # Windows may have switched to the secure desktop. No escalation.
            pass
        finally:
            if self.device_lock:
                self.device_lock.release()
            self.device_lock = self.owner = None
            self.deadline = 0
            self.last_seq = 0
            self.results.clear()

    def protects_input(self):
        self.expire()
        return self.owner is not None

    def _own(self, actor, session_id, lease_id):
        self.expire()
        if self.owner != (actor, session_id, lease_id):
            raise DesktopError("desktop_control_expired", 409)

    def _set_view(self, value, actor, session_id):
        with self.guard:
            self.expire()
            view = view_options(value)
            sequence = view.pop("sequence", None)
            rows, _ = self.native.displays()
            if not set(self._view_display_ids(view)).issubset({r["id"] for r in rows}):
                raise DesktopError("desktop_display_changed", 409)
            rev = self._display_revision(rows, view)
            sess = self._get_session(session_id)
            if sequence is None and sess.view_sequence or sequence is not None and sequence < sess.view_sequence:
                raise DesktopError("desktop_view_superseded", 409)
            if sequence is not None:
                if sequence == sess.view_sequence and view != sess.view:
                    raise DesktopError("desktop_view_conflict", 409)
                sess.view_sequence = sequence
            if view == sess.view and rev == sess.display_revision:
                return {"view_revision": sess.view_revision}
            if self.owner and self.owner[:2] == (actor, session_id):
                self.native.reset()
            sess.view = view
            sess.display_revision = rev
            sess.view_revision = self._view_id(session_id, view, rev)
            sess.frame_cache = None
            sess.frame_history.clear()
            sess.last_capture = -100.0
            return {"view_revision": sess.view_revision}

    def _view_id(self, session_id, view, revision):
        return hashlib.sha256(json.dumps([session_id, view, revision], sort_keys=True).encode()).hexdigest()[:24]

    @staticmethod
    def _view_display_ids(view):
        return list(view.get("display_ids") or [view["display_id"]])

    @classmethod
    def _selected_displays(cls, rows, view):
        by_id = {row["id"]: row for row in rows}
        return [by_id[display_id] for display_id in cls._view_display_ids(view) if display_id in by_id]

    @classmethod
    def _display_revision(cls, rows, view):
        # Input coordinates depend only on selected monitors. An unselected
        # monitor waking or sleeping must not revoke the current control lease.
        selected = cls._selected_displays(rows, view)
        return hashlib.sha256(json.dumps(selected, sort_keys=True).encode()).hexdigest()[:24]

    @classmethod
    def _surviving_view(cls, view, rows):
        available = {row["id"] for row in rows}
        selected = [display_id for display_id in cls._view_display_ids(view) if display_id in available]
        if not selected:
            selected = [rows[0]["id"]]
        value = {
            "small": view["small"],
            "crop": view["crop"],
            **({"display_id": selected[0]} if len(selected) == 1 else {"display_ids": selected}),
        }
        return view_options(value)

    @staticmethod
    def _view_geometry(selected, crop):
        left = min(display["x"] for display in selected)
        top = min(display["y"] for display in selected)
        right = max(display["x"] + display["width"] for display in selected)
        bottom = max(display["y"] + display["height"] for display in selected)
        width, height = right - left, bottom - top
        x, y = round(crop["x"] * width), round(crop["y"] * height)
        rect = {
            "x": left + x,
            "y": top + y,
            "width": max(1, min(width - x, round(crop["width"] * width))),
            "height": max(1, min(height - y, round(crop["height"] * height))),
        }
        regions = []
        for display in selected:
            region_left = max(rect["x"], display["x"])
            region_top = max(rect["y"], display["y"])
            region_right = min(rect["x"] + rect["width"], display["x"] + display["width"])
            region_bottom = min(rect["y"] + rect["height"], display["y"] + display["height"])
            if region_right > region_left and region_bottom > region_top:
                regions.append({"id": display["id"], "x": region_left, "y": region_top,
                                "width": region_right - region_left, "height": region_bottom - region_top})
        return rect, regions

    def handle(self, operation, args, actor, session_id):
        if not isinstance(actor, str) or not 1 <= len(actor) <= 256:
            raise DesktopError("desktop_actor_invalid", 403)
        identifier(session_id, "session")
        self.expire()
        if operation == "desktop_info":
            fields(args, set())
            rows, rev = self.native.displays()
            with self.guard:
                self._get_session(session_id)
            return {"displays": rows, "display_revision": rev, "protocol_version": 1, "preview_supported": True, "view_sequence_supported": True}
        if operation == "desktop_view":
            return self._set_view(args, actor, session_id)
        if operation == "desktop_previews":
            return self.previews(args, session_id)
        if operation == "desktop_frame":
            fields(args, {"after_frame", "refresh_profile", "engine_mode"})
            return self.frame(str(args.get("after_frame", "")), session_id, args.get("refresh_profile", "standard"),
                              args.get("engine_mode", "classic"))
        if operation == "desktop_close":
            fields(args, set())
            with self.guard:
                if self.owner and self.owner[:2] == (actor, session_id): self._release()
                self.sessions.pop(session_id or "", None)
            return {"closed": True}
        if operation == "desktop_control":
            fields(args, {"mode", "lease_id", "ttl"}, {"mode", "lease_id"})
            lease_id = identifier(args["lease_id"], "lease")
            key = (actor, session_id, lease_id)
            with self.guard:
                if args["mode"] == "release":
                    if self.owner == key: self._release()
                    return {"controlling": False}
                if args["mode"] not in {"acquire", "heartbeat"}:
                    raise DesktopError("desktop_invalid_control")
                self.native.available()
                self._get_session(session_id)
                if self.owner is None:
                    if args["mode"] != "acquire": raise DesktopError("desktop_control_expired", 409)
                    lock = self.lock_factory()
                    try: lock.acquire()
                    except Exception as exc: raise DesktopError("desktop_control_busy", 409) from exc
                    self.device_lock, self.owner = lock, key
                    self.last_seq = 0; self.results.clear()
                if self.owner != key: raise DesktopError("desktop_control_busy", 409)
                ttl = args.get("ttl", CONTROL_TTL)
                if isinstance(ttl, bool) or not isinstance(ttl, (float, int)) or not 0 < ttl <= CONTROL_TTL:
                    raise DesktopError("desktop_invalid_lease")
                self.last_contact = self.clock()
                self.deadline = self.last_contact + ttl
                return {"controlling": True, "lease_id": lease_id, "ttl_ms": round(ttl * 1000)}
        if operation == "desktop_input":
            fields(args, {"lease_id", "event"}, {"lease_id", "event"})
            return self.input(args["event"], actor, session_id, args["lease_id"])
        if operation == "desktop_clipboard_push":
            fields(args, {"kind", "text", "image_base64", "mime", "auto_paste", "lease_id"}, {"kind", "lease_id"})
            return self.clipboard_push(args, actor, session_id)
        if operation == "desktop_clipboard_file":
            fields(args, {"upload_id", "name", "index", "data_base64", "last", "size", "auto_paste", "lease_id"},
                   {"upload_id", "index", "data_base64", "lease_id"})
            return self.clipboard_file(args, actor, session_id)
        if operation == "desktop_clipboard_pull":
            fields(args, {"lease_id"}, {"lease_id"})
            return self.clipboard_pull(args, actor, session_id)
        raise DesktopError("desktop_invalid_operation")

    def _preview_available(self):
        # Native availability and actual capture errors are authoritative.
        # A locked/secure label alone cannot veto a picture the adapter can read.
        self.native.available()

    def previews(self, value, session_id):
        options = preview_options(value)
        if not self.capture_guard.acquire(blocking=False):
            raise DesktopError("desktop_capture_busy", 429)
        try:
            self._preview_available()
            rows, revision = self.native.displays()
            by_id = {row["id"]: row for row in rows}
            if revision != options["display_revision"] or not set(options["display_ids"]).issubset(by_id):
                raise DesktopError("desktop_display_changed", 409)
            with self.guard:
                sess = self.sessions.get(session_id)
                if sess is None:
                    raise DesktopError("desktop_session_expired", 410)
                now = self.clock()
                sess.last_contact = now
                if now - max(sess.last_preview, self.last_preview) < PREVIEW_INTERVAL:
                    raise DesktopError("desktop_preview_busy", 429)
                sess.last_preview = self.last_preview = now
            result = []
            for display_id in options["display_ids"]:
                row = by_id[display_id]
                rect = {key: row[key] for key in ("x", "y", "width", "height")}
                scale = min(1, 320 / rect["width"], 180 / rect["height"])
                size = (max(1, round(rect["width"] * scale)), max(1, round(rect["height"] * scale)))
                self._preview_available()
                with self.guard:
                    if self.sessions.get(session_id) is not sess:
                        raise DesktopError("desktop_session_expired", 410)
                image = self.native.capture(rect, size)
                try:
                    data = jpeg_bytes(image, max_bytes=PREVIEW_MAX_BYTES)
                finally:
                    image.close()
                from PIL import Image
                with Image.open(io.BytesIO(data)) as encoded:
                    width, height = encoded.size
                result.append({"display_id": display_id, "width": width, "height": height,
                               "jpeg": base64.b64encode(data).decode("ascii")})
            # A close or hot-plug during capture discards all prepared content.
            self._preview_available()
            if self.native.displays()[1] != revision:
                raise DesktopError("desktop_display_changed", 409)
            with self.guard:
                if self.sessions.get(session_id) is not sess:
                    raise DesktopError("desktop_session_expired", 410)
            return {"display_revision": revision, "ttl_ms": PREVIEW_TTL_MS, "previews": result}
        finally:
            self.capture_guard.release()

    def frame(self, after, session_id, refresh_profile="standard", engine_mode="classic"):
        frame_interval_seconds(refresh_profile, idle=False)
        if not self.capture_guard.acquire(blocking=False):
            raise DesktopError("desktop_capture_busy", 429)
        try:
            self.native.available()
            with self.guard:
                now = self.clock()
                sess = self._get_session(session_id)
                interval = self._frame_interval(sess, refresh_profile, now)
                cached = sess.frame_cache
                size_profile_changed = (sess.last_profile == "ultra_smooth") != (refresh_profile == "ultra_smooth")
                turbo = engine_mode == "turbo_tiles"
                # A cached classic frame cannot stand in for turbo: the viewer is holding a
                # turbo frame id, so reusing the cache answers with an unmarked JPEG and a
                # static picture would never switch engines. Turbo always goes through
                # _tile_payload, which answers a keyframe while the viewer has no baseline.
                # The cache carries its own capture time: every turbo answer refreshes the shared
                # last_capture, so measuring a cached classic frame against it reported a
                # seven-second-old picture as age_ms=0 and handed out an old frame_id that
                # the input path then refused as desktop_stale_frame.
                if cached and not size_profile_changed and not turbo and now-cached["captured_at"] < interval:
                    if refresh_profile == "ultra_smooth" and after != cached["meta"]["frame_id"]:
                        raise DesktopError("desktop_capture_busy", 429)
                    return self._project(cached, after, sess, refresh_profile)
                rows, revision = self.native.displays()
                if sess.view is None:
                    sess.view = view_options({"display_id": rows[0]["id"]})
                selected_revision = self._display_revision(rows, sess.view)
                if selected_revision != sess.display_revision:
                    if self.owner and self.owner[1] == (session_id or ""):
                        self._release()
                    sess.view = self._surviving_view(sess.view, rows)
                    sess.display_revision = self._display_revision(rows, sess.view)
                    sess.view_revision = self._view_id(session_id, sess.view, sess.display_revision)
                    sess.frame_cache = None; sess.frame_history.clear()
                view = dict(sess.view)
                view_revision = sess.view_revision
                selected = self._selected_displays(rows, view)
                display_ids = self._view_display_ids(view)
                rect, display_regions = self._view_geometry(selected, view["crop"])
            # Encoding never holds the input lock. Sessions have independent views.
            capture_at = self.clock()
            image = self.native.capture(rect, fit_size(rect["width"], rect["height"], view["small"] or refresh_profile == "ultra_smooth"))
            if len(selected) > 1:
                image = self._mask_unselected(image, rect, display_regions)
            digest = hashlib.blake2b(image.tobytes(), digest_size=16).hexdigest()
            with self.guard:
                cached = sess.frame_cache
                changed = not cached or cached["digest"] != digest or cached["meta"]["view_revision"] != view_revision or (cached["profile"] == "ultra_smooth") != (refresh_profile == "ultra_smooth")
            if turbo:
                tiled = self._tile_payload(session_id, sess, image, after, capture_at, refresh_profile,
                                           view_revision, display_ids, rect, display_regions)
                if tiled is not None: return tiled
            data = jpeg_bytes(image, max_bytes=ULTRA_FRAME_BYTES if refresh_profile == "ultra_smooth" else MAX_FRAME_BYTES) if changed else cached["data"]
            if changed:
                from PIL import Image
                with Image.open(io.BytesIO(data)) as encoded: encoded_size = encoded.size
            else: encoded_size = cached["meta"]["width"], cached["meta"]["height"]
            work_seconds = max(0.0, self.clock() - capture_at)
            with self.guard:
                if self.sessions.get(session_id) is not sess:
                    raise DesktopError("desktop_session_expired", 410)
                if view_revision != sess.view_revision:
                    raise DesktopError("desktop_view_changed", 409)
                sess.last_capture = capture_at
                sess.last_profile = refresh_profile
                sess.last_work_seconds = work_seconds
                if changed:
                    sess.frames += 1
                    sess.last_changed = capture_at
                frame_id = f"frame-{view_revision}-{sess.frames}"
                sess.last_frame_bytes = len(data) if after != frame_id else 0
                meta = {"frame_id": frame_id, "view_revision": view_revision,
                        "display_revision": revision, "display_ids": display_ids,
                        "width": encoded_size[0], "height": encoded_size[1], "rect": rect,
                        "selected_displays": selected, "display_regions": display_regions,
                        "displays": rows, "checked_at": time.time(), "cursor": self.native.cursor()}
                if len(selected) == 1:
                    meta["display_id"] = display_ids[0]
                    meta["display"] = selected[0]
                if callable(getattr(self.native, 'desktop_state', None)):
                    status = self.native.desktop_state()
                    meta['windows_locked'] = bool(status.get('locked'))
                    meta['secure_desktop'] = bool(status.get('secure_desktop'))
                sess.frame_history[frame_id] = (sess.last_capture, rect, view_revision, display_regions)
                sess.frame_history.move_to_end(frame_id)
                while len(sess.frame_history) > 8: sess.frame_history.popitem(last=False)
                sess.frame_cache = {"meta": meta, "digest": digest, "data": data, "profile": refresh_profile, "captured_at": capture_at}
                return self._project(sess.frame_cache, after, sess, refresh_profile)
        finally:
            self.capture_guard.release()

    @staticmethod
    def _mask_unselected(image, rect, display_regions):
        """Keep physical layout while blanking gaps and unselected monitors."""
        from PIL import Image
        masked = Image.new("RGB", image.size, (8, 13, 18))
        scale_x, scale_y = image.width / rect["width"], image.height / rect["height"]
        for region in display_regions:
            left = max(0, math.floor((region["x"] - rect["x"]) * scale_x))
            top = max(0, math.floor((region["y"] - rect["y"]) * scale_y))
            right = min(image.width, math.ceil((region["x"] + region["width"] - rect["x"]) * scale_x))
            bottom = min(image.height, math.ceil((region["y"] + region["height"] - rect["y"]) * scale_y))
            if right > left and bottom > top:
                masked.paste(image.crop((left, top, right, bottom)), (left, top))
        return masked

    def _project(self, cached, after, sess, refresh_profile):
        meta = dict(cached["meta"])
        now = self.clock()
        elapsed = max(0.0, now - cached.get("captured_at", sess.last_capture))
        meta["age_ms"] = round(elapsed * 1000)
        meta["cursor"] = self.native.cursor()
        meta["control_active"] = self.owner is not None
        interval = self._frame_interval(sess, refresh_profile, now)
        if refresh_profile == "ultra_smooth":
            # The interval is measured between capture starts. The completed
            # capture has already used part of that budget.
            interval = max(0.0, interval - elapsed)
        meta["next_poll_ms"] = round(interval * 1000)
        return {"meta": meta, "jpeg": None if after == meta["frame_id"] else base64.b64encode(cached["data"]).decode("ascii")}


    def _tile_payload(self, session_id, sess, image, after, capture_at, refresh_profile,
                      view_revision, display_ids, rect, display_regions):
        """Encode changed tiles for the source-side transport.

        Returns ``{"meta": ..., "patch_body_b64": ...}`` for a frame the viewer
        can splice, ``{"meta": ...}`` with ``encoding="unchanged"`` when nothing
        moved (the relay answers it as a 204 so the baseline survives), or
        ``None`` when the bundle cannot be sent inside the receiver's budget and
        the classic whole-frame path has to answer instead. Only reached for ``engine_mode=turbo_tiles``; the
        classic path never calls it, so its behaviour is unchanged.

        The delta baseline is the frame the viewer acknowledged in
        ``after_frame``: an empty or unknown value (or another view) yields a
        keyframe, so a viewer that never received the previous frame is not
        handed a delta it cannot apply. The meta carries the same geometry and
        identity fields as the classic frame, and the frame id is registered in
        the session frame history so same-frame input mapping keeps working.
        Frame dimensions and patch rectangles use the encoded picture (the
        scaled capture), while ``rect`` stays physical for input mapping.
        """
        rgb = image.convert("RGB")
        size = rgb.size
        current = rgb.tobytes()
        # The classic branch re-checks the session and the view right before it
        # commits (desktop_view_changed). A turbo frame is built from a capture
        # that can outlive a view switch, so run the same check before this path
        # touches the frame history or the delta baseline: the picture of the
        # monitor we left must never be published as the new view's frame.
        with self.guard:
            if self.sessions.get(session_id) is not sess:
                raise DesktopError("desktop_session_expired", 410)
            if view_revision != sess.view_revision:
                raise DesktopError("desktop_view_changed", 409)
            baseline = getattr(sess, "tile_frame_id", "")
            previous = getattr(sess, "tile_raw", None)
            # The delta baseline belongs to one view: a different monitor (even of
            # the same size) or a different crop gives a new view_revision, and its
            # first frame has to be a keyframe so the viewer never splices old tiles.
            if (not after or after != baseline or getattr(sess, "tile_size", None) != size
                    or getattr(sess, "tile_view", "") != view_revision):
                previous = None
        kind, rects = tile_frame_plan(previous, current, size[0], size[1])
        if kind == "unchanged":
            # Nothing moved while a confirmed baseline exists: report the static
            # picture instead of dropping out of turbo. The relay turns this into
            # an ``unchanged`` frame, so the client keeps the baseline frame id and
            # the next small change is still a delta instead of a keyframe.
            if not baseline: return None
            with self.guard:
                # A capture taken while the view was changing must not resurrect the
                # frame of the monitor we left, so re-check at commit time as well.
                if self.sessions.get(session_id) is not sess:
                    raise DesktopError("desktop_session_expired", 410)
                if view_revision != sess.view_revision:
                    raise DesktopError("desktop_view_changed", 409)
                # A still picture keeps its confirmed frame id, so the input path has
                # to keep seeing that frame as fresh: refresh the history record, not
                # only the capture clock, or a click three seconds into a static
                # picture is refused as desktop_stale_frame.
                sess.frame_history[baseline] = (capture_at, rect, view_revision, display_regions)
                sess.frame_history.move_to_end(baseline)
                while len(sess.frame_history) > 8: sess.frame_history.popitem(last=False)
                sess.last_capture = capture_at
                sess.last_profile = refresh_profile
                sess.last_frame_bytes = 0
            return {"meta": {"protocol_version": 1, "frame_id": baseline,
                             "view_revision": view_revision, "display_revision": sess.display_revision,
                             "display_ids": display_ids, "width": size[0], "height": size[1],
                             "rect": rect, "encoding": "unchanged", "patches": [],
                             "payload_length": 0, "age_ms": round((self.clock() - capture_at) * 1000)}}
        body, entries = tile_pack(rgb, rects, lambda part: jpeg_bytes(part, max_bytes=MAX_FRAME_BYTES))
        if entries and len(body) > MAX_FRAME_BYTES and kind == "tiles":
            # The receiver caps the whole binary frame, not one JPEG: a bundle of
            # many tiles can respect the per-tile limit and still be refused. One
            # JPEG of the picture always fits that budget, so send a keyframe.
            kind, rects = tile_frame_plan(None, current, size[0], size[1])
            body, entries = tile_pack(rgb, rects, lambda part: jpeg_bytes(part, max_bytes=MAX_FRAME_BYTES))
        if not entries or len(body) > MAX_FRAME_BYTES: return None
        # Only a frame that is known to be sendable becomes the baseline the next
        # frame is diffed against.
        with self.guard:
            # Encoding the tiles takes long enough for a monitor switch to land, and a
            # capture of the monitor we left must never be published as the new view's
            # frame. Re-run the session and view check the classic branch performs
            # right before it commits, then write the baseline and the history.
            if self.sessions.get(session_id) is not sess:
                raise DesktopError("desktop_session_expired", 410)
            if view_revision != sess.view_revision:
                raise DesktopError("desktop_view_changed", 409)
            sess.tile_raw, sess.tile_size = current, size
            sess.frames += 1
            frame_id = f"frame-{view_revision}-{sess.frames}"
            meta = {"protocol_version": 1, "frame_id": frame_id,
                    "view_revision": view_revision, "display_revision": sess.display_revision,
                    "display_ids": display_ids, "width": size[0], "height": size[1],
                    "rect": rect, "encoding": kind, "patches": entries,
                    "payload_length": len(body), "age_ms": round((self.clock() - capture_at) * 1000)}
            sess.last_capture = capture_at
            sess.last_profile = refresh_profile
            sess.last_frame_bytes = len(body) if after != frame_id else 0
            sess.tile_frame_id = frame_id
            sess.tile_view = view_revision
            sess.frame_history[frame_id] = (capture_at, rect, view_revision, display_regions)
            sess.frame_history.move_to_end(frame_id)
            while len(sess.frame_history) > 8: sess.frame_history.popitem(last=False)
        return {"meta": meta, "patch_body_b64": base64.b64encode(body).decode("ascii")}

    def _frame_interval(self, sess, profile, now):
        inactive = now - max(sess.last_changed, self.last_input)
        if profile == "ultra_smooth":
            if inactive > 2:
                return 0.5
            if inactive > 0.5:
                return 0.1
            return max(frame_interval_seconds(profile, idle=False), sess.last_frame_bytes / ULTRA_BYTES_PER_SECOND, sess.last_work_seconds * 2)
        return frame_interval_seconds(profile, idle=inactive > 10)

    def _clipboard(self):
        if self.clipboard is None:
            from tools.windows_helper import clipboard_bridge
            self.clipboard = clipboard_bridge
        return self.clipboard

    def _paste(self):
        """One Ctrl+V. Key releases are replayed by ``reset`` if a step fails."""
        for event in ({"kind": "key_down", "key": "ControlLeft"},
                      {"kind": "key_down", "key": "KeyV"},
                      {"kind": "key_up", "key": "KeyV"},
                      {"kind": "key_up", "key": "ControlLeft"}):
            try:
                self.native.inject(event)
            except DesktopError:
                raise
            except Exception as exc:
                raise DesktopError("desktop_clipboard_failed", 503) from exc

    def clipboard_push(self, args, actor, session_id):
        """Write text or a picture. Only the current control lease may write."""
        paste = args.get("auto_paste", False)
        if not isinstance(paste, bool):
            raise DesktopError("desktop_invalid_fields")
        kind = args["kind"]
        with self.guard:
            self._own(actor, session_id, args["lease_id"])
            self._get_session(session_id)
            if kind == "text":
                text = clipboard_text(args.get("text"))
                self._clipboard().write_text(text)
                written = {"kind": "text", "text_length": len(text)}
            elif kind == "image":
                data, mime = clipboard_image(args)
                self._clipboard().write_picture(data)
                written = {"kind": "image", "mime": mime, "bytes": len(data)}
            else:
                raise DesktopError("desktop_clipboard_invalid_kind")
            if paste:
                self._paste()
            self.last_contact = self.clock()
        return {**written, "auto_paste": paste}

    def clipboard_file(self, args, actor, session_id):
        """Stage one file in chunks, then drop it on the clipboard as CF_HDROP."""
        with self.guard:
            self._own(actor, session_id, args["lease_id"])
            self._get_session(session_id)
            upload_id = identifier(args["upload_id"], "upload")
            last, paste = args.get("last", False), args.get("auto_paste", False)
            if not isinstance(last, bool) or not isinstance(paste, bool):
                raise DesktopError("desktop_invalid_fields")
            index = args["index"]
            if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index <= 4095:
                raise DesktopError("desktop_invalid_number")
            chunk = clipboard_chunk(args["data_base64"])
            upload = self.uploads.get(upload_id)
            if index == 0:
                if upload is not None:
                    self._discard_upload(upload_id)
                upload = self._new_upload(upload_id, clipboard_name(args.get("name")), actor, session_id)
            if upload is None or (upload["actor"], upload["session"]) != (actor, session_id):
                raise DesktopError("desktop_clipboard_upload_unknown", 409)
            if index != upload["next"]:
                raise DesktopError("desktop_clipboard_upload_out_of_order", 409)
            if upload["size"] + len(chunk) > MAX_CLIPBOARD_FILE_BYTES:
                self._discard_upload(upload_id)
                raise DesktopError("desktop_clipboard_too_large", 413)
            with upload["path"].open("ab") as handle:
                handle.write(chunk)
            upload["size"] += len(chunk)
            upload["next"] += 1
            upload["touched"] = self.clock()
            if not last:
                return {"received": upload["size"], "complete": False}
            target = self._transfer_target(upload["name"])
            size = upload["size"]
            shutil.move(str(upload["path"]), str(target))
            self._discard_upload(upload_id)
            try:
                self._clipboard().write_files([str(target)])
            except Exception:
                try: target.unlink()
                except OSError: pass
                raise
            if paste:
                self._paste()
            self.last_contact = self.clock()
        return {"kind": "file", "complete": True, "name": target.name, "path": str(target), "bytes": size}

    def clipboard_pull(self, args, actor, session_id):
        """Reading is gated exactly like a keystroke: session plus control lease."""
        with self.guard:
            self._own(actor, session_id, args["lease_id"])
            self._get_session(session_id)
            return self._clipboard().read()

    def _new_upload(self, upload_id, name, actor, session_id):
        directory = Path(tempfile.mkdtemp(prefix="hashi-clipboard-"))
        upload = {"actor": actor, "session": session_id, "name": name,
                  "path": directory / "payload", "directory": directory,
                  "size": 0, "next": 0, "touched": self.clock()}
        self.uploads[upload_id] = upload
        return upload

    def _discard_upload(self, upload_id):
        upload = self.uploads.pop(upload_id, None)
        if upload is None:
            return
        try: shutil.rmtree(upload["directory"], ignore_errors=True)
        except OSError: pass

    def _purge_uploads(self, now=None):
        cutoff = (self.clock() if now is None else now) - CLIPBOARD_UPLOAD_TTL
        for upload_id in [key for key, value in self.uploads.items() if value["touched"] < cutoff]:
            self._discard_upload(upload_id)

    @staticmethod
    def _transfer_target(name):
        """Downloads\\HASHI-Transfer, never outside it, never overwriting a file."""
        root = Path(os.path.expanduser("~")) / "Downloads" / "HASHI-Transfer"
        root.mkdir(parents=True, exist_ok=True)
        resolved = (root / name).resolve()
        if resolved.parent != root.resolve():
            raise DesktopError("desktop_clipboard_invalid_name")
        candidate, number = resolved, 1
        while candidate.exists():
            candidate = resolved.with_name(f"{resolved.stem} ({number}){resolved.suffix}")
            number += 1
        return candidate

    def input(self, value, actor, session_id, lease_id):
        input_received = self.clock()
        event = validate_input(value)
        digest = hashlib.sha256(json.dumps(event, sort_keys=True).encode()).hexdigest()
        with self.guard:
            self._own(actor, session_id, lease_id)
            sess = self._get_session(session_id)
            seq = event["seq"]
            if seq in self.results:
                old_digest, receipt = self.results[seq]
                if old_digest != digest: raise DesktopError("desktop_input_conflict", 409)
                return receipt
            if seq != self.last_seq+1: raise DesktopError("desktop_input_out_of_order", 409)
            release = event["kind"] in {"reset", "up", "key_up"}
            ignored = False
            if not release:
                record = sess.frame_history.get(event["frame_id"])
                if not record or event["view_revision"] != sess.view_revision or record[2] != sess.view_revision or self.clock()-record[0] > 3:
                    error = DesktopError("desktop_stale_frame", 409)
                    error.desktop_diagnostics = {
                        "frame_age_ms": round((self.clock()-record[0])*1000) if record else -1,
                        "input_wait_ms": round((self.clock()-input_received)*1000),
                    }
                    raise error
                # Close the display-change race before mapping input coordinates.
                try:
                    rows, _ = self.native.displays()
                except DesktopError:
                    # A locked/secure desktop (or a display failure) cannot
                    # receive this input; release the OS lock so that a later
                    # acquisition after unlock succeeds immediately.
                    self._release()
                    raise
                if self._display_revision(rows, sess.view) != sess.display_revision:
                    self._release()
                    raise DesktopError("desktop_display_changed", 409)
                if self.clock()-self.rate_start >= 1: self.rate_start, self.rate_count = self.clock(), 0
                self.rate_count += 1
                if self.rate_count > 60: raise DesktopError("desktop_input_rate", 429)
                if "x" in event:
                    r = record[1]
                    event["px"] = r["x"] + round(event["x"]*(r["width"]-1))
                    event["py"] = r["y"] + round(event["y"]*(r["height"]-1))
                    regions = record[3] if len(record) > 3 else [r]
                    ignored = not any(region["x"] <= event["px"] < region["x"] + region["width"]
                                      and region["y"] <= event["py"] < region["y"] + region["height"]
                                      for region in regions)
            if not ignored:
                try:
                    self.native.inject(event)
                except DesktopError:
                    self._release()
                    raise
                except Exception as exc:
                    self._release()
                    raise DesktopError("desktop_input_failed", 503) from exc
            self.last_seq = seq
            self.last_contact = self.last_input = self.clock()
            receipt = {"seq": seq, "injected": not ignored, **({"ignored": True} if ignored else {})}
            self.results[seq] = (digest, receipt)
            while len(self.results) > 64: self.results.popitem(last=False)
            return receipt
