"""Three compact browser entry points for small local models.

A 21-tool browser surface makes a small model guess which of six similar
tools to call and which of three connection parameters to pass. These three
facades keep one obvious verb per intent:

    browser_read  -> text | html | screenshot   (browser_get_text / get_html / screenshot)
    browser_act   -> click | fill | type | scroll | key | wait | select | hover
    browser_eval  -> run one JavaScript expression (browser_evaluate)

The facade is presentation only. Every call is expanded to the concrete
``browser_*`` tool *before* the PAO registry admits it, so permissions,
capability availability, audit records and dispatch keep operating on the
real action; the 21 original tools stay callable and stay discoverable
through ``tool_find``. Schema size is the whole point: three small schemas
instead of twenty-one large ones.
"""

from __future__ import annotations

from typing import Any, Mapping

COMPACT_BROWSER_TOOLS = ("browser_read", "browser_act", "browser_eval")

# Read intents. "what" is the only thing the model has to choose.
_READ_TARGETS = {
    "text": "browser_get_text",
    "html": "browser_get_html",
    "screenshot": "browser_screenshot",
}

# Act intents. "fill" sets an input value; "type" drives a contenteditable
# (rich composer) with real key events -- that difference is the one small
# models get wrong when both live in separate tools.
_ACT_TARGETS = {
    "click": "browser_click",
    "fill": "browser_fill",
    "type": "browser_type_text",
    "scroll": "browser_scroll",
    "key": "browser_key",
    "wait": "browser_wait_for",
    "select": "browser_select",
    "hover": "browser_hover",
}

# The standalone headless executor (route 1) drives Playwright directly. It
# can click, fill, scroll, press keys, wait, select and hover; it has no
# extension to synthesize rich-editor input, so 'type' belongs to route 4 only.
# The schema published on route 1 lists exactly this set.
HEADLESS_ACT_TARGETS = tuple(name for name in _ACT_TARGETS if name != "type")

# Arguments each concrete tool understands. Anything else is dropped so a
# connection override (cdp_url/headed/browser_target) cannot travel through
# the facade: the route binding owns those.
_ALLOWED_ARGUMENTS = {
    "browser_get_text": ("url", "wait_ms", "max_length"),
    "browser_get_html": ("url", "wait_ms", "max_length"),
    "browser_screenshot": ("url", "wait_ms", "full_page"),
    "browser_click": ("url", "selector", "timeout_ms"),
    "browser_fill": ("url", "selector", "text", "submit"),
    "browser_type_text": ("url", "selector", "text"),
    "browser_scroll": ("url", "selector", "x", "y"),
    "browser_key": ("url", "key", "selector"),
    "browser_wait_for": ("url", "selector", "timeout_ms"),
    "browser_select": ("url", "selector", "value", "label", "index"),
    "browser_hover": ("url", "selector", "timeout_ms", "wait_ms"),
    "browser_evaluate": ("url", "script", "wait_ms"),
}


# The only connection argument a compact call may carry: route 4 keeps the
# user's explicit Chrome/Edge choice. cdp_url/headed stay out of the facade --
# the route decides the transport (route 1 ignores them outright).
_ROUTE_ARGUMENTS = ("browser_target",)

# Route 4 may name the connected bridge browser. Route 1 strips it, and a turn
# with no route leaves the choice to the bridge default, so the property is
# advertised next to the browser tools instead of only being accepted by code.
_BROWSER_TARGET_PROPERTY = {
    "type": "string",
    "description": (
        "Optional connected browser for the logged-in extension route "
        "(/browser 4), e.g. 'chrome' or 'edge'. Omit to use the single "
        "connected browser; the headless route ignores it."
    ),
}


