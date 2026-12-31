import asyncio
import hashlib
import inspect
import json
import logging
import os
import sys
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import replace
from contextlib import contextmanager
from contextvars import ContextVar

_STRICT_SETTINGS_SAVE = ContextVar("hashi_strict_settings_save", default=False)
from pathlib import Path
from typing import Any, Optional

from orchestrator.backend_switch_result import BackendSwitchResult
from orchestrator.lifecycle_timing import span
from orchestrator.config_json import ConfigConflictError, ConfigDurabilityError
from orchestrator.operation_failures import OperationFailed, OperationRejected, operation_failure

from adapters.timeout_policy import (
    HARD_TIMEOUT_KEY,
    IDLE_TIMEOUT_KEY,
    LEGACY_TIMEOUT_KEY,
    TIMEOUT_POLICY_META_KEY,
    TimeoutPolicySnapshot,
    apply_timeout_layers,
    timeout_policy_snapshot,
)
from orchestrator.backend_timeout import (
    clear_timeout_override,
    read_timeout_override,
    set_timeout_override,
)
from orchestrator.config import (
    DEFAULT_AGENT_MODE,
    RETIRED_AGENT_MODES,
    SESSION_MODE_BACKENDS,
    SUPPORTED_AGENT_MODES,
    AgentConfig,
    FlexibleAgentConfig,
    GlobalConfig,
    default_global_tools_config,
)
from orchestrator.flexible_backend_registry import (
    HER_V2_ENGINE,
    PROVIDER_ONLY_ENGINE_IDS,
    canonical_backend_engine,
    canonical_model_provider,
    get_backend_entry,
    get_default_model,
    get_secret_lookup_order,
    is_codex_engine,
    is_selectable_backend,
    public_backend_engine,
)
from orchestrator.her_v2.config import HERv2Config
from orchestrator.her_v2.v3_config import (
    HER_V3_CONFIGURATION_STATE_KEY,
    HERv3ModelTarget,
    apply_target_to_profile,
    apply_v3_target,
    build_v3_provider_options,
    resolve_v3_target,
)
from orchestrator.her_v2.models import Route
from orchestrator.her_v2.privacy_gate import (
    PrivacyGateError,
    configured_filter_python,
    configured_filter_script,
)
from orchestrator.her_v2.runtime_configuration import (
    HER_V2_CONFIGURATION_DRAFT_STATE_KEY,
    HER_V2_CONFIGURATION_PRESETS_STATE_KEY,
    HER_V2_CONFIGURATION_STATE_KEY,
    HERv2RuntimeConfiguration,
    ProviderModelTarget,
    apply_her_v2_runtime_configuration,
    build_her_v2_provider_options,
    resolve_her_v2_configuration,
    select_her_v2_hybrid,
    select_her_v2_provider,
    set_her_v2_fallback,
    set_her_v2_route_model_slot,
    set_her_v2_route_reasoning,
    set_her_v2_route_target,
    set_her_v2_slot_model,
)
from orchestrator.privacy_levels import (
    PrivacyLevel,
    PrivacyPolicyError,
    parse_privacy_level,
    require_backend_compatibility,
    require_herv3_provider_compatibility,
    require_level_available,
)
from orchestrator.endpoint_identity import scope_from_config
from orchestrator.runtime_effort_options import (
    get_available_efforts as runtime_available_efforts, model_is_allowed,
)
from orchestrator.workspace_state import WorkspaceStateStore
from orchestrator import workzone as workzone_module

HER_HABIT_MEDITATION_STATE_KEY = "her_habit_meditation"
AGENT_MODE_POLICY_VERSION_STATE_KEY = "agent_mode_policy_version"
CURRENT_AGENT_MODE_POLICY_VERSION = 1


def _additional_access_roots_from_environment() -> tuple[Path, ...]:
    """Return explicitly granted filesystem roots for portable/host access."""

    configured = str(os.environ.get("HASHI_ADDITIONAL_ACCESS_ROOTS") or "").strip()
    if not configured:
        return ()
    roots: list[Path] = []
    for value in configured.split(os.pathsep):
        value = value.strip()
        if not value:
            continue
        root = Path(value).expanduser().resolve()
        if root.is_dir() and root not in roots:
            roots.append(root)
    return tuple(roots)


