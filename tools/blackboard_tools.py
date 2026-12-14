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


def _without_inline_picture(payload: dict[str, Any], reason: str) -> str:
    text = dict(payload)
    text["screenshot"] = None
    text["screenshot_reason"] = str(payload.get("screenshot_reason") or reason)
    return json.dumps(text, ensure_ascii=False)


def _typed_blackboard_answer(answer: Any) -> Any:
    """Hand a captured board picture to the model as an image content block.

    ``blackboard_observe`` answers JSON whose ``screenshot`` is a ``data:image``
    URL. Returning that as plain text leaves the model unable to *see* the
    board, so real image bytes go through the same typed media helper the other
    screenshot tools use. Without a picture the JSON text is returned unchanged.
    """

    if not isinstance(answer, str):
        return answer
    try:
        payload = json.loads(answer)
    except Exception:
        return answer
    if not isinstance(payload, dict):
        return answer
    image = payload.get("screenshot")
    if not (isinstance(image, str) and image.startswith("data:image/")):
        return answer
    header, sep, encoded = image.partition(",")
    mime_type = header[5:].split(";", 1)[0].strip().lower()
    if not sep or not mime_type or ";base64" not in header.lower():
        return _without_inline_picture(payload, "screenshot_unavailable")
    try:
        import base64

        from tools.typed_media_result import screenshot_tool_result

        raw = base64.b64decode(encoded, validate=True)
        description = json.dumps(
            {
                **{key: value for key, value in payload.items() if key != "screenshot"},
                "screenshot": None,
                "screenshot_attached": True,
            },
            ensure_ascii=False,
        )
        return screenshot_tool_result(raw, description, mime_type=mime_type)
    except Exception:
        return _without_inline_picture(payload, "screenshot_unavailable")


async def execute_blackboard_tool(
    tool_name: str,
    arguments: Mapping[str, Any],
    *,
    audit_context: Mapping[str, Any] | None,
) -> Any:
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
    answer = await asyncio.to_thread(
        execute_tool, tool_name, dict(arguments or {}), audit_context=audit_context
    )
    return _typed_blackboard_answer(answer)


__all__ = ["execute_blackboard_tool"]