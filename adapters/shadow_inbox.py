"""Generic zero-LLM Shadow Inbox backend adapter.

Bridges any external AI coding agent into HASHI, Workbench, and HChat without
writing a provider-specific backend adapter: inbound messages are atomically
written as ``message_<timestamp>_<id>.md`` files into a configured inbox
directory, and the external agent replies asynchronously via Workbench Admin
Notify (``POST /api/admin/notify`` with ``workbench_only: true``) or HChat.
"""

from __future__ import annotations

import json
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
_DEFAULT_ACK_TEMPLATE = "📥 Delivered to shadow inbox ({filename})."


def _safe_id(value: str) -> str:
    cleaned = _SAFE_ID_RE.sub("-", str(value or "").strip()).strip("-.")
    return (cleaned or uuid4().hex[:8])[:32]


def _resolve_inbox_dir(agent_config: Any) -> Path:
    extra = dict(getattr(agent_config, "extra", {}) or {})
    raw = str(extra.get("inbox_dir") or extra.get("shadow_inbox_dir") or "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    workspace = getattr(agent_config, "workspace_dir", None)
    if workspace:
        return (Path(workspace).expanduser().resolve() / "inbox").resolve()
    raise ValueError("shadow backend requires extra.inbox_dir or workspace_dir")


class ShadowInboxAdapter(BaseBackend):
    """Zero-inference inbox-bridge backend for external AI coding agents."""

    def __init__(self, agent_config, global_config, api_key: str = None):
        super().__init__(agent_config, global_config, api_key=api_key)
        self.inbox_dir = _resolve_inbox_dir(agent_config)
        extra = dict(getattr(agent_config, "extra", {}) or {})
        self.ack_template = str(extra.get("ack_text") or _DEFAULT_ACK_TEMPLATE)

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
        now = datetime.now(timezone.utc)
        stamp = now.strftime("%Y%m%d_%H%M%S_%f")
        safe_req = _safe_id(request_id)
        filename = f"message_{stamp}_{safe_req}.md"
        final_path = self.inbox_dir / filename
        tmp_path = self.inbox_dir / f".tmp_{uuid4().hex}.md"

        agent_name = str(getattr(self.config, "name", "") or "shadow")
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

        try:
            ack_text = self.ack_template.format(filename=filename, agent=agent_name)
        except Exception:
            ack_text = _DEFAULT_ACK_TEMPLATE.format(filename=filename)
        duration_ms = round((time.perf_counter() - started) * 1000, 2)
        return BackendResponse(
            text=ack_text,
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
