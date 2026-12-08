"""Request-local HERV3 tool presentation; never a permission/authority layer.

Small models see a compact default set. Calling tool_find changes the *next*
model payload to show relevant existing tool schemas. The PAO registry still
owns every allowlist, availability check and execution admission.
"""

from __future__ import annotations

from collections import OrderedDict
import json
from typing import Any

from tools.developer_toolkit import _tool_find_selections

_QUESTION_TOOLS = frozenset({"ask_user", "get_user_answer"})

_STARTER_TOOLS = (
    "tool_find", "project_locate", "code_search", "git_inspect",
    "file_manage", "text_replace", "data_inspect", "file_read", "file_write",
    "file_list", "shell", "ask_user", "get_user_answer",
    "memory_search", "file_search", "log_query",
    # Everyday outcomes a local small model reaches for before it thinks of
    # tool_find: sending a finished file, writing or reading an Office
    # document, looking something up on the web, inspecting an image and
    # listing a directory. Without them models shell out (pip/Word COM),
    # answer from memory, or never look for the tool at all.
    "frontend_send_attachments",
    "office_create",
    "office_inspect",
    "web_search",
    "web_fetch",
    "vision_inspect",
)

# Bounded request-local presentation: later tool_find discoveries accumulate
# onto earlier ones (never silently drop an already-revealed, still-authorised
# schema), capped so the model payload stays compact for small models.
_MAX_DISCOVERED = 48
# In-use tools are also bounded with the same LRU strategy so a very long
# tool-enabled turn cannot grow the exposed schemas without limit.
_MAX_IN_USE = 48


class OnDemandToolView:
    """Only schemas change. Every other operation delegates to the same registry."""

    def __init__(
        self, base: Any, *, goal: str = "",
        question_cards_available: bool | None = None,
    ) -> None:
        self._base = base
        self.max_loops = None
        # Ordered LRU map so tools are retained by recency/usage rather than
        # alphabetically evicting names like 'windows_*' / 'z*' above 48.
        self._discovered: OrderedDict[str, bool] = OrderedDict()
        self._in_use: OrderedDict[str, bool] = OrderedDict()
        # `goal` is accepted for caller compatibility only. Goal-seeded starters
        # were removed: they guessed four tools from the prompt text, which both
        # duplicated what tool_find already does and changed the exposed schema
        # prefix on every new turn (defeating prefix reuse and costing a round
        # trip before the model could act).
        del goal
        available = tuple(
            str((schema.get("function") or {}).get("name") or "")
            for schema in base.get_tool_definitions(tiers=None)
        )
        self._starter = set(_STARTER_TOOLS).intersection(available)
        # A /browser turn pre-attaches its compact browser tools: a local small
        # model must not have to call tool_find before its first browser
        # action. The route is read per payload (see ``_starters``) because HLI
        # installs this view once and reuses it across turns: deciding here
        # would pin the starter set to the turn that constructed the view.
        # A disabled question-card policy makes ask_user/get_user_answer dead:
        # the call waits ~15 s and then answers question_cards_disabled. Never
        # show them, and never let tool_find re-reveal them.
        self._hidden = (
            _QUESTION_TOOLS if question_cards_available is False else frozenset()
        )
        self._starter -= self._hidden

    def __setattr__(self, name: str, value: Any) -> None:
        # The backend manager refreshes the per-request audit context on
        # whatever object ``tool_registry`` points at. Route detection
        # (schemas, argument binding, availability) reads it from the wrapped
        # registry, so a context written to this view has to land there too;
        # otherwise a /browser turn is judged with the context captured at
        # construction time.
        object.__setattr__(self, name, value)
        if name == "audit_context":
            base = self.__dict__.get("_base")
            if base is not None:
                try:
                    setattr(base, "audit_context", value)
                except Exception:
                    pass

    def _route_tool_names(self) -> set[str]:
        """Compact browser tools for the turn that is being assembled now."""

        resolver = getattr(self._base, "browser_route_tool_names", None)
        if not callable(resolver):
            return set()
        try:
            return {str(name) for name in resolver()}
        except Exception:
            return set()

    def _starters(self) -> set[str]:
        return self._starter | self._route_tool_names()

    @property
    def base(self) -> Any:
        return getattr(self._base, "base", self._base)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._base, name)

    def get_tool_definitions(self, tiers=None) -> list[dict]:
        # Ignore Ollama's historical ["core"] presentation tier *only* in
        # this opt-in view; the original registry still validates permission.
        all_definitions = self._base.get_tool_definitions(tiers=None)
        visible = (
            self._starters() | set(self._discovered.keys())
            | set(self._in_use.keys())
        ) - self._hidden
        return [
            item for item in all_definitions
            if str((item.get("function") or {}).get("name") or "") in visible
        ]

    def _note_used(self, tool_name: str) -> None:
        if (
            tool_name and tool_name not in self._starters()
            and tool_name not in self._hidden
        ):
            self._in_use[tool_name] = True
            self._in_use.move_to_end(tool_name)
            if tool_name in self._discovered:
                self._discovered.move_to_end(tool_name)
            # Bounded LRU: evict the least-recently-used in-use tool so a long
            # turn never expands the exposed schemas indefinitely. The just-used
            # tool sits at the MRU end and is never the eviction victim.
            while len(self._in_use) > _MAX_IN_USE:
                evict = next(iter(self._in_use))
                del self._in_use[evict]

    def _visible_tool_find_output(self, arguments: dict, result: Any) -> Any:
        """tool_find answers from the raw registry candidate set.

        A disabled question-card policy hides ask_user/get_user_answer from the
        schemas, so the answer must agree: re-ask the same search with those
        candidates already excluded, otherwise the dead tool consumes the
        requested limit and a usable tool never appears.
        """
        if not self._hidden or getattr(result, "is_error", False):
            return result
        available = tuple(
            str((schema.get("function") or {}).get("name") or "")
            for schema in self._base.get_tool_definitions(tiers=None)
        )
        from tools.developer_toolkit import tool_find
        from tools.registry import ToolResult

        return ToolResult(
            tool_call_id=str(getattr(result, "tool_call_id", "") or ""),
            output=tool_find(arguments, available, self._hidden),
            is_error=False,
            content=getattr(result, "content", None),
            details=getattr(result, "details", None),
        )

    def _activate_after_success(self, tool_name: str, arguments: dict, result: Any) -> None:
        self._note_used(tool_name)
        if tool_name != "tool_find" or getattr(result, "is_error", False):
            return
        output = str(getattr(result, "output", "") or "")
        try:
            payload = json.loads(output)
        except (ValueError, TypeError):
            # Smart Registry may wrap the output; compute only from the
            # already-admitted, registry-visible schema names below.
            payload = None
        if isinstance(payload, dict) and payload.get("ok") is False:
            return
        available = tuple(
            str((schema.get("function") or {}).get("name") or "")
            for schema in self._base.get_tool_definitions(tiers=None)
        )
        available_set = set(available)
        for name in list(self._discovered):
            if name not in available_set:
                del self._discovered[name]
        # Use the same filtered selection the answer reported: the helper drops
        # hidden candidates before scoring and before `limit`, so the tool that
        # the answer named is the one activated for the next request.
        for name in _tool_find_selections(arguments, available, self._hidden):
            if name in available_set:
                self._discovered[name] = True
                self._discovered.move_to_end(name)
        while len(self._discovered) > _MAX_DISCOVERED:
            evict = next((k for k in self._discovered if k not in self._in_use), None)
            if evict is None:
                break
            del self._discovered[evict]

    async def execute(self, tool_name: str, arguments: dict, tool_call_id: str = ""):
        result = await self._base.execute(tool_name, arguments, tool_call_id)
        if tool_name == "tool_find":
            result = self._visible_tool_find_output(arguments, result)
        self._activate_after_success(tool_name, arguments, result)
        return result

    async def execute_with_audit_context(
        self, tool_name: str, arguments: dict, tool_call_id: str = "",
        *, audit_context: dict | None = None,
    ):
        execute = getattr(self._base, "execute_with_audit_context", None)
        if callable(execute):
            result = await execute(
                tool_name, arguments, tool_call_id, audit_context=audit_context
            )
        else:
            result = await self._base.execute(tool_name, arguments, tool_call_id)
        if tool_name == "tool_find":
            result = self._visible_tool_find_output(arguments, result)
        self._activate_after_success(tool_name, arguments, result)
        return result


