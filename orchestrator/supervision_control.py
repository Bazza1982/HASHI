"""Supervision M2: the backend enforcement of a dispatched control policy.

The administrator already delivers configuration through the M1 overlay. M2
adds one more section to that overlay -- ``control`` -- and turns it into a
deterministic backend refusal. A frontend that hides buttons is not a control:
every consumer here re-reads the same document and refuses on its own.

Three consumers, one policy:

* :func:`route_capability` + :class:`ControlPolicy` drive the HTTP middleware,
  so an Agent -- or an injected prompt driving one -- cannot create Agents,
  rewrite models or credentials, or schedule automation while those items are
  locked.
* :func:`tool_capability` drives tool admission, so shell, files, computer use,
  internet egress and automation tools are refused before they run.
* :func:`protected_write_denial` refuses tool writes to the two documents that
  hold the policy itself, so an Agent can never self-unlock.

The policy lives in ``<bridge_home>/state/supervision.json``; it is read from
disk on every decision (cached by file stat), so an offline instance keeps
enforcing the last policy it received and a delivered change applies without a
restart.

Everything is inert unless the instance is ``managed`` and the dispatched
``control`` section carries ``enforce: true``: standalone and administrator
instances behave exactly as before M2.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, time
from pathlib import Path
from typing import Any, Callable, Mapping

STATE_NAME = "supervision.json"
CREDENTIAL_NAME = "supervision_credential.json"
STATE_DIR = "state"

# Every lockable capability, exactly the items the card enumerates. A policy
# names the ones it restricts; anything not named keeps working.
CAPABILITIES = (
    "agent.create",
    "agent.modify",
    "agent.delete",
    "model.modify",
    "model.local",
    "model.cloud",
    "credential.modify",
    "tool.shell",
    "tool.file_access",
    "tool.computer_use",
    "egress.internet",
    "egress.automation",
)

LOCKED_REASON = "supervision_control_locked"
WINDOW_REASON = "outside_usage_window"
PROTECTED_REASON = "supervision_files_locked"
POLICY_VALIDATION_ERROR = "invalid_control"

MAX_LOCKED = len(CAPABILITIES)
WINDOW_RE = re.compile(r"^([01][0-9]|2[0-3]):([0-5][0-9])$")

# The routes that write each capability, as method + aiohttp request path (the
# request path is the URL, so ``{...}`` segments appear as ``[^/]+``).
_ROUTE_RULES: tuple[tuple[frozenset[str], re.Pattern[str], str], ...] = tuple(
    (frozenset(methods.split("|")), re.compile(pattern), capability)
    for methods, pattern, capability in (
        ("POST", r"^/api/admin/add-agent$", "agent.create"),
        ("POST|DELETE", r"^/api/admin/agents/[^/]+/deletion$", "agent.delete"),
        ("PUT", r"^/api/agents/[^/]+/agent-document$", "agent.modify"),
        ("PATCH", r"^/api/agents/[^/]+/metadata$", "agent.modify"),
        ("POST", r"^/api/agents/[^/]+/active$", "agent.modify"),
        ("PUT", r"^/api/agents/[^/]+/workzones/[^/]+$", "agent.modify"),
        ("POST", r"^/api/agents/[^/]+/system-prompts/[^/]+/delete-if-unchanged$", "agent.modify"),
        ("POST", r"^/api/agents/[^/]+/parked-topics/[^/]+/delete-if-unchanged$", "agent.modify"),
        ("PATCH", r"^/api/v1/agents/[^/]+/settings/(?:permissions|privacy)$", "agent.modify"),
        ("POST|PATCH|DELETE", r"^/api/admin/her-providers(?:/[^/]+)?$", "model.modify"),
        ("POST", r"^/api/admin/her-providers/test$", "model.modify"),
        ("PUT", r"^/api/admin/agents/[^/]+/telegram-access$", "agent.modify"),
        ("POST|PUT", r"^/api/admin/agents/[^/]+/telegram-credential$", "credential.modify"),
        ("POST|PATCH|DELETE", r"^/api/agents/[^/]+/scheduler(?:/.*)?$", "egress.automation"),
        ("POST|PATCH|DELETE", r"^/api/agents/[^/]+/superloops(?:/.*)?$", "egress.automation"),
        ("POST", r"^/api/agents/[^/]+/jobs/run$", "egress.automation"),
        ("POST|PATCH|DELETE", r"^/api/background-jobs(?:/.*)?$", "egress.automation"),
        (
            "POST|PATCH|DELETE",
            r"^/api/v1/agents/[^/]+/settings/activity(?:/.*)?$",
            "egress.automation",
        ),
        ("POST|PATCH|DELETE", r"^/api/v1/hal(?:/.*)?$", "egress.automation"),
    )
)

# New work: a usage window restricts starting a turn, never reading the UI.
_TURN_ROUTES = tuple(
    re.compile(pattern)
    for pattern in (
        r"^/api/chat$",
        r"^/api/bridge/(?:message|reply|spawn|cos|fork|transfer)$",
        r"^/api/bridge/exchange/(?:accept|schedule)$",
        r"^/api/bridge/hchat-exchange$",
        r"^/api/admin/notify$",
    )
)

_FILE_TOOLS = frozenset(
    {
        "file_read",
        "file_write",
        "file_list",
        "file_search",
        "file_manage",
        "apply_patch",
        "data_inspect",
        "log_query",
        "office_inspect",
        "office_create",
        "office_edit",
        "vision_inspect",
    }
)
_PATH_ARGUMENTS = ("path", "image_ref", "source", "destination")
_SHELL_TOOLS = frozenset({"shell", "bash"})
_AUTOMATION_TOOLS = frozenset(
    {
        "background_job_start",
        "background_job_cancel",
        "hashi_scheduler_create",
        "hashi_scheduler_update",
        "hashi_scheduler_delete",
        "hashi_scheduler_rerun",
        "hashi_scheduler_recovery_resolve",
    }
)
_INTERNET_TOOLS = frozenset({"web_search", "web_fetch", "http_request"})
_REMOTE_DESKTOP_PREFIX = "desktop_"
# ``windows_*`` is the other half of the same Computer Use registry; locking the
# capability must not leave those actions runnable.
_WINDOWS_DESKTOP_PREFIX = "windows_"


class ControlError(ValueError):
    """A control section that cannot be enforced as written."""


def _flag(value: Any, field: str) -> bool:
    if not isinstance(value, bool):
        raise ControlError(f"{field} must be a boolean")
    return value


def _clock(raw: Any, field: str) -> time:
    text = str(raw or "").strip()
    match = WINDOW_RE.match(text)
    if not match:
        raise ControlError(f"{field} must be HH:MM (24-hour)")
    return time(int(match.group(1)), int(match.group(2)))


def validate_control(fields: Any) -> dict[str, Any]:
    """Validate one dispatched ``control`` section. Raises before any write.

    ``locked`` names capabilities to refuse; ``enforce`` arms them; an optional
    ``usage_window`` refuses new work outside the given local-time window. A
    replacement dispatch carries the whole section, so an empty ``locked`` list
    is how an administrator unlocks everything again.
    """

    if not isinstance(fields, Mapping) or not fields:
        raise ControlError("control must be a non-empty object")
    unknown = set(map(str, fields)) - {"enforce", "locked", "usage_window"}
    if unknown:
        raise ControlError(f"control does not accept {sorted(unknown)}")
    enforced = _flag(fields.get("enforce", False), "control.enforce")
    raw_locked = fields.get("locked", [])
    if not isinstance(raw_locked, list):
        raise ControlError("control.locked must be a list")
    locked: list[str] = []
    for entry in raw_locked:
        name = str(entry or "").strip()
        if name not in CAPABILITIES:
            raise ControlError(
                f"unknown capability {name!r}; accepted are {list(CAPABILITIES)}"
            )
        if name not in locked:
            locked.append(name)
    if len(locked) > MAX_LOCKED:
        raise ControlError("control.locked names more capabilities than exist")
    window = fields.get("usage_window")
    normalised_window = None
    if window is not None:
        if not isinstance(window, Mapping):
            raise ControlError("control.usage_window must be an object")
        unknown_window = set(map(str, window)) - {"start", "end"}
        if unknown_window:
            raise ControlError(
                f"control.usage_window does not accept {sorted(unknown_window)}"
            )
        start = _clock(window.get("start"), "control.usage_window.start")
        end = _clock(window.get("end"), "control.usage_window.end")
        if start == end:
            raise ControlError("control.usage_window.start and end must differ")
        normalised_window = {
            "start": start.strftime("%H:%M"),
            "end": end.strftime("%H:%M"),
        }
    return {"enforce": enforced, "locked": locked, "usage_window": normalised_window}


@dataclass(frozen=True)
class ControlPolicy:
    """The enforceable view of a state document. Inert unless armed."""

    role: str = "standalone"
    enforce: bool = False
    locked: frozenset[str] = frozenset()
    window: tuple[time, time] | None = None
    policy_version: int = 0

    @property
    def active(self) -> bool:
        return self.role == "managed" and self.enforce

    def window_closed(self, now: datetime | None = None) -> bool:
        if not self.active or self.window is None:
            return False
        moment = (now or datetime.now()).time().replace(second=0, microsecond=0)
        start, end = self.window
        if start < end:
            return not (start <= moment < end)
        return not (moment >= start or moment < end)

    def denial(self, capability: str | None, now: datetime | None = None) -> str | None:
        """Why this capability is refused right now, or ``None`` when allowed."""

        if not self.active:
            return None
        if self.window_closed(now):
            return WINDOW_REASON
        if capability and capability in self.locked:
            return LOCKED_REASON
        return None


def policy_from_state(state: Mapping[str, Any]) -> ControlPolicy:
    """Build the enforceable policy from a supervision state document."""

    if not isinstance(state, Mapping):
        return ControlPolicy()
    overlay = state.get("overlay")
    control = overlay.get("control") if isinstance(overlay, Mapping) else None
    role = str(state.get("role") or "standalone")
    if not isinstance(control, Mapping):
        return ControlPolicy(role=role)
    window = None
    raw_window = control.get("usage_window")
    if isinstance(raw_window, Mapping):
        try:
            window = (
                _clock(raw_window.get("start"), "start"),
                _clock(raw_window.get("end"), "end"),
            )
        except ControlError:
            window = None  # an unreadable window cannot be enforced as written
    locked = frozenset(
        str(entry)
        for entry in (control.get("locked") or [])
        if str(entry) in CAPABILITIES
    )
    version = state.get("policy_version")
    return ControlPolicy(
        role=role,
        enforce=control.get("enforce") is True,
        locked=locked,
        window=window,
        policy_version=version if type(version) is int else 0,
    )


def policy_path(global_config: Any) -> Path | None:
    """``<bridge_home>/state/supervision.json`` for this instance, or None."""

    home = getattr(global_config, "bridge_home", None)
    if home is None:
        config_path = getattr(global_config, "config_path", None)
        home = Path(config_path).parent if config_path is not None else None
    if home is None:
        return None
    return Path(home) / STATE_DIR / STATE_NAME


_POLICY_CACHE: dict[str, tuple[tuple[int, int], ControlPolicy]] = {}


def load_policy(global_config: Any) -> ControlPolicy:
    """Read the policy from disk, cached by file stat.

    Nothing here polls a peer: an offline instance keeps the last document it
    received, which is exactly the offline-continuity requirement.
    """

    import json

    path = policy_path(global_config)
    if path is None:
        return ControlPolicy()
    try:
        stat = path.stat()
    except OSError:
        return ControlPolicy()
    key = (stat.st_mtime_ns, stat.st_size)
    cache_key = str(path)
    cached = _POLICY_CACHE.get(cache_key)
    if cached is not None and cached[0] == key:
        return cached[1]
    try:
        raw = json.loads(path.read_text(encoding="utf-8") or "{}")
    except (OSError, ValueError):
        return ControlPolicy()
    policy = policy_from_state(raw if isinstance(raw, Mapping) else {})
    _POLICY_CACHE[cache_key] = (key, policy)
    return policy


def reset_policy_cache() -> None:
    _POLICY_CACHE.clear()


def route_capability(method: str, path: str) -> str | None:
    """The capability a local mutation route writes, if any."""

    verb = str(method or "").upper()
    for methods, pattern, capability in _ROUTE_RULES:
        if verb in methods and pattern.match(path):
            return capability
    return None


def is_turn_route(method: str, path: str) -> bool:
    if str(method or "").upper() != "POST":
        return False
    return any(pattern.match(path) for pattern in _TURN_ROUTES)


def tool_capability(tool_name: str) -> str | None:
    """The capability a tool needs, mirroring the card's tool switches."""

    name = str(tool_name or "")
    if name in _SHELL_TOOLS:
        return "tool.shell"
    if name in _AUTOMATION_TOOLS or name.startswith("hashi_scheduler_"):
        return "egress.automation"
    if name in _INTERNET_TOOLS or name.startswith("browser_"):
        return "egress.internet"
    if name.startswith(_REMOTE_DESKTOP_PREFIX) or name.startswith(_WINDOWS_DESKTOP_PREFIX):
        return "tool.computer_use"
    if name in _FILE_TOOLS:
        return "tool.file_access"
    return None


