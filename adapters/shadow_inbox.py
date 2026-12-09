"""Generic zero-LLM Shadow Inbox backend adapter.

Bridges any external AI coding agent into HASHI, Workbench, and HChat without
writing a provider-specific backend adapter: inbound messages are atomically
written as ``message_<timestamp>_<id>.md`` files into a configured inbox
directory, and the external agent replies asynchronously via Workbench Admin
Notify (``POST /api/admin/notify`` with ``workbench_only: true``) or HChat.
Delivery is silent: the inbox file is the receipt, so no acknowledgement
bubble is posted back into the chat stream.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from adapters.base import BackendCapabilities, BackendResponse, BaseBackend, TokenUsage
from adapters.stream_events import StreamCallback

_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9_.-]+")

# Presence heartbeat published by the external watcher (docs/SHADOW_INBOX.md).
_PRESENCE_FILENAME = ".presence.json"
_PRESENCE_TTL_DEFAULTS = {"listening": 45.0, "processing": 120.0}
_PRESENCE_MAX_TTL = 3600.0
_OFFLINE_ERROR = "Shadow agent is offline (no active background listener)."
_WINDOWS_QUERY_LIMITED = 0x1000
_WINDOWS_STILL_ACTIVE = 259
_WINDOWS_ACCESS_DENIED = 5


def _safe_id(value: str) -> str:
    cleaned = _SAFE_ID_RE.sub("-", str(value or "").strip()).strip("-.")
    return (cleaned or uuid4().hex[:8])[:32]


def _resolve_inbox_dir(agent_config: Any, base: Path | str | None = None) -> Path:
    """Resolve the inbox directory of a Shadow agent.

    ``base`` is the HASHI root the configuration was read from.  A relative
    ``inbox_dir``/``workspace_dir`` is resolved against it, so a configured
    ``inbox`` lands under the instance root instead of the process working
    directory; absolute values are unaffected.
    """

    extra = dict(getattr(agent_config, "extra", {}) or {})
    root = Path(base).expanduser() if base is not None else None

    def _absolutise(value: Any) -> Path:
        text = str(value or "").strip()
        # Workspace configuration may address the instance root as ``@home``:
        # without stripping it a literal ``@home`` directory appears next to the
        # instance and the inbox lands in the wrong place.
        lowered = text.lower()
        if lowered.startswith("@home/") or lowered.startswith("@home\\"):
            text = text[6:]
        path = Path(text).expanduser()
        if root is not None and not path.is_absolute():
            path = root / path
        return path.resolve()

    raw = str(extra.get("inbox_dir") or extra.get("shadow_inbox_dir") or "").strip()
    if raw:
        return _absolutise(raw)
    workspace = getattr(agent_config, "workspace_dir", None)
    if workspace:
        return (_absolutise(workspace) / "inbox").resolve()
    raise ValueError("shadow backend requires extra.inbox_dir or workspace_dir")


def _parse_utc(value: Any) -> datetime | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    if raw[-1:] in ("Z", "z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _presence_ttl(data: Mapping[str, Any], state: str) -> float:
    default = _PRESENCE_TTL_DEFAULTS[state]
    try:
        ttl = float(data.get("ttl_seconds", default))
    except (TypeError, ValueError):
        return default
    return ttl if 0 < ttl <= _PRESENCE_MAX_TTL else default


def _pid_alive(pid: int) -> bool:
    """Return whether ``pid`` is a live process on this host."""
    if pid <= 0:
        return False
    if os.name == "nt":
        return _windows_pid_alive(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # alive, owned by another user
    except OSError:
        return False
    return True


def _windows_pid_alive(pid: int) -> bool:
    # os.kill(pid, 0) is NOT a liveness probe on Windows (it terminates the
    # process), so ask the process handle for its exit code instead.
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetExitCodeProcess.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    handle = kernel32.OpenProcess(_WINDOWS_QUERY_LIMITED, False, int(pid))
    if not handle:
        # Access denied still means the process exists.
        return ctypes.get_last_error() == _WINDOWS_ACCESS_DENIED
    try:
        code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return code.value == _WINDOWS_STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def _presence_detail(data: Mapping[str, Any] | None) -> tuple[bool, str]:
    """Interpret one ``.presence.json`` payload as (online, reason)."""
    if not isinstance(data, Mapping):
        return False, "no usable .presence.json in the inbox"
    state = str(data.get("state") or "").strip().casefold()
    if state not in _PRESENCE_TTL_DEFAULTS:
        return False, f"presence state {state or '<empty>'} is not listening"
    ttl = _presence_ttl(data, state)
    updated = _parse_utc(data.get("updated_at"))
    if updated is None:
        return False, "presence has no valid updated_at"
    age = (datetime.now(timezone.utc) - updated).total_seconds()
    if age > ttl:
        return False, f"presence is stale ({age:.0f}s old, ttl {ttl:.0f}s)"
    if state == "listening":
        try:
            pid = int(data.get("pid"))
        except (TypeError, ValueError):
            return False, "listening presence has no pid"
        if not _pid_alive(pid):
            return False, f"listening process {pid} is gone"
    return True, state


class ShadowInboxAdapter(BaseBackend):
    """Zero-inference inbox-bridge backend for external AI coding agents."""

    def __init__(self, agent_config, global_config, api_key: str = None):
        super().__init__(agent_config, global_config, api_key=api_key)
        self.inbox_dir = _resolve_inbox_dir(agent_config)
        self.logger = logging.getLogger(f"Backend.Shadow.{self.config.name}")

    def _presence_path(self) -> Path:
        return self.inbox_dir / _PRESENCE_FILENAME

    def _read_presence(self) -> dict[str, Any] | None:
        try:
            raw = self._presence_path().read_bytes()
        except OSError:
            return None
        try:
            # ``utf-8-sig`` tolerates a BOM a writer may prepend. Any other
            # encoding (a heartbeat saved as UTF-16, say) is an unusable
            # marker, not a crash: it must reach the same retryable
            # ``shadow_offline`` answer as a missing file.
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            return None
        try:
            data = json.loads(text)
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    async def _presence_status(self) -> tuple[bool, str]:
        data = self._read_presence()
        if data is None and self._presence_path().exists():
            # A watcher that rewrites the file in place can be caught
            # mid-write; retry once before declaring the listener gone.
            await asyncio.sleep(0.05)
            data = self._read_presence()
        return _presence_detail(data)

    def _define_capabilities(self) -> BackendCapabilities:
        return BackendCapabilities(
            supports_sessions=False,
            supports_files=False,
            supports_tool_use=False,
            supports_thinking_stream=False,
            supports_headless_mode=True,
            input_modalities=frozenset({"text"}),
            output_modalities=frozenset({"text"}),
            api_surface="shadow_inbox",
            continuation_mode="reconstructed",
            tool_request_mode="none",
            recovery_mode="reconstruct_safe",
            reasoning_transport="absent",
        )

    async def initialize(self) -> bool:
        self.inbox_dir.mkdir(parents=True, exist_ok=True)
        return True

    async def generate_response(
        self,
        prompt: str,
        request_id: str,
        is_retry: bool = False,
        silent: bool = False,
        on_stream_event: StreamCallback = None,
        request_content: Mapping[str, Any] | None = None,
    ) -> BackendResponse:
        started = time.perf_counter()
        self.inbox_dir.mkdir(parents=True, exist_ok=True)
        agent_name = str(getattr(self.config, "name", "") or "shadow")
        online, presence = await self._presence_status()
        if not online:
            # Never hand a message to nobody: the chat would sit on a
            # typing indicator until the run times out.
            self.logger.warning(
                "Shadow inbox refused for agent=%s: %s", agent_name, presence
            )
            return BackendResponse(
                text="",
                duration_ms=round((time.perf_counter() - started) * 1000, 2),
                is_success=False,
                error=_OFFLINE_ERROR,
                stop_reason="shadow_offline",
                error_code="shadow_offline",
                error_retryable=True,
                structured_data={"shadow_presence": presence},
            )
        now = datetime.now(timezone.utc)
        stamp = now.strftime("%Y%m%d_%H%M%S_%f")
        safe_req = _safe_id(request_id)
        filename = f"message_{stamp}_{safe_req}.md"
        final_path = self.inbox_dir / filename
        tmp_path = self.inbox_dir / f".tmp_{uuid4().hex}.md"

        meta = {
            "agent": agent_name,
            "request_id": str(request_id or ""),
            "received_at": now.isoformat().replace("+00:00", "Z"),
            "is_retry": bool(is_retry),
            "silent": bool(silent),
        }
        lines = [
            "---",
            f"agent: {json.dumps(meta['agent'], ensure_ascii=False)}",
            f"request_id: {json.dumps(meta['request_id'], ensure_ascii=False)}",
            f"received_at: {json.dumps(meta['received_at'])}",
            f"is_retry: {str(meta['is_retry']).lower()}",
            f"silent: {str(meta['silent']).lower()}",
            "---",
            "",
            str(prompt or ""),
            "",
        ]
        if request_content:
            lines.extend(
                [
                    "<!-- request_content -->",
                    "```json",
                    json.dumps(dict(request_content), ensure_ascii=False, default=str),
                    "```",
                    "",
                ]
            )
        payload = "\n".join(lines).encode("utf-8")
        try:
            with open(tmp_path, "wb") as handle:
                handle.write(payload)
                handle.flush()
            os.replace(tmp_path, final_path)
        except Exception:
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except OSError:
                pass
            raise

        duration_ms = round((time.perf_counter() - started) * 1000, 2)
        self.logger.info(
            "Shadow inbox delivered %s for agent=%s", filename, agent_name
        )
        return BackendResponse(
            text="",
            duration_ms=duration_ms,
            is_success=True,
            stop_reason="shadow_inbox_delivered",
            usage=TokenUsage(),
            structured_data={
                "inbox_file": str(final_path),
                "filename": filename,
                "agent": agent_name,
            },
        )

    async def handle_new_session(self) -> bool:
        return True

    async def shutdown(self):
        return None