_ON_DEMAND_DISABLED_MODES = frozenset({"full", "off", "disabled", "none", "false"})
_GUIDANCE_DISABLED_MODES = frozenset({"off", "disabled", "none", "false"})


def on_demand_requested(
    tool_options: dict | None, *, model: str, is_herv3: bool,
) -> bool:
    """Default ON for HERV3; opt out with herv3_tool_presentation.mode='full'|'off'."""
    if not is_herv3:
        return False
    if isinstance(tool_options, dict):
        options = tool_options.get("herv3_tool_presentation")
        if isinstance(options, dict):
            mode = str(options.get("mode") or "").strip().casefold()
            if mode in _ON_DEMAND_DISABLED_MODES:
                return False
            if mode == "on_demand":
                return True
    return True


def developer_toolkit_guidance_enabled(
    tool_options: dict | None,
    tool_names: set[str] | frozenset[str],
    *,
    model: str,
    is_herv3: bool,
) -> bool:
    """Enable HERV3 Developer Toolkit guidance whenever toolkit tools are present."""
    if not is_herv3:
        return False
    options = (
        tool_options.get("herv3_tool_presentation")
        if isinstance(tool_options, dict)
        else None
    )
    if isinstance(options, dict):
        mode = str(options.get("mode") or "").strip().casefold()
        if mode in _GUIDANCE_DISABLED_MODES:
            return False
    from tools.developer_toolkit_schemas import TOOLKIT_TOOL_NAMES

    return bool(set(tool_names) & set(TOOLKIT_TOOL_NAMES))
# HASHI-Fingerprint: hfp_97da8252cb9641fa91550d458a5b193f
