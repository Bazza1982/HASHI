"""Agent-scoped policy for the optional HERV3 final presentation check.

The policy is the single source of truth for four related facts: whether the
presentation check runs, which configured Provider/model performs it, the
user's structured style presets, and the user's own free-text style
instruction.  Version 1 files (``{"version": 1, "enabled": bool}``) stay
readable: every added field is optional and unset means "not chosen".
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from orchestrator.config_json import (
    new_config_json,
    read_config_json,
    write_config_json,
)


FINAL_STYLE_POLICY_VERSION = 2
DEFAULT_FINAL_STYLE_ENABLED = False

STYLE_MODEL_FOLLOW_MAIN = "follow_main"
STYLE_MODEL_FIXED = "fixed"
STYLE_MODEL_MODES = frozenset({STYLE_MODEL_FOLLOW_MAIN, STYLE_MODEL_FIXED})

# Structured presets. An empty value means "not chosen", so the policy adds no
# instruction of its own and the existing system/Persona requirements stand.
STYLE_LENGTHS = ("concise", "balanced", "detailed")
STYLE_DETAIL_MODES = ("outcome", "full")

MAX_CUSTOM_PROMPT_CHARS = 2000


class FinalStylePreferenceError(ValueError):
    """A style preference is not one of the supported values."""


@dataclass(frozen=True)
class FinalStyleModel:
    """The configured Provider/model that performs the presentation check."""

    mode: str = STYLE_MODEL_FOLLOW_MAIN
    engine: str = ""
    model: str = ""
    provider_id: str = ""

    def __post_init__(self) -> None:
        mode = str(self.mode or STYLE_MODEL_FOLLOW_MAIN).strip().casefold()
        if mode not in STYLE_MODEL_MODES:
            raise FinalStylePreferenceError(
                f"unknown final style model mode: {self.mode!r}"
            )
        engine = str(self.engine or "").strip()
        model = str(self.model or "").strip()
        provider_id = str(self.provider_id or "").strip()
        if mode == STYLE_MODEL_FIXED and not model:
            raise FinalStylePreferenceError(
                "a fixed final style model needs an exact model name"
            )
        if mode == STYLE_MODEL_FOLLOW_MAIN:
            engine, model, provider_id = "", "", ""
        object.__setattr__(self, "mode", mode)
        object.__setattr__(self, "engine", engine)
        object.__setattr__(self, "model", model)
        object.__setattr__(self, "provider_id", provider_id)

    @property
    def is_fixed(self) -> bool:
        return self.mode == STYLE_MODEL_FIXED and bool(self.model)

    @property
    def identity(self) -> str:
        """A stable, human-readable identity for menus and logs."""

        if not self.is_fixed:
            return STYLE_MODEL_FOLLOW_MAIN
        return f"{self.engine or self.provider_id or 'provider'}:{self.model}"


FOLLOW_MAIN = FinalStyleModel()


@dataclass(frozen=True)
class FinalStyleSettings:
    """The effective presentation policy for one Agent."""

    enabled: bool = DEFAULT_FINAL_STYLE_ENABLED
    source: str = "functional default"
    model: FinalStyleModel = FOLLOW_MAIN
    length: str = ""
    detail: str = ""
    custom_prompt: str = ""

    @property
    def has_preferences(self) -> bool:
        return bool(self.length or self.detail or self.custom_prompt)


DISABLED = FinalStyleSettings()


def preferences_path(runtime: Any) -> Path:
    workspace = getattr(runtime, "workspace_dir", None)
    if workspace is None:
        workspace = getattr(getattr(runtime, "config", None), "workspace_dir", ".")
    return Path(workspace) / "state" / "final_style.json"


def _read_payload(path: Path, *, strict: bool) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        payload = read_config_json(path)
    except Exception:  # noqa: BLE001 - a corrupt file must not stop a turn
        if strict:
            raise
        return {}
    return dict(payload) if isinstance(payload, Mapping) else {}


def _configured_section(runtime: Any) -> Mapping[str, Any] | None:
    extra = getattr(getattr(runtime, "config", None), "extra", {}) or {}
    if not isinstance(extra, Mapping):
        return None
    raw = extra.get("final_style")
    return raw if isinstance(raw, Mapping) else None


def _configured_enabled(runtime: Any) -> bool | None:
    extra = getattr(getattr(runtime, "config", None), "extra", {}) or {}
    if not isinstance(extra, Mapping):
        return None
    configured = _configured_section(runtime)
    if configured is not None and isinstance(configured.get("enabled"), bool):
        return bool(configured["enabled"])
    raw = extra.get("final_style")
    if isinstance(raw, bool):
        return raw
    legacy = extra.get("final_style_enabled")
    return bool(legacy) if isinstance(legacy, bool) else None


def _model_from_mapping(raw: Any) -> FinalStyleModel:
    if isinstance(raw, Mapping):
        mode = str(raw.get("mode") or "").strip().casefold()
        if not mode:
            mode = STYLE_MODEL_FIXED if raw.get("model") else STYLE_MODEL_FOLLOW_MAIN
        try:
            return FinalStyleModel(
                mode=mode,
                engine=str(raw.get("engine") or ""),
                model=str(raw.get("model") or ""),
                provider_id=str(raw.get("provider_id") or ""),
            )
        except FinalStylePreferenceError:
            return FOLLOW_MAIN
    if isinstance(raw, str):
        value = raw.strip()
        if not value or value.casefold() in {"follow", "follow_main", "main"}:
            return FOLLOW_MAIN
        engine, _, model = value.partition(":")
        try:
            return FinalStyleModel(
                mode=STYLE_MODEL_FIXED, engine=engine, model=model or engine
            )
        except FinalStylePreferenceError:
            return FOLLOW_MAIN
    return FOLLOW_MAIN


def _preset(value: Any, allowed: tuple[str, ...]) -> str:
    text = str(value or "").strip().casefold()
    return text if text in allowed else ""


def _prompt(value: Any) -> str:
    text = str(value or "").strip()
    return text[:MAX_CUSTOM_PROMPT_CHARS]


def read_settings(
    runtime: Any,
    *,
    default: bool = DEFAULT_FINAL_STYLE_ENABLED,
    strict: bool = False,
) -> FinalStyleSettings:
    """Read the effective settings without creating or rewriting state."""

    payload = _read_payload(preferences_path(runtime), strict=strict)
    configured = _configured_section(runtime) or {}

    if isinstance(payload.get("enabled"), bool):
        enabled = bool(payload["enabled"])
        source = "persisted override"
    else:
        configured_enabled = _configured_enabled(runtime)
        if configured_enabled is not None:
            enabled = configured_enabled
            source = "config default"
        else:
            enabled = bool(default)
            source = "functional default"

    model_raw = payload.get("model")
    if model_raw is None:
        model_raw = configured.get("model")
    if model_raw is None and configured.get("engine") and configured.get("model"):
        model_raw = {
            "engine": configured.get("engine"),
            "model": configured.get("model"),
            "provider_id": configured.get("provider_id"),
        }

    length = _preset(payload.get("length"), STYLE_LENGTHS) or _preset(
        configured.get("length"), STYLE_LENGTHS
    )
    detail = _preset(payload.get("detail"), STYLE_DETAIL_MODES) or _preset(
        configured.get("detail"), STYLE_DETAIL_MODES
    )
    prompt = _prompt(payload.get("prompt")) or _prompt(
        configured.get("prompt") or configured.get("prompt_text")
    )

    return FinalStyleSettings(
        enabled=enabled,
        source=source,
        model=_model_from_mapping(model_raw),
        length=length,
        detail=detail,
        custom_prompt=prompt,
    )


def get_policy(
    runtime: Any,
    *,
    default: bool = DEFAULT_FINAL_STYLE_ENABLED,
    strict: bool = False,
) -> FinalStyleSettings:
    """Backwards-compatible alias for :func:`read_settings`."""

    return read_settings(runtime, default=default, strict=strict)


def get_enabled(
    runtime: Any,
    *,
    default: bool = DEFAULT_FINAL_STYLE_ENABLED,
) -> bool:
    return read_settings(runtime, default=default).enabled


def _write(runtime: Any, changes: Mapping[str, Any]) -> Path:
    """Apply one partial update to the workspace override."""

    path = preferences_path(runtime)
    payload = _read_payload(path, strict=True)
    for key, value in changes.items():
        if value is None:
            payload.pop(key, None)
        else:
            payload[key] = value
    payload["version"] = FINAL_STYLE_POLICY_VERSION
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        payload = new_config_json(path, payload)
    write_config_json(path, payload)
    return path


def set_enabled(runtime: Any, enabled: bool) -> Path:
    """Persist the on/off switch without disturbing the other preferences."""

    return _write(runtime, {"enabled": bool(enabled)})


def set_model(runtime: Any, model: FinalStyleModel | None) -> Path:
    choice = model or FOLLOW_MAIN
    if not choice.is_fixed:
        return _write(runtime, {"model": {"mode": STYLE_MODEL_FOLLOW_MAIN}})
    return _write(
        runtime,
        {
            "model": {
                "mode": STYLE_MODEL_FIXED,
                "engine": choice.engine,
                "model": choice.model,
                "provider_id": choice.provider_id,
            }
        },
    )


def set_length(runtime: Any, length: str | None) -> Path:
    value = _preset(length, STYLE_LENGTHS)
    if length not in (None, "") and not value:
        raise FinalStylePreferenceError(
            f"unknown style length: {length!r}; expected one of {STYLE_LENGTHS}"
        )
    return _write(runtime, {"length": value or None})


def set_detail(runtime: Any, detail: str | None) -> Path:
    value = _preset(detail, STYLE_DETAIL_MODES)
    if detail not in (None, "") and not value:
        raise FinalStylePreferenceError(
            f"unknown detail policy: {detail!r}; expected one of {STYLE_DETAIL_MODES}"
        )
    return _write(runtime, {"detail": value or None})


def set_custom_prompt(runtime: Any, prompt: str | None) -> Path:
    text = _prompt(prompt)
    return _write(runtime, {"prompt": text or None})


def reset_preferences(runtime: Any) -> Path:
    """Clear the model choice and the style preferences, keep the switch."""

    return _write(runtime, {"model": None, "length": None, "detail": None, "prompt": None})


def style_guidance(settings: FinalStyleSettings) -> tuple[str, ...]:
    """Render the user's preferences as model-facing presentation rules.

    These rules govern expression only. They are handed to the presentation
    check as the user's own standard, and every existing guard about facts,
    risks, blockers and delivered work still outranks them.
    """

    lines: list[str] = []
    if settings.length == "concise":
        lines.append(
            "Length: keep the answer to a few short sentences unless the user "
            "asked for more."
        )
    elif settings.length == "balanced":
        lines.append(
            "Length: match what the user asked for; answer a short question "
            "shortly and a broad request fully."
        )
    elif settings.length == "detailed":
        lines.append(
            "Length: give the complete answer the request needs, with the "
            "detail the user asked for."
        )
    if settings.detail == "outcome":
        lines.append(
            "Report the outcome: what was done, what was found, what is "
            "blocked, what comes next. Leave out implementation trivia such as "
            "file paths, line numbers, test counts, tool names and hashes "
            "unless the user asked for them."
        )
    elif settings.detail == "full":
        lines.append(
            "Keep the technical detail: name the files, commands, numbers and "
            "evidence the user may want to check."
        )
    if settings.custom_prompt:
        lines.append(
            "The user's own style instruction, which outranks the presets "
            "above for expression only: " + settings.custom_prompt
        )
    return tuple(lines)
# HASHI-Fingerprint: hfp_726c5e2b88d14d2c80e92fae8d65239c