def _pick(concrete: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    picked = {
        key: arguments[key]
        for key in (*_ALLOWED_ARGUMENTS[concrete], *_ROUTE_ARGUMENTS)
        if key in arguments
    }
    return picked


def expand_browser_call(
    name: str, arguments: Mapping[str, Any] | None
) -> tuple[str, dict[str, Any]] | str:
    """Resolve a compact call to (concrete tool, concrete arguments).

    Returns an ``"Error: ..."`` string for an unusable intent so the model
    gets one clear sentence instead of a registry-level rejection.
    """
    args = dict(arguments or {})
    if name == "browser_read":
        what = str(args.pop("what", "text") or "text").strip().casefold()
        concrete = _READ_TARGETS.get(what)
        if concrete is None:
            return (
                "Error: browser_read 'what' must be one of: "
                + ", ".join(_READ_TARGETS)
                + f" (got '{what}')"
            )
        return concrete, _pick(concrete, args)
    if name == "browser_act":
        action = str(args.pop("action", "") or "").strip().casefold()
        concrete = _ACT_TARGETS.get(action)
        if concrete is None:
            return (
                "Error: browser_act 'action' must be one of: "
                + ", ".join(_ACT_TARGETS)
                + f" (got '{action}')"
            )
        return concrete, _pick(concrete, args)
    if name == "browser_eval":
        expression = args.pop("expression", None)
        if expression is not None and "script" not in args:
            args["script"] = expression
        return "browser_evaluate", _pick("browser_evaluate", args)
    return f"Error: unknown compact browser tool '{name}'"


def act_description(actions=None) -> str:
    """The act facade's help text for one route's supported action set.

    The published enum and this sentence come from the same set: a route that
    cannot run an action must not name it in prose either, or a small model
    reads the sentence and sends a call that can only fail.
    """

    names = [
        name for name in _ACT_TARGETS if actions is None or name in actions
    ]
    notes = []
    if "fill" in names:
        notes.append("'fill' sets an input value")
    if "type" in names:
        notes.append("'type' drives a rich editor (contenteditable)")
    if "wait" in names:
        notes.append("'wait' waits for a selector to appear")
    text = (
        "Act on a web page with a real browser on one call. Pick the action: "
        + " | ".join(names)
        + ". "
    )
    if notes:
        text += "; ".join(notes) + ". "
    return text + (
        "Supply url, then selector, plus text/key/value for the chosen action."
    )


_ACT_DESCRIPTION = act_description()

COMPACT_BROWSER_SCHEMAS: list[dict] = [
    {
        "type": "function",
        "function": {
            "name": "browser_read",
            "description": (
                "Read a web page with a real browser: 'text' returns visible "
                "post-JavaScript text, 'html' returns rendered HTML, "
                "'screenshot' returns an image. Use this instead of guessing "
                "between separate text/html/screenshot tools."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "Absolute page URL to open and read.",
                    },
                    "what": {
                        "type": "string",
                        "enum": list(_READ_TARGETS),
                        "description": "What to read. Default text.",
                    },
                    "wait_ms": {
                        "type": "integer",
                        "minimum": 0,
                        "maximum": 15000,
                        "description": "Extra settle wait after load. Default 1500.",
                    },
                    "max_length": {
                        "type": "integer",
                        "minimum": 500,
                        "maximum": 50000,
                        "description": "Maximum characters returned for text/html. Default 15000.",
                    },
                    "browser_target": _BROWSER_TARGET_PROPERTY,
                },
                "required": ["url"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_act",
            "description": _ACT_DESCRIPTION,
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "Absolute page URL the action applies to.",
                    },
                    "action": {
                        "type": "string",
                        "enum": list(_ACT_TARGETS),
                        "description": " | ".join(_ACT_TARGETS) + ".",
                    },
                    "selector": {
                        "type": "string",
                        "description": "CSS selector of the target element.",
                    },
                    "text": {
                        "type": "string",
                        "description": "Text to fill/type into the target.",
                    },
                    "key": {
                        "type": "string",
                        "description": "Key or combination for action=key, e.g. Enter, Tab, Control+a.",
                    },
                    "value": {
                        "type": "string",
                        "description": "Option value for action=select.",
                    },
                    "x": {
                        "type": "integer",
                        "description": "Horizontal scroll pixels for action=scroll. Default 0.",
                    },
                    "y": {
                        "type": "integer",
                        "description": "Vertical scroll pixels for action=scroll. Default 500.",
                    },
                    "timeout_ms": {
                        "type": "integer",
                        "minimum": 500,
                        "maximum": 60000,
                        "description": "Maximum wait for click/wait/hover. Default 10000.",
                    },
                    "browser_target": _BROWSER_TARGET_PROPERTY,
                },
                "required": ["url", "action"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_eval",
            "description": (
                "Run one JavaScript expression in the page and return its "
                "result as text. Fallback for page state the read/act tools "
                "do not cover, e.g. '() => document.title'."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "Absolute page URL to open before evaluating.",
                    },
                    "expression": {
                        "type": "string",
                        "description": "JavaScript expression or function, e.g. '() => document.title'.",
                    },
                    "wait_ms": {
                        "type": "integer",
                        "minimum": 0,
                        "maximum": 15000,
                        "description": "Extra settle wait after load. Default 1000.",
                    },
                    "browser_target": _BROWSER_TARGET_PROPERTY,
                },
                "required": ["url", "expression"],
                "additionalProperties": False,
            },
        },
    },
]