class FlexibleBackendManager:
    def __init__(self, config: FlexibleAgentConfig, global_config: GlobalConfig, secrets: dict):
        self.config = config
        self.global_config = global_config
        self.secrets = secrets
        self.logger = logging.getLogger(f"BackendMgr.{config.name}")
        self.current_backend = None
        self.runtime = None
        self.state_file = self.config.workspace_dir / "state.json"
        self.state_store = WorkspaceStateStore(self.config.workspace_dir)
        self._agents_json_global = self._load_agents_json_global()
        self._load_state()

    def _load_agents_json_global(self) -> dict | None:
        """Load the 'global' section from agents.json for default_tools etc."""
        try:
            cfg_path = getattr(self.global_config, 'config_path', None)
            if cfg_path and Path(cfg_path).exists():
                # ConfigManager accepts the UTF-8 BOM used by the live
                # agents.json. Keep this secondary read consistent; otherwise
                # global default_tools silently disappear after agent startup.
                raw = json.loads(Path(cfg_path).read_text(encoding="utf-8-sig"))
                global_raw = raw.get("global", {})
                return global_raw if isinstance(global_raw, dict) else None
        except Exception:
            # A broken secondary read must not turn the open-by-default policy
            # into a fail-open configuration load. ConfigManager normally
            # rejects the same file before a Worker reaches this boundary.
            return None
        return {}

    @staticmethod
    def _mode_for_backend(requested: str | None, engine: str | None) -> str:
        mode = str(requested or DEFAULT_AGENT_MODE).strip().lower()
        if mode not in SUPPORTED_AGENT_MODES:
            mode = DEFAULT_AGENT_MODE
        if (
            mode == "fixed"
            and canonical_backend_engine(engine) not in SESSION_MODE_BACKENDS
        ):
            return "flex"
        return mode

    def _load_state(self):
        self._active_model_override = None
        self._her_v3_configuration_override: dict[str, Any] | None = None
        self._her_v2_configuration_override: dict[str, Any] | None = None
        self._her_v2_configuration_draft: dict[str, Any] | None = None
        self.agent_mode = self._mode_for_backend(
            self.config.default_mode,
            self.config.active_backend,
        )
        self.privacy_level = PrivacyLevel.PROVIDER_TRUST
        configured_backend = self.config.active_backend
        allowed_engines = {
            canonical_backend_engine(backend_cfg.get("engine"))
            for backend_cfg in self.config.allowed_backends
            if backend_cfg.get("engine")
        }
        # HERV3 effort is Provider reasoning.  Preserve the configured value;
        # its concrete Provider/model capability is validated by the runtime
        # once the main target has been resolved.
        for backend_cfg in self.config.allowed_backends:
            engine = canonical_backend_engine(backend_cfg.get("engine"))
            raw_effort = backend_cfg.get("effort")
            if engine == HER_V2_ENGINE and isinstance(raw_effort, str):
                backend_cfg["effort"] = {
                    "none": "off",
                    "zero": "off",
                }.get(raw_effort.strip().casefold(), raw_effort.strip().casefold())
        if self.state_file.exists():
            try:
                state, revision = self.state_store.read_for_repair()
                restore_backend_overrides = True
                state_needs_repair = False
                # A verified local connection change supersedes old persisted
                # backend overrides once, through this state owner.
                connection_revision = (self.config.extra or {}).get("connection_revision")
                if connection_revision and state.get("connection_revision") != connection_revision:
                    state["active_backend"] = configured_backend
                    for key in (
                        "active_model",
                        "active_provider",
                        HER_V3_CONFIGURATION_STATE_KEY,
                        HER_V2_CONFIGURATION_STATE_KEY,
                        HER_V2_CONFIGURATION_DRAFT_STATE_KEY,
                    ):
                        state.pop(key, None)
                    state["connection_revision"] = connection_revision
                    state_needs_repair = True
                # Check the pair before accepting a saved Engine. Otherwise an
                # allowed HERV3 Engine masks the Agent's standalone default.
                saved_target = state.get(HER_V3_CONFIGURATION_STATE_KEY)
                saved_engine = canonical_backend_engine(
                    state.get("active_backend", configured_backend)
                )
                if (
                    saved_engine == HER_V2_ENGINE
                    and isinstance(saved_target, dict)
                    and is_codex_engine(
                        saved_target.get("provider") or saved_target.get("engine")
                    )
                    and configured_backend in allowed_engines
                    and is_selectable_backend(configured_backend)
                ):
                    self.logger.warning(
                        "Discarding incompatible HERV3 Codex selection; "
                        "using configured backend %r and its default model.",
                        configured_backend,
                    )
                    state["active_backend"] = configured_backend
                    for key in (
                        HER_V3_CONFIGURATION_STATE_KEY,
                        "her_v3_last_model_preflight",
                        "active_model",
                        "active_provider",
                    ):
                        state.pop(key, None)
                    state_needs_repair = True
                if "active_backend" in state:
                    persisted_backend = canonical_backend_engine(state["active_backend"])
                    if (
                        persisted_backend in PROVIDER_ONLY_ENGINE_IDS
                        and HER_V2_ENGINE in allowed_engines
                    ):
                        state["active_provider"] = persisted_backend
                        persisted_backend = HER_V2_ENGINE
                    if persisted_backend in allowed_engines:
                        self.config.active_backend = persisted_backend
                        if state.get("active_backend") != persisted_backend:
                            state["active_backend"] = persisted_backend
                            state_needs_repair = True
                    else:
                        restore_backend_overrides = False
                        self.logger.warning(
                            "Ignoring persisted active backend %r because it is not "
                            "present in allowed_backends; using configured backend %r.",
                            state.get("active_backend"),
                            configured_backend,
                        )
                        state["active_backend"] = configured_backend
                        state_needs_repair = True
                        if "active_model" in state or "active_provider" in state:
                            state.pop("active_model", None)
                            state.pop("active_provider", None)
                self.agent_mode = self._mode_for_backend(
                    self.config.default_mode,
                    self.config.active_backend,
                )
                persisted_her_v2 = state.get(HER_V2_CONFIGURATION_STATE_KEY)
                if isinstance(persisted_her_v2, dict):
                    self._her_v2_configuration_override = dict(persisted_her_v2)
                persisted_her_v2_draft = state.get(
                    HER_V2_CONFIGURATION_DRAFT_STATE_KEY
                )
                if isinstance(persisted_her_v2_draft, dict):
                    self._her_v2_configuration_draft = dict(
                        persisted_her_v2_draft
                    )
                persisted_her_v3 = state.get(HER_V3_CONFIGURATION_STATE_KEY)
                if isinstance(persisted_her_v3, dict):
                    self._her_v3_configuration_override = dict(persisted_her_v3)
                if (
                    restore_backend_overrides
                    and self.config.active_backend != HER_V2_ENGINE
                    and "active_model" in state
                ):
                    self._active_model_override = state["active_model"]
                if restore_backend_overrides and self.config.active_backend == HER_V2_ENGINE:
                    legacy_provider = str(state.get("active_provider") or "").strip()
                    legacy_model = str(state.get("active_model") or "").strip()
                    if self._her_v2_configuration_override is None and legacy_provider:
                        try:
                            migrated = self.prepare_her_v2_provider(legacy_provider)
                            option = self._her_v2_provider_option(migrated.provider)
                            if (
                                legacy_model
                                and legacy_model != "role-configured"
                                and option
                                and legacy_model in option["models"]
                            ):
                                migrated = set_her_v2_slot_model(
                                    migrated,
                                    "fast",
                                    legacy_model,
                                    allowed_models=option["models"],
                                )
                                migrated = set_her_v2_slot_model(
                                    migrated,
                                    "pro",
                                    legacy_model,
                                    allowed_models=option["models"],
                                )
                            self._her_v2_configuration_override = migrated.to_dict()
                            state[HER_V2_CONFIGURATION_STATE_KEY] = migrated.to_dict()
                        except (TypeError, ValueError) as exc:
                            self.logger.warning(
                                "Ignoring legacy HER provider/model state during v2 migration: %s",
                                exc,
                            )
                    if "active_model" in state or "active_provider" in state:
                        state.pop("active_model", None)
                        state.pop("active_provider", None)
                        state_needs_repair = True
                if "agent_mode" in state:
                    persisted_mode = str(state["agent_mode"] or "").strip().lower()
                    if persisted_mode == "memory+":
                        # The lifecycle migration also enables the independent
                        # Memory+ flag once backend capabilities are available.
                        self.agent_mode = persisted_mode
                    elif persisted_mode in SUPPORTED_AGENT_MODES:
                        policy_version = self._agent_mode_policy_version(state)
                        migrate_legacy_flex = (
                            persisted_mode == "flex"
                            and policy_version < CURRENT_AGENT_MODE_POLICY_VERSION
                            and self._mode_for_backend(
                                self.config.default_mode,
                                self.config.active_backend,
                            )
                            == "fixed"
                        )
                        if migrate_legacy_flex:
                            persisted_mode = "fixed"
                            state["agent_mode"] = persisted_mode
                            state_needs_repair = True
                            self.logger.warning(
                                "Migrated legacy persisted flex mode to the fixed "
                                "product default; future explicit mode choices are "
                                "preserved by policy version %s.",
                                CURRENT_AGENT_MODE_POLICY_VERSION,
                            )
                        self.agent_mode = self._mode_for_backend(
                            persisted_mode,
                            self.config.active_backend,
                        )
                        if self.agent_mode != persisted_mode:
                            self.logger.warning(
                                "Persisted fixed mode is incompatible with stateless "
                                "backend %s; migrated to flex.",
                                self.config.active_backend,
                            )
                            state["agent_mode"] = self.agent_mode
                            state_needs_repair = True
                    else:
                        self.agent_mode = self._mode_for_backend(
                            self.config.default_mode,
                            self.config.active_backend,
                        )
                        category = (
                            "retired"
                            if persisted_mode in RETIRED_AGENT_MODES
                            else "unsupported"
                        )
                        self.logger.warning(
                            "Migrated %s persisted agent mode %r to %s; "
                            "mode-specific configuration blocks were preserved.",
                            category,
                            persisted_mode,
                            self.agent_mode,
                        )
                        state["agent_mode"] = self.agent_mode
                        state_needs_repair = True
                if (
                    self._agent_mode_policy_version(state)
                    < CURRENT_AGENT_MODE_POLICY_VERSION
                ):
                    # This marker distinguishes legacy persisted ``flex`` from
                    # an explicit choice made after Fixed became the product
                    # default.  It is written once and then carried by every
                    # normal state save.
                    state[AGENT_MODE_POLICY_VERSION_STATE_KEY] = (
                        CURRENT_AGENT_MODE_POLICY_VERSION
                    )
                    state_needs_repair = True
                if "privacy_level" in state:
                    try:
                        self.privacy_level = parse_privacy_level(state["privacy_level"])
                    except PrivacyPolicyError as exc:
                        self.logger.error(
                            "Ignoring invalid privacy_level in state.json: %s",
                            exc,
                        )
                backend_efforts = state.get("backend_efforts")
                if isinstance(backend_efforts, dict):
                    for backend_cfg in self.config.allowed_backends:
                        engine = backend_cfg.get("engine")
                        effort = backend_efforts.get(engine)
                        canonical_engine = canonical_backend_engine(engine)
                        if effort is None and canonical_engine == HER_V2_ENGINE:
                            effort = backend_efforts.get("her")
                        if isinstance(effort, str) and effort.strip():
                            raw_effort = effort.strip().lower()
                            normalized = (
                                {"none": "off", "zero": "off"}.get(
                                    raw_effort, raw_effort
                                )
                                if canonical_engine == HER_V2_ENGINE
                                else raw_effort
                            )
                            if canonical_engine == HER_V2_ENGINE:
                                target = self.get_her_v3_target()
                                repaired = self._supported_her_v3_effort(target, normalized)
                                if repaired != normalized:
                                    normalized = repaired
                                    self.logger.warning(
                                        "Repaired unsupported HERV3 effort %r for %s/%s to %r",
                                        raw_effort, target.provider, target.model, normalized,
                                    )
                            if normalized:
                                backend_cfg["effort"] = normalized
                            if canonical_engine == HER_V2_ENGINE and (
                                normalized != raw_effort
                                or "her" in backend_efforts
                                or backend_efforts.get(HER_V2_ENGINE) != normalized
                            ):
                                backend_efforts[HER_V2_ENGINE] = normalized
                                backend_efforts.pop("her", None)
                                state_needs_repair = True
                if state_needs_repair:
                    self.state_store.publish_repair(state, revision=revision)
            except ConfigConflictError:
                # Never start with a stale selection or overwrite a newer one.
                raise
            except Exception as e:
                self.logger.error(f"Failed to load state.json: {e}")

    def _read_state_dict(self) -> dict[str, Any]:
        if _STRICT_SETTINGS_SAVE.get():
            return self.state_store.read_strict()
        try:
            return self.state_store.read()
        except Exception as e:
            self.logger.error(f"Failed to read state.json: {e}")
        return {}

    @staticmethod
    def _agent_mode_policy_version(state: dict[str, Any]) -> int:
        try:
            return max(
                0,
                int(state.get(AGENT_MODE_POLICY_VERSION_STATE_KEY) or 0),
            )
        except (TypeError, ValueError):
            return 0

    def _apply_managed_state_fields(self, state: dict[str, Any]) -> None:
        state["active_backend"] = self.config.active_backend
        state["agent_mode"] = self.agent_mode
        state[AGENT_MODE_POLICY_VERSION_STATE_KEY] = max(
            self._agent_mode_policy_version(state),
            CURRENT_AGENT_MODE_POLICY_VERSION,
        )
        state["privacy_level"] = int(self.privacy_level)
        if (
            self.config.active_backend != HER_V2_ENGINE
            and getattr(self, "_active_model_override", None)
        ):
            state["active_model"] = self._active_model_override
        else:
            state.pop("active_model", None)
        state.pop("active_provider", None)
        backend_efforts = {
            backend_cfg["engine"]: backend_cfg["effort"]
            for backend_cfg in self.config.allowed_backends
            if backend_cfg.get("engine") and backend_cfg.get("effort")
        }
        if backend_efforts:
            state["backend_efforts"] = backend_efforts
        else:
            state.pop("backend_efforts", None)

    def _write_state_dict(self, state: dict[str, Any]) -> None:
        self._apply_managed_state_fields(state)
        try:
            self.state_store.replace(state)
        except Exception as e:
            if _STRICT_SETTINGS_SAVE.get():
                raise
            self.logger.error(f"Failed to save state.json: {e}")

    @contextmanager
    def strict_settings_save(self):
        """Propagate owner persistence failures for confirmed control operations."""
        token = _STRICT_SETTINGS_SAVE.set(True)
        try:
            yield
        finally:
            _STRICT_SETTINGS_SAVE.reset(token)

    def _save_state(
        self,
        active_model: str | None = None,
    ):
        if active_model is not None:
            self._active_model_override = active_model
        # Preserve state blocks owned by newer/optional features. This method is
        # called from the runtime event loop and is expected to stay serialized.
        self._write_state_dict(self._read_state_dict())

    def persist_state(
        self,
        active_model: str | None = None,
    ):
        self._save_state(active_model=active_model)

    def set_privacy_level(
        self,
        level: int | str | PrivacyLevel,
        *,
        expected_current_level: int | None = None,
    ) -> PrivacyLevel:
        parsed = require_level_available(level)
        require_backend_compatibility(self.config.active_backend, parsed)
        if parsed is PrivacyLevel.BASIC_REDACTION:
            try:
                configured_filter_python()
                configured_filter_script()
            except PrivacyGateError as exc:
                raise PrivacyPolicyError(str(exc)) from exc
            base = self._her_v3_base_config()
            target = resolve_v3_target(base, self._her_v3_configuration_override)
            effective = HERv2Config.from_mapping(apply_v3_target(base, target))
            for profile in effective.all_provider_profiles():
                require_herv3_provider_compatibility(profile.engine, parsed)

        def update_state(state: dict[str, Any]) -> dict[str, Any]:
            if expected_current_level is not None:
                persisted_level = parse_privacy_level(
                    state.get("privacy_level", self.privacy_level)
                )
                if persisted_level != expected_current_level:
                    raise PrivacyPolicyError(
                        "privacy setting changed; refresh before applying"
                    )
            self._apply_managed_state_fields(state)
            state["privacy_level"] = int(parsed)
            return state

        # A write failure may be post-commit. Keep the stricter in-memory
        # level and report uncertainty; never pretend a downgrade succeeded.
        try:
            self.state_store.update(update_state)
        except Exception:
            if parsed > self.privacy_level:
                self.privacy_level = parsed
                if self.current_backend is not None:
                    self.current_backend.privacy_level = parsed
            raise
        self.privacy_level = parsed
        if self.current_backend is not None:
            self.current_backend.privacy_level = parsed
        return parsed

    def get_state_snapshot(self) -> dict[str, Any]:
        state = self._read_state_dict()
        self._apply_managed_state_fields(state)
        return state

    def get_habit_meditation_override(self) -> bool | None:
        raw = self._read_state_dict().get(HER_HABIT_MEDITATION_STATE_KEY)
        if not isinstance(raw, dict) or not isinstance(raw.get("enabled"), bool):
            return None
        return bool(raw["enabled"])

    def set_habit_meditation_override(self, enabled: bool | None) -> None:
        """Persist an agent-local HER Habit switch and refresh the live adapter."""

        state = self._read_state_dict()
        if enabled is None:
            state.pop(HER_HABIT_MEDITATION_STATE_KEY, None)
        else:
            state[HER_HABIT_MEDITATION_STATE_KEY] = {
                "enabled": bool(enabled),
            }
        self._write_state_dict(state)
        self._refresh_current_habit_meditation_config()

    def _refresh_current_habit_meditation_config(self) -> None:
        backend = self.current_backend
        engine = str(
            getattr(getattr(backend, "config", None), "engine", "") or ""
        )
        if backend is None or engine != "her-v2":
            return
        provider = None
        backend_cfg_raw = self._select_backend_cfg(
            engine,
            target_model=getattr(backend.config, "model", None),
            target_provider=provider,
        )
        if backend_cfg_raw is None:
            raise ValueError(f"{engine} backend configuration is unavailable.")
        rebuilt = self._build_adapter_config(
            engine,
            backend_cfg_raw,
            target_model=getattr(backend.config, "model", None),
            target_provider=provider,
        )
        if backend.config.extra is None:
            backend.config.extra = {}
        for key in (
            "habit_meditation",
            "habit_meditation_enabled",
            "habit_learning_eligible",
        ):
            if key in rebuilt.extra:
                backend.config.extra[key] = rebuilt.extra[key]
            else:
                backend.config.extra.pop(key, None)

    def _timeout_override_for(self, engine: str) -> dict[str, int]:
        try:
            return read_timeout_override(self.state_store, engine)
        except ValueError as exc:
            self.logger.error(
                "Ignoring invalid persisted timeout override for %s: %s",
                engine,
                exc,
            )
            return {}

    @staticmethod
    def _unique_strings(values) -> list[str]:
        result: list[str] = []
        for value in values or []:
            text = str(value or "").strip()
            if text and text not in result:
                result.append(text)
        return result

    def _her_v2_backend_config(self) -> dict[str, Any] | None:
        return next(
            (
                backend
                for backend in self.config.allowed_backends
                if canonical_backend_engine(backend.get("engine")) == HER_V2_ENGINE
            ),
            None,
        )

    def _her_v2_base_config(self) -> dict[str, Any]:
        backend = self._her_v2_backend_config() or {}
        raw = backend.get("her_v2")
        if not isinstance(raw, dict):
            raise ValueError("HERv3 backend has no her_v2 provider configuration")
        return raw

    def _her_v3_base_config(self) -> dict[str, Any]:
        """Return the HERV3 source while keeping the storage key compatible."""

        return self._her_v2_base_config()

    def get_her_v3_provider_options(self) -> list[dict[str, Any]]:
        options = build_v3_provider_options(
            self.config.allowed_backends,
            self._her_provider_profiles(),
            resolve_v3_target(
                self._her_v3_base_config(),
                self._her_v3_configuration_override,
            ),
            allowed_providers=self._her_v3_base_config().get("v3_provider_allowlist"),
        )
        for option in options:
            if not option.get("available"):
                continue
            try:
                require_level_available(self.privacy_level)
                require_herv3_provider_compatibility(
                    str(option.get("engine") or ""),
                    self.privacy_level,
                )
            except PrivacyPolicyError as exc:
                option["available"] = False
                option["reason"] = str(exc)
        return options

    def _her_v3_provider_option(self, requested: str) -> dict[str, Any] | None:
        value = str(requested or "").strip().casefold()
        options = self.get_her_v3_provider_options()
        if value:
            # An exact Provider id always wins. Several Providers may share one
            # adapter engine, so an engine match is only a fallback for legacy
            # engine-only selections.
            for option in options:
                if value == str(option.get("provider_id") or "").strip().casefold():
                    return option
        return next(
            (
                option
                for option in options
                if value
                in {
                    str(option.get("name") or "").casefold(),
                    str(option.get("engine") or "").casefold(),
                    str(option.get("label") or "").casefold(),
                }
            ),
            None,
        )

    def _her_v3_provider_option_by_id(self, provider_id: str) -> dict[str, Any] | None:
        """Resolve one configured Provider by its exact id, never by adapter."""

        value = str(provider_id or "").strip().casefold()
        if not value:
            return None
        for option in self.get_her_v3_provider_options():
            if value == str(option.get("provider_id") or "").strip().casefold():
                return option
        return None

    def _her_v3_provider_option_for_target(
        self, target: Any
    ) -> dict[str, Any] | None:
        """Resolve the option a target selects.

        An identified target is exact: a Provider that merely shares the same
        adapter engine is a different Provider, not a substitute.  Only a
        legacy engine-only target keeps the adapter-level lookup.
        """

        provider_id = str(getattr(target, "provider_id", "") or "").strip()
        if provider_id:
            return self._her_v3_provider_option_by_id(provider_id)
        return self._her_v3_provider_option(str(getattr(target, "provider", "") or ""))

    def _validate_her_v3_target(self, target: HERv3ModelTarget) -> None:
        require_level_available(self.privacy_level)
        require_herv3_provider_compatibility(target.provider, self.privacy_level)
        option = self._her_v3_provider_option_for_target(target)
        if option is None or not option.get("available"):
            provider_id = str(getattr(target, "provider_id", "") or "").strip()
            if provider_id and option is None:
                raise ValueError(
                    f"HERV3 Provider {provider_id!r} is no longer configured; "
                    "select a Provider again"
                )
            raise ValueError(
                f"HERV3 Provider {target.provider!r} is unavailable on this instance"
            )
        if target.model not in option.get("models", []):
            raise ValueError(
                f"model {target.model!r} is not available from {target.provider!r}"
            )
        configured_engine = canonical_model_provider(
            str(option.get("engine") or "")
        )
        if canonical_model_provider(target.provider) != configured_engine:
            raise ValueError(
                f"HERV3 Provider {str(getattr(target, 'provider_id', '') or '')!r} "
                f"uses adapter {configured_engine!r}, not {target.provider!r}"
            )

    def _her_v3_saved_target(self) -> HERv3ModelTarget | None:
        """Resolve exactly what the user last saved; ``None`` when unreadable."""

        try:
            return resolve_v3_target(
                self._her_v3_base_config(),
                self._her_v3_configuration_override,
            )
        except (TypeError, ValueError):
            return None

    def get_her_v3_target(self) -> HERv3ModelTarget:
        override = self._her_v3_configuration_override
        try:
            target = resolve_v3_target(self._her_v3_base_config(), override)
            self._validate_her_v3_target(target)
            return target
        except (TypeError, ValueError) as exc:
            saved = self._her_v3_saved_target()
            provider_id = str(getattr(saved, "provider_id", "") or "").strip()
            if provider_id:
                # A saved selection keeps its identity when it can no longer
                # run: menus show that Provider, and every write or call
                # resolves the identity exactly and refuses by name. Switching
                # to another Provider here is what hid a deleted Provider.
                self.logger.warning(
                    "HERV3 saved Provider %r cannot be used: %s; "
                    "select a Provider again",
                    provider_id,
                    exc,
                )
                return saved
            if override is not None:
                self.logger.warning(
                    "Ignoring invalid persisted HERV3 model target: %s",
                    exc,
                )
                self._her_v3_configuration_override = None
                target = resolve_v3_target(self._her_v3_base_config())
                self._validate_her_v3_target(target)
                return target
            raise

    def _her_v3_runtime_projection(
        self,
        raw: Mapping[str, Any],
        target: HERv3ModelTarget,
    ) -> dict[str, Any]:
        """Write one target into the adapter config without losing identity.

        A saved selection whose Provider has been removed keeps its id in both
        lanes so the adapter refuses the call with an explanation. Normalising
        that projection would otherwise reject the id (it left the allowlist
        with its Provider) and the adapter would silently run on the first
        remaining Provider instead. The widened allowlist lives only in this
        throwaway projection; the stored configuration is untouched.
        """

        provider_id = str(getattr(target, "provider_id", "") or "").strip()
        if (
            not provider_id
            or self._her_v3_provider_option_by_id(provider_id) is not None
        ):
            return apply_v3_target(raw, target)
        projected = deepcopy(dict(raw))
        allowlist = projected.get("v3_provider_allowlist")
        if isinstance(allowlist, (list, tuple)):
            projected["v3_provider_allowlist"] = [*allowlist, provider_id]
        return apply_v3_target(projected, target)

    def prepare_her_v3_provider(self, provider: str) -> HERv3ModelTarget:
        option = self._her_v3_provider_option(provider)
        if option is None:
            raise ValueError(f"unknown HERV3 Provider: {provider}")
        if not option.get("available"):
            raise ValueError(str(option.get("reason") or "Provider is unavailable"))
        current = self.get_her_v3_target()
        models = list(option.get("models") or [])
        provider_id = str(option.get("provider_id") or "").strip() or None
        current_id = str(getattr(current, "provider_id", "") or "").strip()
        if current_id:
            # An identified selection only keeps its model for the same Provider.
            keeps_model = current_id == provider_id
        else:
            # Legacy engine-only selection keeps today's behaviour.
            keeps_model = option.get("engine") == current.provider
        if keeps_model and current.model in models:
            model = current.model
        else:
            model = str(
                option.get("pro_model")
                or option.get("fast_model")
                or next(iter(models), "")
            )
        target = HERv3ModelTarget(
            str(option["engine"]),
            model,
            provider_id=provider_id,
        )
        self._validate_her_v3_target(target)
        return target

    def prepare_her_v3_model(self, model: str) -> HERv3ModelTarget:
        current = self.get_her_v3_target()
        target = HERv3ModelTarget(
            current.provider,
            model,
            provider_id=getattr(current, "provider_id", None),
        )
        self._validate_her_v3_target(target)
        return target

    def get_her_v3_hli_endpoint(self, target: HERv3ModelTarget) -> str:
        """Resolve the inference endpoint without constructing a Provider or reading its key."""
        if target.provider != "hli-api":
            raise ValueError("Expected an HLI Provider")
        raw, _ = self._provider_call_config(
            target.provider, target_model=target.model, provider_id=target.provider_id,
        )
        config = self._build_adapter_config(
            target.provider, raw, target_model=target.model, apply_persisted_timeout=False,
            _permission_provider=True,
        )
        return scope_from_config({"extra": config.extra}, engine=target.provider)

    def get_her_v3_available_efforts(self, target: HERv3ModelTarget) -> list[str]:
        """Resolve settings and requests against the same serving Provider."""
        engine = canonical_backend_engine(target.provider)
        provider_id = target.provider_id or ""
        endpoint = ""
        if engine == "hli-api":
            try:
                endpoint = self.get_her_v3_hli_endpoint(target)
            except ValueError:
                pass  # The target validator owns details for unavailable Providers.
        return runtime_available_efforts(
            engine, target.model, allowed_backends=self.config.allowed_backends,
            provider=True, provider_id=provider_id, endpoint=endpoint,
        )

    def _supported_her_v3_effort(self, target: HERv3ModelTarget, raw: str | None) -> str:
        normalized = str(raw or "").strip().casefold()
        normalized = {"none": "off", "zero": "off"}.get(normalized, normalized)
        choices = self.get_her_v3_available_efforts(target)
        if normalized in choices:
            return normalized
        main = self._her_v3_base_config().get("main") or {}
        configured = str(main.get("reasoning") or "").strip().casefold()
        return configured if configured in choices else "high" if "high" in choices else next(iter(choices), "")

    def apply_her_v3_target(self, target: HERv3ModelTarget) -> None:
        """Persist one main target and refresh future turns immediately."""

        if self.config.active_backend != HER_V2_ENGINE:
            raise ValueError("HERV3 model settings are available only while HERV3 is active")
        self._validate_her_v3_target(target)
        effective = apply_v3_target(self._her_v3_base_config(), target)
        parsed = HERv2Config.from_mapping(effective)
        preflight: dict[str, Any] = {
            "status": "runtime_unavailable",
            "targets": [],
            "insufficient_targets": [],
        }
        if self.runtime is not None:
            from orchestrator.context_compaction import preflight_route_context_fit

            preflight = preflight_route_context_fit(
                self.runtime,
                target,
                targets=(target,),
            )
            insufficient = list(preflight.get("insufficient_targets") or [])
            if insufficient:
                item = insufficient[0]
                raise ValueError(
                    "Target model context is too small for this Session "
                    f"({target.provider}/{target.model}: "
                    f"{int(item.get('current_context_tokens') or 0):,} > "
                    f"{int(item.get('usable_input_tokens') or 0):,} tokens). "
                    "Pick a model with a larger context window, or start a new "
                    "Session with /new and switch there; the current Session "
                    "keeps its history."
                )
        serialized = target.to_dict()
        backend_config = next((row for row in self.config.allowed_backends
                               if canonical_backend_engine(row.get("engine")) == HER_V2_ENGINE), {})
        effort = self._supported_her_v3_effort(target, backend_config.get("effort"))

        def update_state(state: dict[str, Any]) -> dict[str, Any]:
            state[HER_V3_CONFIGURATION_STATE_KEY] = serialized
            state["her_v3_last_model_preflight"] = preflight
            for key in (
                HER_V2_CONFIGURATION_STATE_KEY,
                HER_V2_CONFIGURATION_DRAFT_STATE_KEY,
                HER_V2_CONFIGURATION_PRESETS_STATE_KEY,
            ):
                state.pop(key, None)
            self._apply_managed_state_fields(state)
            state.setdefault("backend_efforts", {})[HER_V2_ENGINE] = effort
            return state

        try:
            self.state_store.update(update_state)
        except Exception as exc:
            raise OSError(f"failed to persist HERV3 model target: {exc}") from exc
        self._her_v3_configuration_override = serialized
        self._her_v2_configuration_override = None
        self._her_v2_configuration_draft = None
        if effort:
            backend_config["effort"] = effort
        self._refresh_live_her_v2_configuration(effective, parsed)
        if self.current_backend is not None and effort:
            self.current_backend.effort = "zero" if effort == "off" else effort
            self.current_backend.config.extra["effort"] = effort

    def get_her_v2_provider_options(self) -> list[dict[str, Any]]:
        options = build_her_v2_provider_options(
            self.config.allowed_backends,
            self._her_provider_profiles(),
            self._her_v2_base_config(),
        )
        for option in options:
            if not option.get("available"):
                continue
            try:
                require_level_available(self.privacy_level)
                require_herv3_provider_compatibility(
                    str(option.get("engine") or ""),
                    self.privacy_level,
                )
            except PrivacyPolicyError as exc:
                option["available"] = False
                option["reason"] = str(exc)
        return options

    def _her_v2_provider_option(self, requested: str) -> dict[str, Any] | None:
        value = str(requested or "").strip().casefold()
        return next(
            (
                option
                for option in self.get_her_v2_provider_options()
                if value
                in {
                    str(option.get("name") or "").casefold(),
                    str(option.get("engine") or "").casefold(),
                    str(option.get("label") or "").casefold(),
                }
            ),
            None,
        )

    def get_her_v2_configuration(self) -> HERv2RuntimeConfiguration:
        try:
            selected = resolve_her_v2_configuration(
                self._her_v2_base_config(),
                self._her_v2_configuration_override,
            )
            selected = self._normalise_her_v2_target_providers(selected)
            self._validate_her_v2_selection(selected)
            return selected
        except (TypeError, ValueError) as exc:
            if self._her_v2_configuration_override is None:
                raise
            self.logger.warning(
                "Ignoring invalid persisted HERv3 runtime configuration: %s",
                exc,
            )
            self._her_v2_configuration_override = None
            fallback = resolve_her_v2_configuration(self._her_v2_base_config())
            fallback = self._normalise_her_v2_target_providers(fallback)
            self._validate_her_v2_selection(fallback)
            return fallback

    def get_her_v2_draft_configuration(
        self,
    ) -> HERv2RuntimeConfiguration | None:
        raw = self._her_v2_configuration_draft
        if not isinstance(raw, dict):
            return None
        try:
            selected = resolve_her_v2_configuration(
                self._her_v2_base_config(),
                raw,
            )
            selected = self._normalise_her_v2_target_providers(selected)
            self._validate_her_v2_selection(selected)
            return selected
        except (TypeError, ValueError) as exc:
            self.logger.warning(
                "Ignoring invalid persisted HERv3 configuration draft: %s",
                exc,
            )
            self._her_v2_configuration_draft = None
            return None

    def get_her_v2_edit_configuration(self) -> HERv2RuntimeConfiguration:
        return self.get_her_v2_draft_configuration() or self.get_her_v2_configuration()

    def has_her_v2_configuration_draft(self) -> bool:
        return self.get_her_v2_draft_configuration() is not None

    def _normalise_her_v2_target_providers(
        self,
        selected: HERv2RuntimeConfiguration,
    ) -> HERv2RuntimeConfiguration:
        def normalize(target: ProviderModelTarget) -> ProviderModelTarget:
            option = self._her_v2_provider_option(target.provider)
            if option is None:
                return target
            return ProviderModelTarget(str(option["engine"]), target.model)

        fast = normalize(selected.target_for_slot("fast"))
        pro = normalize(selected.target_for_slot("pro"))
        routes = {
            route: normalize(target)
            for route, target in selected.route_targets.items()
        }
        fallbacks = {
            int(level): {
                model_class: normalize(target)
                for model_class, target in targets.items()
            }
            for level, targets in selected.fallback_targets.items()
        }
        return replace(
            selected,
            fast_provider=fast.provider,
            fast_model=fast.model,
            pro_provider=pro.provider,
            pro_model=pro.model,
            route_targets=routes,
            fallback_targets=fallbacks,
        )

    def _validate_her_v2_selection(
        self,
        selected: HERv2RuntimeConfiguration,
    ) -> None:
        require_level_available(self.privacy_level)
        for target in selected.all_targets():
            require_herv3_provider_compatibility(target.provider, self.privacy_level)
            option = self._her_v2_provider_option(target.provider)
            if option is None or not option.get("available"):
                raise ValueError(
                    f"HERv3 provider {target.provider!r} is not configured on this instance"
                )
            if target.model not in option["models"]:
                raise ValueError(
                    f"model {target.model!r} is not allowed by configured provider {target.provider!r}"
                )

    def prepare_her_v2_provider(
        self,
        provider: str,
        *,
        current: HERv2RuntimeConfiguration | None = None,
    ) -> HERv2RuntimeConfiguration:
        option = self._her_v2_provider_option(provider)
        if option is None:
            raise ValueError(f"unknown HERv3 provider: {provider}")
        selected = current or self.get_her_v2_configuration()
        if (
            selected.routing_mode == "single"
            and option.get("engine") == selected.provider
        ):
            option = dict(option)
            models = option.get("models") or []
            if selected.fast_model in models:
                option["fast_model"] = selected.fast_model
            if selected.pro_model in models:
                option["pro_model"] = selected.pro_model
        return select_her_v2_provider(
            selected,
            option,
        )

    def prepare_her_v2_hybrid(
        self,
        *,
        current: HERv2RuntimeConfiguration | None = None,
    ) -> HERv2RuntimeConfiguration:
        return select_her_v2_hybrid(current or self.get_her_v2_configuration())

    def prepare_her_v2_model(
        self,
        slot: str,
        model: str,
        *,
        provider: str | None = None,
        current: HERv2RuntimeConfiguration | None = None,
    ) -> HERv2RuntimeConfiguration:
        selected = current or self.get_her_v2_configuration()
        requested_provider = (
            provider if provider else selected.target_for_slot(slot).provider
        )
        option = self._her_v2_provider_option(requested_provider)
        if option is None or not option.get("available"):
            raise ValueError(
                f"HERv3 provider {requested_provider!r} is not configured on this instance"
            )
        selected_provider = str(option["engine"])
        return set_her_v2_slot_model(
            selected,
            slot,
            model,
            provider=selected_provider,
            allowed_models=option["models"],
        )

    def prepare_her_v2_route_model_slot(
        self,
        route: str,
        slot: str,
        *,
        current: HERv2RuntimeConfiguration | None = None,
    ) -> HERv2RuntimeConfiguration:
        return set_her_v2_route_model_slot(
            current or self.get_her_v2_configuration(),
            route,
            slot,
        )

    def prepare_her_v2_route_reasoning(
        self,
        route: str,
        reasoning: str | None,
        *,
        current: HERv2RuntimeConfiguration | None = None,
    ) -> HERv2RuntimeConfiguration:
        return set_her_v2_route_reasoning(
            current or self.get_her_v2_configuration(),
            route,
            reasoning,
        )

    def prepare_her_v2_route_target(
        self,
        route: str,
        provider: str,
        model: str,
        *,
        current: HERv2RuntimeConfiguration | None = None,
    ) -> HERv2RuntimeConfiguration:
        option = self._her_v2_provider_option(provider)
        if option is None or not option.get("available"):
            raise ValueError(
                f"HERv3 provider {provider!r} is not configured on this instance"
            )
        selected_provider = str(option["engine"])
        return set_her_v2_route_target(
            current or self.get_her_v2_configuration(),
            route,
            provider=selected_provider,
            model=model,
            allowed_models=option["models"],
        )

    def prepare_her_v2_fallback(
        self,
        *,
        enabled: bool | None = None,
        level: int | None = None,
        model_class: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        clear: bool = False,
        current: HERv2RuntimeConfiguration | None = None,
    ) -> HERv2RuntimeConfiguration:
        selected = current or self.get_her_v2_configuration()
        target = None
        if level is not None and not clear:
            option = self._her_v2_provider_option(str(provider or ""))
            if option is None or not option.get("available"):
                raise ValueError(
                    f"HERv3 provider {provider!r} is not configured on this instance"
                )
            requested_model = str(model or "").strip()
            if requested_model not in option["models"]:
                raise ValueError(
                    f"model {requested_model!r} is not allowed by configured "
                    f"provider {option['engine']!r}"
                )
            normalized_class = str(model_class or "").strip().casefold()
            slot = "fast" if normalized_class in {"light", "fast", "quick"} else "pro"
            primary = selected.target_for_slot(slot)
            selected_provider = str(option["engine"])
            if int(level) == 1 and selected_provider != primary.provider:
                raise ValueError("level 1 fallback must use the primary provider")
            if int(level) == 2 and selected_provider == primary.provider:
                raise ValueError("level 2 fallback must use another provider")
            target = ProviderModelTarget(selected_provider, requested_model)
        candidate = set_her_v2_fallback(
            selected,
            enabled=enabled,
            level=level,
            model_class=model_class,
            target=target,
            clear=clear,
        )
        candidate = self._normalise_her_v2_target_providers(candidate)
        self._validate_her_v2_selection(candidate)
        return candidate

    def _effective_her_v2_config(
        self,
        selected: HERv2RuntimeConfiguration | None = None,
    ) -> dict[str, Any]:
        return apply_her_v2_runtime_configuration(
            self._her_v2_base_config(),
            selected or self.get_her_v2_configuration(),
        )

    def apply_her_v2_configuration(
        self,
        selected: HERv2RuntimeConfiguration,
    ) -> None:
        from orchestrator.supervision_control import write_denial

        reason = write_denial(self.global_config, "model.modify")
        if reason:
            raise ValueError(
                "the administrator's control policy locks model configuration on this "
                f"instance ({reason})"
            )
        if self.config.active_backend != HER_V2_ENGINE:
            raise ValueError("HERv3 configuration is available only while HERv3 is active")
        selected = self._normalise_her_v2_target_providers(selected)
        self._validate_her_v2_selection(selected)

        current = self.get_her_v2_configuration()
        current_route = current.to_dict()
        selected_route = selected.to_dict()
        for payload in (current_route, selected_route):
            payload.pop("routing_revision", None)
            payload.pop("capability_revision", None)
            payload.pop("pricing_revision", None)
        next_revision = current.routing_revision + (
            1 if selected_route != current_route else 0
        )
        selected = replace(
            selected,
            routing_revision=next_revision,
            capability_revision=current.capability_revision,
            pricing_revision=current.pricing_revision,
        )

        changed_targets = []
        for route in Route:
            old_target = current.target_for_route(route)
            new_target = selected.target_for_route(route)
            if new_target != old_target and new_target not in changed_targets:
                changed_targets.append(new_target)
        for new_target in selected.all_targets():
            if (
                new_target not in current.all_targets()
                and new_target not in changed_targets
            ):
                changed_targets.append(new_target)

        preflight: dict[str, Any] = {
            "status": "not_required" if not changed_targets else "runtime_unavailable",
            "targets": [],
            "insufficient_targets": [],
        }
        if self.runtime is not None and changed_targets:
            from orchestrator.context_compaction import preflight_route_context_fit

            preflight = preflight_route_context_fit(
                self.runtime,
                selected,
                targets=changed_targets,
            )
            insufficient = list(preflight.get("insufficient_targets") or [])
            if insufficient:
                target = insufficient[0]
                raise ValueError(
                    "Target model context is too small for the settled Session "
                    f"({target.get('provider')}/{target.get('model')}: "
                    f"{int(target.get('current_context_tokens') or 0):,} > "
                    f"{int(target.get('usable_input_tokens') or 0):,} tokens). "
                    "Pick a model with a larger context window, or start a new "
                    "Session with /new and switch there; the current Session "
                    "keeps its history."
                )

        # Legacy route choices remain persisted compatibility data. They must
        # not rewrite HERV3's configured main or auxiliary target for live
        # turns: the adapter rebuilt after restart uses the v3 target and base
        # configuration, not the retired route matrix.
        legacy_effective = self._effective_her_v2_config(selected)
        legacy_parsed = HERv2Config.from_mapping(legacy_effective)
        effective = apply_v3_target(self._her_v3_base_config(), self.get_her_v3_target())
        warnings = list(effective.get("migration_warnings") or ())
        for warning in legacy_parsed.migration_warnings:
            if warning not in warnings:
                warnings.append(warning)
        effective["migration_warnings"] = tuple(warnings)
        parsed = HERv2Config.from_mapping(effective)
        serialized = selected.to_dict()
        draft = self.get_her_v2_draft_configuration()

        def update_state(state: dict[str, Any]) -> dict[str, Any]:
            state[HER_V2_CONFIGURATION_STATE_KEY] = serialized
            state["her_v2_last_route_preflight"] = preflight
            presets = state.get(HER_V2_CONFIGURATION_PRESETS_STATE_KEY)
            presets = dict(presets) if isinstance(presets, dict) else {}
            presets[current.routing_mode] = current.to_dict()
            if draft is not None:
                presets[draft.routing_mode] = draft.to_dict()
            presets[selected.routing_mode] = serialized
            state[HER_V2_CONFIGURATION_PRESETS_STATE_KEY] = presets
            state.pop(HER_V2_CONFIGURATION_DRAFT_STATE_KEY, None)
            self._apply_managed_state_fields(state)
            state.pop("active_model", None)
            state.pop("active_provider", None)
            return state

        try:
            self.state_store.update(update_state)
        except Exception as exc:
            raise OSError(f"failed to persist HERv3 configuration: {exc}") from exc
        self._active_model_override = None
        self._her_v2_configuration_override = serialized
        self._her_v2_configuration_draft = None

        self._refresh_live_her_v2_configuration(effective, parsed)

    def _refresh_live_her_v2_configuration(
        self,
        effective: dict[str, Any],
        parsed: HERv2Config,
    ) -> None:
        """Refresh only future turns; each in-flight runtime owns its snapshot."""

        backend = self.current_backend
        backend_engine = str(
            getattr(getattr(backend, "config", None), "engine", "") or ""
        )
        if backend is not None and backend_engine == HER_V2_ENGINE:
            extra = dict(getattr(backend.config, "extra", None) or {})
            extra["her_v2"] = effective
            backend.config.extra = extra
            if hasattr(backend, "_v2_config"):
                backend._v2_config = parsed

    def stage_her_v2_configuration(
        self,
        selected: HERv2RuntimeConfiguration,
    ) -> HERv2RuntimeConfiguration:
        if self.config.active_backend != HER_V2_ENGINE:
            raise ValueError(
                "HERv3 configuration is available only while HERv3 is active"
            )
        selected = self._normalise_her_v2_target_providers(selected)
        self._validate_her_v2_selection(selected)
        HERv2Config.from_mapping(self._effective_her_v2_config(selected))
        serialized = selected.to_dict()

        def update_state(state: dict[str, Any]) -> dict[str, Any]:
            state[HER_V2_CONFIGURATION_DRAFT_STATE_KEY] = serialized
            self._apply_managed_state_fields(state)
            return state

        try:
            self.state_store.update(update_state)
        except Exception as exc:
            raise OSError(f"failed to persist HERv3 configuration draft: {exc}") from exc
        self._her_v2_configuration_draft = serialized
        return selected

    def begin_her_v2_hybrid_draft(self) -> HERv2RuntimeConfiguration:
        if self.config.active_backend != HER_V2_ENGINE:
            raise ValueError(
                "HERv3 configuration is available only while HERv3 is active"
            )
        existing = self.get_her_v2_draft_configuration()
        if existing is not None and existing.routing_mode == "hybrid":
            return existing
        current = self.get_her_v2_configuration()
        state = self._read_state_dict()
        presets = state.get(HER_V2_CONFIGURATION_PRESETS_STATE_KEY)
        preset = presets.get("hybrid") if isinstance(presets, dict) else None
        candidate: HERv2RuntimeConfiguration | None = None
        if isinstance(preset, dict):
            try:
                candidate = resolve_her_v2_configuration(
                    self._her_v2_base_config(),
                    preset,
                )
                candidate = self._normalise_her_v2_target_providers(candidate)
                candidate = select_her_v2_hybrid(candidate)
                self._validate_her_v2_selection(candidate)
            except (TypeError, ValueError) as exc:
                self.logger.warning(
                    "Ignoring invalid saved HERv3 Hybrid preset: %s",
                    exc,
                )
        if candidate is None:
            candidate = select_her_v2_hybrid(current)

        serialized = candidate.to_dict()

        def update_state(state: dict[str, Any]) -> dict[str, Any]:
            saved = state.get(HER_V2_CONFIGURATION_PRESETS_STATE_KEY)
            saved = dict(saved) if isinstance(saved, dict) else {}
            saved[current.routing_mode] = current.to_dict()
            state[HER_V2_CONFIGURATION_PRESETS_STATE_KEY] = saved
            state[HER_V2_CONFIGURATION_DRAFT_STATE_KEY] = serialized
            self._apply_managed_state_fields(state)
            return state

        try:
            self.state_store.update(update_state)
        except Exception as exc:
            raise OSError(f"failed to start HERv3 Hybrid draft: {exc}") from exc
        self._her_v2_configuration_draft = serialized
        return candidate

    def discard_her_v2_configuration_draft(self) -> None:
        def update_state(state: dict[str, Any]) -> dict[str, Any]:
            state.pop(HER_V2_CONFIGURATION_DRAFT_STATE_KEY, None)
            self._apply_managed_state_fields(state)
            return state

        try:
            self.state_store.update(update_state)
        except Exception as exc:
            raise OSError(f"failed to discard HERv3 configuration draft: {exc}") from exc
        self._her_v2_configuration_draft = None

    def apply_her_v2_configuration_draft(self) -> HERv2RuntimeConfiguration:
        selected = self.get_her_v2_draft_configuration()
        if selected is None:
            raise ValueError("there is no HERv3 configuration draft to apply")
        self.apply_her_v2_configuration(selected)
        return selected

    def _her_provider_profiles(self) -> dict[str, dict[str, Any]]:
        raw = getattr(self.global_config, "her_providers", None) or {}
        providers = raw.get("providers") if isinstance(raw, dict) else {}
        if not isinstance(providers, dict):
            return {}
        return {
            str(name).strip(): dict(profile)
            for name, profile in providers.items()
            if str(name).strip() and isinstance(profile, dict)
        }

    def _agent_permission_settings(self):
        """Read the one Agent setting without constructing any permission service."""
        raw = getattr(self.config, "permission_settings", None)
        present = getattr(self.config, "permission_settings_present", False) or raw is not None
        extra = dict(getattr(self.config, "extra", None) or {})
        if getattr(self.config, "permission_settings_conflict", False):
            raise ValueError("conflicting permission settings")
        if "permission_settings" in extra:
            if present:
                raise ValueError("conflicting permission settings")
            raw = extra.pop("permission_settings")
            present = True
        if not present:
            return None, extra
        if raw is None:
            raise ValueError("invalid permission settings")
        from orchestrator.permissions.models import PermissionSettings

        try:
            return PermissionSettings.from_mapping(raw), extra
        except (TypeError, ValueError) as exc:
            raise ValueError("invalid permission settings") from exc

    def permission_status(self):
        """Read fresh installed controls, retaining unmanaged compatibility paths."""
        settings, _ = self._agent_permission_settings()
        if settings is None or settings.requested_level.value == "L0":
            return None
        from orchestrator.permissions.backend_capabilities import BackendPermissionStatus

        backend = self.current_backend
        engine = str(getattr(getattr(backend, "config", None), "engine", "") or self.config.active_backend)
        state = "unmanaged" if backend is not None and canonical_backend_engine(engine) != HER_V2_ENGINE else "unavailable"
        reports = ()
        if state != "unmanaged":
            owner = getattr(getattr(self, "runtime", None), "permission_service_client", None)
            reader = getattr(owner, "actual_controls", None)
            if callable(reader):
                try:
                    reports = tuple(reader())
                    if reports:
                        state = "managed"
                except (OSError, ValueError):
                    reports = ()
        return BackendPermissionStatus(
            settings.requested_level, public_backend_engine(engine), state, reports,
        )

    def _build_adapter_config(
        self,
        engine: str,
        backend_cfg_raw: dict[str, Any],
        *,
        target_model: str | None = None,
        target_provider: str | None = None,
        apply_persisted_timeout: bool = True,
        _permission_provider: bool = False,
    ) -> AgentConfig:
        settings, agent_extra = self._agent_permission_settings()
        if "permission_settings" in backend_cfg_raw:
            raise ValueError("permission settings must belong to the Agent")
        # The user's third-party Engine remains selectable with an explicit
        # unmanaged coverage notice. Native HASHI tool paths cannot claim a
        # requested level until their trusted executor is installed.
        if (settings is not None and settings.requested_level.value != "L0"
                and (canonical_backend_engine(engine) == HER_V2_ENGINE or _permission_provider)):
            owner = getattr(getattr(self, "runtime", None), "permission_service_client", None)
            if owner is None or not owner.permits_native(engine, provider=_permission_provider):
                raise ValueError("requested permission controls are not yet available")
        backend_extra = dict(backend_cfg_raw)
        backend_extra.pop("engine", None)
        backend_extra.pop("model", None)
        backend_extra.pop("models", None)
        backend_extra.pop("default_model", None)
        backend_extra.pop("available_models", None)
        # Provider identity selects the endpoint and credential here; it is not
        # an adapter option and must not leak into the adapter's extras.
        backend_extra.pop("provider_id", None)
        backend_scope = backend_cfg_raw.get("access_scope", self.config.access_scope)
        backend_extra.pop("access_scope", None)
        extra = {**agent_extra, **backend_extra}
        if engine == HER_V2_ENGINE:
            raw_her_v2 = extra.get("her_v2")
            if isinstance(raw_her_v2, dict):
                try:
                    if target_provider:
                        if not str(target_model or "").strip():
                            raise ValueError(
                                "an exact HERV3 Provider target requires a model"
                            )
                        # A request-local target names the adapter; carry the
                        # Provider id when the active selection already resolved
                        # one for that adapter, so two same-engine Providers do
                        # not collapse back into the first one.
                        inherited_provider_id = None
                        try:
                            active_target = self.get_her_v3_target()
                        except (TypeError, ValueError):
                            active_target = None
                        if active_target is not None:
                            active_id = str(
                                getattr(active_target, "provider_id", "") or ""
                            ).strip()
                            if active_id and (
                                canonical_backend_engine(active_target.provider)
                                == canonical_backend_engine(target_provider)
                            ):
                                # An expired identity inherits too: the call
                                # then refuses by name instead of quietly
                                # running on another Provider.
                                inherited_provider_id = active_id
                        selected_target = HERv3ModelTarget(
                            provider=target_provider,
                            model=str(target_model),
                            provider_id=inherited_provider_id,
                        )
                        self._validate_her_v3_target(selected_target)
                        # This backend is request-local and authorised for one
                        # exact target. Do not retain an otherwise valid
                        # auxiliary profile that could execute a different
                        # Provider/model during the temporary HERV3 Turn.
                        raw_her_v2 = deepcopy(raw_her_v2)
                        # Both lanes describe the same temporary target, so the
                        # auxiliary lane cannot keep an id that no longer
                        # applies to the Provider being called.
                        raw_her_v2["auxiliary"] = apply_target_to_profile(
                            raw_her_v2.get("auxiliary"),
                            selected_target,
                        )
                    else:
                        selected_target = self.get_her_v3_target()
                    extra["her_v2"] = self._her_v3_runtime_projection(
                        raw_her_v2,
                        selected_target,
                    )
                except (TypeError, ValueError) as exc:
                    if target_provider:
                        raise
                    self.logger.warning(
                        "Ignoring invalid HERV3 model target while building adapter config: %s",
                        exc,
                    )
        habit_override = self.get_habit_meditation_override()
        if engine == "her-v2" and habit_override is not None:
            extra["habit_meditation_enabled"] = habit_override
        extra = apply_timeout_layers(
            extra,
            engine=engine,
            agent_extra=agent_extra,
            backend_extra=backend_extra,
            persisted_override=(
                self._timeout_override_for(engine)
                if apply_persisted_timeout
                else {}
            ),
        )
        resolved_model = target_model or backend_cfg_raw.get("default_model") or backend_cfg_raw.get("model")
        if not resolved_model and isinstance(backend_cfg_raw.get("models"), list):
            resolved_model = next(iter(backend_cfg_raw["models"]), None)
        if engine != HER_V2_ENGINE and "available_models" in backend_cfg_raw:
            if not model_is_allowed(engine, resolved_model, backend=backend_cfg_raw):
                raise ValueError(f"model {resolved_model!r} is not available for backend {engine!r}")
        return AgentConfig(
            name=self.config.name,
            engine=engine,
            workspace_dir=self.config.workspace_dir,
            system_md=self.config.system_md,
            model=resolved_model or "default",
            is_active=True,
            extra=extra,
            access_scope=backend_scope,
            project_root=self.config.project_root,
        )

    def _refresh_current_backend_timeout_config(self, engine: str) -> None:
        backend = self.current_backend
        if backend is None or getattr(getattr(backend, "config", None), "engine", None) != engine:
            return
        current_provider = None
        backend_cfg_raw = self._select_backend_cfg(
            engine,
            target_model=getattr(backend.config, "model", None),
            target_provider=current_provider,
        )
        if backend_cfg_raw is None:
            raise ValueError(f"Backend {engine} is not allowed for {self.config.name}.")
        rebuilt = self._build_adapter_config(
            engine,
            backend_cfg_raw,
            target_model=getattr(backend.config, "model", None),
            target_provider=current_provider,
        )
        if backend.config.extra is None:
            backend.config.extra = {}
        for key in (IDLE_TIMEOUT_KEY, HARD_TIMEOUT_KEY, LEGACY_TIMEOUT_KEY, TIMEOUT_POLICY_META_KEY):
            if key in rebuilt.extra:
                backend.config.extra[key] = rebuilt.extra[key]
            else:
                backend.config.extra.pop(key, None)
        backend._validate_timeout_configuration()

    def get_active_timeout_policy(self) -> TimeoutPolicySnapshot:
        if self.current_backend is None:
            raise RuntimeError("No active backend is initialized.")
        return timeout_policy_snapshot(self.current_backend)

    def set_active_timeout_override(
        self,
        *,
        idle_seconds: int,
    ) -> TimeoutPolicySnapshot:
        policy = self.get_active_timeout_policy()
        set_timeout_override(
            self.state_store,
            policy.engine,
            idle_seconds=idle_seconds,
        )
        self._save_state()
        self._refresh_current_backend_timeout_config(policy.engine)
        return self.get_active_timeout_policy()

    def clear_active_timeout_override(self) -> TimeoutPolicySnapshot:
        policy = self.get_active_timeout_policy()
        clear_timeout_override(self.state_store, policy.engine)
        self._save_state()
        self._refresh_current_backend_timeout_config(policy.engine)
        return self.get_active_timeout_policy()

    def _attach_runtime_context(self, adapter_cfg: AgentConfig) -> None:
        setattr(adapter_cfg, "_hashi_secrets", self.secrets)
        setattr(adapter_cfg, "_hashi_runtime", self.runtime)

    def _select_backend_cfg(
        self,
        engine: str,
        target_model: str | None = None,
        target_provider: str | None = None,
    ) -> dict | None:
        """Pick allowed backend entry for engine, preferring model/provider match.

        Provider-specific HERv3 routing is resolved by its dedicated runtime
        configuration before this generic backend selector is called.
        """
        candidates = self._backend_cfg_candidates(engine)
        if not candidates:
            return None
        model = str(target_model or "").strip()
        if not model:
            return candidates[0]

        for backend in candidates:
            matches = str(backend.get("model") or "").strip() == model
            if matches:
                return backend

        return candidates[0]

    def _backend_cfg_candidates(self, engine: str) -> list[dict]:
        engine = canonical_backend_engine(engine)
        return [
            backend
            for backend in self.config.allowed_backends
            if canonical_backend_engine(backend.get("engine")) == engine
        ]

    @staticmethod
    def _batch_credential_route(source: str, cfg: dict[str, Any]) -> str:
        # The selector identifies a config slot. Never persist the resolved key.
        model = str(cfg.get("model") or "").strip() if source == "agent" else ""
        secret_ref = str(cfg.get("api_key_secret") or cfg.get("secret") or "").strip()
        slot = json.dumps([model, secret_ref]).encode("utf-8")
        return f"{source}:{hashlib.sha256(slot).hexdigest()}"

    def _provider_call_config(
        self,
        engine: str,
        *,
        target_model: str | None,
        provider_id: str | None,
        credential_route: str | None = None,
    ) -> tuple[dict[str, Any], str]:
        named = bool(str(provider_id or "").strip())
        agent_cfg = None
        if not named:
            if credential_route is None:
                agent_cfg = self._select_backend_cfg(engine, target_model=target_model)
            elif not credential_route:
                candidates = self._backend_cfg_candidates(engine)
                if len(candidates) > 1:
                    raise ValueError("This batch predates account binding and has multiple "
                                     "possible Agent configurations.")
                agent_cfg = candidates[0] if candidates else None
            elif credential_route.startswith("agent:"):
                agent_cfg = next((
                    cfg for cfg in self._backend_cfg_candidates(engine)
                    if self._batch_credential_route("agent", cfg) == credential_route
                ), None)
                if agent_cfg is None:
                    raise ValueError("The Agent configuration used to submit this batch "
                                     "is no longer available.")

        cfg = agent_cfg or self._instance_provider_backend_cfg(
            engine, target_model=target_model, provider_id=provider_id
        )
        if not cfg:
            raise ValueError(f"Backend {engine} is not configured for {self.config.name}.")
        route = ""
        if engine == "openrouter-api":
            source = "provider" if named else ("agent" if agent_cfg else "instance")
            route = self._batch_credential_route(source, cfg)
        if credential_route and route != credential_route:
            raise ValueError("The Provider configuration used to submit this batch "
                             "is no longer available.")
        return cfg, route

    def _instance_provider_backend_cfg(
        self,
        engine: str,
        *,
        target_model: str | None,
        provider_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Build an internal call config from an instance-level HERV3 Provider.

        ``provider_id`` selects one configured Provider exactly. Without it the
        first Provider that uses the adapter is used, which is the historical
        behaviour and is only unambiguous while one Provider owns that adapter.
        """

        requested_id = str(provider_id or "").strip()
        option = self._her_v3_provider_option(requested_id or engine)
        if option is None or not option.get("available"):
            if requested_id:
                # A saved selection whose Provider disappeared must fail loudly
                # rather than quietly running on a different Provider.
                raise ValueError(
                    f"HERV3 Provider {requested_id!r} is no longer configured or "
                    "is unavailable; select a Provider again"
                )
            return None
        models = list(option.get("models") or [])
        if target_model and target_model not in models:
            return None
        profiles = self._her_provider_profiles()
        if requested_id:
            candidate = profiles.get(requested_id)
            if not isinstance(candidate, Mapping):
                raise ValueError(
                    f"HERV3 Provider {requested_id!r} is no longer configured; "
                    "select a Provider again"
                )
            candidate_engine = canonical_backend_engine(
                candidate.get("engine") or f"{requested_id}-api"
            )
            if candidate_engine != canonical_backend_engine(engine):
                raise ValueError(
                    f"HERV3 Provider {requested_id!r} uses adapter "
                    f"{candidate_engine!r}, not {canonical_backend_engine(engine)!r}"
                )
            profile: Mapping[str, Any] = candidate
        else:
            profile = next(
                (
                    raw
                    for name, raw in profiles.items()
                    if canonical_backend_engine(raw.get("engine") or f"{name}-api")
                    == canonical_backend_engine(engine)
                ),
                {},
            )
        result = dict(profile)
        result.update(
            {
                "engine": canonical_backend_engine(engine),
                "models": models,
                "default_model": (
                    target_model
                    or option.get("fast_model")
                    or option.get("pro_model")
                ),
            }
        )
        if requested_id:
            result["provider_id"] = requested_id
        return result

    def create_ephemeral_backend(
        self,
        engine: str,
        target_model: str | None = None,
        *,
        provider_id: str | None = None,
    ):
        return self._create_ephemeral_backend(
            engine,
            target_model=target_model,
            herv3_provider=False,
            provider_id=provider_id,
        )

    @staticmethod
    def _engine_supports_tool_free(engine: str) -> bool:
        """Return True when the adapter module declares tool-free prompt isolation."""

        canonical = canonical_backend_engine(engine)
        if not canonical or canonical in (HER_V2_ENGINE, "shadow"):
            return False
        try:
            from adapters.registry import get_backend_class

            backend_cls = get_backend_class(canonical)
            caps = getattr(
                __import__(
                    backend_cls.__module__,
                    fromlist=["HASHI_COMPACTION_CAPABILITIES"],
                ),
                "HASHI_COMPACTION_CAPABILITIES",
                {},
            )
            return bool(caps.get("prompt_isolation") and caps.get("tool_disablement"))
        except Exception:
            return False

    def tool_free_call_renderer(self, provider: str = "") -> tuple[Any, str, str] | None:
        """Resolve an instance-level tool-free ephemeral backend for /call.

        Used when an Agent's active backend is non-shadow (e.g. pure CLI) and
        has no HERV3 auxiliary lane configured, so /call opening & spoken
        judgment stay tool-free, isolated, and low-latency without requiring
        manual HERV3 rows in agents.json.

        ``provider`` pins the search to one configured instance Provider; the
        phone settings use that to honour an explicit renderer choice instead of
        silently substituting the instance default.
        """

        try:
            require_level_available(self.privacy_level)
        except PrivacyPolicyError:
            return None

        def _pick_model(engine: str, cfg: Mapping[str, Any]) -> str:
            for key in ("fast_model", "default_model", "model", "pro_model"):
                value = str(cfg.get(key) or "").strip()
                if value and value.casefold() != "role-configured":
                    return value
            models = cfg.get("models")
            if isinstance(models, list):
                for item in models:
                    value = str(item or "").strip()
                    if value and value.casefold() != "role-configured":
                        return value
            entry = get_backend_entry(engine)
            for candidate in (
                entry.get("fast_model"),
                get_default_model(engine),
                *(entry.get("models") or ()),
            ):
                value = str(candidate or "").strip()
                if value:
                    return value
            return ""

        def _try_build(engine: str, cfg: dict[str, Any], model: str):
            canonical = canonical_backend_engine(engine)
            if not model or not self._engine_supports_tool_free(canonical):
                return None
            try:
                require_backend_compatibility(canonical, self.privacy_level)
            except PrivacyPolicyError:
                return None
            if canonical == "openai-compatible-api" and not (
                cfg.get("chat_completions_url") or cfg.get("base_url")
            ):
                return None
            try:
                api_key, _slot_id = self._resolve_api_key_and_slot(canonical, cfg)
            except ValueError:
                return None
            explicit_secret = str(
                cfg.get("api_key_secret") or cfg.get("secret") or ""
            ).strip()
            secret_keys = get_backend_entry(canonical).get("secret_keys") or []
            if (
                explicit_secret
                or (secret_keys and canonical != "openai-compatible-api")
            ) and not api_key:
                return None
            try:
                adapter_cfg = self._build_adapter_config(
                    canonical,
                    cfg,
                    target_model=model,
                    apply_persisted_timeout=False,
                    _permission_provider=False,
                )
                self._attach_runtime_context(adapter_cfg)
                from adapters.registry import get_backend_class

                BackendClass = get_backend_class(canonical)
                backend = BackendClass(adapter_cfg, self.global_config, api_key)
                backend.privacy_level = self.privacy_level
                return backend, canonical, model
            except Exception as exc:
                self.logger.debug(
                    "Skipping tool-free /call fallback candidate %s (%s): %s",
                    canonical,
                    model,
                    exc,
                )
                return None

        # 1. Any tool-free API backend already present on this Agent.
        for row in (() if provider else self.config.allowed_backends):
            if not isinstance(row, Mapping):
                continue
            engine = canonical_backend_engine(row.get("engine"))
            if not self._engine_supports_tool_free(engine):
                continue
            cfg = dict(row)
            built = _try_build(engine, cfg, _pick_model(engine, cfg))
            if built is not None:
                return built

        # 2. Instance-level configured Providers (her_providers.json).
        for provider_id, profile in self._her_provider_profiles().items():
            if provider and provider_id != provider:
                continue
            if str(profile.get("status") or "stable").strip().casefold() == "disabled":
                continue
            raw_engine = str(
                profile.get("engine")
                or (provider_id if provider_id.endswith("-api") else f"{provider_id}-api")
            ).strip()
            engine = canonical_model_provider(raw_engine)
            if not self._engine_supports_tool_free(engine):
                continue
            cfg = {**profile, "engine": engine}
            if str(profile.get("api_key_secret") or profile.get("secret") or "").strip():
                cfg["provider_id"] = provider_id
            built = _try_build(engine, cfg, _pick_model(engine, cfg))
            if built is not None:
                return built

        if provider:
            return None

        # 3. Instance-level API credentials in secrets.json (fast models).
        for engine, preferred_model in (
            ("openrouter-api", "google/gemini-3.8-flash"),
            ("deepseek-api", "deepseek-flash"),
        ):
            entry = get_backend_entry(engine)
            models = list(entry.get("models") or ())
            model = (
                preferred_model
                if preferred_model in models
                else (get_default_model(engine) or (models[0] if models else ""))
            )
            cfg = {"engine": engine, "model": model, "default_model": model}
            built = _try_build(engine, cfg, model)
            if built is not None:
                return built

        return None

    # Retained name for callers written before the explicit renderer contract.
    create_instance_tool_free_backend = tool_free_call_renderer

    def create_batch_service(
        self,
        engine: str,
        *,
        target_model: str | None = None,
        provider_id: str | None = None,
        store_root: Path | str,
        transport: Any = None,
        credential_route: str | None = None,
    ):
        """Build a Provider's asynchronous batch service from its own identity.

        This deliberately does not construct the realtime adapter.  The batch
        path is not a realtime turn: ``OpenRouterAdapter.__init__`` refuses a
        ``:batch`` variant (``assert_realtime_model_allowed``) and that refusal
        has to stay, because the variant genuinely cannot serve a live turn.  A
        job admitted under a card that authorises only the variant therefore used
        to be unreadable — the read built a realtime adapter and died in its
        constructor.  What the batch path actually needs from a Provider is its
        credential and endpoint, so both are resolved here through the same
        profile and secret lookups the adapter uses; there is still one
        credential path, and the realtime entry keeps its rejection rule.
        """

        from adapters.openrouter_batch import batch_service_for_credential

        engine = canonical_backend_engine(engine)
        require_level_available(self.privacy_level)
        if int(self.privacy_level) == 2:
            if canonical_backend_engine(self.config.active_backend) != HER_V2_ENGINE:
                raise PrivacyPolicyError("HERV3 Provider requires the HERV3 backend")
            require_herv3_provider_compatibility(engine, self.privacy_level)
        else:
            require_backend_compatibility(engine, self.privacy_level)
        config_route, _, slot_id = (credential_route or "").partition("/")
        if credential_route and not (config_route and slot_id):
            raise ValueError("The original credential slot was not recorded for this batch.")
        backend_cfg_raw, route = self._provider_call_config(
            engine, target_model=target_model, provider_id=provider_id,
            credential_route=config_route if credential_route is not None else None,
        )
        api_key, slot_id = self._resolve_api_key_and_slot(
            engine, backend_cfg_raw, bound_slot_id=slot_id
        )
        return batch_service_for_credential(
            api_key=api_key,
            chat_completions_url=self.global_config.openrouter_url,
            store_root=store_root,
            transport=transport,
            credential_route=f"{route}/{slot_id}" if route and slot_id else "",
        )

    def create_herv3_provider_backend(
        self,
        engine: str,
        target_model: str | None = None,
        *,
        provider_id: str | None = None,
    ):
        """Create a qualified model Provider solely for a HERV3 invocation."""

        if canonical_backend_engine(self.config.active_backend) != HER_V2_ENGINE:
            raise PrivacyPolicyError("HERV3 Provider requires the HERV3 backend")
        return self._create_ephemeral_backend(
            engine,
            target_model=target_model,
            herv3_provider=True,
            provider_id=provider_id,
        )

    def _create_ephemeral_backend(
        self,
        engine: str,
        *,
        target_model: str | None,
        herv3_provider: bool,
        provider_id: str | None = None,
    ):
        engine = canonical_backend_engine(engine)
        require_level_available(self.privacy_level)
        compatibility = (
            require_herv3_provider_compatibility
            if herv3_provider
            else require_backend_compatibility
        )
        compatibility(engine, self.privacy_level)
        backend_cfg_raw, route = self._provider_call_config(
            engine, target_model=target_model, provider_id=provider_id
        )

        adapter_cfg = self._build_adapter_config(
            engine,
            backend_cfg_raw,
            target_model=target_model,
            apply_persisted_timeout=False,
            _permission_provider=herv3_provider,
        )
        if engine == "her-v2":
            # One-shot internal sidecars are not agent runs. Keep globally
            # enabled Habit planning/Meditation out of health probes, wrapper
            # helpers, and other ephemeral HER invocations.
            extra = dict(adapter_cfg.extra or {})
            habit_config = extra.get("habit_meditation")
            habit_config = (
                dict(habit_config) if isinstance(habit_config, dict) else {}
            )
            habit_config["enabled"] = False
            extra["habit_meditation"] = habit_config
            extra["habit_meditation_enabled"] = False
            extra["habit_learning_eligible"] = False
            extra["ephemeral_session"] = True
            adapter_cfg.extra = extra
        self._attach_runtime_context(adapter_cfg)
        from adapters.registry import get_backend_class

        BackendClass = get_backend_class(engine)
        api_key, slot_id = self._resolve_api_key_and_slot(engine, backend_cfg_raw)
        backend = BackendClass(adapter_cfg, self.global_config, api_key)
        if route and slot_id:
            backend._batch_credential_route = f"{route}/{slot_id}"
        backend.privacy_level = self.privacy_level
        if herv3_provider:
            if not hasattr(backend, "_herv3_privacy_scope"):
                raise PrivacyPolicyError(
                    f"HERV3 Provider {engine!r} has no privacy gate"
                )
            backend._herv3_privacy_scope = True
        return backend

    async def generate_ephemeral_response(
        self,
        *,
        engine: str,
        model: str,
        prompt: str,
        request_id: str,
        silent: bool = True,
    ):
        backend = self.create_ephemeral_backend(engine, target_model=model)
        try:
            initialized = await backend.initialize()
            if not initialized:
                raise RuntimeError(f"Failed to initialize ephemeral backend {engine}.")
            return await backend.generate_response(
                prompt,
                request_id,
                is_retry=False,
                silent=silent,
                on_stream_event=None,
            )
        finally:
            await backend.shutdown()

    async def generate_tool_free_ephemeral_response(
        self,
        *,
        engine: str,
        model: str,
        prompt: str,
        request_id: str,
        silent: bool = True,
    ):
        """Run a one-shot API render with no HASHI tool registry attached."""

        engine = canonical_backend_engine(engine)
        if engine not in {
            "deepseek-api",
            "hashi-api",
            "ollama-api",
            "hli-api",
            "openai-compatible-api",
            "openrouter-api",
        }:
            raise ValueError(f"Backend {engine} is not a tool-free API renderer.")
        require_level_available(self.privacy_level)
        require_backend_compatibility(engine, self.privacy_level)
        backend = self.create_ephemeral_backend(engine, target_model=model)
        backend.privacy_level = self.privacy_level
        if hasattr(backend, "tool_registry"):
            backend.tool_registry = None
        try:
            initialized = await backend.initialize()
            if not initialized:
                raise RuntimeError(f"Failed to initialize ephemeral backend {engine}.")
            if hasattr(backend, "tool_registry"):
                backend.tool_registry = None
            return await backend.generate_response(
                prompt,
                request_id,
                is_retry=False,
                silent=silent,
                on_stream_event=None,
            )
        finally:
            await backend.shutdown()

    def _resolve_api_key(
        self,
        engine: str,
        backend_cfg_raw: dict[str, Any] | None = None,
    ) -> Optional[Any]:
        api_key, _ = self._resolve_api_key_and_slot(engine, backend_cfg_raw)
        return api_key

    def _resolve_api_key_and_slot(
        self,
        engine: str,
        backend_cfg_raw: dict[str, Any] | None = None,
        *,
        bound_slot_id: str = "",
    ) -> tuple[Any, str]:
        cfg = backend_cfg_raw or {}
        explicit_secret = str(
            cfg.get("api_key_secret") or cfg.get("secret") or ""
        ).strip()
        provider_id = str(cfg.get("provider_id") or "").strip()
        slots = [explicit_secret] if explicit_secret else []
        if not provider_id:
            slots.extend(get_secret_lookup_order(engine, self.config.name))
        from orchestrator.supervision_credentials import managed_slot, managed_value

        for name in slots:
            # The fingerprint is of the slot name. A new value in the same
            # slot keeps the binding, and credential material stays in memory.
            # The supervised value lives in its own slot, so the two bind
            # separately: a job admitted against the user's own key must never
            # start spending a supervised key that appeared later, and a job
            # admitted against a supervised key fails once it is withdrawn
            # instead of silently falling back to the user's.
            user_slot = hashlib.sha256(name.encode("utf-8")).hexdigest()
            supervised_slot = hashlib.sha256(
                managed_slot(name).encode("utf-8")
            ).hexdigest()
            if bound_slot_id:
                if bound_slot_id == supervised_slot:
                    api_key = self.secrets.get(managed_slot(name))
                    slot_id, supervised = supervised_slot, True
                elif bound_slot_id == user_slot:
                    api_key = self.secrets.get(name)
                    slot_id, supervised = user_slot, False
                else:
                    continue
            else:
                # A supervised value shadows only its own slot, so the user's
                # own key stays in the file and comes back when the instance
                # is unmanaged.
                api_key, supervised = managed_value(self.secrets, name)
                slot_id = supervised_slot if supervised else user_slot
            if api_key:
                self.logger.info(
                    "Resolved API key for %s via '%s'%s",
                    provider_id or engine,
                    name,
                    " (supervised)" if supervised else "",
                )
                return api_key, slot_id
        if bound_slot_id:
            raise ValueError("The original credential for this batch is unavailable. "
                             "Restore it to continue.")
        if provider_id and explicit_secret:
            raise ValueError(
                f"HERV3 Provider {provider_id!r} references secret "
                f"{explicit_secret!r}, which is not configured"
            )
        return None, ""

    async def initialize_active_backend(
        self,
        target_model: str | None = None,
        target_provider: str | None = None,
    ) -> bool:
        backend = await self._create_initialized_backend(
            self.config.active_backend,
            target_model=target_model or getattr(self, "_active_model_override", None),
            target_provider=target_provider,
        )
        if backend is None:
            return False
        self.current_backend = backend
        return True

    async def _create_initialized_backend(
        self,
        engine: str,
        target_model: str | None = None,
        target_provider: str | None = None,
        *,
        raise_on_failure: bool = False,
    ):
        """Prepare an adapter without replacing the live backend or saved state."""
        # Keep the adapter's own failure reason so the execution layer can
        # report something actionable instead of only "initialization failed".
        self.last_backend_init_error = ""

        def rejected(error: Exception, phase: str):
            if not self.last_backend_init_error:
                self.last_backend_init_error = (
                    str(error).strip() or type(error).__name__
                )
            if raise_on_failure:
                raise OperationFailed(operation_failure(
                    error, operation="backend_switch", phase=phase,
                )) from None
            return None

        self.logger.info(f"Initializing active backend: {engine}")
        try:
            require_level_available(self.privacy_level)
            require_backend_compatibility(engine, self.privacy_level)
        except PrivacyPolicyError as exc:
            self.logger.error("Backend blocked by privacy policy: %s", exc)
            return rejected(OperationRejected("privacy_blocked"), "configuration")

        resolved_model = target_model
        resolved_provider = target_provider
        backend_cfg_raw = self._select_backend_cfg(
            engine,
            target_model=resolved_model,
            target_provider=resolved_provider,
        )
        if not backend_cfg_raw:
            self.logger.error(f"Active backend {engine} not found in allowed_backends.")
            return rejected(OperationRejected("backend_not_allowed"), "configuration")

        try:
            adapter_cfg = self._build_adapter_config(
                engine,
                backend_cfg_raw,
                target_model=resolved_model,
                target_provider=resolved_provider,
            )
        except ValueError as exc:
            self.logger.error("Backend configuration rejected: %s", exc)
            return rejected(exc, "configuration")

        backend = None
        initialized = False
        try:
            with span("backend.load_adapter"):
                from adapters.registry import get_backend_class
                BackendClass = get_backend_class(engine)
            api_key = self._resolve_api_key(engine, backend_cfg_raw)
            self._attach_runtime_context(adapter_cfg)

            with span("backend.construct_adapter"):
                backend = BackendClass(adapter_cfg, self.global_config, api_key)
                backend.privacy_level = self.privacy_level

            with span("backend.attach_tools"):
                # V2.2+: inject the canonical ToolRegistry into tool-capable backends.
                # API adapters consume it directly; HER exposes it through the
                # protocol-neutral HASHI Tool Gateway over MCP stdio.
                if engine in (
                    "openrouter-api",
                    "deepseek-api",
                    "openai-compatible-api",
                    "hashi-api",
                    "ollama-api",
                    "hli-api",
                    "her-v2",
                    "codex-cli",
                    "claude-cli",
                    "dsh-cli",
                ):
                    tools_cfg = self._resolve_tools_config(backend_cfg_raw)
                    if tools_cfg:
                        self._attach_tool_registry(tools_cfg, adapter_cfg, backend=backend)

            with span("backend.initialize_adapter"):
                initialized = bool(await backend.initialize())
            if not initialized:
                detail = str(
                    getattr(backend, "last_initialize_error", "") or ""
                ).strip()
                self.last_backend_init_error = (
                    f"{engine}: {detail}"
                    if detail
                    else f"{engine}: initialize() returned false"
                )
                self.logger.error(
                    "Backend %s unavailable: %s", engine, self.last_backend_init_error
                )
                return rejected(OperationRejected("backend_unavailable"), "initialize")
            return backend
        except OperationFailed:
            raise
        except Exception as e:
            self.logger.error(f"Failed to initialize backend {engine}: {e}")
            return rejected(e, "initialize")
        finally:
            if backend is not None and not initialized:
                try:
                    await self._dispose_backend(backend)
                except Exception as cleanup_error:
                    issue = operation_failure(cleanup_error, operation="backend_switch", phase="cleanup")
                    self.logger.error("Discarded backend cleanup failure: %s", issue.diagnostic())

    async def _dispose_backend(self, backend, *, operation="backend_cleanup", phase="cleanup"):
        issue = None
        try:
            await backend.shutdown()
        except Exception as exc:
            issue = operation_failure(exc, operation=operation, phase=phase)
            self.logger.error("Backend shutdown failure: %s", issue.diagnostic())
        proxy = getattr(backend, "_browser_gateway_proxy", None)
        if proxy is not None:
            try:
                await asyncio.to_thread(proxy.close)
                backend._browser_gateway_proxy = None
            except Exception as exc:
                proxy_issue = operation_failure(exc, operation=operation, phase=phase)
                self.logger.error("Backend proxy cleanup failure: %s", proxy_issue.diagnostic())
                if issue is None:
                    issue = proxy_issue
        return issue

    def _resolve_tools_config(self, backend_cfg_raw: dict) -> dict | None:
        """Merge global default_tools with per-backend tools config.

        Priority: per-backend 'allowed' list extends (not replaces) global defaults.
        Per-backend tool options override global ones. Historical ``max_loops``
        values are discarded because active execution has no tool-round cap.
        """
        global_raw = getattr(self, '_agents_json_global', None)
        if global_raw is None:
            global_tools = {}
        elif "default_tools" in global_raw:
            global_tools = global_raw.get("default_tools") or {}
        else:
            global_tools = default_global_tools_config()
        backend_tools = backend_cfg_raw.get("tools", {})
        if isinstance(backend_tools, dict) and backend_tools.get("enabled") is False:
            return None

        if not isinstance(global_tools, dict) or not isinstance(backend_tools, dict):
            return None

        if not global_tools and not backend_tools:
            return None

        # Merge allowed lists (union, global first). A backend-level wildcard must
        # survive the merge with global defaults; otherwise ["*"] + defaults would
        # become ["*", "telegram_send_file"] and fail ToolRegistry's wildcard check.
        global_allowed = set(global_tools.get("allowed", []))
        backend_allowed = set(backend_tools.get("allowed", []))
        if "*" in global_allowed or "*" in backend_allowed:
            # Wildcards remain fail-closed for media tools inside ToolRegistry.
            # Preserve only explicit media opt-ins alongside the wildcard so
            # configured vision cannot silently disappear during this merge.
            explicit_media = sorted(
                (global_allowed | backend_allowed)
                & {"media_read", "vision_inspect"}
            )
            merged_allowed = ["*", *explicit_media]
        else:
            merged_allowed = list(global_allowed | backend_allowed)

        configured_mode = str(backend_cfg_raw.get("image_input") or "").strip().casefold()
        if not configured_mode:
            configured_mode = "tool" if "vision_inspect" in merged_allowed else "none"
        if configured_mode not in {"none", "native", "tool"}:
            raise ValueError("image_input must be one of: none, native, tool")
        # Native support is preferred per attachment at invocation time.  Keep
        # explicitly configured media fallbacks available for other modalities
        # and for one typed capability-drift recovery.

        if not merged_allowed:
            return None

        # Backend-specific settings override global
        merged = dict(global_tools)
        merged.update(backend_tools)
        if "max_loops" in merged:
            self.logger.warning(
                "Ignoring removed tools.max_loops execution ceiling for %s",
                backend_cfg_raw.get("engine") or "backend",
            )
            merged.pop("max_loops", None)
        merged["allowed"] = merged_allowed
        return merged

    def _attach_tool_registry(self, tools_cfg: dict, adapter_cfg, *, backend=None) -> None:
        """Create and attach the canonical ToolRegistry to a tool-capable backend."""
        try:
            from tools.registry import ToolRegistry

            allowed = tools_cfg.get("allowed", [])
            if not allowed:
                return

            extra = adapter_cfg.extra or {}
            state = workzone_module.normalize_workzone_state(
                extra.get("workzone_state")
            )
            workzone_dir = str(extra.get("workzone_dir") or "").strip()
            if not state["slots"] and workzone_dir:
                state = workzone_module.normalize_workzone_state(
                    {
                        "slots": [
                            {
                                "slot_id": "main",
                                "path": workzone_dir,
                                "enabled": True,
                            }
                        ]
                    }
                )
            primary = workzone_module.primary_workzone_path(state)
            workspace_dir = primary or adapter_cfg.workspace_dir
            access_scope = str(
                getattr(adapter_cfg, "access_scope", "project") or "project"
            ).strip().casefold()
            allow_wsl_windows_drive_paths = (
                access_scope == "drive"
                and not workzone_module.active_workzone_slots(state)
            )
            access_roots = workzone_module.access_roots_for_workzones(
                adapter_cfg.resolve_access_root(),
                state,
                workspace_dir=adapter_cfg.workspace_dir,
            )
            # Per-tool options (e.g. bash.timeout_max, file_write.max_file_size_kb)
            tool_options = {k: v for k, v in tools_cfg.items()
                            if k != "allowed"}

            # Inject agent token and authorized_id for telegram_send_file tool
            enriched_secrets = dict(self.secrets)
            agent_token = self.secrets.get(self.config.telegram_token_key)
            if agent_token:
                enriched_secrets["_agent_telegram_token"] = agent_token
            if self.global_config and self.global_config.authorized_id:
                enriched_secrets["_authorized_telegram_id"] = str(self.global_config.authorized_id)

            registry_class = ToolRegistry
            permission_settings, _ = self._agent_permission_settings()
            if (permission_settings is not None and permission_settings.requested_level.value != "L0"
                    and canonical_backend_engine(adapter_cfg.engine) == HER_V2_ENGINE):
                from orchestrator.permissions.registry import ManagedCatalogueRegistry

                registry_class = ManagedCatalogueRegistry
                enriched_secrets = {}
            registry = registry_class(
                allowed_tools=allowed,
                access_root=access_roots[0],
                workspace_dir=workspace_dir,
                secrets=enriched_secrets,
                tool_options=tool_options,
                max_loops=None,
                audit_context={
                    "agent_name": getattr(adapter_cfg, "name", workspace_dir.name),
                    "workspace_dir": str(workspace_dir),
                    "access_scope": access_scope,
                    "allow_wsl_windows_drive_paths": allow_wsl_windows_drive_paths,
                    "safety_mode": "read_write",
                    "live_runtime_prefix": str(Path(sys.prefix).resolve()),
                    "global_config": self.global_config,
                    "_runtime": getattr(self, "runtime", None),
                },
                media_roots=self._vision_media_roots(adapter_cfg),
                canonical_audit=getattr(
                    getattr(self, "runtime", None), "canonical_audit", None
                ),
                access_roots=list(access_roots),
                search_scope=workzone_module.build_search_scope(
                    state, owner_id=str(getattr(self.global_config, "authorized_id", "") or ""),
                    agent_id=str(adapter_cfg.name), agent_home=adapter_cfg.workspace_dir,
                    execution_cwd=workspace_dir, access_roots=tuple(access_roots),
                ),
            )
            target = backend if backend is not None else self.current_backend
            target.tool_registry = registry
            self.logger.info(
                "ToolRegistry attached with unbounded tool rounds: allowed=%s",
                allowed,
            )
        except Exception as e:
            self.logger.error(f"Failed to attach ToolRegistry: {e}")

    def _vision_media_roots(self, adapter_cfg) -> list[Path]:
        """Return agent media and remote attachment roots without broadening file tools."""
        roots: list[Path] = []
        base_media_dir = getattr(self.global_config, "base_media_dir", None)
        if base_media_dir:
            roots.append(Path(base_media_dir) / str(adapter_cfg.name))
        project_root = (
            getattr(self.global_config, "project_root", None)
            or getattr(self.config, "project_root", None)
        )
        instance_id = str(
            getattr(self.global_config, "instance_id", None) or "hashi"
        ).strip().lower()
        if project_root:
            roots.append(Path(project_root) / "state" / "remote_attachments" / instance_id)
        return roots

    async def switch_backend(
        self,
        target_engine: str,
        target_model: str | None = None,
        target_provider: str | None = None,
    ) -> bool:
        """Retain the established Boolean view of the actual live selection."""
        result = await self.switch_backend_result(target_engine, target_model, target_provider)
        return result.switched

    async def switch_backend_result(
        self,
        target_engine: str,
        target_model: str | None = None,
        target_provider: str | None = None,
    ) -> BackendSwitchResult:
        if not hasattr(self, "_backend_switch_lock"):
            self._backend_switch_lock = asyncio.Lock()
        async with self._backend_switch_lock:
            return await self._switch_backend_transaction(target_engine, target_model, target_provider)

    async def _switch_backend_transaction(
        self, target_engine: str, target_model: str | None, target_provider: str | None,
    ) -> BackendSwitchResult:
        candidate = None
        committed = False
        issue = None
        phase = "configuration"
        try:
            target_engine = canonical_backend_engine(target_engine)
            backend_cfg_raw = self._select_backend_cfg(
                target_engine, target_model=target_model, target_provider=target_provider,
            )
            if not backend_cfg_raw:
                raise OperationRejected("backend_not_allowed")
            try:
                require_backend_compatibility(target_engine, self.privacy_level)
            except PrivacyPolicyError:
                raise OperationRejected("privacy_blocked") from None

            phase = "initialize"
            candidate = await self._create_initialized_backend(
                target_engine, target_model=target_model, target_provider=target_provider,
                raise_on_failure=True,
            )
            if candidate is None:
                raise OperationRejected("backend_unavailable")
            phase = "session"
            supports_sessions = bool(candidate.capabilities.supports_sessions)
            target_mode = "fixed" if supports_sessions else "flex"
            if hasattr(candidate, "set_session_mode"):
                candidate.set_session_mode(supports_sessions)
            if supports_sessions and not await candidate.handle_new_session():
                raise OperationRejected("backend_refused")

            phase = "fence"
            controller = getattr(getattr(self, "runtime", None), "permission_runs", None)
            fence_previous = getattr(controller, "before_backend_switch", None)
            if callable(fence_previous):
                await fence_previous(target_engine)
            previous_backend = self.current_backend
            previous_engine = self.config.active_backend
            previous_model = self._active_model_override
            previous_mode = self.agent_mode
            # No await between candidate fields, the authoritative atomic write,
            # and adopting the live adapter. A published write cannot be rolled back.
            self.config.active_backend = target_engine
            self._active_model_override = target_model
            self.agent_mode = target_mode
            phase = "persist"
            try:
                self.state_store.update(self._apply_managed_state_fields)
            except ConfigDurabilityError as exc:
                issue = operation_failure(exc, operation="backend_switch", phase=phase)
                self.logger.warning("Backend selection published with uncertain durability: %s", issue.diagnostic())
            except Exception:
                self.config.active_backend = previous_engine
                self._active_model_override = previous_model
                self.agent_mode = previous_mode
                raise
            self.current_backend = candidate
            committed = True
        except Exception as exc:
            failure = exc.failure if isinstance(exc, OperationFailed) else operation_failure(
                exc, operation="backend_switch", phase=phase,
            )
            self.logger.error("Backend selection failure; live selection retained: %s", failure.diagnostic())
            return BackendSwitchResult(False, failure)
        finally:
            if candidate is not None and not committed:
                try:
                    await self._dispose_backend(candidate)
                except Exception as cleanup_error:
                    cleanup = operation_failure(cleanup_error, operation="backend_switch", phase="cleanup")
                    self.logger.error("Candidate cleanup failure: %s", cleanup.diagnostic())

        # Retirement happens after commitment and cannot turn it into a failed switch.
        if previous_backend is not None:
            try:
                retirement = await self._dispose_backend(previous_backend, operation="backend_switch", phase="retire")
                if issue is None:
                    issue = retirement
            except Exception as cleanup_error:
                cleanup = operation_failure(cleanup_error, operation="backend_switch", phase="retire")
                self.logger.warning("Retired backend cleanup failure: %s", cleanup.diagnostic())
                if issue is None:
                    issue = cleanup
        return BackendSwitchResult(True, issue)

    async def shutdown(self):
        if self.current_backend:
            await self._dispose_backend(self.current_backend)
            self.current_backend = None

    async def generate_fallback_response(
        self,
        *,
        target_kind: str,
        provider: str,
        model: str,
        prompt: str,
        request_id: str,
        is_retry: bool = False,
        silent: bool = False,
        on_stream_event=None,
        request_content: dict[str, Any] | None = None,
    ):
        """Invoke one exact user-authorised route without changing defaults.

        PAO owns selection and consent.  The manager owns qualified Engine
        construction and disposal.  The candidate is request-local: it never
        replaces ``current_backend`` or writes the Agent's selected backend.
        """

        from orchestrator import model_fallback_policy as fallback_policy
        from orchestrator.session_attachment_authorization import (
            bind_backend_attachment_reads,
            current_run_attachment_grants,
        )

        if target_kind == fallback_policy.TARGET_KIND_HERV3_MODEL:
            engine = "her-v2"
            target_provider = str(provider or "").strip()
            target_model = str(model or "").strip()
            if not target_provider or not target_model:
                raise ValueError("HERV3 fallback requires an exact Provider/model")
        elif target_kind == fallback_policy.TARGET_KIND_CODEX_CLI:
            engine = "codex-cli"
            target_provider = None
            target_model = str(model or "").strip() or None
        else:
            raise ValueError(f"unsupported fallback target kind: {target_kind!r}")

        candidate = await self._create_initialized_backend(
            engine,
            target_model=target_model,
            target_provider=target_provider,
        )
        if candidate is None:
            raise RuntimeError("fallback target could not be initialized")
        try:
            if target_kind == fallback_policy.TARGET_KIND_HERV3_MODEL:
                expected_target = HERv3ModelTarget(
                    provider=str(target_provider or ""),
                    model=str(target_model or ""),
                )
                initialized_config = getattr(candidate, "_v2_config", None)
                all_provider_profiles = getattr(
                    initialized_config, "all_provider_profiles", None
                )
                actual_targets = None
                if callable(all_provider_profiles):
                    try:
                        actual_targets = {
                            HERv3ModelTarget(
                                provider=str(
                                    getattr(profile, "engine", "") or ""
                                ),
                                model=str(
                                    getattr(profile, "model", "") or ""
                                ),
                            )
                            for profile in all_provider_profiles()
                        }
                    except (AttributeError, TypeError, ValueError):
                        actual_targets = None
                if actual_targets != {expected_target}:
                    raise RuntimeError(
                        "initialized backend did not retain the exact HERV3 "
                        "fallback target"
                    )
            set_session_mode = getattr(candidate, "set_session_mode", None)
            if callable(set_session_mode):
                # A cross-Engine fallback receives the complete frozen PAO
                # prompt.  It is deliberately a request-local Engine Session,
                # not a replacement for the Conversation's normal binding.
                set_session_mode(False)
            grants = current_run_attachment_grants(self, request_id, request_content)
            with bind_backend_attachment_reads(candidate, grants):
                kwargs = {
                    "is_retry": bool(is_retry),
                    "silent": bool(silent),
                    "on_stream_event": on_stream_event,
                }
                if request_content is not None:
                    kwargs["request_content"] = deepcopy(request_content)
                return await candidate.generate_response(
                    prompt,
                    request_id,
                    **kwargs,
                )
        finally:
            await self._dispose_backend(candidate)

    def _media_contract_failure(self, exc, request_id):
        from adapters.base import BackendResponse

        diagnostic = dict(getattr(exc, "diagnostic", {}) or {})
        metadata = {"attachment_id": exc.attachment_id or None}
        if diagnostic:
            metadata["media_diagnostic"] = diagnostic
            self.logger.warning(
                "Media validation failed request_id=%s attachment_id=%s phase=%s "
                "reason=%s error_type=%s errno=%s winerror=%s",
                request_id, exc.attachment_id or "", diagnostic.get("phase"),
                diagnostic.get("reason"), diagnostic.get("error_type"),
                diagnostic.get("errno"), diagnostic.get("winerror"),
            )
        return BackendResponse(
            text="", duration_ms=0, error=str(exc), is_success=False,
            error_code=exc.code, error_retryable=False, stream_metadata=metadata,
        )

    async def generate_response(
        self,
        prompt: str,
        request_id: str,
        is_retry: bool = False,
        silent: bool = False,
        on_stream_event=None,
        request_content: dict[str, Any] | None = None,
    ):
        from adapters.base import BackendResponse
        from orchestrator.multimodal_contract import MultimodalContractError
        from orchestrator.session_attachment_authorization import (
            VoiceTranscriptDiscarded, bind_backend_attachment_reads, current_run_attachment_grants,
            released_voice_input,
        )
        try:
            grants = current_run_attachment_grants(self, request_id, request_content)
            with bind_backend_attachment_reads(self.current_backend, grants):
                prompt, request_content, transcript_routes = await released_voice_input(
                    self, request_id, prompt, request_content,
                )
                response = await self._generate_response_with_attachment_reads(
                    prompt, request_id, is_retry=is_retry, silent=silent,
                    on_stream_event=on_stream_event, request_content=request_content,
                )
                if transcript_routes:
                    metadata = dict(getattr(response, "stream_metadata", None) or {})
                    metadata["multimodal_routing"] = list(transcript_routes) + list(metadata.get("multimodal_routing") or [])
                    response.stream_metadata = metadata
                return response
        except VoiceTranscriptDiscarded as decision:
            return BackendResponse(
                text="", duration_ms=0, is_success=False, stop_reason=decision.stop_reason,
            )
        except MultimodalContractError as exc:
            return self._media_contract_failure(exc, request_id)

    async def _generate_response_with_attachment_reads(
        self,
        prompt: str,
        request_id: str,
        is_retry: bool = False,
        silent: bool = False,
        on_stream_event=None,
        request_content: dict[str, Any] | None = None,
    ):
        if not self.current_backend:
            raise RuntimeError("No active backend initialized.")
        kwargs = {
            "is_retry": is_retry,
            "silent": silent,
            "on_stream_event": on_stream_event,
        }
        if request_content is not None:
            from adapters.base import BackendResponse
            from orchestrator.multimodal_contract import (
                MultimodalContractError,
                route_request_content,
                validate_authorized_media_references,
            )

            roots_resolver = getattr(
                self.current_backend,
                "authorized_media_roots",
                None,
            )
            try:
                if callable(roots_resolver):
                    validate_authorized_media_references(
                        request_content,
                        authorized_roots=roots_resolver(),
                    )
            except MultimodalContractError as exc:
                return self._media_contract_failure(exc, request_id)

            parameters = inspect.signature(
                self.current_backend.generate_response
            ).parameters
            accepts_structured_content = "request_content" in parameters or any(
                parameter.kind is inspect.Parameter.VAR_KEYWORD
                for parameter in parameters.values()
            )
            if accepts_structured_content:
                kwargs["request_content"] = request_content
            else:
                capability_resolver = getattr(
                    self.current_backend,
                    "resolve_input_capability",
                    None,
                )
                try:
                    capability = (
                        capability_resolver()
                        if callable(capability_resolver)
                        else None
                    )
                    if capability is not None:
                        decisions = route_request_content(
                            request_content,
                            capability,
                        )
                    else:
                        decisions = ()
                except MultimodalContractError as exc:
                    return BackendResponse(
                        text="",
                        duration_ms=0,
                        error=str(exc),
                        is_success=False,
                        error_code=exc.code,
                        error_retryable=False,
                        stream_metadata={
                            "attachment_id": exc.attachment_id or None
                        },
                    )
                if capability is not None:
                    native = [item for item in decisions if item.route == "native"]
                    if native:
                        first = native[0]
                        return BackendResponse(
                            text="",
                            duration_ms=0,
                            error=(
                                "Backend declared native media capability but its "
                                "generate_response boundary cannot accept canonical "
                                f"content for attachment {first.attachment_id!r}"
                            ),
                            is_success=False,
                            error_code="ADAPTER_MEDIA_ROUTE_UNIMPLEMENTED",
                            error_retryable=False,
                            stream_metadata={
                                "attachment_id": first.attachment_id,
                                "multimodal_routing": [
                                    item.as_dict() for item in decisions
                                ],
                            },
                        )
        excluded_tools = await self._question_tool_exclusion(request_id)
        invocation = self._refresh_tool_runtime_context(
            request_id, excluded_tools=excluded_tools
        )
        try:
            return await self.current_backend.generate_response(
                prompt,
                request_id,
                **kwargs,
            )
        finally:
            if invocation is not None:
                invocation.close()

    async def _question_tool_exclusion(self, request_id: str):
        """Decide which tools this request must not be offered.

        The request-scoped Gateway is written before the provider starts, so a
        turn that lost its question channel has to lose the tools too. The probe
        touches a database, so it runs off the event loop.
        """
        reserve_questions = getattr(self.current_backend, "reserve_question_channel", None)
        if not callable(reserve_questions):
            return None
        decision = await asyncio.to_thread(reserve_questions, request_id)
        if isinstance(decision, dict) and decision.get("degradation"):
            return {"ask_user", "get_user_answer"}
        return None

    def _refresh_tool_runtime_context(self, request_id: str, *, excluded_tools=None):
        registry = getattr(self.current_backend, "tool_registry", None)
        if registry is None:
            return
        context = dict(getattr(registry, "audit_context", {}) or {})
        runtime = getattr(self, "runtime", None)
        meta_registry = getattr(runtime, "_request_meta_by_id", None)
        request_meta = (
            dict(meta_registry.get(request_id) or {})
            if isinstance(meta_registry, dict)
            else {}
        )
        if not request_meta:
            current_meta = dict(getattr(runtime, "current_request_meta", None) or {})
            if str(current_meta.get("request_id") or "") == str(request_id or ""):
                request_meta = current_meta
        context.update(
            {
                "_runtime": runtime,
                "agent_name": getattr(runtime, "name", context.get("agent_name")),
                "request_id": request_meta.get("request_id") or request_id,
                "chat_id": request_meta.get("chat_id"),
                "request_source": request_meta.get("source"),
                "request_summary": request_meta.get("summary"),
            }
        )
        for key in (
            "hashi_session_id",
            "hashi_run_id",
            "hashi_fencing_token",
            "owner_id",
            "context_generation",
            "session_workspace",
            "session_surface",
            "session_channel_key",
            "session_store_descriptor",
        ):
            context.pop(key, None)
        for key in (
            "hashi_session_id",
            "hashi_run_id",
            "hashi_fencing_token",
            "owner_id",
            "context_generation",
            "session_workspace",
            "session_surface",
            "session_channel_key",
        ):
            value = request_meta.get(key)
            if value is not None and str(value).strip():
                context[key] = value
        session_store = getattr(runtime, "session_store", None)
        if all(
            getattr(session_store, key, None) is not None
            for key in ("db_path", "instance_id", "attachment_files_root")
        ):
            context["session_store_descriptor"] = {
                "db_path": str(session_store.db_path),
                "instance_id": str(session_store.instance_id),
                "attachment_root": str(session_store.attachment_files_root),
            }
        request_metadata = request_meta.get("request_metadata")
        from orchestrator.fingerprint.models import FingerprintPolicy
        context["fingerprint_policy"] = FingerprintPolicy.from_snapshot(
            (request_metadata or {}).get("fingerprint_policy")
            if isinstance(request_metadata, dict) else None
        ).snapshot()
        context["instance_id"] = str(getattr(getattr(runtime, "global_config", None), "instance_id", ""))
        context.pop("memory_search_authorization", None)
        context.pop("request_tool_allowlist", None)
        context.pop("agent_activity_context", None)
        for key in (
            "system_exchange",
            "system_exchange_kind",
            "system_exchange_terminal",
            "protocol_message_id",
            "protocol_conversation_id",
            "protocol_from_instance",
            "protocol_from_agent",
        ):
            context.pop(key, None)
        if isinstance(request_metadata, dict):
            activity_context = request_metadata.get("agent_activity_context")
            if isinstance(activity_context, dict):
                context["agent_activity_context"] = dict(activity_context)
            for key in (
                "system_exchange",
                "system_exchange_kind",
                "system_exchange_terminal",
                "protocol_message_id",
                "protocol_conversation_id",
                "protocol_from_instance",
                "protocol_from_agent",
            ):
                if key in request_metadata:
                    context[key] = request_metadata[key]
            raw_allowlist = request_metadata.get("tool_allowlist")
            if isinstance(raw_allowlist, list):
                context["request_tool_allowlist"] = sorted(
                    {
                        str(name).strip()
                        for name in raw_allowlist
                        if str(name).strip() and registry.is_allowed(str(name).strip())
                    }
                )
            authorization = request_metadata.get("memory_search_authorization")
            if isinstance(authorization, dict):
                context["memory_search_authorization"] = dict(authorization)
        if str(getattr(self.config, "active_backend", "")) in {
            "codex-cli",
            "claude-cli",
        } and bool(getattr(self.current_backend, "_hashi_mcp_enabled", False)):
            # Fixed CLI gateways are subprocesses. Refresh their owner-only
            # request snapshot immediately before launch so request id and
            # scoped authority cannot be stale from backend initialisation.
            from adapters.hashi_mcp import prepare_hashi_mcp

            return prepare_hashi_mcp(
                self.current_backend,
                backend=str(self.config.active_backend),
                audit_context=context,
                excluded_tools=excluded_tools,
            )
        registry.audit_context = context
        return None
