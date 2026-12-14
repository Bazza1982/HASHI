"""/settings: owner-facing view and edit of Phase 1 runtime settings.

Parses ``/settings``, ``/settings list [group]``, ``/settings get <key>``,
``/settings set <key> <value>`` and ``/settings reset <key|group|all>`` onto
:mod:`orchestrator.runtime_settings`.  Validation lives in that module; this
module only formats the outcome.  Nothing here needs a restart: values are
read hot by their consumers on every use.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from orchestrator.command_registry import RuntimeCommand
from orchestrator.runtime_settings import (
    SETTING_GROUPS,
    SETTING_KEYS,
    SETTING_SPECS,
    SettingsError,
    apply_updates,
    get_setting,
    reset_settings,
    snapshot,
)

USAGE = (
    "/settings - show every setting\n"
    "/settings list [call|live_voice|translate] - list one group\n"
    "/settings get <key> - show one effective value\n"
    "/settings set <key> <value> - change one value (hot-reloaded)\n"
    "/settings reset <key|group|all> - back to defaults"
)

ERR_UNKNOWN_KEY = "settings_unknown_key"
ERR_VALUE_INVALID = "settings_value_invalid"


def _format_value(key: str, value: Any) -> str:
    spec = SETTING_SPECS[key]
    return f"{value} {spec.unit}" if spec.unit else str(value)


def _listing(root: Path | None, group: str | None) -> str:
    snap = snapshot(root=root)
    lines: list[str] = []
    for key, spec in SETTING_SPECS.items():
        if group and spec.group != group:
            continue
        value = snap["values"][key]
        marker = "*" if key in snap["overridden"] else " "
        lines.append(
            f"{marker} {key} = {_format_value(key, value)} "
            f"(default {spec.default}, range [{spec.minimum}, {spec.maximum}])"
        )
    header = f"runtime settings ({snap['path']})"
    if group:
        header += f" [group: {group}]"
    lines.insert(0, header)
    lines.append("(* = overridden; defaults match the previously hardcoded values)")
    return "\n".join(lines)


def _get(root: Path | None, key: str) -> str:
    value = get_setting(key, root=root)
    spec = SETTING_SPECS[key]
    return (
        f"{key} = {_format_value(key, value)}\n"
        f"default {spec.default} {spec.unit}, range [{spec.minimum}, {spec.maximum}] {spec.unit}\n"
        f"{spec.description_en}"
    )


def _set(root: Path | None, key: str, raw: str) -> str:
    spec = SETTING_SPECS[key]
    try:
        value = int(raw) if spec.kind is int else float(raw)
    except ValueError:
        kind = "integer" if spec.kind is int else "number"
        raise SettingsError(ERR_VALUE_INVALID, f"{key} expects a {kind}, got: {raw}") from None
    snap = apply_updates({key: value}, root=root)
    return (
        f"updated {key} = {_format_value(key, value)} (hot-reloaded)\n"
        f"range [{spec.minimum}, {spec.maximum}] {spec.unit}; revision {snap['revision'][:12]}"
    )


def _reset(root: Path | None, target: str) -> str:
    target = (target or "all").strip()
    if target == "all":
        scope, key = "all", None
    elif target in SETTING_KEYS:
        scope, key = "key", target
    elif target in SETTING_GROUPS:
        scope, key = "group", target
    else:
        raise SettingsError(ERR_VALUE_INVALID, f"unknown reset target: {target}\n{USAGE}")
    snap = reset_settings(scope, key, root=root)
    what = {"key": target, "group": target, "all": "all overrides"}[scope]
    return f"reset {what} to defaults; {len(snap['overridden'])} override(s) remain"


def _root_for(runtime: Any) -> Path | None:
    """Resolve the settings directory from the live runtime.

    Order: ``runtime.global_config.bridge_home`` (what the Supervisor
    actually uses), then a direct ``runtime.bridge_home``, then
    ``runtime.global_config.project_root``.  ``None`` means "let
    :mod:`orchestrator.runtime_settings` apply its environment/fallback
    resolution" so the command can never diverge from REST/Worker.
    """

    global_config = getattr(runtime, "global_config", None)
    for candidate in (
        getattr(global_config, "bridge_home", None),
        getattr(runtime, "bridge_home", None),
        getattr(global_config, "project_root", None),
    ):
        if candidate:
            return Path(candidate)
    return None


def parse_settings_args(args: list[str], *, root: Path | None = None) -> str:
    """Pure formatter shared by the Telegram handler and the tests."""

    try:
        if not args:
            return _listing(root, None)
        if args[0] == "list":
            group = args[1] if len(args) > 1 else None
            if group and group not in SETTING_GROUPS:
                raise SettingsError(
                    ERR_VALUE_INVALID,
                    f"unknown group: {group}\ngroups: {', '.join(SETTING_GROUPS)}",
                )
            return _listing(root, group)
        if args[0] == "get" and len(args) == 2:
            key = args[1]
            if key not in SETTING_KEYS:
                raise SettingsError(ERR_UNKNOWN_KEY, f"unknown setting key: {key}\n{USAGE}")
            return _get(root, key)
        if args[0] == "set" and len(args) == 3:
            key = args[1]
            if key not in SETTING_KEYS:
                raise SettingsError(ERR_UNKNOWN_KEY, f"unknown setting key: {key}\n{USAGE}")
            return _set(root, key, args[2])
        if args[0] == "reset" and len(args) == 2:
            return _reset(root, args[1])
        raise SettingsError(ERR_VALUE_INVALID, f"cannot parse /settings\n{USAGE}")
    except SettingsError as exc:
        return f"settings error [{exc.code}]: {exc}"


async def settings_command(runtime: Any, update: Any, context: Any) -> None:
    args = [str(part).strip() for part in (context.args or []) if str(part).strip()]
    text = parse_settings_args(args, root=_root_for(runtime))
    await update.message.reply_text(text)


COMMANDS = [
    RuntimeCommand(
        name="settings",
        description="View or change runtime timeouts [list|get|set|reset]",
        callback=settings_command,
    )
]