# ---- where the model runs ---------------------------------------------------

LOCAL_ENGINES = frozenset({"ollama-api", "hli-api"})


def model_locality(engine: str, provider_engine: str = "") -> str | None:
    """``local`` for on-box inference, ``cloud`` for anything off the box.

    A ``her-v2``/``her-v3`` turn actually runs on one of the provider engines,
    so that engine decides where the work happens; every other backend is its
    own engine.
    """

    name = str(provider_engine or engine or "").strip().lower()
    if not name:
        return None
    return "local" if name in LOCAL_ENGINES else "cloud"


def capability_for_model(engine: str, provider_engine: str = "") -> str | None:
    """The capability that governs using this backend (not writing about it)."""

    locality = model_locality(engine, provider_engine)
    return f"model.{locality}" if locality else None


PROVIDER_BACKED_ENGINES = frozenset({"her-v2", "her-v3"})


def _her_v3_provider(manager: Any) -> str:
    getter = getattr(manager, "get_her_v3_target", None)
    if not callable(getter):
        return ""
    try:
        target = getter()
    except (AttributeError, TypeError, ValueError):
        return ""
    if target is None:
        return ""
    # The inference adapter is ``provider`` on a real ``HERv3ModelTarget``;
    # legacy targets carried ``engine``.  Reading only ``engine`` left the
    # adapter empty, so a local Ollama target behind HER was judged as
    # off-box work and ``model.cloud`` (not ``model.local``) decided it.
    return str(getattr(target, "provider", "") or getattr(target, "engine", "") or "")


