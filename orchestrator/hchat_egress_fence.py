"""Stop an act-on-reply turn from sending HChat back to the peer it is reading.

The automatic reply is already suppressed inside the runtime, but an Agent may
also call ``tools/hchat_send.py`` itself, and that runs as a separate process.
The fence therefore lives in the instance state directory instead of in process
memory, and the sender checks it at the point where a message would leave the
machine.

Entries are bounded by a TTL so a crashed turn cannot wedge an Agent forever.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Mapping

FENCE_FILE = "hchat_egress_fence.json"
DEFAULT_TTL_SECONDS = 3600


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
    return {
        str(key): dict(value)
        for key, value in entries.items()
        if isinstance(value, Mapping)
    }


def _write(path: Path, entries: Mapping[str, Mapping[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(f"{path.suffix}.{os.getpid()}.tmp")
    temporary.write_text(
        json.dumps({"fences": dict(entries)}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    os.replace(temporary, path)


def _key(agent: str, peer_agent: str) -> str:
    return f"{str(agent or '').strip().casefold()}->{str(peer_agent or '').strip().casefold()}"


def arm_fence(
    bridge_home: Any,
    *,
    agent: str,
    peer_agent: str,
    peer_instance: str = "",
    request_id: str = "",
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
) -> bool:
    """Record that ``agent`` must not message ``peer_agent`` until released."""

    path = fence_path(bridge_home)
    local_agent = str(agent or "").strip().casefold()
    remote_agent = str(peer_agent or "").strip().casefold()
    if path is None or not local_agent or not remote_agent:
        return False
    now = int(time.time())
    entries = _read(path)
    entries[_key(local_agent, remote_agent)] = {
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
        return False
    return True


def release_fence(
    bridge_home: Any,
    *,
    agent: str,
    peer_agent: str = "",
    request_id: str = "",
) -> bool:
    """Remove one fence, or every fence of ``agent`` when no peer is named."""

    path = fence_path(bridge_home)
    local_agent = str(agent or "").strip().casefold()
    if path is None or not local_agent:
        return False
    entries = _read(path)
    wanted_request = str(request_id or "").strip()
    changed = False
    for key, entry in list(entries.items()):
        if str(entry.get("agent") or "").strip().casefold() != local_agent:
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


def fence_blocking(
    bridge_home: Any,
    *,
    agent: str,
    to_agent: str,
    target_instance: str = "",
) -> dict[str, Any] | None:
    """Return the fence entry that forbids this send, if any."""

    path = fence_path(bridge_home)
    local_agent = str(agent or "").strip().casefold()
    destination = str(to_agent or "").strip().casefold()
    instance = str(target_instance or "").strip().upper()
    if path is None or not local_agent or not destination:
        return None
    entries = _read(path)
    entry = entries.get(_key(local_agent, destination))
    if not isinstance(entry, Mapping):
        return None
    try:
        expires_at = int(entry.get("expires_at") or 0)
    except (TypeError, ValueError):
        expires_at = 0
    if expires_at and expires_at <= int(time.time()):
        return None
    fenced_instance = str(entry.get("peer_instance") or "").strip().upper()
    if fenced_instance and instance and fenced_instance != instance:
        return None
    return dict(entry)


__all__ = [
    "DEFAULT_TTL_SECONDS",
    "FENCE_FILE",
    "arm_fence",
    "fence_blocking",
    "fence_path",
    "release_fence",
]
# HASHI-Fingerprint: hfp_6434e0f7be594b43bb0b34dccce60e7b
