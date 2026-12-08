"""One resolver for the HASHI Remote endpoint (port + TLS), shared by the launcher.

Round 1 made a fresh Remote serve plain HTTP, but each side still parsed the
files its own way: ``remote_lifecycle._resolve_remote_port`` read
``instances.json`` as plain UTF-8, so a BOM written by PowerShell 5.1 hid the
instance port and the launcher fell back to ``server.port`` while the probe read
the instance port (a 48255/48257 split); and the probe evaluated
``bool(server.get("use_tls", False))``, which reads the string ``"false"`` as
*on*.  Both sides now call :func:`resolve_remote_endpoint`, so one file value
means one thing for the launcher and for the Workbench probe.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from orchestrator.runtime_defaults import DEFAULT_HASHI_REMOTE_PORT


def as_bool(value: Any, default: bool) -> bool:
    """Coerce a YAML/JSON scalar to a bool the way a human reads it."""

    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on", "enabled"}:
        return True
    if text in {"0", "false", "no", "off", "disabled"}:
        return False
    return default


def read_json_file(path: Path) -> dict[str, Any]:
    """Load a config file that PowerShell may have written with a BOM."""

    try:
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def resolve_remote_endpoint(root: Path | str, config: dict[str, Any] | None = None) -> dict[str, Any]:
    """Resolve ``{"port", "use_tls"}`` for ``root``.

    Precedence is the launcher's: instance ``remote_port`` beats ``agents.json``
    ``global.remote_port``, which beats ``server.port``, which beats
    ``DEFAULT_HASHI_REMOTE_PORT``.  ``use_tls`` goes through :func:`as_bool`, so a
    quoted ``'false'`` means off on both sides.
    """

    base = Path(root)
    data = config if isinstance(config, dict) else {}
    server = data.get("server") or {}
    agents = read_json_file(base / "agents.json")
    global_cfg = agents.get("global") or {}
    port: Any = server.get("port")
    if global_cfg.get("remote_port"):
        port = global_cfg.get("remote_port")
    instance_id = str(global_cfg.get("instance_id") or "").strip().lower()
    instances_path = base / "instances.json"
    if instance_id and instances_path.exists():
        instances = read_json_file(instances_path).get("instances") or {}
        entry = instances.get(instance_id) or {}
        if isinstance(entry, dict) and entry.get("remote_port"):
            port = entry.get("remote_port")
    try:
        resolved = int(port or DEFAULT_HASHI_REMOTE_PORT)
    except Exception:
        resolved = DEFAULT_HASHI_REMOTE_PORT
    if resolved <= 0:
        resolved = DEFAULT_HASHI_REMOTE_PORT
    return {"port": resolved, "use_tls": as_bool(server.get("use_tls"), False)}