def _her_v2_provider(manager: Any) -> str:
    getter = getattr(manager, "get_her_v2_configuration", None)
    if not callable(getter):
        return ""
    try:
        configuration = getter()
    except (AttributeError, TypeError, ValueError):
        return ""
    # ``HERv2RuntimeConfiguration.provider`` is the engine that runs the turn.
    return str(getattr(configuration, "provider", "") or "")


def active_engines(runtime: Any) -> tuple[str, str]:
    """(backend engine, provider engine) as the runtime would use them now.

    Only a Provider-backed backend has a Provider target, so only those read one.
    Reading the saved HER v3 target for every backend let a target this turn does
    not use decide the locality: an Ollama turn was judged off-box by a stale
    HERV3 target, and a cloud backend was let through by a saved local one.
    """

    engine = (
        str(getattr(getattr(runtime, "config", None), "active_backend", "") or "")
        .strip()
        .lower()
    )
    manager = getattr(runtime, "backend_manager", None)
    provider = ""
    if engine == "her-v3":
        provider = _her_v3_provider(manager)
    elif engine == "her-v2":
        provider = _her_v2_provider(manager)
    return engine, provider


def turn_denial(
    policy: ControlPolicy,
    engine: str,
    provider_engine: str = "",
    now: datetime | None = None,
) -> tuple[str, str] | None:
    """Why a new turn may not start, or ``None`` when it may.

    A closed usage window and a locked model locality refuse *starting* work;
    neither touches reading the UI nor let an already configured backend keep
    running when its locality was switched off.
    """

    if not policy.active:
        return None
    if policy.window_closed(now):
        return ("usage.window", WINDOW_REASON)
    capability = capability_for_model(engine, provider_engine)
    if capability and capability in policy.locked:
        return (capability, LOCKED_REASON)
    return None


