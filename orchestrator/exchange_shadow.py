"""Direct Shadow-inbox delivery for Exchange ingress.

A Shadow agent runs no Worker: its durable destination is its own inbox
directory.  ``_schedule_key`` rejected every recipient without a live runtime,
so a public Exchange delivery addressed to a Shadow agent could never leave
``accepted``: each retry hit the same gate and released the record again.

This module answers the two questions the schedule path needs:

``shadow_inbox_dir``  is this recipient a Shadow agent, and where is its inbox;
``deliver_shadow_inbox``  write the delivery there in the same shape the Shadow
backend itself writes, idempotently, so a retried schedule does not duplicate it.

Only agents configured *solely* with the Shadow backend qualify; every other
agent keeps the existing runtime requirement untouched.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

from adapters.shadow_inbox import (
    _PRESENCE_FILENAME,
    _presence_detail,
    _resolve_inbox_dir,
    _safe_id,
)
from orchestrator.config_json import read_config_json

__all__ = ["deliver_shadow_inbox", "shadow_inbox_dir"]

LOG = logging.getLogger(__name__)



class ShadowInboxOffline(RuntimeError):
    """The recipient is a Shadow agent whose inbox watcher is not running.

    ``deliver_shadow_inbox`` used to answer ``None`` for this case as well as
    for "not a Shadow agent", so the caller continued into ordinary runtime
    scheduling and reported the delivery ``scheduled`` although no inbox file
    existed and no process would ever read it.  Offline is a recoverable
    condition: the caller must leave the record ``accepted`` so the recovery
    loop retries it once the watcher is back.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason or "offline")
        self.reason = reason or "offline"


def _shadow_row(hashi_root: Path | str, agent_id: str) -> Mapping[str, Any] | None:
    try:
        document = read_config_json(Path(hashi_root) / "agents.json")
    except (OSError, UnicodeError, ValueError):
        return None
    rows = document.get("agents") if isinstance(document, Mapping) else None
    for raw in rows or ():
        if not isinstance(raw, Mapping):
            continue
        if str(raw.get("name") or "") != agent_id:
            continue
        if raw.get("is_active", True) is False:
            return None
        return raw
    return None


def shadow_inbox_dir(hashi_root: Path | str, agent_id: str) -> Path | None:
    """Return the inbox directory of a Shadow agent, or ``None``.

    ``None`` means "not a Shadow recipient": the caller must keep its existing
    behaviour for that agent.
    """

    row = _shadow_row(hashi_root, agent_id)
    if row is None:
        return None
    # Imported here so this module stays importable without the runtime config
    # graph; the predicate itself is shared with the loader rather than copied.
    from orchestrator.config import _is_pure_shadow_agent

    if not _is_pure_shadow_agent(row.get("active_backend"), row.get("allowed_backends")):
        return None
    shim = SimpleNamespace(
        extra=dict(row.get("extra") or {}),
        workspace_dir=row.get("workspace_dir"),
    )
    try:
        return _resolve_inbox_dir(shim, base=hashi_root)
    except (OSError, ValueError):
        return None


def _existing_message(inbox_dir: Path, safe_request: str) -> str | None:
    """Return the file name already holding this delivery, if any."""

    # The Shadow watcher archives handled files into ``processed/``; a delivery
    # whose inbox write succeeded but whose state commit failed is retried by the
    # recovery loop after that archival, so the archived copy still counts as the
    # durable identity of this delivery.
    try:
        for folder in (inbox_dir, inbox_dir / "processed"):
            for candidate in folder.glob(f"message_*_{safe_request}.md"):
                if candidate.is_file():
                    return candidate.name
    except OSError:
        return None
    return None


def presence_online(inbox_dir: Path) -> tuple[bool, str]:
    """Apply the Shadow adapter's own liveness rule to a direct write.

    Writing into an inbox nobody is watching would move the record to
    ``scheduled`` while the delivery silently sat unread, so this path reuses
    ``_presence_detail`` from the adapter instead of keeping a second opinion
    about what "online" means.
    """
    try:
        raw = (inbox_dir / _PRESENCE_FILENAME).read_bytes()
    except OSError:
        return _presence_detail(None)
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError):
        return _presence_detail(None)
    return _presence_detail(data)


def deliver_shadow_inbox(
    hashi_root: Path | str,
    delivery: Mapping[str, Any],
    prompt: str,
    identity: str | None = None,
) -> str | None:
    """Write one Exchange delivery into the recipient's Shadow inbox.

    Returns the file name that now holds the delivery, or ``None`` when the
    recipient is not a Shadow agent.  Raises :class:`ShadowInboxOffline` when the
    recipient is a Shadow agent whose watcher is not running.  Re-scheduling the same delivery (the
    recovery loop retries it) returns the existing file instead of a second one.

    ``identity`` is the durable inbox record's own key when the caller knows
    it; it becomes the file's identity, so two distinct deliveries can never
    share one file.
    """

    recipient = delivery.get("recipient")
    agent_id = ""
    if isinstance(recipient, Mapping):
        agent_id = str(recipient.get("agent_id") or "")
    elif recipient is not None:
        agent_id = str(getattr(recipient, "agent_id", "") or "")
    if not agent_id:
        return None
    inbox_dir = shadow_inbox_dir(hashi_root, agent_id)
    if inbox_dir is None:
        return None

    message_id = str(delivery.get("message_id") or "")
    # ``_safe_id`` truncates to 32 characters, so two identities that share a
    # prefix would resolve to the same file.  Prefer the persisted inbox key
    # (unique per accepted delivery, stable across retries) and pin it with a
    # digest of the full value so truncation can never merge two deliveries.
    source = str(identity or message_id or agent_id)
    safe_request = f"{_safe_id(source)}-{hashlib.sha256(source.encode('utf-8')).hexdigest()[:12]}"
    existing = _existing_message(inbox_dir, safe_request)
    if existing is not None:
        return existing

    # Reuse the watcher's own liveness rule: an offline inbox must leave the
    # record ``accepted`` (the recovery loop retries it) rather than write a
    # file that no process will read.
    online, reason = presence_online(inbox_dir)
    if not online:
        LOG.warning(
            "Shadow inbox delivery for agent=%s deferred: %s", agent_id, reason
        )
        raise ShadowInboxOffline(reason)

    now = datetime.now(timezone.utc)
    stamp = now.strftime("%Y%m%d_%H%M%S_%f")
    filename = f"message_{stamp}_{safe_request}.md"
    meta = {
        "agent": agent_id,
        "request_id": message_id,
        "received_at": now.isoformat().replace("+00:00", "Z"),
        "is_retry": False,
        "silent": False,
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
    inbox_dir.mkdir(parents=True, exist_ok=True)
    final_path = inbox_dir / filename
    tmp_path = inbox_dir / f".tmp_{uuid4().hex}.md"
    tmp_path.write_text("\n".join(lines), encoding="utf-8", newline="\n")
    os.replace(tmp_path, final_path)
    return filename
