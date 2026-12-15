"""Runtime Settings Phase 1: hot-reloaded operational timeouts and gaps.

Single source of truth for the ``/call``, ``/phone`` and ``/translate``
operational timeouts previously hardcoded across the call and live-voice
modules.  The store lives in ``<bridge_home>/runtime_settings.json`` and is
published through :mod:`orchestrator.config_json` (atomic write, OS lock,
SHA-256 revision optimistic locking).

Reads are free of side effects and hot-reload whenever the document's
mtime/size changes (cached per process by ``(path, mtime_ns, size)`` so the
call hot path never re-parses an unchanged file); no restart is required.
Writes validate strictly: unknown keys, bad types, out-of-range values and
cross-field constraint violations are rejected with stable error codes
before anything touches disk.
"""
from __future__ import annotations

import os
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from orchestrator.config_json import (
    ConfigConflictError,
    delete_config_json,
    read_config_json,
    write_config_json,
)

SETTINGS_FILE_NAME = "runtime_settings.json"

# Stable error codes shared by the slash command and the REST API.
ERR_UNKNOWN_KEY = "settings_unknown_key"
ERR_VALUE_INVALID = "settings_value_invalid"
ERR_CONSTRAINT_VIOLATION = "settings_constraint_violation"
ERR_REVISION_CONFLICT = "settings_revision_conflict"
ERR_REVISION_INVALID = "settings_revision_invalid"


@dataclass(frozen=True)
class SettingSpec:
    key: str
    kind: type  # float or int (strict; bool is never accepted)
    default: Any
    minimum: Any
    maximum: Any
    unit: str
    group: str
    label_en: str
    label_zh: str
    description_en: str
    description_zh: str


class SettingsError(Exception):
    def __init__(self, code: str, message: str, *, key: str | None = None):
        super().__init__(message)
        self.code = code
        self.key = key


# Phase 1: twelve operational parameters.  Defaults are the intentional
# Phase 1 values (e.g. provider HTTP 60s vs the legacy hardcoded 25s;
# opening 45s; speak worker 45s; speak RPC 50s), not byte-for-byte matches
# of every legacy literal.
SETTING_SPECS: dict[str, SettingSpec] = {spec.key: spec for spec in (
    SettingSpec(
        "call.provider_http_timeout_s", float, 60.0, 10.0, 180.0, "s", "call",
        "Call provider HTTP timeout", "呼叫提供方 HTTP 超时",
        "Total HTTP timeout for /call provider requests.",
        "/call 提供方 HTTP 请求总超时。",
    ),
    SettingSpec(
        "call.opening_timeout_s", float, 45.0, 5.0, 120.0, "s", "call",
        "Call opening timeout", "呼叫开场白超时",
        "Timeout for generating the audible call opening greeting.",
        "生成呼叫开场白语音的超时。",
    ),
    SettingSpec(
        "call.vision_join_timeout_s", float, 2.5, 1.0, 30.0, "s", "call",
        "Call vision join timeout", "呼叫视觉加入超时",
        "Bounded wait for a fresh vision observation before a turn.",
        "回合前等待新鲜视觉观察的有界时长。",
    ),
    SettingSpec(
        "call.startup_video_timeout_s", float, 8.0, 3.0, 60.0, "s", "call",
        "Call startup video timeout", "呼叫启动视频超时",
        "Default startup video capture timeout when no explicit override is set.",
        "未显式覆盖时的启动视频采集默认超时。",
    ),
    SettingSpec(
        "call.speak_worker_timeout_s", float, 45.0, 5.0, 120.0, "s", "call",
        "Call speak worker timeout", "呼叫 speak Worker 超时",
        "Worker inference timeout for speech=True phone actions; non-speech keeps 7.5s.",
        "speech=True 电话动作的 Worker 推理超时；非语音保持 7.5 秒。",
    ),
    SettingSpec(
        "call.speak_rpc_timeout_s", float, 50.0, 10.0, 150.0, "s", "call",
        "Call speak RPC timeout", "呼叫 speak RPC 超时",
        "Supervisor RPC timeout for call_speak; other operations keep 12s.",
        "call_speak 的 supervisor RPC 超时；其他操作保持 12 秒。",
    ),
    SettingSpec(
        "live_voice.provider_http_total_timeout_s", float, 40.0, 15.0, 120.0, "s",
        "live_voice",
        "Provider HTTP total timeout", "提供方 HTTP 总超时",
        "Total timeout for live-voice provider HTTP requests.",
        "live voice 提供方 HTTP 请求总超时。",
    ),
    SettingSpec(
        "live_voice.provider_sock_read_timeout_s", float, 30.0, 10.0, 90.0, "s",
        "live_voice",
        "Provider socket read timeout", "提供方套接字读取超时",
        "Socket read timeout for live-voice provider HTTP requests.",
        "live voice 提供方 HTTP 请求的套接字读取超时。",
    ),
    SettingSpec(
        "live_voice.opening_timeout_s", float, 15.0, 5.0, 60.0, "s", "live_voice",
        "Live voice opening timeout", "live voice 开场超时",
        "Timeout for the live voice opening render request.",
        "live voice 开场渲染请求超时。",
    ),
    SettingSpec(
        "live_voice.ws_heartbeat_s", float, 20.0, 5.0, 60.0, "s", "live_voice",
        "WebSocket heartbeat interval", "WebSocket 心跳间隔",
        "aiohttp WebSocket ping heartbeat interval.",
        "aiohttp WebSocket ping 心跳间隔。",
    ),
    SettingSpec(
        "live_voice.client_lease_s", float, 45.0, 15.0, 180.0, "s", "live_voice",
        "Client lease seconds", "客户端租约时长",
        "Initial lease granted to a connected live-voice client.",
        "授予已连接 live voice 客户端的初始租约时长。",
    ),
    SettingSpec(
        "translate.mid_sentence_gap_ms", int, 15000, 2000, 60000, "ms", "translate",
        "Mid-sentence merge gap", "句中合并最大间隔",
        "Maximum gap between interpretation chunks that still merges mid-sentence.",
        "同传分块之间仍可句中合并的最大间隔。",
    ),
)}