def write_denial(global_config: Any, capability: str) -> str | None:
    """Why a runtime configuration write is refused, or ``None``."""

    return load_policy(global_config).denial(capability)


def protected_paths(global_config: Any) -> tuple[Path, ...]:
    """The two documents an Agent may never rewrite: policy and credential."""

    path = policy_path(global_config)
    if path is None:
        return ()
    return (path, path.with_name(CREDENTIAL_NAME))


def _resolve(raw: Any, workspace: Path) -> Path | None:
    text = str(raw or "").strip()
    if not text or text.startswith("attachment:"):
        return None
    candidate = Path(text).expanduser()
    if not candidate.is_absolute():
        candidate = workspace / candidate
    try:
        return candidate.resolve()
    except OSError:
        return None


def _as_paths(value: Any) -> list[Any]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        return list(value)
    return []


def protected_write_denial(
    policy: ControlPolicy,
    global_config: Any,
    tool_name: str,
    arguments: Mapping[str, Any] | None,
    workspace: Path | None = None,
) -> str | None:
    """Refuse a tool write aimed at the policy or its credential.

    Path-taking tools are compared after resolution; a shell command is refused
    when it names either file, because proving the absence of a write from shell
    syntax is not a guarantee we can offer.
    """

    if not policy.active:
        return None
    targets = protected_paths(global_config)
    if not targets:
        return None
    names = {target.name.casefold() for target in targets}
    arguments = arguments or {}
    name = str(tool_name or "")
    if name in _SHELL_TOOLS:
        command = str(arguments.get("command") or "").casefold()
        return PROTECTED_REASON if any(entry in command for entry in names) else None
    if name not in _FILE_TOOLS:
        return None
    base = Path(workspace or getattr(global_config, "bridge_home", ".") or ".")
    resolved_targets = set()
    for target in targets:
        try:
            resolved_targets.add(target.resolve())
        except OSError:
            continue
    for key in _PATH_ARGUMENTS:
        for raw in _as_paths(arguments.get(key)):
            candidate = _resolve(raw, base)
            if candidate is not None and candidate in resolved_targets:
                return PROTECTED_REASON
    return None


def control_middleware(loader: Callable[[], ControlPolicy] = ControlPolicy):
    """Aiohttp middleware: backend refusal before any handler runs."""

    from aiohttp import web

    @web.middleware
    async def supervision_control(request, handler):
        # The supervision surface itself always answers: the local owner must be
        # able to read the policy and leave the pairing while it is locked.
        if request.path.startswith("/api/v1/supervision"):
            return await handler(request)
        policy = loader()
        if policy.active:
            capability = route_capability(request.method, request.path)
            if capability is not None:
                reason = policy.denial(capability)
            elif is_turn_route(request.method, request.path):
                reason = policy.denial(None)
            else:
                reason = None
            if reason is not None:
                return web.json_response(
                    {
                        "ok": False,
                        "error": "supervision_control",
                        "reason": reason,
                        "capability": capability or "usage.window",
                        "policy_version": policy.policy_version,
                    },
                    status=403,
                )
        return await handler(request)

    return supervision_control
