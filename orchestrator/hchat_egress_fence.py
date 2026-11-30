"""Stop an act-on-reply turn from sending HChat back to the peer it is reading.

The automatic reply is already suppressed inside the runtime, but an Agent may
also call ``tools/hchat_send.py`` itself, and that runs as a separate process.
The fence therefore lives in the instance state directory instead of in process
memory, and the sender checks it at the point where a message would leave the
machine.

Every armed turn owns one entry of its own, identified by a fence id that the
runtime also stores on the request metadata.  Two turns that read the same peer
therefore never overwrite or release each other, and the runtime can release
exactly the entry its own turn created when that turn ends -- normally, after an
error, or when it is cancelled.  ``expires_at`` stays as the only recovery for a
process that dies before it can release anything.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path
from typing import Any, Mapping

FENCE_FILE = "hchat_egress_fence.json"
DEFAULT_TTL_SECONDS = 3600
# Request-metadata key that binds one turn to the entry it armed.
FENCE_ID_METADATA_KEY = "_hchat_fence_id"


def fence_path(bridge_home: Any) -> Path | None:
    """Return the fence file for one instance root, or ``None`` when unknown."""

    root = str(bridge_home or "").strip()
    if not root:
        return None
    return Path(root).expanduser() / "state" / FENCE_FILE


def _read(path: Path) -> dict[str, dict[str, Any]]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    entries = raw.get("fences") if isinstance(raw, Mapping) else None
    if not isinstance(entries, Mapping):
        return {}
    # Older files keyed one entry per (agent, peer) pair.  Keep reading them so
    # an upgrade in the middle of a turn does not silently drop a live fence.
    normalized: dict[str, dict[str, Any]] = {}
    for key, value in entries.items():
        if not isinstance(value, Mapping):
            continue
        entry = dict(value)
        fence_id = str(entry.get("fence_id") or key).strip()
        if not fence_id:
            continue
        entry["fence_id"] = fence_id
        normalized[fence_id] = entry
    return normalized


def _write(path: Path, entries: Mapping[str, Mapping[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(f"{path.suffix}.{os.getpid()}.tmp")
    temporary.write_text(
        json.dumps({"fences": dict(entries)}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    os.replace(temporary, path)


def _is_expired(entry: Mapping[str, Any], now: int) -> bool:
    try:
        expires_at = int(entry.get("expires_at") or 0)
    except (TypeError, ValueError):
        expires_at = 0
    return bool(expires_at) and expires_at <= now


def arm_fence(
    bridge_home: Any,
    *,
    agent: str,
    peer_agent: str,
    peer_instance: str = "",
    request_id: str = "",
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    fence_id: str = "",
) -> str | None:
    """Record that ``agent`` must not message ``peer_agent`` until released.

    Returns the fence id that identifies this turn's entry, or ``None`` when the
    fence could not be stored.
    """

    path = fence_path(bridge_home)
    local_agent = str(agent or "").strip().casefold()
    remote_agent = str(peer_agent or "").strip().casefold()
    if path is None or not local_agent or not remote_agent:
        return None
    now = int(time.time())
    entries = {
        key: value for key, value in _read(path).items() if not _is_expired(value, now)
    }
    resolved_id = str(fence_id or "").strip() or uuid.uuid4().hex
    entries[resolved_id] = {
        "fence_id": resolved_id,
        "agent": local_agent,
        "peer_agent": remote_agent,
        "peer_instance": str(peer_instance or "").strip().upper(),
        "request_id": str(request_id or "").strip(),
        "armed_at": now,
        "expires_at": now + max(60, int(ttl_seconds)),
    }
    try:
        _write(path, entries)
    except OSError:
        return None
    return resolved_id


def release_fence(
    bridge_home: Any,
    *,
    agent: str,
    peer_agent: str = "",
    request_id: str = "",
    fence_id: str = "",
) -> bool:
    """Remove one turn's fence, or every fence matching ``agent`` and the rest.

    ``fence_id`` names exactly one entry, which is how a finished turn releases
    only what it armed.  Without it the older filters stay available for
    callers that do not track an id.
    """

    path = fence_path(bridge_home)
    local_agent = str(agent or "").strip().casefold()
    if path is None or not local_agent:
        return False
    entries = _read(path)
    wanted_id = str(fence_id or "").strip()
    wanted_request = str(request_id or "").strip()
    changed = False
    for key, entry in list(entries.items()):
        if str(entry.get("agent") or "").strip().casefold() != local_agent:
            continue
        if wanted_id and key != wanted_id:
            continue
        if peer_agent and (
            str(entry.get("peer_agent") or "").strip().casefold()
            != str(peer_agent).strip().casefold()
        ):
            continue
        if wanted_request and str(entry.get("request_id") or "").strip() != wanted_request:
            continue
        entries.pop(key, None)
        changed = True
    if not changed:
        return False
    try:
        _write(path, entries)
    except OSError:
        return False
    return True


def fence_entry_exists(bridge_home: Any, fence_id: str) -> bool:
    """Return whether one specific fence entry is still live."""

    path = fence_path(bridge_home)
    wanted = str(fence_id or "").strip()
    if path is None or not wanted:
        return False
    return wanted in _read(path)


def fence_blocking(
    bridge_home: Any,
    *,
    agent: str,
    to_agent: str,
    target_instance: str = "",
) -> dict[str, Any] | None:
    """Return a fence entry that forbids this send, if any."""

    path = fence_path(bridge_home)
    local_agent = str(agent or "").strip().casefold()
    destination = str(to_agent or "").strip().casefold()
    instance = str(target_instance or "").strip().upper()
    if path is None or not local_agent or not destination:
        return None
    now = int(time.time())
    for entry in _read(path).values():
        if str(entry.get("agent") or "").strip().casefold() != local_agent:
            continue
        if str(entry.get("peer_agent") or "").strip().casefold() != destination:
            continue
        if _is_expired(entry, now):
            continue
        fenced_instance = str(entry.get("peer_instance") or "").strip().upper()
        if fenced_instance and instance and fenced_instance != instance:
            continue
        return dict(entry)
    return None


__all__ = [
    "DEFAULT_TTL_SECONDS",
    "FENCE_FILE",
    "FENCE_ID_METADATA_KEY",
    "arm_fence",
    "fence_blocking",
    "fence_entry_exists",
    "fence_path",
    "release_fence",
]
# HASHI-Fingerprint: hfp_6434e0f7be594b43bb0b34dccce60e7b