SETTING_KEYS: frozenset[str] = frozenset(SETTING_SPECS)
SETTING_GROUPS: tuple[str, ...] = ("call", "live_voice", "translate")

# Cross-field invariants (Phase 1).  Each entry: (left key, right key,
# minimum gap).  The left value must be >= right value + gap.
_CROSS_FIELD_RULES: tuple[tuple[str, str, float], ...] = (
    (
        "call.speak_rpc_timeout_s",
        "call.speak_worker_timeout_s",
        5.0,
    ),
    (
        "live_voice.provider_http_total_timeout_s",
        "live_voice.provider_sock_read_timeout_s",
        5.0,
    ),
)

_DEFAULT_REVISION = ""  # Empty document == defaults; revision stays "".

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


def _is_sha256_hex(value: Any) -> bool:
    return isinstance(value, str) and bool(_SHA256_HEX_RE.match(value))


def settings_path(root: Path | None = None) -> Path:
    """Resolve ``<bridge_home>/runtime_settings.json``.

    Resolution order: explicit ``root`` argument first, then
    :func:`orchestrator.kernel_process.canonical_instance_home` (which
    honours the ``BRIDGE_HOME`` environment override and falls back to the
    project root).  This is deliberately the SAME precedence the kernel
    process uses for its instance home, so Supervisor, Worker, REST and
    ``/settings`` all read and write the exact same file.
    """

    if root is not None:
        return Path(root) / SETTINGS_FILE_NAME
    from orchestrator.kernel_process import canonical_instance_home

    code_root = Path(__file__).resolve().parent.parent
    return canonical_instance_home(code_root) / SETTINGS_FILE_NAME


def _coerce(key: str, value: Any) -> Any:
    """Strict type coercion: floats accept int; ints accept only int (no bool)."""

    spec = SETTING_SPECS[key]
    if spec.kind is float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise SettingsError(
                ERR_VALUE_INVALID,
                f"{key} must be a number, got {type(value).__name__}",
                key=key,
            )
        return float(value)
    if isinstance(value, bool) or not isinstance(value, int):
        raise SettingsError(
            ERR_VALUE_INVALID,
            f"{key} must be an integer, got {type(value).__name__}",
            key=key,
        )
    return int(value)


def _check_bounds(key: str, value: Any) -> Any:
    spec = SETTING_SPECS[key]
    if not spec.minimum <= value <= spec.maximum:
        raise SettingsError(
            ERR_VALUE_INVALID,
            f"{key}={value} is outside [{spec.minimum}, {spec.maximum}] {spec.unit}",
            key=key,
        )
    return value


