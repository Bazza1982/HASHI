"""Authoritative command scope and panel metadata (Stage 2B).

This module is the single source of truth for *where* a retained slash command
may appear: the per-Agent command panel, the instance-wide control panel, or
both.  It also carries the structured panel actions each panel may expose and
the backend boundary check that keeps a global-only action out of the
per-Agent panel.

Design rules:

* One table row per retained command, keyed by the slash command name.
* ``CommandSpec`` rows are decorated from this table at import time, so a
  missing row is a hard import error instead of a silent front-end default.
* Nothing here grants execution authority.  Panel metadata is descriptive; the
  existing identity, admission and secondary-confirmation paths still decide
  whether a command runs.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any, Callable, Iterable

from orchestrator import autoupdate_window

SCOPE_AGENT = "agent"
SCOPE_GLOBAL = "global"
SCOPE_BOTH = "both"
VALID_SCOPES = frozenset({SCOPE_AGENT, SCOPE_GLOBAL, SCOPE_BOTH})

PANEL_AGENT = "agent"
PANEL_GLOBAL = "global"
VALID_PANELS = frozenset({PANEL_AGENT, PANEL_GLOBAL})

CATALOG_CONTRACT = {"type": "hashi.command-catalog", "version": 1}

#: What a catalog publisher guarantees about its own command boundary.
#:
#: The catalog contract itself stays at version 1: every field a client already
#: reads keeps its meaning.  What changed is that a catalog alone no longer
#: implies the publisher *enforces* the panel a command was declared for.  An
#: instance publishes ``command_panel_scope`` only when its command channel
#: actually judges the declared panel before running anything, so a client can
#: open a panel that would be honoured instead of one it merely hopes about.
CAPABILITY_PANEL_SCOPE = "command_panel_scope"
CATALOG_CAPABILITIES = (CAPABILITY_PANEL_SCOPE,)

# Template placeholder for "the Agent this panel is scoped to".  An action that
# carries it is bound to the panel's own Agent: the frontend substitutes the
# Agent id it is showing, and the backend refuses an Agent-panel invocation
# whose target is a different Agent.
AGENT_TARGET_PLACEHOLDER = "{agent}"


@dataclass(frozen=True)
class PanelActionSpec:
    """One structured, panel-specific action for a slash command."""

    action_id: str
    command_template: str
    label_key: str | None = None
    requires_input: bool = False
    danger_confirm: bool = False


@dataclass(frozen=True)
class CommandScopeSpec:
    """Scope, grouping and panel actions for one retained command."""

    scope: str
    panel_category: str
    panel_visible: bool = True
    danger_confirm: bool = False
    agent_actions: tuple[PanelActionSpec, ...] = ()
    global_actions: tuple[PanelActionSpec, ...] = ()


# Panel categories are stable frontend grouping keys.  Labels live in the
# runtime locale catalogs under ``panel.category.<id>``.
PANEL_CATEGORIES: tuple[str, ...] = (
    "interaction",
    "lifecycle",
    "scheduling",
    "diagnostics",
    "cost",
    "ops",
    "host",
    "skills",
    "prompts",
    "channels",
    "models",
    "session",
    "workspace",
    "execution",
    "display",
    "voice",
    "input",
    "security",
    "instance",
    "help",
    "knowledge",
    "remote",
)


def _a(
    action_id: str,
    template: str,
    *,
    label: str | None = None,
    needs_input: bool = False,
    danger: bool = False,
) -> PanelActionSpec:
    return PanelActionSpec(
        action_id=action_id,
        command_template=template,
        label_key=label,
        requires_input=needs_input,
        danger_confirm=danger,
    )


def _simple(scope: str, category: str, *, danger: bool = False, visible: bool = True) -> CommandScopeSpec:
    return CommandScopeSpec(
        scope=scope,
        panel_category=category,
        panel_visible=visible,
        danger_confirm=danger,
    )


def _autoupdate_presets() -> tuple[PanelActionSpec, ...]:
    """One panel button per window in ``autoupdate_window.PRESET_WINDOWS``.

    The Telegram keyboard reads that same list, so the two one-click surfaces
    cannot offer different times and no times are spelled out here.
    """

    return tuple(
        _a(
            name,
            f"/autoupdate {autoupdate_window.format_hhmm(start)}"
            f" {autoupdate_window.format_hhmm(end)}",
            label=f"panel.action.autoupdate.{name}",
        )
        for name, start, end in autoupdate_window.PRESET_WINDOWS
    )


# Rows are ordered by the original command tables (global, both, agent) so a
# reviewer can diff this block against the card's authoritative list.
COMMAND_SCOPE_TABLE: dict[str, CommandScopeSpec] = {
    # --- Dual-scope commands: both panels, each with its own actions ----------
    "askme": CommandScopeSpec(
        scope=SCOPE_BOTH,
        panel_category="interaction",
        agent_actions=(
            _a("on", "/askme on", label="panel.action.askme.agent_on"),
            _a("off", "/askme off", label="panel.action.askme.agent_off"),
        ),
        global_actions=(
            _a("on", "/askme global on", label="panel.action.askme.global_on"),
            _a("off", "/askme global off", label="panel.action.askme.global_off"),
        ),
    ),
    "clone": CommandScopeSpec(
        scope=SCOPE_BOTH,
        panel_category="lifecycle",
        agent_actions=(
            # The per-Agent panel clones *this* Agent: the target is bound by the
            # ``{agent}`` placeholder so the panel can never clone a sibling.
            _a("clone_this", "/clone {agent}", label="panel.action.clone.agent"),
        ),
        global_actions=(
            _a("clone_target", "/clone", label="panel.action.clone.global", needs_input=True),
        ),
    ),
    "cron": CommandScopeSpec(
        scope=SCOPE_BOTH,
        panel_category="scheduling",
        agent_actions=(
            _a("list", "/cron list", label="panel.action.cron.agent_list"),
            _a("run", "/cron run", label="panel.action.cron.agent_run", needs_input=True),
        ),
        global_actions=(
            # Instance-wide forms: the global panel must reach every Agent's
            # scheduler, not only the Agent whose runtime serves the request.
            _a("list", "/cron list all", label="panel.action.cron.global_list"),
            _a("run", "/cron run all", label="panel.action.cron.global_run", needs_input=True),
        ),
    ),
    "debug": CommandScopeSpec(
        scope=SCOPE_BOTH,
        panel_category="diagnostics",
        agent_actions=(
            _a("run", "/debug", label="panel.action.debug.agent_run", needs_input=True),
        ),
        global_actions=(
            _a("enable", "/debug on", label="panel.action.debug.global_enable", needs_input=True),
            _a("disable", "/debug off", label="panel.action.debug.global_disable"),
        ),
    ),
    "heartbeat": CommandScopeSpec(
        scope=SCOPE_BOTH,
        panel_category="scheduling",
        agent_actions=(
            _a("list", "/heartbeat list", label="panel.action.heartbeat.agent_list"),
            _a(
                "run",
                "/heartbeat run",
                label="panel.action.heartbeat.agent_run",
                needs_input=True,
            ),
        ),
        global_actions=(
            _a("list", "/heartbeat list all", label="panel.action.heartbeat.global_list"),
            _a(
                "run",
                "/heartbeat run all",
                label="panel.action.heartbeat.global_run",
                needs_input=True,
            ),
        ),
    ),
    "jobs": CommandScopeSpec(
        scope=SCOPE_BOTH,
        panel_category="scheduling",
        agent_actions=(_a("this_agent", "/jobs", label="panel.action.jobs.agent"),),
        global_actions=(_a("all_agents", "/jobs all", label="panel.action.jobs.global"),),
    ),
    "meter": CommandScopeSpec(
        scope=SCOPE_BOTH,
        panel_category="cost",
        agent_actions=(
            _a("on", "/meter on", label="panel.action.meter.agent_on"),
            _a("off", "/meter off", label="panel.action.meter.agent_off"),
            _a("session", "/meter session", label="panel.action.meter.agent_session"),
            _a("turn", "/meter turn", label="panel.action.meter.agent_turn"),
        ),
        global_actions=(
            _a("summary", "/meter summary", label="panel.action.meter.global_summary"),
            _a("provider", "/meter provider", label="panel.action.meter.global_provider"),
        ),
    ),
    "metre": CommandScopeSpec(
        scope=SCOPE_BOTH,
        panel_category="cost",
        panel_visible=False,
    ),
    "move": CommandScopeSpec(
        scope=SCOPE_BOTH,
        panel_category="lifecycle",
        danger_confirm=True,
        agent_actions=(
            # Moving *this* Agent: the source Agent is bound, the panel only
            # supplies the destination instance.
            _a("move_this", "/move {agent}", label="panel.action.move.agent", needs_input=True),
        ),
        global_actions=(
            _a("move_any", "/move", label="panel.action.move.global", needs_input=True),
        ),
    ),
    "reboot": CommandScopeSpec(
        scope=SCOPE_BOTH,
        panel_category="ops",
        danger_confirm=True,
        agent_actions=(
            _a("min", "/reboot min", label="panel.action.reboot.agent_min"),
        ),
        global_actions=(
            _a(
                "max",
                "/reboot max",
                label="panel.action.reboot.global_max",
                danger=True,
            ),
            _a("status", "/reboot status", label="panel.action.reboot.global_status"),
        ),
    ),
    "skill": CommandScopeSpec(
        scope=SCOPE_BOTH,
        panel_category="skills",
        agent_actions=(
            _a("browse", "/skill", label="panel.action.skill.agent_browse"),
        ),
        global_actions=(
            _a("rescan", "/skill rescan", label="panel.action.skill.global_rescan"),
            _a("validate", "/skill validate", label="panel.action.skill.global_validate"),
        ),
    ),
    "status": CommandScopeSpec(
        scope=SCOPE_BOTH,
        panel_category="diagnostics",
        agent_actions=(_a("this_agent", "/status", label="panel.action.status.agent"),),
        global_actions=(
            _a("all", "/status all", label="panel.action.status.global_all"),
            _a("full", "/status full", label="panel.action.status.global_full"),
        ),
    ),
    "sys": CommandScopeSpec(
        scope=SCOPE_BOTH,
        panel_category="prompts",
        agent_actions=(
            _a("local_slot", "/sys", label="panel.action.sys.agent", needs_input=True),
        ),
        global_actions=(
            _a("global_slot", "/sys global", label="panel.action.sys.global", needs_input=True),
        ),
    ),
    "telegram": CommandScopeSpec(
        scope=SCOPE_BOTH,
        panel_category="channels",
        danger_confirm=True,
        agent_actions=(
            _a(
                "disconnect",
                "/telegram disconnect",
                label="panel.action.telegram.agent_disconnect",
                danger=True,
            ),
        ),
        global_actions=(
            _a("on", "/telegram on global", label="panel.action.telegram.global_on"),
            _a("off", "/telegram off global", label="panel.action.telegram.global_off"),
            _a(
                "silent",
                "/telegram silent global",
                label="panel.action.telegram.global_silent",
                danger=True,
            ),
        ),
    ),
    # --- Instance-wide commands: global control panel only --------------------
    "agents": _simple(SCOPE_GLOBAL, "lifecycle"),
    "group": _simple(SCOPE_GLOBAL, "lifecycle", visible=False),
    "start": _simple(SCOPE_GLOBAL, "lifecycle"),
    "hashideploy": _simple(SCOPE_GLOBAL, "ops"),
    # The window upgrades the whole instance on its own, so it belongs to the
    # instance panel and never to a per-Agent one.  A free-text window needs two
    # times, so the panel offers the maintenance slots people actually pick,
    # derived from ``autoupdate_window.PRESET_WINDOWS`` - the same list the
    # Telegram keyboard reads.  Any other window is still typed, and nothing
    # here invents a default.
    "autoupdate": CommandScopeSpec(
        scope=SCOPE_GLOBAL,
        panel_category="ops",
        global_actions=_autoupdate_presets()
        + (
            _a("status", "/autoupdate", label="panel.action.autoupdate.global_status"),
            _a("off", "/autoupdate off", label="panel.action.autoupdate.global_off"),
        ),
    ),
    # One package covers every Agent's settings and memory, so this belongs to
    # the control panel rather than to one Agent's panel.  The panel carries the
    # two one-tap forms only: a password and a restore target are typed, and the
    # interactive menu owns that conversation.
    "hashibackup": CommandScopeSpec(
        scope=SCOPE_GLOBAL,
        panel_category="ops",
        global_actions=(
            _a("pack", "/hashibackup plain", label="panel.action.hashibackup.global_pack"),
            _a(
                "restore",
                "/hashibackup restore",
                label="panel.action.hashibackup.global_restore",
                needs_input=True,
            ),
        ),
    ),
    "hibernate": _simple(SCOPE_GLOBAL, "host", danger=True),
    # Host power: restart/shut down the *machine*, never HASHI itself.  These
    # are instance-wide only, and they deliberately carry no confirm dialog:
    # the protection is the short, cancellable ``shutdown /t`` countdown that
    # ``orchestrator/commands/pc_power.py`` schedules before anything happens.
    "pcreboot": CommandScopeSpec(
        scope=SCOPE_GLOBAL,
        panel_category="host",
        global_actions=(
            _a("invoke", "/pcreboot", label="panel.action.pcreboot.global_invoke"),
            _a("cancel", "/pcreboot cancel", label="panel.action.pcreboot.global_cancel"),
        ),
    ),
    "pcshutdown": CommandScopeSpec(
        scope=SCOPE_GLOBAL,
        panel_category="host",
        global_actions=(
            _a("invoke", "/pcshutdown", label="panel.action.pcshutdown.global_invoke"),
            _a("cancel", "/pcshutdown cancel", label="panel.action.pcshutdown.global_cancel"),
        ),
    ),
    "restart": _simple(SCOPE_GLOBAL, "ops", danger=True),
    "sleep": _simple(SCOPE_GLOBAL, "host", danger=True),
    "wol": _simple(SCOPE_GLOBAL, "host"),
    "fallback": _simple(SCOPE_GLOBAL, "models"),
    "language": _simple(SCOPE_GLOBAL, "instance"),
    # Runtime settings are instance-wide operational knobs (Phase 1), so the
    # command belongs to the control panel, never to a per-Agent one.
    "settings": CommandScopeSpec(
        scope=SCOPE_GLOBAL,
        panel_category="ops",
        global_actions=(
            _a("list", "/settings list", label="panel.action.settings.global_list"),
            _a(
                "get",
                "/settings get",
                label="panel.action.settings.global_get",
                needs_input=True,
            ),
            _a(
                "set",
                "/settings set",
                label="panel.action.settings.global_set",
                needs_input=True,
            ),
            _a("reset", "/settings reset all", label="panel.action.settings.global_reset"),
        ),
    ),
    "terminal": _simple(SCOPE_GLOBAL, "instance"),
    "help": _simple(SCOPE_GLOBAL, "help"),
    "version": _simple(SCOPE_GLOBAL, "diagnostics"),
    "wiki": _simple(SCOPE_GLOBAL, "knowledge"),
    "api": _simple(SCOPE_GLOBAL, "remote"),
    "remote": _simple(SCOPE_GLOBAL, "remote"),
    "agentpresence": _simple(SCOPE_GLOBAL, "channels"),
    "localmodelwarmup": _simple(SCOPE_GLOBAL, "models"),
    "wa_off": _simple(SCOPE_GLOBAL, "channels", danger=True),
    "wa_on": _simple(SCOPE_GLOBAL, "channels"),
    "wa_send": _simple(SCOPE_GLOBAL, "channels"),
    "whatsapp": _simple(SCOPE_GLOBAL, "channels"),
    # --- Per-Agent commands: single-Agent panel only --------------------------
    "dream": _simple(SCOPE_AGENT, "skills"),
    "habit": _simple(SCOPE_AGENT, "skills"),
    "fork": _simple(SCOPE_AGENT, "session"),
    "hchat": _simple(SCOPE_AGENT, "interaction"),
    "transfer": _simple(SCOPE_AGENT, "session", danger=True),
    "archive": _simple(SCOPE_AGENT, "session", danger=True, visible=False),
    "current": _simple(SCOPE_AGENT, "session", visible=False),
    "handoff": _simple(SCOPE_AGENT, "session"),
    "load": _simple(SCOPE_AGENT, "session"),
    "new": _simple(SCOPE_AGENT, "session"),
    "park": _simple(SCOPE_AGENT, "session"),
    "promote": _simple(SCOPE_AGENT, "session", visible=False),
    "sessions": _simple(SCOPE_AGENT, "session"),
    "use": _simple(SCOPE_AGENT, "session", visible=False),
    "forget": _simple(SCOPE_AGENT, "security", danger=True),
    "privacy": _simple(SCOPE_AGENT, "security"),
    "safety": _simple(SCOPE_AGENT, "security"),
    "hcc": _simple(SCOPE_AGENT, "prompts"),
    "memory": _simple(SCOPE_AGENT, "workspace"),
    "notepad": _simple(SCOPE_AGENT, "workspace"),
    "standby": _simple(SCOPE_AGENT, "workspace"),
    "wipe": _simple(SCOPE_AGENT, "workspace", danger=True, visible=False),
    "workzone": _simple(SCOPE_AGENT, "workspace"),
    "batch": _simple(SCOPE_AGENT, "execution"),
    "bg": _simple(SCOPE_AGENT, "execution"),
    "delay": _simple(SCOPE_AGENT, "execution"),
    "queue": _simple(SCOPE_AGENT, "execution"),
    "recall": _simple(SCOPE_AGENT, "execution"),
    "resend": _simple(SCOPE_AGENT, "execution"),
    "steer": _simple(SCOPE_AGENT, "execution"),
    "stop": _simple(SCOPE_AGENT, "execution"),
    "terminate": _simple(SCOPE_AGENT, "execution", danger=True),
    "timeout": _simple(SCOPE_AGENT, "execution"),
    "browser": _simple(SCOPE_AGENT, "skills"),
    "exp": _simple(SCOPE_AGENT, "skills"),
    "usecomputer": _simple(SCOPE_AGENT, "skills"),
    "commentary": _simple(SCOPE_AGENT, "display"),
    "notify": _simple(SCOPE_AGENT, "display"),
    "style": _simple(SCOPE_AGENT, "display"),
    "think": _simple(SCOPE_AGENT, "display"),
    "typing": _simple(SCOPE_AGENT, "display"),
    "verbose": _simple(SCOPE_AGENT, "display"),
    "backend": _simple(SCOPE_AGENT, "models"),
    "config": _simple(SCOPE_AGENT, "models"),
    "effort": _simple(SCOPE_AGENT, "models"),
    "mode": _simple(SCOPE_AGENT, "models"),
    "model": _simple(SCOPE_AGENT, "models"),
    "provider": _simple(SCOPE_AGENT, "models"),
    "fyi": _simple(SCOPE_AGENT, "diagnostics"),
    "call": _simple(SCOPE_AGENT, "voice"),
    "phone": _simple(SCOPE_AGENT, "voice"),
    "safevoice": _simple(SCOPE_AGENT, "voice"),
    "say": _simple(SCOPE_AGENT, "voice"),
    "translate": _simple(SCOPE_AGENT, "voice"),
    "voice": _simple(SCOPE_AGENT, "voice"),
    "loop": _simple(SCOPE_AGENT, "scheduling"),
    "nudge": _simple(SCOPE_AGENT, "scheduling"),
    "superloop": _simple(SCOPE_AGENT, "scheduling"),
    "credit": _simple(SCOPE_AGENT, "cost"),
    "clear": _simple(SCOPE_AGENT, "input", danger=True),
    "end": _simple(SCOPE_AGENT, "input"),
    "getfile": _simple(SCOPE_AGENT, "input"),
    "long": _simple(SCOPE_AGENT, "input"),
}

# Argument prefixes that identify which variant of a dual-scope command is
# being invoked.  A one-element prefix is the old "first argument" rule; a
# longer prefix lets a command whose global form is a suffix of its Agent form
# (``/cron list`` vs ``/cron list all``) be judged exactly instead of by head
# only.
_PanelPrefixes = tuple[tuple[str, ...], ...]

# Actions in the Agent panel may never reach a global-only variant of the same
# command.
_AGENT_PANEL_BLOCKED_PREFIXES: dict[str, _PanelPrefixes] = {
    "reboot": (("max",),),
    "telegram": (("on",), ("off",), ("silent",), ("global",)),
    "sys": (("global",),),
    "askme": (("global",),),
    "jobs": (("all",),),
    "status": (("all",), ("full",), ("more",)),
    "meter": (("summary",), ("provider",)),
    "skill": (
        ("find",),
        ("install",),
        ("link",),
        ("validate",),
        ("rescan",),
        ("delete",),
    ),
    "debug": (("on",), ("off",)),
    "cron": (("list", "all"), ("run", "all")),
    "heartbeat": (("list", "all"), ("run", "all")),
}

# A global-panel action must state its instance-wide variant; a bare or
# Agent-local form stays on the per-Agent panel.
_GLOBAL_PANEL_REQUIRED_PREFIXES: dict[str, _PanelPrefixes] = {
    "reboot": (("max",), ("status",)),
    "telegram": (("on",), ("off",), ("silent",)),
    "sys": (("global",),),
    "askme": (("global",),),
    "jobs": (("all",),),
    "status": (("all",), ("full",), ("more",)),
    "meter": (("summary",), ("provider",)),
    "skill": (
        ("find",),
        ("install",),
        ("link",),
        ("validate",),
        ("rescan",),
        ("delete",),
    ),
    "debug": (("on",), ("off",)),
    "cron": (("list", "all"), ("run", "all")),
    "heartbeat": (("list", "all"), ("run", "all")),
}

_GLOBAL_PANEL_BLOCKED_PREFIXES: dict[str, _PanelPrefixes] = {
    "reboot": (("min",), ("same",)),
    "telegram": (("disconnect",),),
}

# Sub-commands that browse or resume rather than act on an Agent other than the
# panel's own; they are allowed through the Agent-panel target binding.
_AGENT_TARGET_NEUTRAL_HEADS = frozenset({"list", "continue", "finalize"})


def scope_spec(name: str) -> CommandScopeSpec | None:
    return COMMAND_SCOPE_TABLE.get(str(name or "").casefold())


def decorate_command_specs(specs: Iterable[Any]) -> tuple[Any, ...]:
    """Attach the authoritative panel metadata to every ``CommandSpec``.

    Missing rows raise immediately: a retained command without a declared scope
    must never reach the frontend with an implicit default.
    """

    decorated: list[Any] = []
    missing: list[str] = []
    for spec in specs:
        entry = scope_spec(spec.name)
        if entry is None:
            missing.append(spec.name)
            continue
        decorated.append(_attach(spec, entry))
    if missing:
        raise RuntimeError(
            "command scope table is missing retained command(s): "
            + ", ".join(sorted(missing))
        )
    return tuple(decorated)


def _attach(spec: Any, entry: CommandScopeSpec) -> Any:
    changes: dict[str, Any] = {
        "scope": entry.scope,
        "panel_category": entry.panel_category,
        "panel_visible": entry.panel_visible,
        "danger_confirm": entry.danger_confirm,
        "agent_actions": entry.agent_actions,
        "global_actions": entry.global_actions,
    }
    fields = getattr(spec, "__dataclass_fields__", {})
    return replace(spec, **{key: value for key, value in changes.items() if key in fields})


def annotate_runtime_command(command: Any) -> Any:
    """Fill panel metadata on a runtime command from the authoritative table.

    The table is the only answer, so a runtime command carries exactly the same
    scope *and* the same panel actions as the matching ``CommandSpec``.  Nothing
    is left for the catalog to re-derive, which is why a runtime-registered
    dual-scope command (``/askme``, ``/telegram``) can be inspected directly
    instead of only through the HTTP payload.
    """

    entry = scope_spec(getattr(command, "name", ""))
    if entry is None:
        return command
    fields = getattr(command, "__dataclass_fields__", {})
    changes: dict[str, Any] = {
        "scope": entry.scope,
        "panel_category": entry.panel_category,
        "panel_visible": entry.panel_visible,
        "danger_confirm": entry.danger_confirm,
        "agent_actions": entry.agent_actions,
        "global_actions": entry.global_actions,
    }
    return replace(
        command, **{key: value for key, value in changes.items() if key in fields}
    )


def agent_target_bound_commands() -> frozenset[str]:
    """Commands whose per-Agent action names its target through ``{agent}``."""

    return frozenset(
        name
        for name, entry in COMMAND_SCOPE_TABLE.items()
        if any(
            AGENT_TARGET_PLACEHOLDER in action.command_template
            for action in entry.agent_actions
        )
    )


def validate_scope_catalog(spec_names: Iterable[str], runtime_names: Iterable[str] = ()) -> list[str]:
    """Return human-readable problems with the authoritative scope table."""

    errors: list[str] = []
    specs = {str(name).casefold() for name in spec_names}
    runtime = {str(name).casefold() for name in runtime_names}
    known = specs | runtime
    table = set(COMMAND_SCOPE_TABLE)

    for name in sorted(specs - table):
        errors.append(f"missing scope row for spec /{name}")
    for name in sorted(table - known):
        errors.append(f"scope row for unknown command /{name}")
    for category in PANEL_CATEGORIES:
        if not category.strip() or not category.isascii():
            errors.append(f"invalid panel category {category!r}")

    seen_actions: dict[str, set[str]] = {}
    for name in sorted(table & known):
        entry = COMMAND_SCOPE_TABLE[name]
        if entry.scope not in VALID_SCOPES:
            errors.append(f"/{name}: invalid scope {entry.scope!r}")
        if entry.panel_category not in PANEL_CATEGORIES:
            errors.append(f"/{name}: unknown panel category {entry.panel_category!r}")
        if entry.scope == SCOPE_BOTH:
            if entry.panel_visible and not entry.agent_actions:
                errors.append(f"/{name}: both-scope command needs agent_actions")
            if entry.panel_visible and not entry.global_actions:
                errors.append(f"/{name}: both-scope command needs global_actions")
        if entry.scope == SCOPE_AGENT and entry.global_actions:
            errors.append(f"/{name}: agent-scope command declares global_actions")
        if entry.scope == SCOPE_GLOBAL and entry.agent_actions:
            errors.append(f"/{name}: global-scope command declares agent_actions")
        for panel, actions in (
            (PANEL_AGENT, entry.agent_actions),
            (PANEL_GLOBAL, entry.global_actions),
        ):
            ids = seen_actions.setdefault(f"{name}:{panel}", set())
            for action in actions:
                if not action.action_id or not action.action_id.isascii():
                    errors.append(f"/{name}: invalid {panel} action id {action.action_id!r}")
                if action.action_id in ids:
                    errors.append(f"/{name}: duplicate {panel} action {action.action_id!r}")
                ids.add(action.action_id)
                if not action.command_template.startswith(f"/{name}"):
                    errors.append(
                        f"/{name}: {panel} action {action.action_id!r} template "
                        f"{action.command_template!r} does not target /{name}"
                    )
    for name in sorted(agent_target_bound_commands() & table):
        entry = COMMAND_SCOPE_TABLE[name]
        for action in entry.global_actions:
            if AGENT_TARGET_PLACEHOLDER in action.command_template:
                errors.append(
                    f"/{name}: global action {action.action_id!r} must not bind "
                    f"the per-Agent {AGENT_TARGET_PLACEHOLDER} placeholder"
                )
    return errors


def check_panel_scope(command: str, arguments: Iterable[str], panel: str) -> str | None:
    """Return an error code when ``command`` may not run from ``panel``.

    Returns ``None`` when the call is inside the panel's surface.  Commands
    without authoritative metadata (local command extensions) are not judged
    here; they keep their existing admission path.
    """

    name = str(command or "").strip().casefold()
    selected = str(panel or "").strip().casefold()
    if selected not in VALID_PANELS:
        return "panel_scope_invalid"
    entry = scope_spec(name)
    if entry is None:
        return None
    if not entry.panel_visible:
        return "command_not_in_panel"
    if selected == PANEL_AGENT and entry.scope == SCOPE_GLOBAL:
        return "command_not_in_panel"
    if selected == PANEL_GLOBAL and entry.scope == SCOPE_AGENT:
        return "command_not_in_panel"

    tokens = [
        str(argument).strip().casefold()
        for argument in arguments
        if str(argument).strip()
    ]
    if selected == PANEL_AGENT:
        blocked = _AGENT_PANEL_BLOCKED_PREFIXES.get(name, ())
        if _matches_any_prefix(tokens, blocked):
            return "action_requires_global_panel"
    else:
        blocked = _GLOBAL_PANEL_BLOCKED_PREFIXES.get(name, ())
        if _matches_any_prefix(tokens, blocked):
            return "action_requires_agent_panel"
        required = _GLOBAL_PANEL_REQUIRED_PREFIXES.get(name)
        if required is not None and not _matches_any_prefix(tokens, required):
            # A global-panel action must state its instance-wide variant; a bare
            # or agent-local form stays on the per-Agent panel.
            return "action_requires_global_panel"
    return None


def _matches_any_prefix(
    tokens: list[str], prefixes: _PanelPrefixes
) -> bool:
    return any(tokens[: len(prefix)] == list(prefix) for prefix in prefixes)


def check_panel_agent_target(
    command: str,
    arguments: Iterable[str],
    panel: str,
    agent_id: str | None,
) -> str | None:
    """Return an error code when an Agent-panel action targets another Agent.

    The per-Agent panel speaks for exactly one Agent.  Commands whose Agent
    action binds ``{agent}`` (``/clone``, ``/move``) therefore may only name the
    Agent the panel is showing.  The browse/resume forms (``list``,
    ``continue``, ``finalize``) name no target and stay allowed.
    """

    name = str(command or "").strip().casefold()
    selected = str(panel or "").strip().casefold()
    if selected != PANEL_AGENT:
        return None
    if name not in agent_target_bound_commands():
        return None
    tokens = [
        str(argument).strip()
        for argument in arguments
        if str(argument).strip()
    ]
    if not tokens or tokens[0].casefold() in _AGENT_TARGET_NEUTRAL_HEADS:
        return None
    target = str(agent_id or "").strip()
    if not target:
        return "agent_target_unresolved"
    if tokens[0].casefold() != target.casefold():
        return "action_target_must_be_current_agent"
    return None


def check_panel_scope_line(
    command_line: str,
    panel: str,
    agent_id: str | None = None,
) -> str | None:
    """Judge one slash command *line* against a panel.

    The command channels that accept a client-declared ``panel_scope`` receive a
    whole slash line, not a name plus argument list.  Re-parse it here first so
    the judgement runs on exactly the form the executor will parse: whitespace
    must not hide a global-only variant, and an Agent-panel target must be the
    Session's own Agent.

    Returns the error code to refuse with, or ``None`` to allow.
    """

    from orchestrator.admin_local_testing import parse_slash_command_text

    name, arguments = parse_slash_command_text(str(command_line or ""))
    violation = check_panel_scope(name or "", arguments, panel)
    if violation is not None:
        return violation
    return check_panel_agent_target(name or "", arguments, panel, agent_id)


def _default_action(name: str, description: str, guide: Any, panel: str) -> dict[str, Any]:
    usage = getattr(guide, "usage", "") or ""
    return {
        "action_id": "invoke",
        "panel": panel,
        "label": description,
        "label_key": None,
        "command_template": f"/{name}",
        "requires_input": "<" in usage,
        "danger_confirm": False,
    }


def _action_payload(action: PanelActionSpec, panel: str, locale: str | None) -> dict[str, Any]:
    from orchestrator import ui_language

    label = (
        ui_language.tr(action.label_key, locale=locale)
        if action.label_key
        else action.command_template
    )
    return {
        "action_id": action.action_id,
        "panel": panel,
        "label": label,
        "label_key": action.label_key,
        "command_template": action.command_template,
        "requires_input": action.requires_input,
        "danger_confirm": action.danger_confirm,
    }


def _catalog_entry(
    *,
    name: str,
    description: str,
    entry: CommandScopeSpec,
    source: str,
    group: str | None,
    menu_visible: bool,
    alias_of: str | None,
    guide: Any,
    locale: str,
    agent_available: bool = True,
) -> tuple[dict[str, Any], bool, bool]:
    agent_actions = [
        _action_payload(action, PANEL_AGENT, locale) for action in entry.agent_actions
    ]
    global_actions = [
        _action_payload(action, PANEL_GLOBAL, locale) for action in entry.global_actions
    ]
    in_agent = (
        entry.panel_visible
        and entry.scope in {SCOPE_AGENT, SCOPE_BOTH}
        and agent_available
    )
    in_global = entry.panel_visible and entry.scope in {SCOPE_GLOBAL, SCOPE_BOTH}
    if in_agent and not agent_actions:
        agent_actions = [_default_action(name, description, guide, PANEL_AGENT)]
    if in_global and not global_actions:
        global_actions = [_default_action(name, description, guide, PANEL_GLOBAL)]
    payload = {
        "name": name,
        "description": description,
        "scope": entry.scope,
        "panel_category": entry.panel_category,
        "panel_visible": entry.panel_visible,
        "danger_confirm": entry.danger_confirm,
        "group": group,
        "menu_visible": menu_visible,
        "alias_of": alias_of,
        "source": source,
        "available": {"agent": bool(agent_available), "global": True},
        "panels": {"agent": in_agent, "global": in_global},
        "actions": {"agent": agent_actions, "global": global_actions},
    }
    return payload, in_agent, in_global


def resolve_agent_availability(runtime: Any) -> Callable[[str], bool] | None:
    """Return "may *this* Agent run *this* command", or ``None`` when unknown.

    Two independent facts decide it and both must hold:

    * what the Agent's process actually supports, and
    * the Agent's own command policy, when this process can evaluate it.

    The Core hands ``WorkbenchApiServer`` a stable ``AgentRuntimeHandle`` for a
    Worker-hosted Agent.  That handle carries no policy method, but it does
    publish the capability set its Worker advertised -- the same list the
    Worker uses for its own admission and menus.  Reading it keeps the panel
    from offering a button the Worker will refuse.  A runtime running in this
    process answers with its own policy directly.

    Returning ``None`` means "nothing authoritative to say", which leaves the
    catalog unfiltered rather than inventing a judgement.
    """

    if runtime is None:
        return None

    supported = _advertised_command_set(runtime)
    policy = getattr(runtime, "_is_command_allowed", None)
    policy_check = policy if callable(policy) else None
    if supported is None and policy_check is None:
        return None

    def _allowed(name: str) -> bool:
        key = str(name or "").lstrip("/").casefold()
        if supported is not None and key not in supported:
            return False
        if policy_check is None:
            return True
        try:
            return bool(policy_check(key))
        except Exception:  # pragma: no cover - a broken policy must not lie
            return False

    return _allowed


def _advertised_command_set(runtime: Any) -> frozenset[str] | None:
    """The capability set a Worker-hosted Agent reported, if it reported one.

    A Worker reports two different facts.  ``supported_commands`` is its
    handler registry -- what it *could* dispatch if policy allowed, which other
    callers still need in full.  ``available_commands`` is that list after the
    Worker evaluated its own command policy, which is the only one that answers
    "may this Agent run this".  The evaluated list wins whenever the Worker
    could produce one; the registry list stays as the coarse fallback so an
    Agent still never appears to support a command it never registered.
    """

    if not getattr(runtime, "is_function_worker_proxy", False):
        return None
    metadata = getattr(runtime, "metadata", None)
    if not isinstance(metadata, Mapping):
        reader = getattr(runtime, "get_runtime_metadata", None)
        metadata = reader() if callable(reader) else None
    if not isinstance(metadata, Mapping):
        return None
    if "available_commands" in metadata:
        evaluated = metadata.get("available_commands")
        if isinstance(evaluated, (list, tuple, set, frozenset)):
            raw: Any = evaluated
        else:
            # The Worker has a policy but could not evaluate it: fall through
            # to the registry list rather than pretending nothing is known.
            raw = metadata.get("supported_commands") or ()
    elif "supported_commands" in metadata:
        raw = metadata.get("supported_commands") or ()
    else:
        return None
    if isinstance(raw, str):
        raw = (raw,)
    try:
        return frozenset(str(item).lstrip("/").casefold() for item in raw)
    except TypeError:  # pragma: no cover - malformed report is not a policy
        return None


def build_command_catalog(
    *,
    locale: str | None = None,
    panel: str | None = None,
    runtime_commands: Iterable[Any] = (),
    agent_available: Callable[[str], bool] | None = None,
) -> dict[str, Any]:
    """Build the public, read-only command catalog for the two panels.

    ``runtime_commands`` accepts either ``RuntimeCommand`` objects or bare
    names.  They are merged with the static specs so panel-only commands that
    live in command modules (``/askme``, ``/telegram``, ...) appear exactly
    once, with the same authoritative scope row.

    ``agent_available`` is the calling Agent's own "may this Agent run this
    command" judgement (the runtime's existing command policy).  When it is
    given, a per-Agent entry it rejects leaves the Agent panel, so the panel
    never offers a button the backend will refuse.  The global panel is not
    filtered by one Agent's policy.
    """

    from orchestrator import ui_language
    from orchestrator.command_specs import COMMAND_GROUPS, COMMAND_SPECS

    selected_panel = str(panel or "").strip().casefold() or "all"
    if selected_panel not in {"all", *VALID_PANELS}:
        raise ValueError(f"unsupported panel {panel!r}")

    runtime_by_name: dict[str, Any] = {}
    for item in runtime_commands:
        if isinstance(item, str):
            runtime_by_name[item.casefold()] = item
        else:
            runtime_by_name[str(item.name).casefold()] = item

    errors = validate_scope_catalog(
        (spec.name for spec in COMMAND_SPECS), runtime_by_name
    )
    if errors:
        raise RuntimeError("command scope catalog is invalid: " + "; ".join(errors))

    resolved_locale = ui_language.normalize_locale(locale or ui_language.DEFAULT_LOCALE)

    def _agent_allowed(name: str) -> bool:
        if agent_available is None:
            return True
        try:
            return bool(agent_available(name))
        except Exception:  # pragma: no cover - a broken policy must not lie
            return False

    commands: list[dict[str, Any]] = []
    agent_panel: list[str] = []
    global_panel: list[str] = []
    counts = {SCOPE_AGENT: 0, SCOPE_GLOBAL: 0, SCOPE_BOTH: 0}

    agent_hidden: list[str] = []

    def _emit(payload: dict[str, Any], in_agent: bool, in_global: bool) -> None:
        counts[payload["scope"]] += 1
        if (
            payload["panel_visible"]
            and payload["scope"] in {SCOPE_AGENT, SCOPE_BOTH}
            and not payload["available"]["agent"]
        ):
            agent_hidden.append(payload["name"])
        if in_agent:
            agent_panel.append(payload["name"])
        if in_global:
            global_panel.append(payload["name"])
        if selected_panel == PANEL_AGENT and not in_agent:
            return
        if selected_panel == PANEL_GLOBAL and not in_global:
            return
        commands.append(payload)

    for spec in COMMAND_SPECS:
        entry = scope_spec(spec.name)
        if entry is None:  # pragma: no cover - guarded by decorate_command_specs
            continue
        description = ui_language.command_description(
            spec.name, spec.description, locale=resolved_locale
        )
        payload, in_agent, in_global = _catalog_entry(
            name=spec.name,
            description=description,
            entry=entry,
            source="spec",
            group=spec.group,
            menu_visible=spec.menu_visible,
            alias_of=spec.alias_of,
            guide=spec.guide,
            locale=resolved_locale,
            agent_available=_agent_allowed(spec.name),
        )
        _emit(payload, in_agent, in_global)

    spec_names = {spec.name.casefold() for spec in COMMAND_SPECS}
    for name in sorted(runtime_by_name):
        if name in spec_names:
            continue
        entry = scope_spec(name)
        if entry is None:  # pragma: no cover - guarded by the validation above
            continue
        command = runtime_by_name[name]
        fallback = getattr(command, "description", "") or name
        description = ui_language.command_description(
            name, fallback, locale=resolved_locale
        )
        payload, in_agent, in_global = _catalog_entry(
            name=name,
            description=description,
            entry=entry,
            source="runtime",
            group=None,
            menu_visible=True,
            alias_of=None,
            guide=None,
            locale=resolved_locale,
            agent_available=_agent_allowed(name),
        )
        _emit(payload, in_agent, in_global)

    return {
        "ok": True,
        "contract": dict(CATALOG_CONTRACT),
        # Declared beside the contract, not inside it: an older client ignores
        # an unknown capability, and a newer one that needs the boundary can
        # tell "this instance publishes scopes" from "this instance enforces
        # them".
        "capabilities": list(CATALOG_CAPABILITIES),
        "locale": resolved_locale,
        "panel": selected_panel,
        "categories": [
            {
                "id": category,
                "label": ui_language.tr(
                    f"panel.category.{category}", locale=resolved_locale
                ),
            }
            for category in PANEL_CATEGORIES
        ],
        "groups": [
            {"id": group_id, "icon": icon, "label": label}
            for group_id, icon, label in COMMAND_GROUPS
        ],
        "counts": {
            SCOPE_AGENT: counts[SCOPE_AGENT],
            SCOPE_GLOBAL: counts[SCOPE_GLOBAL],
            SCOPE_BOTH: counts[SCOPE_BOTH],
            "total": sum(counts.values()),
        },
        "agent_filter": {
            "applied": agent_available is not None,
            "hidden": agent_hidden,
        },
        "panels": {"agent": agent_panel, "global": global_panel},
        "commands": commands,
    }
# HASHI-Fingerprint: hfp_86ba6195fa704dc2a9986b247d3aa32a
