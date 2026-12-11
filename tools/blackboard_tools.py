"""Thin executor adapter for the optional Blackboard tools.

Answers that carry a board ``url`` also carry a ready-to-send
``markdown_link``. An agent sends that string verbatim and never prepends
``127.0.0.1`` or ``localhost``: the stored link is relative so it resolves on
whatever host the reader already uses.

The store lives in ``orchestrator.blackboard``; this module only translates a
Tool call into that store and always answers a JSON string. Any import or store
failure becomes a normal ``ok: false`` answer so a broken optional module can
never break a Run.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from typing import Any


async def execute_blackboard_tool(
    tool_name: str,
    arguments: Mapping[str, Any],
    *,
    audit_context: Mapping[str, Any] | None,
) -> str:
    try:
        from orchestrator.blackboard import execute_tool
    except Exception as exc:  # pragma: no cover - optional module absent
        return json.dumps(
            {
                "ok": False,
                "error": "blackboard_unavailable",
                "message": f"Blackboard is unavailable: {type(exc).__name__}",
            }
        )
    return await asyncio.to_thread(
        execute_tool, tool_name, dict(arguments or {}), audit_context=audit_context
    )


__all__ = ["execute_blackboard_tool"]