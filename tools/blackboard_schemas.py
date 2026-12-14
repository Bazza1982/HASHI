"""Tool schemas for the optional Blackboard module.

Names stay provider-safe (letters, digits, underscore): OpenAI-compatible
providers reject dots in a function name, so the PRD's ``blackboard.show`` is
exposed as ``blackboard_show`` and written that way in the Skill.
"""

from __future__ import annotations

BLACKBOARD_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": "blackboard_show",
            "description": (
                "Publish one interactive Blackboard page and return its id and "
                "relative deep link. Use this instead of a long in-chat dump when "
                "the user should see a board, chart, diagram or interactive view. "
                "A new call always creates a new Blackboard and never overwrites "
                "an earlier one. "
                "The answer carries a ready-to-send markdown_link; send that "
                "string verbatim and never prepend a host such as 127.0.0.1 or localhost."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {
                        "type": "string",
                        "description": "Short board title shown in the board list.",
                    },
                    "html": {
                        "type": "string",
                        "description": (
                            "Self-contained HTML body rendered inside the board. "
                            "Use plain HTML/CSS/SVG; list external libraries in "
                            "libraries instead of inventing a host."
                        ),
                    },
                    "libraries": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Optional library names the page expects, e.g. "
                            "['three@0.160']. Never include a full URL or a domain."
                        ),
                    },
                    "narration": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Optional spoken lines for this board. Text only; the "
                            "board synthesizes speech on demand."
                        ),
                    },
                },
                "required": ["title", "html"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "blackboard_observe",
            "description": (
                "Read one Blackboard's persisted state and recent meaningful "
                "events. Pass include_screenshot to also get one picture of the "
                "board as it is on screen; that picture comes from the page "
                "showing it, so it is null with a reason when no page is open."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "blackboard_id": {"type": "string", "minLength": 1},
                    "include_screenshot": {
                        "type": "boolean",
                        "description": (
                            "Also return one picture of the board taken by the page "
                            "showing it. Costs up to a few seconds; null with a "
                            "reason when no page is open."
                        ),
                    },
                },
                "required": ["blackboard_id"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "blackboard_update",
            "description": (
                "Update an existing Blackboard. Supplying html replaces the source; "
                "supplying only state/narration/title is a parameter update that "
                "bumps the version without touching the rendered source. "
                "The answer carries a ready-to-send markdown_link; send that "
                "string verbatim and never prepend a host such as 127.0.0.1 or localhost."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "blackboard_id": {"type": "string", "minLength": 1},
                    "html": {
                        "type": "string",
                        "description": "Replacement HTML source. Omit for a state-only update.",
                    },
                    "state": {
                        "type": "object",
                        "description": "Latest interaction state to persist.",
                    },
                    "narration": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Replacement spoken lines.",
                    },
                    "title": {"type": "string", "description": "Replacement title."},
                },
                "required": ["blackboard_id"],
                "additionalProperties": False,
            },
        },
    },
]

BLACKBOARD_TOOL_NAMES = tuple(
    schema["function"]["name"] for schema in BLACKBOARD_SCHEMAS
)

__all__ = ["BLACKBOARD_SCHEMAS", "BLACKBOARD_TOOL_NAMES"]