def _check_constraints(overrides: dict[str, Any]) -> None:
    effective = {key: spec.default for key, spec in SETTING_SPECS.items()}
    effective.update(overrides)
    for left, right, gap in _CROSS_FIELD_RULES:
        if effective[left] < effective[right] + gap:
            raise SettingsError(
                ERR_CONSTRAINT_VIOLATION,
                f"{left} must be >= {right} + {gap} "
                f"(current: {left}={effective[left]}, {right}={effective[right]})",
                key=left,
            )


def _constraint_pairs() -> list[tuple[str, str]]:
    """The (left, right) key pairs involved in any cross-field constraint."""
    return [(left, right) for left, right, _gap in _CROSS_FIELD_RULES]


# Hot-read cache: (path, mtime_ns, size) -> (validated overrides, revision).
# Values and revision are cached together from ONE document read so every
# consumer sees them atomically consistent.  Any change of mtime or size
# invalidates the cache and the next read re-parses.
_CACHE_LOCK = threading.Lock()
_CACHE: dict[Path, tuple[tuple[int, int], dict[str, Any], str]] = {}


def _stat_key(path: Path) -> tuple[int, int] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return (stat.st_mtime_ns, stat.st_size)


def _validated_overrides(overrides: dict[str, Any]) -> dict[str, Any]:
    """Full validation for external (file-sourced) values.

    Unknown keys are ignored; bad types, out-of-range values and
    cross-field constraint violations fall back to the spec default so a
    hand-edited file can NEVER push an invalid value (e.g. -4.0) into a
    consumer.  On a constraint violation only the offending pair is reset,
    so a healthy pair elsewhere in the document is never collaterally
    dropped.
    """

    validated: dict[str, Any] = {}
    for raw_key, value in overrides.items():
        if raw_key not in SETTING_KEYS:
            continue
        try:
            validated[raw_key] = _check_bounds(raw_key, _coerce(raw_key, value))
        except SettingsError:
            continue
    while True:
        try:
            _check_constraints(validated)
            break
        except SettingsError:
            remaining = set(validated)
            dropped = False
            for left, right in _constraint_pairs():
                if {left, right} & remaining:
                    validated = {
                        key: value
                        for key, value in validated.items()
                        if key not in (left, right)
                    }
                    remaining -= {left, right}
                    dropped = True
                    break
            if not dropped:
                break
    return validated


def _read_document(path: Path) -> tuple[dict[str, Any], str]:
    key = _stat_key(path)
    with _CACHE_LOCK:
        cached = _CACHE.get(path)
        if key is not None and cached is not None and cached[0] == key:
            return cached[1], cached[2]
    try:
        document = read_config_json(path)
        revision = document.revision
        raw = dict(document)
    except (FileNotFoundError, OSError, ValueError):
        revision = _DEFAULT_REVISION
        raw = {}
    overrides = _validated_overrides(raw)
    with _CACHE_LOCK:
        _CACHE[path] = (key if key is not None else (0, 0), overrides, revision)
    return overrides, revision


def _read_overrides(path: Path) -> dict[str, Any]:
    return _read_document(path)[0]


def _spec_public(spec: SettingSpec) -> dict[str, Any]:
    return {
        "key": spec.key,
        "kind": "int" if spec.kind is int else "float",
        "default": spec.default,
        "min": spec.minimum,
        "max": spec.maximum,
        "unit": spec.unit,
        "group": spec.group,
        "label_en": spec.label_en,
        "label_zh": spec.label_zh,
        "description_en": spec.description_en,
        "description_zh": spec.description_zh,
    }


def snapshot(*, root: Path | None = None) -> dict[str, Any]:
    """Current effective values plus the document revision.

    The result is a plain dict so it can be JSON-serialized directly by the
    REST API and the slash command.
    """

    path = settings_path(root)
    overrides, revision = _read_document(path)
    return {
        "revision": revision,
        "path": str(path),
        "values": {
            key: overrides.get(key, spec.default) for key, spec in SETTING_SPECS.items()
        },
        "overridden": sorted(overrides),
        "defaults": {key: spec.default for key, spec in SETTING_SPECS.items()},
        "specs": {key: _spec_public(spec) for key, spec in SETTING_SPECS.items()},
    }


def get_setting(key: str, *, root: Path | None = None) -> Any:
    """Hot-reloading process-level accessor used by call/live-voice modules.

    Cached by ``(path, mtime_ns, size)``: unchanged files never re-parse,
    edited files are picked up on the very next call.
    """

    if key not in SETTING_KEYS:
        raise SettingsError(ERR_UNKNOWN_KEY, f"unknown setting key: {key}", key=key)
    overrides = _read_overrides(settings_path(root))
    return overrides.get(key, SETTING_SPECS[key].default)


