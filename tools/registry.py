"""
ToolRegistry — permission-checked tool dispatcher for HASHI.

HERV3 consumes it directly inside its Function Worker. Isolated CLI Engines
consume the same registry through the HASHI Tool Gateway.
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import importlib.util
import json
import logging
import time
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional
from urllib import request as urllib_request
from urllib.parse import urlparse
from uuid import uuid4

from orchestrator.background_job_policy import background_job_start_authorized
from tools.browser_compact import (
    COMPACT_BROWSER_TOOLS,
    HEADLESS_ACT_TARGETS,
    act_description,
    expand_browser_call,
)
from tools.schemas import TOOL_SCHEMA_MAP, ALL_TOOL_NAMES
from tools.smart_tools import SmartToolRuntime, reconcile_native_failure
from tools.office.contract import OFFICE_TOOL_NAMES, OFFICE_READ_ONLY_TOOLS
from tools.developer_toolkit_schemas import TOOLKIT_TOOL_NAMES, TOOLKIT_READ_ONLY_TOOLS

# Tool tiers — send only what's needed per turn to save context window.
# Models can still *call* any allowed tool; tiers only control which
# schemas are included in the API payload.
TOOL_TIERS: dict[str, list[str]] = {
    # frontend_send_attachments is in core/daily so a local small model
    # (Ollama, HLI) can send a finished file to Workbench without guessing
    # through tool_find first: "make a file and send it" is daily work.
    "core": ["ask_user", "get_user_answer", "tool_find", "shell", "file_search", "log_query", "file_read", "file_write", "file_list", "repo_discover", "documentation_read", "frontend_send_attachments"],
    "development": ["tool_find", "project_locate", "code_search", "git_inspect", "text_replace", "workspace_inspect", "verification_run", "apply_patch", "shell"],
    # office_create rides in daily through OFFICE_TOOL_NAMES: generating a
    # document/spreadsheet/deck is the plainest daily Office outcome.
    "daily": ["tool_find", "file_manage", "data_inspect", "file_read", "file_write", "file_list", *OFFICE_TOOL_NAMES, "frontend_send_attachments"],
    "office_basic": list(OFFICE_TOOL_NAMES),
    "vision": ["vision_inspect"],
    "system": ["process_list", "process_kill", "apply_patch"],
    "verification": ["workspace_inspect", "verification_run", "request_diagnostics"],
    "background": [
        "background_job_start", "background_job_status", "background_job_tail",
        "background_job_cancel", "background_job_list",
    ],
    "web": ["web_search", "web_fetch", "http_request"],
    "communication": ["telegram_send", "frontend_send_attachments", "frontend_publish_deliverable"],
    "memory": ["memory_search", "wiki_search"],
    "scheduler": [
        "hashi_scheduler_list",
        "hashi_scheduler_status",
        "hashi_scheduler_run_history",
        "hashi_scheduler_rerun",
        "hashi_scheduler_recovery_resolve",
        "hashi_scheduler_create",
        "hashi_scheduler_update",
        "hashi_scheduler_delete",
    ],
    "superloop": [
        "hashi_superloop_list",
        "hashi_superloop_get",
        "hashi_superloop_create",
        "hashi_superloop_update",
        "hashi_superloop_delete",
    ],
    # A local small model gets three compact entry points. The 21 concrete
    # browser_* tools stay allowed and stay discoverable through tool_find;
    # they are simply no longer part of the default browser pack, because a
    # 21-tool browser surface is where small models pick the wrong tool or
    # fill cdp_url/browser_target by mistake.
    "browser": ["browser_read", "browser_act", "browser_eval"],
    "desktop": [
        "desktop_screenshot", "desktop_mouse_move", "desktop_click",
        "desktop_type", "desktop_key", "desktop_scroll", "desktop_info",
    ],
    "windows_use": [
        "windows_screenshot", "windows_mouse_move", "windows_click", "windows_drag",
        "windows_type", "windows_key", "windows_scroll", "windows_info",
        "windows_helper_warmup",
        "windows_window_list", "windows_window_focus", "windows_window_close",
    ],
}

# Tool safety belongs to the Tool Registry, not to orchestrators that consume
# it.  Per-tool configuration may explicitly add read-only custom tools; the
# built-in defaults remain fail-closed for every mutating or unknown action.
READ_ONLY_TOOL_NAMES = frozenset(
    {
        "get_user_answer",
        "background_job_list",
        "background_job_status",
        "background_job_tail",
        "browser_get_attribute",
        "browser_read",
        "browser_get_html",
        "browser_get_text",
        "browser_screenshot",
        "desktop_info",
        "desktop_screenshot",
        "file_list",
        "file_read",
        *OFFICE_READ_ONLY_TOOLS,
        *TOOLKIT_READ_ONLY_TOOLS,
        "file_search",
        "hashi_scheduler_list",
        "hashi_scheduler_run_history",
        "hashi_scheduler_status",
        "hashi_superloop_list",
        "hashi_superloop_get",
        "media_read",
        "memory_search",
        "log_query",
        "process_list",
        "repo_discover",
        "request_diagnostics",
        "wiki_search",
        "documentation_read",
        "web_fetch",
        "web_search",
        "windows_info",
        "windows_screenshot",
        "windows_window_list",
        "workspace_inspect",
    }
)

_BROWSER_ACTION_OVERRIDES = {
    "browser_get_media_state": "media_state",
    "browser_play": "media_play",
}

# A compact facade advertises one representative concrete action for
# capability availability; execution still resolves the real action.
_COMPACT_BROWSER_ACTIONS = {
    "browser_read": "get_text",
    "browser_act": "click",
    "browser_eval": "evaluate",
}

# Actions only the logged-in extension bridge can perform. The standalone
# headless executor (route 1) drives Playwright itself: it has no extension to
# synthesize rich-editor input, cannot read the user's own tab or its media,
# and has no "open a visible browser and verify playback" contract. Route 1
# therefore refuses these before execution. The media-verification tool used to
# probe the extension (and, on Windows, try to launch a desktop browser) before
# it ever looked at the route, so the refusal has to come first.
_EXTENSION_ONLY_BROWSER_ACTIONS = frozenset(
    {
        "type_text",
        "react",
        "active_tab",
        "media_state",
        "media_play",
        "open_play_verify",
    }
)


def _browser_provider(row: dict) -> str:
    """Which browser transport a catalogue row speaks for.

    Broker registrations always carry ``provider_id``; a missing value means
    the extension (the broker's own default provider).
    """

    return str(row.get("provider_id") or "extension").strip().casefold()

_BRIDGE_BROWSER_DESCRIPTIONS = {
    "browser_active_tab": (
        "Read the selected connected browser's active tab, URL, title, and window state. "
        "Omit url to inspect without navigating."
    ),
    "browser_open_play_verify": (
        "Open a selected video in the connected browser, start playback if needed, "
        "and verify that playback time advances."
    ),
    "browser_screenshot": (
        "Navigate the selected connected browser to a URL and return a screenshot "
        "as model-visible image content."
    ),
    "browser_get_text": (
        "Navigate the selected connected browser to a URL and return visible page text, "
        "including JavaScript-rendered content."
    ),
    "browser_type_text": (
        "Type text into a contenteditable element in the selected connected browser. "
        "This triggers browser input events for editors such as React composers."
    ),
}


def _device_tool_requirement(tool_name: str) -> tuple[str, str] | None:
    name = str(tool_name or "").strip()
    if name in _COMPACT_BROWSER_ACTIONS:
        return ("browser_control", _COMPACT_BROWSER_ACTIONS[name])
    if name.startswith("browser_"):
        return (
            "browser_control",
            _BROWSER_ACTION_OVERRIDES.get(name, name.removeprefix("browser_")),
        )
    if name.startswith("windows_"):
        return "computer_control", name.removeprefix("windows_")
    return None

def _standalone_headless_ready() -> bool:
    """Is the route-1 executor (Playwright in this process) installed?

    Route 1 must never borrow a logged-in transport, so its capability is a
    local fact rather than a broker registration.
    """

    try:
        return importlib.util.find_spec("playwright") is not None
    except (ImportError, ValueError):
        return False


def _registration_available(row: dict, *, now: float, topology: bool) -> bool:
    if "expires_at" not in row:
        # Authenticated Worker topology contains broker registrations without
        # per-heartbeat timestamps. The broker checks liveness on invocation.
        return topology
    try:
        return float(row["expires_at"]) > now
    except (TypeError, ValueError):
        return False


def resolve_tiers(tier_names: list[str]) -> list[str]:
    """Expand tier names into a flat list of tool names."""
    tools = []
    for t in tier_names:
        if t in TOOL_TIERS:
            tools.extend(TOOL_TIERS[t])
        elif t in ALL_TOOL_NAMES:
            tools.append(t)  # allow individual tool names too
    return tools


def _host_allowed(host: str, allowed_hosts: set[str]) -> bool:
    normalized = str(host or "").strip().casefold()
    if not normalized:
        return True
    if "*" in allowed_hosts or normalized in allowed_hosts:
        return True
    return any(
        pattern.startswith("*.") and normalized.endswith(pattern[1:])
        for pattern in allowed_hosts
    )


@dataclass
class ToolResult:
    tool_call_id: str
    output: str
    is_error: bool = False
    content: list[dict[str, Any]] | None = None
    details: dict[str, Any] | None = None


MAX_TEXT_TOOL_OUTPUT_CHARS = 20_000
_IMAGE_OUTPUT_TOOLS = frozenset(
    {"browser_screenshot", "desktop_screenshot", "windows_screenshot"}
)


def _bound_structured_text(
    content: list[dict[str, Any]] | None,
) -> tuple[list[dict[str, Any]] | None, bool]:
    if content is None:
        return None, False
    remaining = MAX_TEXT_TOOL_OUTPUT_CHARS
    bounded = []
    truncated = False
    suffix = "\n[truncated by HASHI; narrow the request or read in parts]"
    for raw in content:
        part = dict(raw)
        holder = part
        key = "text"
        if part.get("type") == "resource" and isinstance(part.get("resource"), dict):
            part["resource"] = dict(part["resource"])
            holder = part["resource"]
        value = holder.get(key)
        if isinstance(value, str) and len(value) > remaining:
            holder[key] = value[:remaining] + suffix
            remaining = 0
            truncated = True
        elif isinstance(value, str):
            remaining -= len(value)
        bounded.append(part)
    return bounded, truncated


@dataclass
class StructuredToolOutput:
    """Tool output with MCP-native content kept separate from audit text."""

    output: str
    content: list[dict[str, Any]]
    is_error: bool = False


class ToolRegistry:
    """
    Manages tool permissions and dispatches execution to builtins.

    Parameters
    ----------
    allowed_tools : list[str]
        Tool names the model is permitted to call.
        Pass ["*"] to allow all tools.
    access_root : Path
        Legacy primary filesystem root for file_read / file_write.
    access_roots : list[Path] | None
        Exact filesystem roots permitted for file-aware tools.  This never
        widens multiple roots to their common parent.
    workspace_dir : Path
        CWD for bash commands; base for relative paths.
    secrets : dict
        Bridge secrets dict, used to look up brave_api_key etc.
    tool_options : dict
        Per-tool config dict from agents.json (e.g. bash.timeout_max).
    max_loops : int | None
        Retired compatibility argument. It is accepted so old callers can
        migrate without a crash, but it is never applied.
    """

    def __init__(
        self,
        allowed_tools: list[str],
        access_root: Path,
        workspace_dir: Path,
        secrets: dict,
        tool_options: Optional[dict] = None,
        max_loops: int | None = None,
        agents_config: Optional[list] = None,
        audit_context: Optional[dict] = None,
        media_roots: Optional[list[Path]] = None,
        canonical_audit: Any = None,
        access_roots: Optional[list[Path]] = None,
        search_scope: Optional[dict] = None,
    ):
        self.logger = logging.getLogger("Tools.Registry")
        roots: list[Path] = []
        for raw_root in [access_root, *(access_roots or [])]:
            root = Path(raw_root).expanduser().resolve()
            if root not in roots:
                roots.append(root)
        self.access_roots = tuple(roots)
        self.access_root = self.access_roots[0]
        self.workspace_dir = Path(workspace_dir)
        self.secrets = secrets or {}
        self.tool_options = tool_options or {}
        del max_loops
        self.max_loops = None
        self.agents_config = agents_config or []
        self.audit_context = audit_context or {}
        self._device_request_scope = uuid4().hex
        self.set_search_scope(search_scope)
        from tools.file_search import Continuations
        self.search_continuations = Continuations()
        self._hchat_attachment_selections: dict[str, dict[str, Any]] = {}
        self._live_runtime_policy_cache_key: tuple | None = None
        self._live_runtime_policy_cache = None
        self.canonical_audit = canonical_audit
        self._audit_context_override: ContextVar[dict | None] = ContextVar(
            f"tool_registry_audit_context_{id(self)}",
            default=None,
        )
        self.media_roots = [Path(root) for root in (media_roots or [])]
        smart_options = self.tool_options.get("smart_registry", {})
        smart_options = dict(smart_options) if isinstance(smart_options, dict) else {}
        if self.search_scope and not smart_options.get("ledger_path"):
            smart_options["ledger_path"] = str(Path(self.search_scope["agent_home"]) / "tool_ledger.jsonl")
        self.smart_tools = SmartToolRuntime(
            self.workspace_dir,
            smart_options if isinstance(smart_options, dict) else {},
        )

        self.config_warnings: list[dict[str, Any]] = []
        explicitly_allowed = set(allowed_tools) - {"*"}
        self._wildcard_allowed = "*" in allowed_tools
        if self._wildcard_allowed:
            self._allowed = set(ALL_TOOL_NAMES)
            # media_read & vision_inspect are permitted under wildcard when the
            # instance declares media roots or explicit vision configuration.
            if "media_read" not in explicitly_allowed and not self.media_roots:
                self._allowed.discard("media_read")
            if (
                "vision_inspect" not in explicitly_allowed
                and not self.media_roots
                and not self.tool_options.get("vision_inspect")
            ):
                self._allowed.discard("vision_inspect")
        else:
            self._allowed = set(allowed_tools) & set(ALL_TOOL_NAMES)
            unknown = set(allowed_tools) - set(ALL_TOOL_NAMES) - {"*"}
            if unknown:
                self.config_warnings.append(
                    {
                        "code": "unknown_configured_tools",
                        "unknown_tools": sorted(unknown),
                    }
                )
                self.logger.warning(f"Unknown tool names in config (ignored): {unknown}")

        # ``bash`` remains executable for persisted/provider in-flight calls,
        # while new tool catalogues expose only the platform-honest ``shell``.
        if "bash" in self._allowed or "shell" in self._allowed:
            self._allowed.update({"bash", "shell"})

        self.logger.info(f"ToolRegistry initialized. Allowed: {sorted(self._allowed)}")
        self._obsidian = None  # lazy-initialized on first obsidian_* tool call
        self._http_capability_cache: tuple[float, dict[str, Any] | None] | None = None

    def is_allowed(self, tool_name: str) -> bool:
        return tool_name in self._allowed

    def set_search_scope(self, scope: dict | None) -> None:
        """Install PAO's frozen read capability, separately from write roots."""
        self.search_scope = dict(scope or {})
        self.read_access_roots = self.access_roots
        if self.search_scope:
            agent = str(self.audit_context.get("agent_name") or "")
            if not agent or self.search_scope.get("agent_id") != agent:
                raise ValueError("search scope Agent binding mismatch")
            home = Path(self.search_scope["agent_home"]).expanduser().resolve()
            if (self.tool_options.get("file_search") or {}).get("enabled") is not False:
                self.read_access_roots = tuple(dict.fromkeys((*self.access_roots, home)))

    def allowed_tool_names(self) -> tuple[str, ...]:
        """Expose names only; permission and execution remain registry-owned."""

        return tuple(sorted(self._allowed))

    def _hchat_attachment_selection_request_id(self, tool_name: str) -> str:
        if tool_name != "frontend_send_attachments":
            return ""
        context = self._effective_audit_context()
        if (
            str(context.get("request_source") or "").strip().casefold()
            != "bridge:hchat-draft"
        ):
            return ""
        return str(context.get("request_id") or "").strip()

    def _remember_hchat_attachment_selection(
        self, tool_name: str, result: ToolResult
    ) -> None:
        request_id = self._hchat_attachment_selection_request_id(tool_name)
        if not request_id:
            return
        self._hchat_attachment_selections.setdefault(
            request_id,
            {
                "success": not result.is_error,
                "error": result.output if result.is_error else "",
                "output": result.output,
                "tool_call_id": result.tool_call_id,
            },
        )

    def consume_hchat_attachment_selection(
        self, request_id: str
    ) -> dict[str, Any] | None:
        """Return and clear the one attachment-selection outcome for a draft."""

        outcome = self._hchat_attachment_selections.pop(
            str(request_id or "").strip(), None
        )
        return dict(outcome) if outcome is not None else None

    def is_read_only(self, tool_name: str) -> bool:
        """Return explicit safety capability for delegated/shadow execution."""

        name = str(tool_name or "").strip()
        if name in OFFICE_TOOL_NAMES:
            return name in OFFICE_READ_ONLY_TOOLS
        configured = self.tool_options.get(name, {})
        if isinstance(configured, dict) and "read_only" in configured:
            return configured.get("read_only") is True
        return name in READ_ONLY_TOOL_NAMES

    def _effective_audit_context(self) -> dict:
        override = self._audit_context_override.get()
        return override if override is not None else self.audit_context

    def _read_scope(self):
        context = self._effective_audit_context()
        return (tuple(Path(root) for root in context.get("_read_access_roots", self.read_access_roots)),
                context.get("_search_scope_snapshot", self.search_scope),
                Path(context.get("_execution_cwd") or self.workspace_dir))

    def _search_options(self):
        options = dict(self.tool_options.get("file_search") or {})
        if self.smart_tools.enabled:
            timeout = self.smart_tools.foreground_timeout_seconds
            if timeout is not None and "timeout_max_seconds" not in options:
                options["timeout_max_seconds"] = timeout
        return options

    async def execute_with_audit_context(
        self,
        tool_name: str,
        arguments: dict,
        tool_call_id: str = "",
        *,
        audit_context: dict | None = None,
    ) -> ToolResult:
        """Execute with task-local authority and audit metadata."""

        scoped_context = dict(self._effective_audit_context())
        scoped_context.update(dict(audit_context or {}))
        scoped_context.setdefault("_search_scope_snapshot", copy.deepcopy(self.search_scope))
        scoped_context.setdefault("_read_access_roots", self.read_access_roots)
        scoped_context.setdefault("_execution_cwd", str(self.workspace_dir))
        token = self._audit_context_override.set(scoped_context)
        try:
            if tool_name.startswith("browser_") or tool_name == "tool_find":
                status = await self._refresh_browser_registration()
                if status is not None:
                    scoped_context["_browser_capability_snapshot"] = status
            return await self.execute(tool_name, arguments, tool_call_id)
        finally:
            self._audit_context_override.reset(token)

    def evaluate_admission_with_audit_context(
        self,
        tool_name: str,
        arguments: dict,
        tool_call_id: str = "",
        *,
        audit_context: dict | None = None,
    ) -> ToolResult | None:
        """Evaluate request-local tool policy without dispatching the tool."""

        scoped_context = dict(self._effective_audit_context())
        scoped_context.update(dict(audit_context or {}))
        token = self._audit_context_override.set(scoped_context)
        try:
            return self.evaluate_admission(tool_name, arguments, tool_call_id)
        finally:
            self._audit_context_override.reset(token)

    def record_delegated_denial(
        self,
        tool_name: str,
        arguments: dict,
        result: ToolResult,
        *,
        audit_context: dict | None = None,
    ) -> ToolResult:
        """Audit a denial made by a narrower delegated registry."""

        scoped_context = dict(self._effective_audit_context())
        scoped_context.update(dict(audit_context or {}))
        token = self._audit_context_override.set(scoped_context)
        try:
            started = time.monotonic()
            effective_call_id = str(result.tool_call_id or "")
            if self.smart_tools.enabled and not effective_call_id:
                effective_call_id = self.smart_tools.new_call_id()
                result = ToolResult(
                    tool_call_id=effective_call_id,
                    output=result.output,
                    is_error=result.is_error,
                    content=result.content,
                    details=result.details,
                )
            result = self._finalize_tool_result(
                tool_name, arguments, result, started
            )
            self._record_tool_audit(tool_name, arguments, result, started)
            return result
        finally:
            self._audit_context_override.reset(token)

    async def browser_catalogue_for_request(self, audit_context: dict) -> list[dict]:
        """Rebuild the current Run's catalogue from live broker registration."""
        token = self._audit_context_override.set(dict(audit_context))
        try:
            status = await self._refresh_browser_registration()
            if status is not None:
                self._effective_audit_context()["_browser_capability_snapshot"] = status
            return self.get_tool_definitions()
        finally:
            self._audit_context_override.reset(token)

    async def _refresh_browser_registration(self) -> dict | None:
        facade = self._function_worker_capability_facade()
        reader = getattr(facade, "refresh_capability_status", None)
        if self.browser_route() != "extension" or not callable(reader):
            return None
        try:
            status = await asyncio.wait_for(reader(), 2)
            return status if isinstance(status, dict) else {}
        except Exception:
            return {}

    def get_tool_definitions(self, tiers: list[str] | None = None) -> list[dict]:
        """Return OpenAI-format tool definitions filtered to allowed tools.

        If *tiers* is given, only include tools belonging to those tiers
        (intersected with allowed). Pass None to include all allowed tools
        (backwards-compatible default).
        """
        available = set(self._allowed)
        request_allowlist = self._effective_audit_context().get(
            "request_tool_allowlist"
        )
        if isinstance(request_allowlist, list):
            normalized_allowlist = {str(name) for name in request_allowlist}
            if "bash" in normalized_allowlist or "shell" in normalized_allowlist:
                normalized_allowlist.update({"bash", "shell"})
            available.intersection_update(normalized_allowlist)
        if not background_job_start_authorized(self._effective_audit_context()):
            available.discard("background_job_start")
            if self._wildcard_allowed:
                for bg_tool in (
                    "background_job_status",
                    "background_job_tail",
                    "background_job_cancel",
                    "background_job_list",
                ):
                    available.discard(bg_tool)
        if "shell" in available:
            available.discard("bash")
        unavailable_browser = False
        for name in tuple(available):
            availability = self.tool_availability(name)
            if availability["available"]:
                continue
            available.discard(name)
            unavailable_browser = unavailable_browser or name.startswith("browser_")
        if tiers is not None:
            tier_tools = set(resolve_tiers(tiers))
            available.intersection_update(tier_tools)
        definitions = [
            copy.deepcopy(TOOL_SCHEMA_MAP[name])
            for name in ALL_TOOL_NAMES
            if name in available
        ]
        # Declare the same frozen-route limits used by attachment preflight/storage.
        # Definitions are deep copies; one HChat request must not change another Session.
        from orchestrator.session_store import frontend_attachment_limits

        policy, limits = frontend_attachment_limits(
            self._effective_audit_context().get("request_source")
        )
        count, file_bytes, total_bytes = limits
        for definition in definitions:
            function = definition["function"]
            if function["name"] in {"frontend_send_attachments", "frontend_publish_deliverable"}:
                attachments = function["parameters"]["properties"]["attachments"]
                attachments["maxItems"] = count
                attachments["description"] = (
                    f"Ordered local files for the frozen {policy} route. "
                    f"Limits: {count} files, {file_bytes} bytes per file, "
                    f"{total_bytes} bytes total; budgets are shared across this Run."
                )
        if any(item["function"]["name"].startswith("browser_") for item in definitions):
            browsers = (
                self._connected_browsers(provider_id="extension")
                if self.browser_route() == "extension"
                else self._connected_browsers()
            )
            choices = ", ".join(
                f"{row.get('browser_name') or 'Browser'} "
                f"[{row.get('browser_id') or row.get('capability_id')}]"
                for row in browsers
            )
            if self.browser_route() == "headless":
                # Route 1 locks the standalone headless browser. The
                # extension-only connection parameters are exactly what a
                # small model fills wrong, so they are not offered at all,
                # and no "connected browser choices" wording is attached.
                choices = ""
                for definition in definitions:
                    function = definition.get("function") or {}
                    name = str(function.get("name") or "")
                    if not name.startswith("browser_"):
                        continue
                    parameters = function.get("parameters") or {}
                    properties = parameters.get("properties") or {}
                    for key in (
                        "cdp_url", "headed", "browser_target",
                        "handoff_id", "tab_id",
                    ):
                        properties.pop(key, None)
                    if name == "browser_act":
                        # 'type' drives a rich editor through the extension;
                        # the isolated executor has no equivalent, so a schema
                        # that lists it recommends a call that can only fail.
                        action_schema = properties.get("action")
                        if isinstance(action_schema, dict):
                            action_schema["enum"] = [
                                item
                                for item in action_schema.get("enum") or ()
                                if item in HEADLESS_ACT_TARGETS
                            ]
                            action_schema["description"] = (
                                " | ".join(HEADLESS_ACT_TARGETS) + "."
                            )
                        # The help text must name the same set as the enum, or
                        # a small model reads 'type' in the sentence and sends
                        # an action this route cannot run.
                        function["description"] = act_description(
                            HEADLESS_ACT_TARGETS
                        )
                    function["description"] = (
                        str(function.get("description") or "").rstrip()
                        + " Runs the standalone HASHI headless browser (route 1);"
                        " the logged-in extension bridge is not used."
                    )
            if choices:
                for definition in definitions:
                    function = definition.get("function") or {}
                    if str(function.get("name") or "").startswith("browser_"):
                        name = str(function["name"])
                        parameters = function.get("parameters") or {}
                        properties = parameters.get("properties") or {}
                        # Standalone/CDP options cannot select the connected
                        # extension Worker and are rejected by that Worker.
                        properties.pop("cdp_url", None)
                        properties.pop("headed", None)
                        for property_schema in properties.values():
                            if isinstance(property_schema, dict):
                                description = property_schema.get("description")
                                if isinstance(description, str):
                                    property_schema["description"] = description.replace(
                                        "Chrome", "selected browser"
                                    )
                        function["description"] = (
                            _BRIDGE_BROWSER_DESCRIPTIONS.get(
                                name, str(function.get("description") or "").rstrip()
                            )
                            + " Uses the HASHI extension bridge and the browser's "
                            "existing login state."
                            + f" Connected browser choices: {choices}. "
                            "If the user did not specify a browser, omit browser_target; "
                            "HASHI selects one and keeps it for this task."
                        )
        if unavailable_browser:
            for definition in definitions:
                function = definition.get("function") or {}
                if function.get("name") != "web_fetch":
                    continue
                description = str(function.get("description") or "").rstrip()
                function["description"] = (
                    description
                    + " Browser control is currently unavailable on this HASHI "
                    "instance. Use web_fetch for ordinary public documents; "
                    "JavaScript, login-state, or interaction requires a live Browser Worker."
                ).strip()
                break
        return definitions

    # -- /browser route binding -------------------------------------------
    #
    # A /browser route is a runtime fact of the turn: the route's source tag
    # ("browser:headless" / "browser:extension") is published as
    # request_source on every tool call's audit context. The route therefore
    # binds the transport for the model instead of asking a small model to
    # pass cdp_url / browser_target on every call.
    _BROWSER_ROUTE_SOURCES = {
        "browser:headless": "headless",
        "browser:extension": "extension",
    }

    def browser_route(self) -> str:
        """Return "headless", "extension", or "" for this turn."""

        source = str(
            self._effective_audit_context().get("request_source") or ""
        ).strip().casefold()
        return self._BROWSER_ROUTE_SOURCES.get(source, "")

    def _connected_browsers(self, *, provider_id: str = "") -> list[dict]:
        snapshot = self._capability_status_snapshot() or {}
        if provider_id == "extension":
            from orchestrator.browser_readiness import registered_extension_browsers

            audit = self._effective_audit_context()
            expected = audit.get("instance_id") or getattr(audit.get("global_config"), "instance_id", "")
            return list(registered_extension_browsers(
                snapshot, expected or snapshot.get("instance_id"),
                topology=self._is_worker_capability_topology(snapshot),
            ))
        topology = self._is_worker_capability_topology(snapshot)
        now = time.time()
        return [
            row for row in snapshot.get("capabilities") or []
            if isinstance(row, dict)
            and row.get("capability_kind") == "browser_control"
            and (not provider_id or _browser_provider(row) == provider_id)
            and _registration_available(row, now=now, topology=topology)
        ]

    def _bind_browser_route(self, arguments: Any) -> dict[str, Any]:
        route = self.browser_route()
        bound = dict(arguments or {})
        if route == "headless":
            # Route 1 is the standalone headless browser: a CDP endpoint or a
            # bridge target would send the call somewhere else entirely.
            for key in (
                "cdp_url", "headed", "browser_target", "handoff_id", "tab_id",
            ):
                bound.pop(key, None)
            # The standalone executor reads this: no extension bridge, no CDP
            # auto-discovery, so route 1 cannot attach to a logged-in browser.
            bound["_route_headless"] = True
            return bound
        if route == "extension" and not str(
            bound.get("browser_target") or ""
        ).strip():
            # Only the extension bridge serves /browser 4; an embedded Worker
            # is a different transport and must not be auto-selected as it.
            browsers = self._connected_browsers(provider_id="extension")
            if len(browsers) == 1:
                row = browsers[0]
                target = str(
                    row.get("browser_id")
                    or row.get("browser_name")
                    or row.get("capability_id")
                    or ""
                ).strip()
                if target:
                    # Exactly one connected browser: select it here so the
                    # model does not repeat browser_target on every call.
                    bound["browser_target"] = target
        return bound

    def browser_route_tool_names(self) -> tuple[str, ...]:
        """Compact browser tools a /browser turn pre-attaches."""

        if not self.browser_route():
            return ()
        return tuple(
            name for name in COMPACT_BROWSER_TOOLS if name in self._allowed
        )

    def _capability_status_snapshot(self) -> dict[str, Any] | None:
        """Return the current instance's executable capability facts.

        Function Workers consume the topology snapshot published by PAO. The
        isolated MCP gateway reads the same Broker endpoint. A standalone
        diagnostic registry has no authoritative source and keeps its explicit
        legacy executor instead of inventing an unavailable state.
        """

        scoped = self._effective_audit_context().get("_browser_capability_snapshot")
        if isinstance(scoped, dict):
            return scoped
        facade = self._function_worker_capability_facade()
        if facade is not None:
            status = getattr(facade, "capability_status", None)
            if callable(status):
                value = status()
                return dict(value) if isinstance(value, dict) else {}
        base_url = str(
            self._effective_audit_context().get("workbench_api_base_url") or ""
        ).strip().rstrip("/")
        if not base_url:
            return None
        now = time.monotonic()
        cached = self._http_capability_cache
        if cached is not None and now - cached[0] < 1.0:
            return copy.deepcopy(cached[1])
        try:
            with urllib_request.urlopen(
                base_url + "/api/device-capabilities/status",
                timeout=1.0,
            ) as response:
                raw = response.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024:
                raise ValueError("capability status response exceeds limit")
            value = json.loads(raw.decode("utf-8"))
            status = dict(value) if isinstance(value, dict) else {}
        except Exception as exc:
            self.logger.warning(
                "Capability catalogue status unavailable (%s)",
                type(exc).__name__,
            )
            status = {}
        self._http_capability_cache = (now, status)
        return copy.deepcopy(status)

    def _is_worker_capability_topology(self, status: dict[str, Any]) -> bool:
        # Only the authenticated Worker facade supplies the structural view.
        # Full status always carries leases and explicit expiry timestamps.
        return self._function_worker_capability_facade() is not None and "leases" not in status

    def _office_runtime(self):
        from tools.office.runtime import OfficeRuntime
        return OfficeRuntime(self.tool_options.get("office") or {})

    def tool_availability(self, tool_name: str) -> dict[str, Any]:
        if tool_name in OFFICE_TOOL_NAMES:
            if getattr(self, "_office_execution_supported", True) is False:
                return {"available":False,"code":"capability_unavailable",
                        "reason":"office_managed_channel_unqualified",
                        "next_step":"Office requires a qualified execution channel for this permission level."}
            return self._office_runtime().availability()
        if tool_name == "file_search" and (self.tool_options.get("file_search") or {}).get("enabled") is False:
            return {"available": False, "code": "capability_unavailable", "reason": "scoped_search_disabled"}
        requirement = _device_tool_requirement(tool_name)
        if requirement is None:
            return {"available": True, "source": "local_executor"}
        kind, action = requirement
        source = self._effective_audit_context().get("request_source")
        if kind == "browser_control" and source in {"browser:brave", "browser:native-cli"}:
            return {"available": False, "code": "capability_unavailable",
                    "reason": "different_browser_route",
                    "next_step": "Use the search tools of the route selected for this request."}
        if kind == "browser_control" and self.browser_route() == "headless":
            # Every registered browser worker speaks for the user's logged-in
            # browser (provider extension/embedded) and the CDP bridge attaches
            # to it, so none of them is the route-1 executor. Availability is
            # therefore the local standalone browser, and its absence is a
            # refusal rather than a quieter fallback into a logged-in session.
            if action in _EXTENSION_ONLY_BROWSER_ACTIONS:
                # The isolated executor has no extension behind it, so these
                # actions are not "temporarily unavailable": they do not exist
                # on this route. Reporting them available is what let the
                # schema recommend an action that can only answer with
                # "requires the extension", and what kept them discoverable.
                return {
                    "available": False,
                    "code": "capability_unavailable",
                    "reason": "headless_action_unsupported",
                    "next_step": (
                        f"The standalone headless browser (/browser 1) cannot "
                        f"run '{action}': it needs the logged-in extension "
                        "bridge. Use browser_read, browser_act "
                        "(click/fill/scroll/key/wait/select/hover) or "
                        "browser_eval, or start a /browser 4 turn."
                    ),
                    "capability_kind": kind,
                    "action": action,
                }
            if not _standalone_headless_ready():
                return {
                    "available": False,
                    "code": "capability_unavailable",
                    "reason": "headless_executor_not_installed",
                    "next_step": (
                        "Install the standalone browser extra (playwright) to run "
                        "/browser 1; this route never reuses a logged-in browser."
                    ),
                    "capability_kind": kind,
                    "action": action,
                }
            return {
                "available": True,
                "source": "standalone_headless_executor",
                "capability_kind": kind,
                "action": action,
            }
        status = self._capability_status_snapshot()
        if status is None and not (kind == "browser_control" and self.browser_route() == "extension"):
            return {"available": True, "source": "standalone_legacy_executor"}
        status = status or {}
        proxy = self._effective_audit_context().get("browser_gateway_proxy")
        gateway_browser = kind == "browser_control" and isinstance(proxy, dict)
        if self._function_worker_capability_facade() is None and not gateway_browser:
            return {
                "available": False,
                "code": "capability_unavailable",
                "reason": "broker_executor_unbound",
                "next_step": (
                    "Use the owning Agent Worker route; this isolated tool route "
                    "cannot invoke the registered device Worker."
                ),
                "capability_kind": kind,
                "action": action,
            }
        expected_instance = str(
            getattr(
                self._effective_audit_context().get("global_config"),
                "instance_id",
                "",
            )
            or ""
        ).strip().upper()
        observed_instance = str(status.get("instance_id") or "").strip().upper()
        if not observed_instance:
            reason = "capability_status_unavailable"
        elif expected_instance and observed_instance != expected_instance:
            reason = "cross_instance_capability_snapshot"
        else:
            now = time.time()
            topology = self._is_worker_capability_topology(status)
            route = self.browser_route()
            # /browser 4 is the logged-in extension bridge. The embedded
            # desktop provider is a different transport, so it never counts as
            # this route's executor -- not for availability, not for display.
            extension_only = kind == "browser_control" and route == "extension"
            matching_kind = []
            active = False
            supporting_action = 0
            registrations = self._connected_browsers(provider_id="extension") if extension_only else status.get("capabilities") or ()
            for row in registrations:
                if not isinstance(row, dict):
                    continue
                if str(row.get("capability_kind") or "").casefold() != kind:
                    continue
                matching_kind.append(row)
                if not _registration_available(row, now=now, topology=topology):
                    continue
                active = True
                actions = {
                    str(item).strip().casefold()
                    for item in row.get("supported_actions") or ()
                }
                if action.casefold() in actions:
                    supporting_action += 1
            if supporting_action:
                return {
                    "available": True,
                    "source": "capability_broker",
                    "capability_kind": kind,
                    "action": action,
                    "registration_count": supporting_action,
                }
            if active:
                reason = "action_not_supported"
            elif matching_kind:
                reason = "registration_expired"
            elif extension_only:
                reason = "extension_bridge_not_connected"
            else:
                reason = "worker_not_registered"
        if reason == "extension_bridge_not_connected":
            next_step = (
                "The logged-in browser is disconnected. Open the selected browser "
                "and reconnect its HASHI extension. Check any previous action before repeating it."
            )
        else:
            next_step = (
                "Use web_fetch for ordinary public documents, or start/recover the "
                "Browser Worker for JavaScript, login-state, or interaction."
                if kind == "browser_control"
                else "Start or recover the Computer Control Worker for this instance."
            )
        return {
            "available": False,
            "code": "capability_unavailable",
            "reason": reason,
            "next_step": next_step,
            "capability_kind": kind,
            "action": action,
        }

    def _capability_unavailable_result(
        self,
        tool_name: str,
        *,
        tool_call_id: str,
        reason: str | None = None,
    ) -> ToolResult | None:
        availability = self.tool_availability(tool_name)
        if availability["available"]:
            return None
        if reason:
            availability["reason"] = reason
        if reason == "bound_browser_disconnected":
            availability["next_step"] = (
                "Reconnect the selected browser and retry, or start a new "
                "browser task to choose another connected browser."
            )
        elif reason == "requested_browser_not_connected":
            availability["next_step"] = "Choose a connected browser target shown by HASHI."
        return ToolResult(
            tool_call_id=tool_call_id,
            output=(
                "Error: capability_unavailable: "
                f"{availability['capability_kind']}/{availability['action']} is "
                f"not currently executable ({availability['reason']}). "
                f"Next step: {availability['next_step']}"
            ),
            is_error=True,
            details={
                **availability,
                "control_disposition": "unavailable",
                "retryable": False,
            },
        )

    def evaluate_admission(
        self, tool_name: str, arguments: dict, tool_call_id: str = ""
    ) -> ToolResult | None:
        """Return an immediate policy denial without executing or auditing."""

        if not self.is_allowed(tool_name):
            return ToolResult(
                tool_call_id=tool_call_id,
                output=f"Error: tool '{tool_name}' is not in your allowed tools list",
                is_error=True,
                details={"control_disposition": "denied"},
            )
        if tool_name == "background_job_start" and not background_job_start_authorized(
            self._effective_audit_context()
        ):
            return ToolResult(
                tool_call_id=tool_call_id,
                output=(
                    "Error: background jobs can only be started from an explicit "
                    "user /bg request. Continue in the foreground unless the user "
                    "chooses /bg."
                ),
                is_error=True,
                details={
                    "control_disposition": "denied",
                    "reason": "explicit_user_bg_required",
                },
            )
        request_allowlist = self._effective_audit_context().get(
            "request_tool_allowlist"
        )
        normalized_allowlist = (
            {str(name) for name in request_allowlist}
            if isinstance(request_allowlist, list)
            else None
        )
        if normalized_allowlist is not None and (
            "bash" in normalized_allowlist or "shell" in normalized_allowlist
        ):
            normalized_allowlist.update({"bash", "shell"})
        if normalized_allowlist is not None and tool_name not in normalized_allowlist:
            return ToolResult(
                tool_call_id=tool_call_id,
                output=(
                    f"Error: tool '{tool_name}' is outside the current request's "
                    "HASHI capability scope"
                ),
                is_error=True,
                details={"control_disposition": "denied"},
            )
        unavailable = self._capability_unavailable_result(
            tool_name,
            tool_call_id=tool_call_id,
        )
        if unavailable is not None:
            return unavailable
        # Reuse canonical file-read/file-write checks for higher-level tools;
        # no second authorization system is introduced.
        if tool_name in TOOLKIT_TOOL_NAMES:
            from tools.developer_toolkit import tool_path_requests
            for path_action, raw_path in tool_path_requests(
                tool_name, arguments, self._read_scope()[2]
            ):
                for check in (self._check_live_runtime_gate, self._check_enterprise_path_gate):
                    denial = check(path_action, {"path": raw_path}, tool_call_id=tool_call_id)
                    if denial is not None:
                        return denial
        denial = self._check_system_exchange_loop_gate(
            tool_name,
            arguments,
            tool_call_id=tool_call_id,
        )
        if denial is not None:
            return denial
        denial = self._check_live_runtime_gate(
            tool_name,
            arguments,
            tool_call_id=tool_call_id,
        )
        if denial is not None:
            return denial
        denial = self._check_supervision_control_gate(
            tool_name,
            arguments,
            tool_call_id=tool_call_id,
        )
        if denial is not None:
            return denial
        denial = self._check_enterprise_path_gate(
            tool_name, arguments, tool_call_id=tool_call_id
        )
        if denial is not None:
            return denial
        denial = self._check_enterprise_shell_gate(
            tool_name, tool_call_id=tool_call_id
        )
        if denial is not None:
            return denial
        denial = self._check_enterprise_network_gate(
            tool_name, arguments, tool_call_id=tool_call_id
        )
        if denial is not None:
            return denial
        denial = self._check_enterprise_browser_gate(
            tool_name, tool_call_id=tool_call_id
        )
        if denial is not None:
            return denial
        smart_admission = self.smart_tools.evaluate_admission(
            tool_name=tool_name,
            arguments=arguments,
            access_roots=self.access_roots,
        )
        if smart_admission is not None:
            admission_data = smart_admission.as_dict()
            message = f"Error: Smart Tool requires replanning: {smart_admission.message}"
            if smart_admission.suggested_tool:
                message += (
                    f" Recommended alternative: use the '{smart_admission.suggested_tool}' tool."
                )
            return ToolResult(
                tool_call_id=tool_call_id,
                output=message,
                is_error=True,
                details={
                    "control_disposition": "needs_replan",
                    "smart_admission": admission_data,
                    "suggested_tool": smart_admission.suggested_tool,
                    "tool_executed": False,
                },
            )
        return None

    def _check_live_runtime_gate(
        self,
        tool_name: str,
        arguments: dict,
        *,
        tool_call_id: str,
    ) -> ToolResult | None:
        context = self._effective_audit_context()
        global_config = context.get("global_config")
        if global_config is None:
            return None
        from orchestrator.live_runtime_protection import (
            evaluate_live_runtime_request,
            load_live_runtime_policy,
            policy_cache_key,
        )

        from orchestrator.runtime_contract import RuntimeContractError
        runtime_prefix = context.get("live_runtime_prefix")
        owner = getattr(context.get("_runtime"), "orchestrator", None)
        try:
            core_runtime = getattr(owner, "core_runtime_fingerprint", None)
            cache_key = policy_cache_key(global_config, runtime_prefix, core_runtime=core_runtime)
            if (
                cache_key != self._live_runtime_policy_cache_key
                or self._live_runtime_policy_cache is None
                or not self._live_runtime_policy_cache.protection_complete
            ):
                self._live_runtime_policy_cache = load_live_runtime_policy(
                    global_config, runtime_prefix=runtime_prefix, core_runtime=core_runtime,
                    previous_policy=self._live_runtime_policy_cache,
                )
                self._live_runtime_policy_cache_key = cache_key
        except (OSError, ValueError, RuntimeContractError):
            return ToolResult(
                tool_call_id=tool_call_id,
                output="Error: installed runtime protection could not be verified; use controlled recovery.",
                is_error=True,
                details={"control_disposition": "denied", "reason": "live_runtime_protection",
                         "operation": "runtime_qualification_unavailable", "retryable": False,
                         "error_code": "runtime_integrity_failed", "tool_executed": False,
                         "runtime_protection": self._runtime_protection_diagnostic(
                             qualification="failed_before_policy_projection",
                             error_code="runtime_integrity_failed",
                             protection_complete=False,
                         )},
            )
        if tool_name in {"file_search", "repo_discover"}:
            for root in arguments.get("roots") or []:
                denial = self._check_live_runtime_gate("file_read", {"path": root}, tool_call_id=tool_call_id)
                if denial is not None:
                    return denial
        decision = evaluate_live_runtime_request(
            self._live_runtime_policy_cache,
            tool_name=tool_name,
            arguments=arguments,
            workspace_dir=self.workspace_dir,
        )
        if decision is None:
            return None
        return ToolResult(
            tool_call_id=tool_call_id,
            output=f"Error: {decision.explanation}",
            is_error=True,
            details=decision.details(),
        )

    def _runtime_protection_diagnostic(
        self,
        *,
        qualification: str,
        error_code: str,
        protection_complete: bool,
    ) -> dict[str, Any]:
        context = self._effective_audit_context()
        global_config = context.get("global_config")
        diagnostic: dict[str, Any] = {
            "qualification": qualification,
            "error_code": error_code,
            "protection_complete": protection_complete,
            "new_process_admission": "strict_qualification_required",
            "execution_role": "functions",
            "qualification_scope": "core_and_functions",
            "recovery": "controlled_installation_maintenance",
        }
        identity = {
            "instance_id": context.get("instance_id")
                or getattr(global_config, "instance_id", None),
            "agent_id": context.get("agent_name"),
            "request_id": context.get("request_id"),
            "session_id": context.get("hashi_session_id"),
            "run_id": context.get("hashi_run_id"),
        }
        diagnostic.update({
            key: str(value)
            for key, value in identity.items()
            if value is not None and str(value).strip()
        })
        return diagnostic

    def _check_system_exchange_loop_gate(
        self,
        tool_name: str,
        arguments: dict,
        *,
        tool_call_id: str,
    ) -> ToolResult | None:
        context = self._effective_audit_context()
        if context.get("system_exchange") is not True:
            return None
        blocked = False
        if tool_name in {"bash", "shell", "background_job_start"}:
            command = str((arguments or {}).get("command") or "").casefold()
            blocked = any(
                marker in command
                for marker in (
                    "hchat_send",
                    "send_hchat",
                    "protocol_send",
                    "/hchat",
                    "/protocol/message",
                    "/protocol/message-with-attachments",
                    "/protocol/outbound",
                    "/api/chat",
                    "/api/bridge/hchat-exchange",
                )
            )
        elif tool_name == "http_request":
            url = str((arguments or {}).get("url") or "").casefold()
            blocked = any(
                marker in url
                for marker in (
                    "/hchat",
                    "/protocol/message",
                    "/protocol/message-with-attachments",
                    "/protocol/outbound",
                    "/api/chat",
                    "/api/bridge/hchat-exchange",
                )
            )
        if not blocked:
            return None
        return ToolResult(
            tool_call_id=tool_call_id,
            output=(
                "Error: cross-instance reply egress is blocked for a System "
                "exchange; respond normally and let the protocol return it once"
            ),
            is_error=True,
            details={
                "control_disposition": "denied",
                "reason": "system_exchange_loop_guard",
            },
        )

    async def execute(self, tool_name: str, arguments: dict, tool_call_id: str = "") -> ToolResult:
        """
        Execute a tool call with permission checking.
        Returns a ToolResult for normal and error outcomes. Task cancellation is
        audited after local cleanup and then deliberately propagated.
        """
        started = time.monotonic()
        effective_call_id = str(tool_call_id or "")
        if self.smart_tools.enabled and not effective_call_id:
            effective_call_id = self.smart_tools.new_call_id()
        # Compact browser facade: resolve to the concrete browser_* action
        # *before* admission, so the permission allowlist, capability
        # availability, read-only classification, audit record and dispatch
        # all keep operating on the real tool rather than on a façade name.
        if tool_name in COMPACT_BROWSER_TOOLS:
            expanded = expand_browser_call(tool_name, arguments)
            if isinstance(expanded, str):
                result = ToolResult(
                    tool_call_id=effective_call_id,
                    output=expanded,
                    is_error=True,
                    details={
                        "control_disposition": "denied",
                        "reason": "invalid_browser_intent",
                        "compact_tool": tool_name,
                    },
                )
                result = self._finalize_tool_result(
                    tool_name, arguments, result, started
                )
                self._record_tool_audit(tool_name, arguments, result, started)
                return result
            tool_name, arguments = expanded
        if str(tool_name).startswith("browser_"):
            arguments = self._bind_browser_route(arguments)
        selection_request_id = self._hchat_attachment_selection_request_id(tool_name)
        if (
            selection_request_id
            and selection_request_id in self._hchat_attachment_selections
        ):
            output = (
                "Error: HChat attachment selection was already attempted for "
                "this message; the first outcome is final"
            )
            first_outcome = self._hchat_attachment_selections[
                selection_request_id
            ]
            if bool(first_outcome.get("success")):
                self._hchat_attachment_selections[selection_request_id] = {
                    "success": False,
                    "error": output,
                    "output": output,
                    "tool_call_id": effective_call_id,
                }
            result = ToolResult(
                tool_call_id=effective_call_id,
                output=output,
                is_error=True,
                details={
                    "control_disposition": "denied",
                    "reason": "hchat_attachment_selection_already_attempted",
                },
            )
            result = self._finalize_tool_result(
                tool_name, arguments, result, started
            )
            self._record_tool_audit(tool_name, arguments, result, started)
            return result
        admission_denial = self.evaluate_admission(
            tool_name, arguments, effective_call_id
        )
        if admission_denial is not None:
            admission_denial = self._finalize_tool_result(
                tool_name, arguments, admission_denial, started
            )
            self._record_tool_audit(tool_name, arguments, admission_denial, started)
            return admission_denial

        try:
            from orchestrator.execution_resources import tool_resource
            async with tool_resource(self, tool_name, arguments) as resource_wait_ms:
                guard = self._effective_audit_context().get("_tool_dispatch_guard")
                if callable(guard):
                    # Never hold a PAO database transaction across an await.
                    # Recheck after any resource wait, immediately before dispatch.
                    from orchestrator.session_store import SessionConflict
                    try:
                        with guard():
                            pass
                    except SessionConflict:
                        result = ToolResult(
                            tool_call_id=effective_call_id, is_error=True,
                            output="Error: owner_run_not_current; this call did not execute.",
                            details={"control_disposition":"denied", "tool_executed":False,
                                     "error_code":"owner_run_not_current", "retryable":False})
                        result = self._finalize_tool_result(tool_name, arguments, result, started)
                        self._record_tool_audit(tool_name, arguments, result, started)
                        return result
                from orchestrator.fingerprint.execution import dispatch_controlled
                dispatched = await dispatch_controlled(
                    self, tool_name, arguments, tool_call_id=effective_call_id,
                )
        except asyncio.CancelledError as exc:
            details = dict(getattr(exc, "hashi_tool_details", {}) or {})
            cleanup = dict(details.get("foreground_cleanup") or {})
            cleanup_status = str(cleanup.get("status") or "not_reported")
            mutation = dict(details.get("toolkit_mutation") or {})
            mutation_status = str(mutation.get("status") or "")
            output = (
                f"Error: tool '{tool_name}' cancelled"
                + (
                    f"; foreground cleanup: {cleanup_status}"
                    if tool_name in {"bash", "shell"}
                    else f"; threaded mutation: {mutation_status}"
                    if mutation_status
                    else ""
                )
            )
            result = ToolResult(
                tool_call_id=effective_call_id,
                output=output,
                is_error=True,
                details=details,
            )
            result = self._finalize_tool_result(
                tool_name, arguments, result, started
            )
            self._record_tool_audit(tool_name, arguments, result, started)
            raise
        except Exception as e:
            from orchestrator.session_store import SessionConflict
            if isinstance(e, SessionConflict):
                details = dict(getattr(e, "hashi_tool_details", {}) or {})
                details.update({
                    "control_disposition": "denied",
                    "tool_executed": False,
                    "error_code": "owner_run_not_current",
                    "retryable": False,
                })
                result = ToolResult(
                    tool_call_id=effective_call_id,
                    output="Error: owner_run_not_current; this call did not execute.",
                    is_error=True,
                    details=details,
                )
                result = self._finalize_tool_result(
                    tool_name, arguments, result, started
                )
                self._record_tool_audit(tool_name, arguments, result, started)
                return result
            remote = getattr(e, "error", None)
            broker_error = (
                type(e).__name__ == "CapabilityBrokerError"
                or (isinstance(remote, dict) and remote.get("type") == "CapabilityBrokerError")
                or "CapabilityBrokerError:" in str(e)
            )
            if (
                broker_error
                and str(tool_name).startswith("browser_")
                and "browser target is fixed for this task" in str(e)
            ):
                result = ToolResult(
                    tool_call_id=effective_call_id,
                    output=(
                        "Error: browser target is fixed for this task. "
                        "Continue with the selected browser, or start a new task to switch."
                    ),
                    is_error=True,
                    details={
                        "code": "browser_target_locked",
                        "control_disposition": "denied",
                        "retryable": False,
                    },
                )
                result = self._finalize_tool_result(
                    tool_name, arguments, result, started
                )
                self._record_tool_audit(tool_name, arguments, result, started)
                return result
            unavailable_type = (
                type(e).__name__ == "CapabilityUnavailableError"
                or (
                    isinstance(remote, dict)
                    and remote.get("type") == "CapabilityUnavailableError"
                )
            )
            if unavailable_type and _device_tool_requirement(tool_name) is not None:
                broker_reason = next(
                    (
                        code for code in (
                            "requested_browser_not_connected",
                            "bound_browser_disconnected",
                        )
                        if code in str(e)
                    ),
                    "disappeared_before_execution",
                )
                result = self._capability_unavailable_result(
                    tool_name,
                    tool_call_id=effective_call_id,
                    reason=broker_reason,
                )
                if result is None:
                    # The catalogue may already contain a newly recovered
                    # registration; the failed invocation remains unavailable.
                    kind, action = _device_tool_requirement(tool_name) or ("device", "action")
                    next_step = (
                        "Reconnect the selected browser and retry, or start a new "
                        "browser task to choose another connected browser."
                        if broker_reason == "bound_browser_disconnected"
                        else "Choose a connected browser target shown by HASHI."
                        if broker_reason == "requested_browser_not_connected"
                        else "Refresh the capability catalogue and choose another tool."
                    )
                    result = ToolResult(
                        tool_call_id=effective_call_id,
                        output=(
                            "Error: capability_unavailable: "
                            f"{kind}/{action} failed ({broker_reason}). "
                            f"{next_step}"
                        ),
                        is_error=True,
                        details={
                            "available": False,
                            "code": "capability_unavailable",
                            "reason": broker_reason,
                            "next_step": next_step,
                            "capability_kind": kind,
                            "action": action,
                            "control_disposition": "unavailable",
                            "retryable": False,
                        },
                    )
                result = self._finalize_tool_result(
                    tool_name, arguments, result, started
                )
                self._record_tool_audit(tool_name, arguments, result, started)
                return result
            self.logger.error(f"Tool '{tool_name}' raised unexpected error: {e}", exc_info=True)
            output = f"Error: unexpected failure in '{tool_name}': {e}"
            result = ToolResult(
                tool_call_id=effective_call_id,
                output=output,
                is_error=True,
                details=dict(getattr(e, "hashi_tool_details", {}) or {}),
            )
            result = self._finalize_tool_result(
                tool_name, arguments, result, started
            )
            self._record_tool_audit(tool_name, arguments, result, started)
            return result

        from tools.builtins import BuiltinExecutionResult

        details = None
        structured_error = False
        if isinstance(dispatched, StructuredToolOutput):
            output = dispatched.output
            content = dispatched.content
            structured_error = dispatched.is_error
            screenshot_count = 1 if tool_name in _IMAGE_OUTPUT_TOOLS else (
                sum(
                    1 for step in (arguments.get("steps") or [])
                    if isinstance(step, Mapping) and step.get("action") == "screenshot"
                ) if tool_name == "browser_session" else 0
            )
            if screenshot_count and not output.startswith("Error:"):
                from orchestrator.multimodal_contract import (
                    HASHI_API_MAX_IMAGE_BYTES,
                    validate_inline_image_data_url,
                )
                content_invalid = not isinstance(content, list) or not all(
                    isinstance(part, Mapping) for part in content
                )
                invalid_images = 0
                image_count = 0
                kept_parts: list[dict[str, Any]] | None = None
                if not content_invalid:
                    kept_parts = []
                    for part in content:
                        if part.get("type") != "image":
                            kept_parts.append(dict(part))
                            continue
                        image_count += 1
                        mime, data = part.get("mimeType"), part.get("data")
                        valid = isinstance(mime, str) and isinstance(data, str)
                        if valid:
                            try:
                                validate_inline_image_data_url(
                                    f"data:{mime};base64,{data}",
                                    max_bytes=HASHI_API_MAX_IMAGE_BYTES,
                                )
                            except ValueError:
                                valid = False
                        if valid:
                            kept_parts.append(dict(part))
                        else:
                            invalid_images += 1
                missing_images = max(0, screenshot_count - image_count)
                failed = (
                    content_invalid or invalid_images > 0
                    or (not structured_error and missing_images > 0)
                )
                if failed:
                    problems = []
                    if content_invalid:
                        problems.append("invalid image content")
                    else:
                        if invalid_images:
                            problems.append(f"{invalid_images} invalid image(s)")
                        if missing_images and not structured_error:
                            problems.append(f"{missing_images} missing image(s)")
                    error = "Error: screenshot returned " + (
                        " and ".join(problems) if problems else "missing or invalid image content"
                    )
                    if tool_name == "browser_session":
                        content = kept_parts if kept_parts is not None else [
                            dict(part) for part in (content or [])
                            if isinstance(part, Mapping) and part.get("type") == "text"
                        ]
                        content.append({"type": "text", "text": error})
                        output = "\n".join(part for part in (output, error) if part)
                    else:
                        output = error
                        content = None
                    structured_error = True
        elif isinstance(dispatched, BuiltinExecutionResult):
            output = dispatched.output
            content = None
            details = dict(dispatched.details)
        else:
            output = dispatched
            content = None
        if (
            (
                tool_name in _IMAGE_OUTPUT_TOOLS
                or (
                    tool_name == "browser_session"
                    and any(
                        isinstance(step, Mapping) and step.get("action") == "screenshot"
                        for step in (arguments.get("steps") or [])
                    )
                )
            )
            and not isinstance(dispatched, StructuredToolOutput)
            and not output.startswith("Error:")
        ):
            output = "Error: screenshot returned missing or invalid image content"
            content = None
            structured_error = True
        content, content_truncated = _bound_structured_text(content)
        if resource_wait_ms >= 50:
            details = {**(details or {}), "resource_wait_ms":resource_wait_ms}
        if content_truncated:
            details = {**(details or {}), "content_text_truncated": True}
        if len(output) > MAX_TEXT_TOOL_OUTPUT_CHARS:
            # A screenshot never needs an unbounded Base64 text exception:
            # image bytes are delivered only in typed ToolResult.content.
            original_chars = len(output)
            output = (
                output[:MAX_TEXT_TOOL_OUTPUT_CHARS]
                + "\n[truncated by HASHI; narrow the query or read the source in parts]"
            )
            details = {
                **(details or {}),
                "output_truncated": True,
                "output_original_chars": original_chars,
            }
        shell_receipt = (
            str((details or {}).get("stop_reason") or "")
            if tool_name in {"shell", "bash"}
            else ""
        )
        if shell_receipt:
            # The executor's own receipt decides a shell result. Its output is
            # data: a command may print a line that starts with "Error:" or
            # quotes an old timeout without this call having failed.
            receipt_exit = (details or {}).get("exit_code")
            receipt_failed = (
                shell_receipt != "completed"
                or (
                    isinstance(receipt_exit, int)
                    and not isinstance(receipt_exit, bool)
                    and receipt_exit != 0
                )
            )
            is_error = structured_error or receipt_failed
        else:
            is_error = structured_error or output.startswith("Error:") or (details or {}).get("search_outcome") in {"failed", "unavailable"}
        if tool_name in OFFICE_TOOL_NAMES:
            is_error = (details or {}).get("office_result", {}).get("status") == "error"
        elif tool_name in TOOLKIT_TOOL_NAMES:
            try:
                is_error = json.loads(output).get("ok") is False
            except (ValueError, AttributeError):
                is_error = output.startswith("Error:")
        result = ToolResult(
            tool_call_id=effective_call_id,
            output=output,
            is_error=is_error,
            content=content,
            details=details,
        )
        result = self._finalize_tool_result(tool_name, arguments, result, started)
        self._record_tool_audit(tool_name, arguments, result, started)
        return result

    def _finalize_tool_result(
        self,
        tool_name: str,
        arguments: dict,
        result: ToolResult,
        started: float,
    ) -> ToolResult:
        """Preserve the native result and append Smart Tool classification."""
        from tools.effect_receipts import observe_tool_effect

        policy = self._live_runtime_policy_cache
        if policy is not None and policy.qualification_error:
            error_code = ("runtime_protection_context_unavailable"
                if policy.qualification_error == "missing_core_receipt"
                else "runtime_integrity_failed")
            result.details = {**(result.details or {}), "runtime_protection":
                self._runtime_protection_diagnostic(
                    qualification="failed_at_boundary_refresh",
                    error_code=error_code,
                    protection_complete=policy.protection_complete,
                )}
        try:
            receipt = (result.details or {}).get("effect_receipt")
            if receipt is None and "fingerprint" not in (result.details or {}):
                receipt = observe_tool_effect(tool_name=tool_name, call_id=result.tool_call_id,
                    arguments=arguments, output=result.output, is_error=result.is_error,
                    workspace_dir=self.workspace_dir, access_roots=self.access_roots)
        except Exception:
            # Observation failure must not turn a committed write into a retryable
            # tool failure. The Phone action will remain unverified instead.
            receipt = None
        if receipt is not None:
            result.details = {**(result.details or {}), "effect_receipt": receipt}
        # This marker is reserved for the local repeat detector even when the
        # Smart Registry is disabled. Native Tool metadata cannot create it.
        if "smart_repeat_warning" in (result.details or {}):
            result.details = {key: value for key, value in result.details.items()
                              if key != "smart_repeat_warning"}
        if not self.smart_tools.enabled:
            return result
        outcome, _spec, _record = self.smart_tools.complete(
            tool_name=tool_name,
            arguments=arguments,
            output=result.output,
            raw_is_error=result.is_error,
            details=result.details,
            duration_ms=int((time.monotonic() - started) * 1000),
            call_id=result.tool_call_id,
            audit_context=self._effective_audit_context(),
        )
        outcome = reconcile_native_failure(outcome, result.is_error)
        details = dict(result.details or {})
        # Repeat advice belongs to this runtime, not to Tool-supplied metadata.
        details.pop("smart_repeat_warning", None)
        if outcome.repeat_warning_code is not None:
            details["smart_repeat_warning"] = outcome.repeat_warning_code
        if outcome.classifier_status is not None:
            details["smart_classifier_status"] = outcome.classifier_status
        details.update(
            {
                "smart_result": True,
                "smart_status": outcome.status,
                "smart_effect": outcome.effect,
            }
        )
        if outcome.warning is not None:
            details["smart_warning"] = outcome.warning.as_dict()
        if outcome.error is not None:
            details["smart_error"] = outcome.error.as_dict()
        return ToolResult(
            tool_call_id=result.tool_call_id,
            output=result.output,
            # Preserve the native execution truth: a genuine failure must never
            # be reclassified as success by an inconsistent smart envelope.
            is_error=result.is_error or outcome.status in {"failed", "unavailable", "needs_replan"},
            content=result.content,
            details=details,
        )

    def _check_supervision_control_gate(
        self,
        tool_name: str,
        arguments: dict,
        *,
        tool_call_id: str,
    ) -> ToolResult | None:
        """Refuse a tool a dispatch has locked, and never the policy it obeys.

        The policy is read from the instance's own state document on every call
        (cached by file stat), so an offline instance keeps the last policy it
        received and a delivered change applies without a restart.
        """

        context = self._effective_audit_context()
        global_config = context.get("global_config")
        if global_config is None:
            return None
        from orchestrator.supervision_control import (
            load_policy,
            protected_write_denial,
            tool_capability,
        )

        policy = load_policy(global_config)
        if not policy.active:
            return None
        capability = tool_capability(tool_name)
        reason = policy.denial(capability) or protected_write_denial(
            policy,
            global_config,
            tool_name,
            arguments,
            getattr(self, "workspace_dir", None),
        )
        if reason is None:
            return None
        return ToolResult(
            tool_call_id=tool_call_id,
            output=f"Error: supervision control denied: {reason}",
            is_error=True,
            details={
                "control_disposition": "denied",
                "reason": reason,
                "capability": capability or "usage.window",
                "policy_version": policy.policy_version,
                "retryable": False,
            },
        )

    def _check_enterprise_path_gate(
        self,
        tool_name: str,
        arguments: dict,
        *,
        tool_call_id: str,
    ) -> ToolResult | None:
        if tool_name not in {
            "file_search",
            "file_read",
            "file_write",
            "file_list",
            "log_query",
            "repo_discover",
            "apply_patch",
            "vision_inspect",
        }:
            return None
        context = self._effective_audit_context()
        org_id = str(context.get("org_id") or "").strip()
        project_id = str(context.get("project_id") or "").strip()
        if not org_id or not project_id:
            return None
        if tool_name in {"file_search", "repo_discover"}:
            raw_roots = arguments.get("roots")
            if raw_roots is None:
                raw_roots = [item["path"] for item in self._read_scope()[1].get("preferred_roots", [])]
            if isinstance(raw_roots, list):
                for raw_root in raw_roots:
                    denial = self._check_enterprise_path_gate(
                        "file_read", {"path": raw_root}, tool_call_id=tool_call_id)
                    if denial is not None:
                        return denial
            return None
        path_key = "image_ref" if tool_name == "vision_inspect" else "path"
        raw_path = str((arguments or {}).get(path_key) or "").strip()
        if tool_name == "vision_inspect" and raw_path.startswith("attachment:"):
            return None
        if not raw_path:
            return None
        root = (
            context.get("enterprise_workspace_root")
            or context.get("project_workspace_root")
            or self.access_root
        )
        try:
            from orchestrator.enterprise.execution import ExecutionScope

            scope = ExecutionScope(
                org_id=org_id,
                project_id=project_id,
                workspace_root=Path(root).expanduser().resolve(),
            )
            decision = scope.check_path(raw_path)
        except Exception as exc:
            return ToolResult(
                tool_call_id=tool_call_id,
                output=f"Error: enterprise execution scope check failed: {exc}",
                is_error=True,
                details={"control_disposition": "denied"},
            )
        if decision.allowed:
            return None
        return ToolResult(
            tool_call_id=tool_call_id,
            output=(
                f"Error: enterprise execution denied: {decision.reason}; "
                f"path={raw_path!r}; root={decision.root}"
            ),
            is_error=True,
            details={"control_disposition": "denied"},
        )

    def _check_enterprise_shell_gate(self, tool_name: str, *, tool_call_id: str) -> ToolResult | None:
        if tool_name not in {"bash", "shell", "background_job_start"}:
            return None
        context = self._effective_audit_context()
        org_id = str(context.get("org_id") or "").strip()
        project_id = str(context.get("project_id") or "").strip()
        if not org_id or not project_id:
            return None
        bash_opts = self.tool_options.get("bash", {})
        shell_opts = self.tool_options.get("shell", {})
        enabled = bool(
            context.get("enterprise_shell_enabled")
            or shell_opts.get("enterprise_enabled")
            or bash_opts.get("enterprise_enabled")
        )
        if enabled:
            return None
        return ToolResult(
            tool_call_id=tool_call_id,
            output="Error: enterprise execution denied: shell_disabled",
            is_error=True,
            details={"control_disposition": "denied"},
        )

    def _check_enterprise_network_gate(
        self,
        tool_name: str,
        arguments: dict,
        *,
        tool_call_id: str,
    ) -> ToolResult | None:
        if tool_name not in {"http_request", "web_fetch", "web_search"}:
            return None
        context = self._effective_audit_context()
        org_id = str(context.get("org_id") or "").strip()
        project_id = str(context.get("project_id") or "").strip()
        if not org_id or not project_id:
            return None
        host = self._network_tool_host(tool_name, arguments)
        if not host:
            return None
        allowed_hosts = self._enterprise_network_allowed_hosts()
        if _host_allowed(host, allowed_hosts):
            return None
        return ToolResult(
            tool_call_id=tool_call_id,
            output=(
                f"Error: enterprise network egress denied: host_not_allowed; "
                f"host={host!r}"
            ),
            is_error=True,
            details={"control_disposition": "denied"},
        )

    def _network_tool_host(self, tool_name: str, arguments: dict) -> str:
        if tool_name == "web_search":
            return "api.search.brave.com"
        raw_url = str((arguments or {}).get("url") or "").strip()
        if not raw_url:
            return ""
        parsed = urlparse(raw_url)
        return str(parsed.hostname or "").strip().casefold()

    def _enterprise_network_allowed_hosts(self) -> set[str]:
        context = self._effective_audit_context()
        raw_hosts = (
            context.get("enterprise_network_allow_hosts")
            or context.get("network_allow_hosts")
            or self.tool_options.get("network", {}).get("allow_hosts")
            or []
        )
        if isinstance(raw_hosts, str):
            raw_hosts = [raw_hosts]
        return {str(host or "").strip().casefold() for host in raw_hosts if str(host or "").strip()}

    def _check_enterprise_browser_gate(self, tool_name: str, *, tool_call_id: str) -> ToolResult | None:
        if not tool_name.startswith("browser_"):
            return None
        context = self._effective_audit_context()
        org_id = str(context.get("org_id") or "").strip()
        project_id = str(context.get("project_id") or "").strip()
        if not org_id or not project_id:
            return None
        browser_opts = self.tool_options.get("browser", {})
        enabled = bool(context.get("enterprise_browser_enabled") or browser_opts.get("enterprise_enabled"))
        if enabled:
            return None
        return ToolResult(
            tool_call_id=tool_call_id,
            output="Error: enterprise execution denied: browser_disabled",
            is_error=True,
            details={"control_disposition": "denied"},
        )

    def _record_tool_audit(
        self,
        tool_name: str,
        arguments: dict,
        result: ToolResult,
        started: float,
    ) -> None:
        self._remember_hchat_attachment_selection(tool_name, result)
        if not result.is_error and isinstance((result.details or {}).get("effect_receipt"), dict):
            try:
                from tools.effect_receipts import publish_phone_effect
                publish_phone_effect(context=self._effective_audit_context(),
                    receipt=result.details["effect_receipt"], tool_call_id=result.tool_call_id,
                    workspace_dir=self.workspace_dir)
            except Exception:
                # Losing a receipt must not turn an already committed effect into
                # a retryable failure. Its Phone action remains unconfirmed.
                self.logger.warning("Could not project Phone effect evidence", exc_info=True)
        artifact_id = self._register_file_write_artifact(
            tool_name, arguments, result
        )
        canonical = self.canonical_audit
        if canonical is not None:
            try:
                context = dict(self._effective_audit_context())
                if artifact_id:
                    context["artifact_id"] = artifact_id
                canonical.record(
                    "tool_call",
                    {
                        "tool_name": tool_name,
                        "tool_call_id": result.tool_call_id,
                        "arguments": arguments,
                        "output": result.output,
                        "content": result.content,
                        "details": result.details,
                        "is_error": result.is_error,
                        "duration_ms": int((time.monotonic() - started) * 1000),
                    },
                    request_id=str(context.get("request_id") or ""),
                    provenance={
                        "source": "hashi_tool_registry",
                        "workspace_dir": str(self.workspace_dir),
                        "access_root": str(self.access_root),
                        "access_roots": [str(root) for root in self.access_roots],
                        "owner_id": str(context.get("owner_id") or ""),
                    },
                )
            except Exception as exc:
                self.logger.error(
                    "Failed to persist canonical Tool audit evidence: %s", exc
                )
                raise
        try:
            from tools.tool_audit import record_tool_action

            audit_context = dict(self._effective_audit_context())
            if artifact_id:
                audit_context["artifact_id"] = artifact_id
            record_tool_action(
                workspace_dir=Path(self._read_scope()[1].get("agent_home") or self.workspace_dir),
                tool_name=tool_name,
                tool_call_id=result.tool_call_id,
                arguments=arguments,
                output=result.output,
                is_error=result.is_error,
                duration_ms=int((time.monotonic() - started) * 1000),
                audit_context=audit_context,
                details=result.details,
            )
        except Exception:
            pass

    def _register_file_write_artifact(
        self,
        tool_name: str,
        arguments: dict,
        result: ToolResult,
    ) -> str | None:
        if tool_name not in {"file_write", "office_finish"} or result.is_error:
            return None
        context = self._effective_audit_context()
        db_path = context.get("enterprise_db_path")
        org_id = context.get("org_id")
        project_id = context.get("project_id")
        task_id = context.get("task_id")
        raw_path = str((arguments or {}).get("path") or "").strip()
        if tool_name == "office_finish":
            raw_path = str((result.details or {}).get("office_result", {}).get("data", {}).get("output") or "")
        if not all([db_path, org_id, project_id, task_id, raw_path]):
            return None
        try:
            path = Path(raw_path)
            if not path.is_absolute():
                path = (self.workspace_dir / path).resolve()
            else:
                path = path.resolve()
            if not any(
                path == root or path.is_relative_to(root)
                for root in self.access_roots
            ):
                return None

            from orchestrator.enterprise.artifacts import ArtifactRegistry

            artifact = ArtifactRegistry.from_path(db_path).register_artifact(
                org_id=str(org_id),
                project_id=str(project_id),
                task_id=str(task_id),
                artifact_type=str(context.get("artifact_type") or "file"),
                path=path,
                metadata={
                    "source": "tool_registry." + tool_name,
                    "tool_call_id": result.tool_call_id,
                    "agent": context.get("agent_name"),
                },
            )
            return artifact.id
        except Exception:
            return None

    def _function_worker_capability_facade(self) -> Any | None:
        """Return the narrow Worker-to-Core facade, never a live Core object."""

        runtime = self._effective_audit_context().get("_runtime")
        orchestrator = getattr(runtime, "orchestrator", None)
        if not bool(getattr(orchestrator, "is_function_worker_facade", False)):
            return None
        invoke = getattr(orchestrator, "invoke_capability", None)
        return orchestrator if callable(invoke) else None

    async def _dispatch_device_capability(
        self,
        facade: Any,
        capability_kind: str,
        action: str,
        arguments: dict,
        *,
        tool_call_id: str,
    ) -> str:
        context = self._effective_audit_context()
        task_id = str(
            context.get("task_id")
            or context.get("request_id")
            or tool_call_id
            or f"tool-{uuid4().hex}"
        )
        # CLI MCP counters restart for each request. Preserve replay detection
        # within a call, while separating calls from different request/Agent
        # scopes. Arguments/actions deliberately do not create a new identity.
        request_id = None
        if tool_call_id:
            scope = [
                "hashi.device-tool-call.v1",
                str(context.get("agent_name") or ""),
                str(context.get("request_id") or context.get("task_id")
                    or self._device_request_scope),
                task_id,
                str(tool_call_id),
            ]
            request_id = "tool-" + hashlib.sha256(
                json.dumps(scope, ensure_ascii=False).encode("utf-8")
            ).hexdigest()
        payload = dict(arguments)
        if capability_kind == "browser_control":
            target = str(payload.pop("browser_target", "") or "").strip()
            if target:
                payload["_browser_target"] = target
            if self.browser_route() == "extension":
                # /browser 4 is the logged-in extension bridge: a target name
                # alone would also match an embedded desktop provider, so the
                # transport is stated rather than inferred.
                payload["_browser_provider"] = "extension"
        payload["_authorized_roots"] = [str(self.access_root)]
        result = await facade.invoke_capability(
            capability_kind,
            action,
            payload,
            task_id=task_id,
            request_id=request_id,
            authorization="tool_registry",
        )
        screenshot_requested = action == "screenshot" or (
            action == "session"
            and any(
                isinstance(step, Mapping) and step.get("action") == "screenshot"
                for step in (arguments.get("steps") or [])
            )
        )
        if isinstance(result, str):
            if (
                capability_kind in {"browser_control", "computer_control"}
                and screenshot_requested
                and not result.startswith("Error:")
            ):
                return (
                    "Error: screenshot unavailable: capability worker returned "
                    "unstructured output. Update the worker and retry."
                )
            return result
        # The authenticated capability Worker can return native Tool content.
        # Trust the structured result type, never infer media from the text.
        if (
            capability_kind in {"browser_control", "computer_control"}
            and action in {"screenshot", "session"}
            and isinstance(result, Mapping)
            and isinstance(result.get("output"), str)
            and isinstance(result.get("content"), list)
        ):
            if not all(isinstance(part, Mapping) for part in result["content"]):
                return "Error: capability worker returned malformed structured content"
            return StructuredToolOutput(
                output=result["output"],
                content=[dict(part) for part in result["content"]],
                is_error=result.get("is_error") is True,
            )
        if capability_kind in {"browser_control", "computer_control"} and screenshot_requested:
            return (
                "Error: screenshot unavailable: capability worker returned "
                "unstructured output. Update the worker and retry."
            )
        return json.dumps(result, ensure_ascii=False, sort_keys=True)

    async def _dispatch_gateway_browser(
        self, tool_name: str, arguments: dict, *, tool_call_id: str
    ) -> str | StructuredToolOutput:
        """Relay a CLI tool call to its owning Function Worker, then Core RPC."""
        from urllib.parse import urlsplit
        from urllib.error import HTTPError
        from orchestrator.api_failures import operation_failure_payload, public_operation_failure_message
        from orchestrator.operation_failures import OperationRejected, operation_failure

        proxy = self._effective_audit_context().get("browser_gateway_proxy")
        if not isinstance(proxy, dict):
            return "Error: browser capability gateway is unavailable"
        url = str(proxy.get("url") or "")
        token = str(proxy.get("token") or "")
        parsed = urlsplit(url)
        if (
            parsed.scheme != "http"
            or parsed.hostname != "127.0.0.1"
            or parsed.path != "/browser-tool"
            or not parsed.port
            or not token
        ):
            return "Error: browser capability gateway configuration is invalid"
        relay_arguments = dict(arguments)
        if self.browser_route() == "extension":
            # The Worker that receives this relay dispatches to the broker on
            # our behalf, so the transport travels with the call. It is stated
            # outright: a value of the same name comes from the caller, and a
            # route's transport is not the caller's to override.
            relay_arguments["_browser_provider"] = "extension"
        payload = json.dumps(
            {
                "tool_name": tool_name,
                "arguments": relay_arguments,
                "tool_call_id": tool_call_id,
            },
            ensure_ascii=False,
        ).encode("utf-8")

        def local_failure(error: Exception) -> str:
            if isinstance(error, HTTPError):
                error = OperationRejected("response_invalid")
            failure = operation_failure(error, operation="browser_gateway", phase="request", unconfirmed=True)
            try:
                self.logger.warning("Browser proxy transport failure: %s", failure.diagnostic())
            except Exception:
                pass
            return "Error: " + operation_failure_payload(failure,
                error_code="browser_gateway_unavailable", effect_state="unconfirmed")["message"]

        def request_proxy() -> str | StructuredToolOutput:
            request = urllib_request.Request(
                url,
                data=payload,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            try:
                with urllib_request.urlopen(request, timeout=80.0) as response:
                    raw = response.read(48 * 1024 * 1024 + 1)
                if len(raw) > 48 * 1024 * 1024:
                    return "Error: browser capability result exceeds gateway limit"
                result = json.loads(raw.decode("utf-8"))
                output = str(result.get("output") or "")
                native_parts = result.get("content")
                if isinstance(native_parts, list) and native_parts:
                    if not all(isinstance(part, dict) for part in native_parts):
                        return "Error: browser gateway returned malformed structured content"
                    return StructuredToolOutput(
                        output=output,
                        content=[dict(part) for part in native_parts],
                        is_error=result.get("is_error") is True,
                    )
                if result.get("is_error") and not output.startswith("Error:"):
                    return "Error: " + output
                return output
            except HTTPError as exc:
                try:
                    raw = exc.read(16 * 1024 + 1)
                    detail = json.loads(raw) if len(raw) <= 16 * 1024 else None
                except Exception:
                    detail = None
                message = public_operation_failure_message(detail)
                if message:
                    return "Error: " + message
                known = {"request must be an object", "browser tool is not allowed", "arguments must be an object"}
                if exc.code == 400 and exc.reason in known:
                    return "Error: " + exc.reason
                return local_failure(exc)
            except Exception as exc:
                return local_failure(exc)

        return await asyncio.to_thread(request_proxy)

    async def _dispatch_observed(self, tool_name, arguments, *, tool_call_id=""):
        from tools.recent_file_effect import dispatch_with_file_receipt
        if tool_name not in {"file_search", "file_list", "log_query", "shell", "bash"}:
            return await dispatch_with_file_receipt(self, tool_name, arguments, tool_call_id=tool_call_id)
        from tools.tool_activity import ToolActivity, broad_scope_advisory, command_search_roots
        from tools.builtins import BuiltinExecutionResult
        if tool_name in {"file_search", "file_list", "log_query"}:
            # Audit is an existing runtime-owned writer. Establish its file
            # before the directory snapshot; appending a receipt must not make
            # every next page stale by creating a new directory entry.
            from tools.tool_audit import default_audit_path
            audit_path = (self.smart_tools.ledger_path if self.smart_tools.enabled else
                default_audit_path(Path(self._read_scope()[1].get("agent_home") or self.workspace_dir)))
            try:
                audit_path.parent.mkdir(parents=True, exist_ok=True)
                with audit_path.open("a", encoding="utf-8"):
                    pass
            except OSError:
                self.logger.warning("Search audit path could not be prepared")

        context = {**self._effective_audit_context(),
                   "_tool_audit_start": self._record_search_start}
        async with ToolActivity(tool_name, tool_call_id, context,
                                self.tool_options.get("tool_activity") or {}) as activity:
            if tool_name in {"shell", "bash"}:
                declared = arguments.get("search_roots")
                if declared is None:
                    declared = command_search_roots(str(arguments.get("command") or ""))
                if isinstance(declared, list) and all(isinstance(root, str) for root in declared):
                    activity.update(selected_roots=declared[:32], scope_provenance="declared",
                                    operation_type="declared_shell_search")
                    if broad_scope_advisory(declared):
                        activity.update(scope_advisory="Broad declared roots; existing permissions still apply")
            result = await dispatch_with_file_receipt(self, tool_name, arguments, tool_call_id=tool_call_id)
            details = dict(result.details) if isinstance(result, BuiltinExecutionResult) else {}
            output = result.output if isinstance(result, BuiltinExecutionResult) else str(result)
            status = details.get("search_outcome")
            failed = status in {"failed", "unavailable"} or output.startswith("Error:") or details.get("exit_code", 0) not in {0, None}
            cleanup = details.get("foreground_cleanup", {})
            cleanup_pending = (cleanup.get("status") == "cleanup_failed" or
                               cleanup.get("group_alive") is True or
                               cleanup.get("process_reaped") is False)
            await activity.finish("cleanup_pending" if cleanup_pending else "failed" if failed else "completed",
                                  partial=status == "partial",
                                  coverage_complete=details.get("coverage_complete"),
                                  stop_reason=details.get("stop_reason", "completed"),
                                  cleanup=cleanup)
            if isinstance(result, BuiltinExecutionResult):
                advisory = activity.snapshot.get("scope_advisory")
                if advisory:
                    output += "\n[scope advisory] " + advisory
                return BuiltinExecutionResult(output, {**details, "activity_observer_failures": activity.failures,
                    "scope_advisory": advisory,
                    "elapsed_ms": int((time.monotonic()-activity.monotonic)*1000),
                    "last_output_at": activity.snapshot["last_output"],
                    "output_counters": activity.snapshot["counters"]})
            return result

    def _record_search_start(self, facts):
        """One bounded start receipt through the existing audit owner."""
        context = self._effective_audit_context()
        if self.canonical_audit is not None:
            self.canonical_audit.record("tool_execution_started", facts,
                request_id=str(context.get("request_id") or context.get("task_id") or ""),
                provenance={"source": "hashi_tool_registry"})
            return
        from tools.tool_audit import (append_tool_audit_record, build_tool_audit_record,
                                      default_audit_path)
        record = build_tool_audit_record(tool_name=facts['tool'],
            tool_call_id=facts['tool_call_id'], arguments={}, output='', is_error=False,
            duration_ms=0, audit_context=context, details=facts)
        record.update(event_type="tool_execution_started", status="started")
        append_tool_audit_record(default_audit_path(Path(
            self._read_scope()[1].get("agent_home") or self.workspace_dir)), record)

    async def _dispatch(
        self,
        tool_name: str,
        arguments: dict,
        *,
        tool_call_id: str = "",
    ) -> str | StructuredToolOutput:
        guard = self._effective_audit_context().get("_tool_dispatch_guard")
        if callable(guard):
            # Fingerprint and other evidence preparation may await after the
            # resource-level check. Recheck at the actual business executor
            # entry, with no await before selecting the tool implementation.
            with guard():
                pass
        from tools.builtins import (
            execute_bash,
            execute_shell,
            execute_log_query,
            execute_file_read,
            execute_file_write,
            execute_file_list,
            execute_apply_patch,
            execute_process_list,
            execute_process_kill,
            execute_background_job_start,
            execute_background_job_status,
            execute_background_job_tail,
            execute_background_job_cancel,
            execute_background_job_list,
            execute_request_diagnostics,
            execute_telegram_send,
            execute_telegram_send_file,
            execute_frontend_send_attachments,
            execute_frontend_publish_deliverable,
            execute_http_request,
            execute_web_search,
            execute_web_fetch,
        )

        opts = self.tool_options
        if tool_name in OFFICE_TOOL_NAMES:
            from tools.office.integration import execute_office
            return await execute_office(self, tool_name, arguments, tool_call_id)
        if tool_name in TOOLKIT_TOOL_NAMES:
            policy = self._live_runtime_policy_cache
            protected_read_paths = tuple(getattr(policy, "protected_read_paths", ()))
            from tools.developer_toolkit import execute_toolkit
            return await execute_toolkit(self, tool_name, arguments,
                                         protected_read_paths=protected_read_paths)
        read_roots, search_scope, read_cwd = self._read_scope()
        context = self._effective_audit_context()
        roots = read_roots
        if context.get("org_id") and context.get("project_id"):
            root = context.get("enterprise_workspace_root") or context.get("project_workspace_root") or self.access_root
            roots = (Path(root).resolve(),)
        if tool_name == "repo_discover":
            from tools.repo_discover import execute_repo_discover
            policy = self._live_runtime_policy_cache
            return await execute_repo_discover(arguments, read_roots=roots,
                cwd=read_cwd, search_scope=search_scope, audit_context=context,
                options=self._search_options(),
                protected_read_paths=getattr(policy, "protected_read_paths", ()))
        if tool_name == "file_search":
            from tools.file_search import execute_file_search
            policy = self._live_runtime_policy_cache
            return await execute_file_search(arguments, read_roots=roots,
                cwd=read_cwd, search_scope=search_scope, audit_context=context,
                continuations=self.search_continuations, options=self._search_options(),
                protected_read_paths=getattr(policy, "protected_read_paths", ()))

        if tool_name in {"bash", "shell"}:
            bash_opts = dict(opts.get("bash", {}) or {})
            shell_opts = dict(opts.get("shell", {}) or {})
            effective_opts = {**bash_opts, **shell_opts}
            configured_timeout_max = (
                effective_opts.get("timeout_max")
                if "timeout_max" in effective_opts
                else None
            )
            # The foreground safety fuse belongs to the executor, not to the
            # smart-policy switch. Tying it to ``enabled`` left an instance that
            # turned the policy off with no deadline at all, so a model call that
            # omitted ``timeout`` could block a Run forever.
            configured_timeout_default = self.smart_tools.shell_default_timeout_seconds
            executor = execute_bash if tool_name == "bash" else execute_shell
            return await executor(
                arguments,
                workspace_dir=self.workspace_dir,
                timeout_max=configured_timeout_max,
                timeout_default=configured_timeout_default,
                blocked_patterns=effective_opts.get("blocked_patterns"),
            )

        if tool_name == "log_query":
            return await execute_log_query(
                arguments,
                access_root=read_roots,
                workspace_dir=read_cwd,
                continuations=self.search_continuations, search_scope=search_scope,
                audit_context=self._effective_audit_context(), options=self._search_options(),
            )

        if tool_name == "file_read":
            return await execute_file_read(
                arguments,
                access_root=read_roots,
                workspace_dir=read_cwd,
            )

        if tool_name == "media_read":
            from tools.media_read import execute_media_read

            return await execute_media_read(
                arguments,
                access_root=self.access_root,
                workspace_dir=self.workspace_dir,
                media_roots=[*self.media_roots, *self.access_roots[1:]],
            )

        if tool_name == "vision_inspect":
            from tools.vision_inspect import execute_vision_inspect

            return await execute_vision_inspect(
                arguments,
                access_root=self.access_root,
                workspace_dir=self.workspace_dir,
                media_roots=[*self.media_roots, *self.access_roots[1:]],
                options=opts.get("vision_inspect", {}),
                secrets=self.secrets,
            )

        if tool_name == "file_write":
            fw_opts = opts.get("file_write", {})
            return await execute_file_write(
                arguments,
                access_root=self.access_roots,
                workspace_dir=self.workspace_dir,
                max_file_size_kb=int(fw_opts.get("max_file_size_kb", 1024)),
            )

        if tool_name == "file_list":
            return await execute_file_list(
                arguments,
                access_root=read_roots,
                workspace_dir=read_cwd,
                continuations=self.search_continuations, search_scope=search_scope,
                audit_context=self._effective_audit_context(), options=self._search_options(),
            )

        if tool_name == "apply_patch":
            return await execute_apply_patch(
                arguments,
                access_root=self.access_roots,
                workspace_dir=self.workspace_dir,
            )

        if tool_name == "workspace_inspect":
            from tools.her_verification import execute_workspace_inspect

            return await execute_workspace_inspect(
                arguments,
                workspace_dir=self.workspace_dir,
            )

        if tool_name == "verification_run":
            from tools.her_verification import execute_verification_run

            return await execute_verification_run(
                arguments,
                workspace_dir=self.workspace_dir,
                options=opts.get("verification_run", {}),
            )

        if tool_name in {"ask_user", "get_user_answer"}:
            from tools.run_questions import execute_run_question_tool
            return await execute_run_question_tool(tool_name, arguments,
                audit_context=self._effective_audit_context(), secrets=self.secrets,
                tool_call_id=tool_call_id)

        if tool_name == "request_diagnostics":
            return await execute_request_diagnostics(
                arguments,
                workspace_dir=self.workspace_dir,
                audit_context=self._effective_audit_context(),
                agent_home=Path(self.search_scope["agent_home"]) if self.search_scope else self.workspace_dir,
            )

        if tool_name == "process_list":
            return await execute_process_list(arguments)

        if tool_name == "process_kill":
            return await execute_process_kill(arguments)

        if tool_name == "background_job_start":
            return await execute_background_job_start(
                arguments,
                access_root=self.access_roots,
                workspace_dir=self.workspace_dir,
                audit_context=self._effective_audit_context(),
            )

        if tool_name == "background_job_status":
            return await execute_background_job_status(
                arguments, audit_context=self._effective_audit_context()
            )

        if tool_name == "background_job_tail":
            return await execute_background_job_tail(
                arguments, audit_context=self._effective_audit_context()
            )

        if tool_name == "background_job_cancel":
            return await execute_background_job_cancel(
                arguments, audit_context=self._effective_audit_context()
            )

        if tool_name == "background_job_list":
            return await execute_background_job_list(
                arguments, audit_context=self._effective_audit_context()
            )

        if tool_name == "telegram_send":
            return await execute_telegram_send(
                arguments,
                secrets=self.secrets,
                agents_config=self.agents_config,
                audit_context=self._effective_audit_context(),
                tool_call_id=tool_call_id,
            )

        if tool_name == "telegram_send_file":
            return await execute_telegram_send_file(
                arguments,
                secrets=self.secrets,
                access_root=self.access_roots,
                workspace_dir=self.workspace_dir,
                audit_context=self._effective_audit_context(),
                tool_call_id=tool_call_id,
            )

        if tool_name == "frontend_send_attachments":
            return await execute_frontend_send_attachments(
                arguments,
                access_root=self.access_roots,
                workspace_dir=self.workspace_dir,
                audit_context=self._effective_audit_context(),
                tool_call_id=tool_call_id,
            )

        if tool_name == "frontend_publish_deliverable":
            return await execute_frontend_publish_deliverable(
                arguments,
                access_root=self.access_roots,
                workspace_dir=self.workspace_dir,
                audit_context=self._effective_audit_context(),
                tool_call_id=tool_call_id,
            )

        if tool_name == "http_request":
            return await execute_http_request(arguments)

        if tool_name == "web_search":
            brave_key = self.secrets.get("brave_api_key")
            return await execute_web_search(arguments, brave_api_key=brave_key)

        if tool_name == "web_fetch":
            return await execute_web_fetch(arguments)

        if tool_name == "memory_search":
            from orchestrator.central_memory import (
                MemorySearchAuthorizationError,
                MemorySearchService,
            )

            context = self._effective_audit_context()
            global_config = context.get("global_config")
            if global_config is None:
                return "Error: memory_search is unavailable without HASHI global context"
            service = MemorySearchService(
                workspace_dir=Path(self._read_scope()[1].get("agent_home") or self.workspace_dir),
                global_config=global_config,
                agent_id=str(context.get("agent_name") or self.workspace_dir.name),
                trusted_authorization=context.get("memory_search_authorization"),
            )
            try:
                return json.dumps(
                    service.search(arguments), ensure_ascii=False, sort_keys=True
                )
            except (ValueError, MemorySearchAuthorizationError) as exc:
                return f"Error: {exc}"

        if tool_name == "documentation_read":
            from tools.documentation_read import execute_documentation_read

            output = await execute_documentation_read(
                arguments,
                global_config=self._effective_audit_context().get("global_config"),
            )
            result = json.loads(output)
            if not result["ok"]:
                return f"Error: {result['error']}: {result['message']}"
            return output

        if tool_name == "wiki_search":
            from tools.wiki_search import execute_wiki_search

            return await execute_wiki_search(
                arguments,
                global_config=self._effective_audit_context().get("global_config"),
            )

        if tool_name.startswith("hashi_scheduler_"):
            from tools.hashi_scheduler import execute_hashi_scheduler_tool, scheduler_tool_credential

            return await execute_hashi_scheduler_tool(
                tool_name,
                arguments,
                audit_context=self._effective_audit_context(),
                credential=scheduler_tool_credential(self.secrets, self._effective_audit_context(), {tool_name}),
            )

        if tool_name.startswith("hashi_superloop_"):
            from tools.hashi_superloop import execute_hashi_superloop_tool
            from tools.hashi_scheduler import scheduler_tool_credential

            return await execute_hashi_superloop_tool(
                tool_name,
                arguments,
                audit_context=self._effective_audit_context(),
                credential=scheduler_tool_credential(self.secrets, self._effective_audit_context(), {tool_name}),
            )

        if tool_name.startswith("browser_"):
            from tools.browser_extension_bridge import project_browser_audit_metadata
            browser_args = dict(arguments)
            browser_args["_audit"] = project_browser_audit_metadata(
                self._effective_audit_context()
            )
            route = self.browser_route()
            # Route 1 executes on the standalone headless browser. A registered
            # browser worker is the user's logged-in session (extension or
            # embedded provider) and the gateway relays to one of them, so the
            # trusted route skips both instead of quietly borrowing a session.
            capability_facade = (
                None
                if route == "headless"
                else self._function_worker_capability_facade()
            )
            if capability_facade is not None:
                action = {
                    "browser_get_media_state": "media_state",
                    "browser_play": "media_play",
                }.get(tool_name, tool_name.removeprefix("browser_"))
                return await self._dispatch_device_capability(
                    capability_facade,
                    "browser_control",
                    action,
                    browser_args,
                    tool_call_id=tool_call_id,
                )
            if route != "headless" and isinstance(
                self._effective_audit_context().get("browser_gateway_proxy"), dict
            ):
                return await self._dispatch_gateway_browser(
                    tool_name,
                    arguments,
                    tool_call_id=tool_call_id,
                )
            requested_provider = str(
                browser_args.get("browser_target") or ""
            ).strip().lower()
            if requested_provider not in {"", "extension", "embedded"}:
                return "Error: invalid browser_target; no browser fallback was attempted"
            if requested_provider == "embedded":
                return "Error: embedded browser requires an authenticated HASHI capability Worker; no browser fallback was attempted"
            browser_options = opts.get("browser", {})
            if isinstance(browser_options, dict):
                bridge_endpoint = str(
                    browser_options.get("bridge_endpoint") or ""
                ).strip()
                bridge_auth_file = str(
                    browser_options.get("bridge_auth_file") or ""
                ).strip()
                if bridge_endpoint:
                    browser_args["_bridge_endpoint"] = bridge_endpoint
                if bridge_auth_file:
                    browser_args["_bridge_auth_file"] = bridge_auth_file
            from tools.browser import (
                execute_browser_screenshot,
                execute_browser_get_text,
                execute_browser_get_html,
                execute_browser_click,
                execute_browser_react,
                execute_browser_fill,
                execute_browser_evaluate,
                execute_browser_scroll,
                execute_browser_hover,
                execute_browser_key,
                execute_browser_select,
                execute_browser_wait_for,
                execute_browser_get_attribute,
                execute_browser_drag,
                execute_browser_upload,
                execute_browser_session,
                execute_browser_type_text,
                execute_browser_active_tab,
                execute_browser_get_media_state,
                execute_browser_play,
                execute_browser_open_play_verify,
            )
            _browser_dispatch = {
                "browser_screenshot":    execute_browser_screenshot,
                "browser_get_text":      execute_browser_get_text,
                "browser_get_html":      execute_browser_get_html,
                "browser_click":         execute_browser_click,
                "browser_react":         execute_browser_react,
                "browser_fill":          execute_browser_fill,
                "browser_type_text":     execute_browser_type_text,
                "browser_evaluate":      execute_browser_evaluate,
                "browser_scroll":        execute_browser_scroll,
                "browser_hover":         execute_browser_hover,
                "browser_key":           execute_browser_key,
                "browser_select":        execute_browser_select,
                "browser_wait_for":      execute_browser_wait_for,
                "browser_get_attribute": execute_browser_get_attribute,
                "browser_drag":          execute_browser_drag,
                "browser_upload":        execute_browser_upload,
                "browser_session":       execute_browser_session,
                "browser_active_tab": execute_browser_active_tab,
                "browser_get_media_state": execute_browser_get_media_state,
                "browser_play": execute_browser_play,
                "browser_open_play_verify": execute_browser_open_play_verify,
            }
            if tool_name in _browser_dispatch:
                if tool_name in {"browser_screenshot", "browser_session"}:
                    return await _browser_dispatch[tool_name](
                        browser_args, typed_media=True,
                    )
                return await _browser_dispatch[tool_name](browser_args)
            return f"Error: unknown browser tool '{tool_name}'"

        if tool_name.startswith("desktop_"):
            from tools.desktop import (
                execute_desktop_screenshot,
                execute_desktop_mouse_move,
                execute_desktop_click,
                execute_desktop_type,
                execute_desktop_key,
                execute_desktop_scroll,
                execute_desktop_info,
                execute_desktop_window_list,
                execute_desktop_window_focus,
            )
            _desktop_dispatch = {
                "desktop_screenshot": execute_desktop_screenshot,
                "desktop_mouse_move": execute_desktop_mouse_move,
                "desktop_click": execute_desktop_click,
                "desktop_type": execute_desktop_type,
                "desktop_key": execute_desktop_key,
                "desktop_scroll": execute_desktop_scroll,
                "desktop_info": execute_desktop_info,
                "desktop_window_list": execute_desktop_window_list,
                "desktop_window_focus": execute_desktop_window_focus,
            }
            if tool_name in _desktop_dispatch:
                if tool_name == "desktop_screenshot":
                    return await execute_desktop_screenshot(
                        arguments, typed_media=True,
                    )
                return await _desktop_dispatch[tool_name](arguments)
            return f"Error: unknown desktop tool '{tool_name}'"

        if tool_name.startswith("windows_"):
            capability_facade = self._function_worker_capability_facade()
            if capability_facade is not None:
                action = tool_name.removeprefix("windows_")
                return await self._dispatch_device_capability(
                    capability_facade,
                    "computer_control",
                    action,
                    arguments,
                    tool_call_id=tool_call_id,
                )
            from tools.windows_use import (
                execute_windows_screenshot,
                execute_windows_mouse_move,
                execute_windows_click,
                execute_windows_drag,
                execute_windows_type,
                execute_windows_key,
                execute_windows_scroll,
                execute_windows_helper_warmup,
                execute_windows_reset_input_state,
                execute_windows_info,
                execute_windows_window_list,
                execute_windows_window_focus,
                execute_windows_window_close,
            )
            _windows_dispatch = {
                "windows_screenshot": execute_windows_screenshot,
                "windows_mouse_move": execute_windows_mouse_move,
                "windows_click": execute_windows_click,
                "windows_drag": execute_windows_drag,
                "windows_type": execute_windows_type,
                "windows_key": execute_windows_key,
                "windows_scroll": execute_windows_scroll,
                "windows_helper_warmup": execute_windows_helper_warmup,
                "windows_reset_input_state": execute_windows_reset_input_state,
                "windows_info": execute_windows_info,
                "windows_window_list": execute_windows_window_list,
                "windows_window_focus": execute_windows_window_focus,
                "windows_window_close": execute_windows_window_close,
            }
            if tool_name in _windows_dispatch:
                if tool_name == "windows_screenshot":
                    return await execute_windows_screenshot(
                        arguments, typed_media=True,
                    )
                return await _windows_dispatch[tool_name](arguments)
            return f"Error: unknown windows tool '{tool_name}'"

        if tool_name.startswith("blackboard_"):
            from tools.blackboard_tools import execute_blackboard_tool

            return await execute_blackboard_tool(
                tool_name,
                arguments,
                audit_context=self._effective_audit_context(),
            )

        if tool_name.startswith("obsidian_"):
            from tools.obsidian_mcp.client import ObsidianClient
            if self._obsidian is None:
                self._obsidian = ObsidianClient(
                    base_url=self.secrets.get("obsidian_base_url", "http://127.0.0.1:27123"),
                    api_key=self.secrets.get("obsidian_api_key", ""),
                )
            return await self._obsidian.dispatch(tool_name, arguments)

        return f"Error: no executor for tool '{tool_name}'"
# HASHI-Fingerprint: hfp_dc7e0236d6584d39abab159f44531a64