def _conflict(exc: BaseException) -> SettingsError:
    return SettingsError(ERR_REVISION_CONFLICT, str(exc))


def _write(path: Path, payload: dict[str, Any], expected_revision: str | None) -> str:
    """Publish with revision optimistic locking, translating errors."""

    try:
        return write_config_json(path, payload, expected_revision=expected_revision)
    except ConfigConflictError as exc:
        raise _conflict(exc) from exc
    except ValueError as exc:
        message = str(exc)
        if "revision" in message.lower() or "changed" in message.lower():
            raise _conflict(exc) from exc
        raise SettingsError(ERR_VALUE_INVALID, message) from exc


def _current_revision(path: Path) -> str:
    try:
        return read_config_json(path).revision
    except (FileNotFoundError, OSError, ValueError):
        return _DEFAULT_REVISION


def _read_payload(path: Path) -> tuple[dict[str, Any], str]:
    try:
        document = read_config_json(path)
        return dict(document), document.revision
    except (FileNotFoundError, OSError, ValueError):
        return {}, _DEFAULT_REVISION


def apply_updates(
    updates: dict[str, Any],
    *,
    expected_revision: str | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    """Validate and atomically publish updates; return a fresh snapshot."""

    path = settings_path(root)
    payload, revision = _read_payload(path)
    if expected_revision is None:
        expected_revision = revision or None
    elif not expected_revision:
        # Caller explicitly pinned "no document yet"; require an absent file.
        expected_revision = None
        if path.exists():
            raise SettingsError(
                ERR_REVISION_CONFLICT,
                f"settings document unexpectedly exists at {path}",
            )
    for key in updates:
        if key not in SETTING_KEYS:
            raise SettingsError(ERR_UNKNOWN_KEY, f"unknown setting key: {key}", key=key)
    merged: dict[str, Any] = {}
    for key, value in updates.items():
        merged[key] = _check_bounds(key, _coerce(key, value))
    payload.update(merged)
    _check_constraints(payload)
    _write(path, payload, expected_revision)
    return snapshot(root=root)


def reset_settings(
    scope: str,
    target: str | None = None,
    *,
    expected_revision: str | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    """Reset one key, one group, or all overrides back to defaults."""

    scope = str(scope or "all").lower()
    if scope not in ("key", "group", "all"):
        raise SettingsError(
            ERR_VALUE_INVALID, f"reset scope must be key, group or all, got {scope}"
        )
    if scope == "all":
        if target is not None:
            raise SettingsError(
                ERR_VALUE_INVALID,
                f"reset scope 'all' takes no target, got {target!r}",
            )
        keys = list(SETTING_KEYS)
    elif scope == "key":
        if not target or target not in SETTING_KEYS:
            raise SettingsError(ERR_UNKNOWN_KEY, f"unknown setting key: {target}")
        keys = [target]
    else:
        if not target or target not in SETTING_GROUPS:
            raise SettingsError(ERR_UNKNOWN_KEY, f"unknown settings group: {target}")
        keys = [key for key, spec in SETTING_SPECS.items() if spec.group == target]
    # Validate the expected_revision format BEFORE the file-missing shortcut:
    # a malformed revision is a client bug and must be rejected even when
    # there is no document to conflict with.
    if expected_revision is not None and not _is_sha256_hex(expected_revision):
        raise SettingsError(
            ERR_REVISION_INVALID,
            "expected_revision must be a 64-char hex SHA-256 revision or None",
        )
    path = settings_path(root)
    if not path.exists():
        # Idempotent reset with no document: defaults are already in force.
        if expected_revision:
            raise SettingsError(
                ERR_REVISION_CONFLICT,
                f"settings document does not exist at {path}",
            )
        return snapshot(root=root)
    payload, revision = _read_payload(path)
    if expected_revision is None:
        expected_revision = revision or None
    elif not expected_revision:
        expected_revision = None
        if path.exists():
            raise SettingsError(
                ERR_REVISION_CONFLICT,
                f"settings document unexpectedly exists at {path}",
            )
    for key in keys:
        payload.pop(key, None)
    _check_constraints(payload)
    if not payload:
        # Nothing left to publish; deleting keeps the directory clean.
        try:
            delete_config_json(path, expected_revision=expected_revision)
        except FileNotFoundError:
            pass
        except ConfigConflictError as exc:
            raise _conflict(exc) from exc
        return snapshot(root=root)
    _write(path, payload, expected_revision)
    return snapshot(root=root)
