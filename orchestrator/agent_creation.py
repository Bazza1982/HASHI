"""HASHI-owned agent creation service.

Converts a public creation intent (name / display_name / backend / model /
effort / is_active) into the internal ``agents.json`` row.  HASHI is the only
authority for validation, backend resolution, HERV3 target construction,
workspace creation, lifecycle identity and configuration publication.
Workbench and other callers never build raw HASHI configuration.

The service performs pre-flight duplicate and workspace-collision checks,
then delegates to the existing ``ConfigAdmin.add_agent_to_config`` scaffold
so the revision-checked publication in ``orchestrator.config_json`` remains
the single write path.  On publication conflict it cleans up only resources
created by the current attempt and never touches pre-existing data.
"""

from __future__ import annotations

import logging
from copy import deepcopy
import re
import time
from dataclasses import dataclass
from typing import Any

from orchestrator.config import default_agent_mode_for_backend
from orchestrator.config_admin import (
    AgentScaffoldReceipt,
    AgentWorkspaceConflictError,
    ConfigAdmin,
    normalize_new_agent_name,
)
from orchestrator.config_json import ConfigConflictError, ConfigDurabilityError
from orchestrator.flexible_backend_registry import (
    CLAUDE_MODEL_ALIASES,
    HER_V2_ENGINE,
    REMOVED_ENGINE_IDS,
    apply_backend_policy_defaults,
    canonical_backend_engine,
    canonical_model_provider,
    public_model_provider,
    get_available_models,
    get_backend_entry,
    get_default_model,
    get_provider_reasoning_efforts,
    is_selectable_backend,
    public_backend_engine,
)
from orchestrator.her_v2.v3_config import (
    HERv3ModelTarget,
    build_v3_provider_options,
)
from orchestrator.pathing import BridgePaths
from orchestrator.runtime_effort_options import (
    get_available_models as runtime_available_models,
    model_is_allowed,
    get_available_efforts,
    normalize_effort,
)

logger = logging.getLogger("BridgeU.AgentCreation")

# Conservative V1 identifier rule.  Letters/digits/hyphen/underscore, no
# leading separator, at most 64 characters.  Names are workspace path
# components, so nothing that could traverse outside workspaces_root.
AGENT_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")

DEFAULT_HER_EFFORT = "high"

class AgentCreationError(Exception):
    """Base class for domain errors mapped to stable HTTP error codes."""

    error_code = "creation_failed"


class CreationPolicyError(AgentCreationError):
    error_code = "creation_policy_invalid"


class InvalidAgentNameError(AgentCreationError):
    error_code = "invalid_agent_name"


class InvalidDisplayNameError(AgentCreationError):
    error_code = "invalid_display_name"


class InvalidBackendError(AgentCreationError):
    error_code = "invalid_backend"


class InvalidModelError(AgentCreationError):
    error_code = "invalid_model"


class InvalidProviderError(AgentCreationError):
    error_code = "invalid_provider"


class InvalidEffortError(AgentCreationError):
    error_code = "invalid_effort"


class AgentExistsError(AgentCreationError):
    error_code = "agent_exists"


class WorkspaceExistsError(AgentCreationError):
    error_code = "workspace_exists"


class ConfigConflictCreationError(AgentCreationError):
    error_code = "config_conflict"


class CreationFailedError(AgentCreationError):
    error_code = "creation_failed"


@dataclass(frozen=True)
class AgentCreationSpec:
    """Public creation intent.  Never carries arbitrary agent_cfg fields."""

    name: str
    backend: str
    display_name: str | None = None
    model: str | None = None
    effort: str | None = None
    is_active: bool = False
    provider: str | None = None
    restricted: bool = False
    allowed_backends: tuple[str, ...] | None = None


@dataclass(frozen=True)
class AgentCreationResult:
    name: str
    display_name: str
    is_active: bool
    active_backend: str
    workspace_created: bool
    config_published: bool
    durability_warning: bool = False
    config_revision: str | None = None


def validate_agent_name(name: str) -> str:
    """Validate ASCII identifier syntax and return the lowercase creation ID.

    Only letter case is normalized; invalid characters are never sanitized.
    """
    if not isinstance(name, str):
        raise InvalidAgentNameError("agent name is required")
    if not AGENT_NAME_PATTERN.fullmatch(name):
        raise InvalidAgentNameError(
            "agent name may contain letters, numbers, hyphens and underscores "
            "only, must start with a letter or number, and be at most 64 "
            "characters"
        )
    return normalize_new_agent_name(name)


def _provider_profiles(global_config: Any) -> dict[str, dict[str, Any]]:
    raw = (
        global_config.get("her_providers")
        if isinstance(global_config, dict)
        else getattr(global_config, "her_providers", None)
    )
    if not isinstance(raw, dict):
        return {}
    providers = raw.get("providers")
    if not isinstance(providers, dict):
        return {}
    return {
        str(name).strip(): dict(profile)
        for name, profile in providers.items()
        if str(name).strip() and isinstance(profile, dict)
    }


def _tier_choice(
    provider_profiles: dict[str, dict[str, Any]],
) -> tuple[str, str, str]:
    """Resolve one default HERV3 Provider/model from instance configuration."""
    if not provider_profiles:
        raise CreationFailedError(
            "no available HERV3 Provider is configured on this instance"
        )
    seed: HERv3ModelTarget | None = None
    for name, profile in provider_profiles.items():
        engine = canonical_model_provider(
            str(
                profile.get("engine")
                or (name if str(name).endswith("-api") else f"{name}-api")
            )
        )
        models = list(
            dict.fromkeys(
                str(value).strip()
                for value in [
                    *(profile.get("models") or []),
                    profile.get("pro_model"),
                    profile.get("default_model"),
                    profile.get("model"),
                    *get_available_models(engine),
                ]
                if str(value or "").strip()
                and str(value).strip().casefold() != "role-configured"
            )
        )
        if engine and models:
            seed = HERv3ModelTarget(engine, models[0])
            break
    if seed is None:
        raise CreationFailedError(
            "no usable HERV3 Provider model is configured on this instance"
        )
    options = build_v3_provider_options([], provider_profiles, seed)
    available = [option for option in options if option.get("available")]
    if not available:
        raise CreationFailedError(
            "no available HERV3 Provider is configured on this instance"
        )
    chosen = available[0]
    engine = str(chosen.get("engine") or "").strip()
    model = str(chosen.get("default_model") or "").strip()
    if not engine or not model:
        raise CreationFailedError(
            "no usable HERV3 Provider model is available"
        )
    return engine, model, model


def build_her_backend_row(
    effort: str,
    provider_profiles: dict[str, dict[str, Any]],
    model: str | None = None,
    provider: str | None = None,
) -> dict:
    """Build a HERV3 row with one Provider, model and reasoning effort."""

    engine, fast_model, pro_model = _tier_choice(provider_profiles)
    del fast_model
    seed = HERv3ModelTarget(engine, pro_model)
    options = build_v3_provider_options([], provider_profiles, seed)
    selected = seed
    requested_provider = canonical_model_provider(provider)
    available = [option for option in options if option.get("available")]
    if requested_provider:
        available = [option for option in available if option["engine"] == requested_provider]
        if not available:
            raise InvalidProviderError("the selected HERV3 Provider is not available")
        selected = HERv3ModelTarget(requested_provider, str(available[0]["default_model"]))
    requested_model = str(model or "").strip()
    if requested_model:
        matches = [
            option
            for option in available
            if requested_model in option.get("models", [])
        ]
        if not matches:
            raise InvalidModelError(
                f"model {requested_model!r} is not available from a configured HERV3 Provider"
            )
        if len(matches) != 1:
            raise InvalidProviderError("this model is available from multiple Providers; select one explicitly")
        selected = HERv3ModelTarget(str(matches[0]["engine"]), requested_model)

    choices = [
        str(value).strip().casefold()
        for value in get_provider_reasoning_efforts(
            selected.provider,
            selected.model,
        )
        if str(value or "").strip()
    ]
    requested_effort = str(effort or DEFAULT_HER_EFFORT).strip().casefold()
    requested_effort = {"extra": "xhigh", "extra_high": "xhigh"}.get(
        requested_effort,
        requested_effort,
    )
    if requested_effort in {"none", "zero"}:
        requested_effort = "off" if "off" in choices else "none"
    if choices and requested_effort not in choices:
        raise InvalidEffortError(
            f"HERV3 model effort must be one of: {', '.join(choices)}"
        )
    row = apply_backend_policy_defaults(
        {"engine": HER_V2_ENGINE, "model": selected.model}
    )
    if choices:
        row["effort"] = requested_effort
    row["her_v2"] = {
        "main": {"provider": selected.provider, "model": selected.model},
        "audit_failure_terminal": "ERROR",
        "shadow_mode": False,
        "user_idle_timeout_s": 300,
    }
    return row


def build_ordinary_backend_row(backend: str, model: str | None, effort: str | None) -> dict:
    """Build a backend row validated against the effective model catalogue."""
    entry = get_backend_entry(backend)
    models = runtime_available_models(backend)
    custom_allowed = bool(entry.get("allow_custom_models"))

    resolved_model: str | None = None
    if model is not None and str(model).strip():
        requested = str(model).strip()
        if backend == "claude-cli":
            requested = CLAUDE_MODEL_ALIASES.get(requested.lower(), requested)
        if requested in models:
            resolved_model = requested
        elif custom_allowed:
            resolved_model = requested
        else:
            raise InvalidModelError(
                f"model {requested!r} is not available for backend {backend!r}"
            )
    else:
        resolved_model = get_default_model(backend)
        if resolved_model is None and not custom_allowed:
            raise InvalidModelError(f"backend {backend!r} has no default model")

    row: dict[str, Any] = {"engine": backend}
    if resolved_model:
        row["model"] = resolved_model

    if effort is not None and str(effort).strip():
        raw_effort = str(effort).strip().lower()
        efforts = [
            str(value).lower()
            for value in get_available_efforts(backend, resolved_model)
        ]
        normalized = normalize_effort(backend, raw_effort, resolved_model)
        normalized_lower = (
            str(normalized).strip().lower() if normalized is not None else ""
        )
        valid = (
            bool(efforts)
            and (raw_effort in efforts or raw_effort in {"extra", "extra_high"})
            and normalized_lower in efforts
        )
        if not valid:
            raise InvalidEffortError(
                f"effort {raw_effort!r} is not available for backend {backend!r}"
            )
        row["effort"] = normalized
    return row


def build_agent_config(spec: AgentCreationSpec, provider_profiles: dict, *, creation_rows=None, catalogue=None, grant_mode="selected") -> dict:
    """Convert a validated creation intent into the internal agent row."""
    backend = canonical_backend_engine(str(spec.backend or "").strip())
    if backend in REMOVED_ENGINE_IDS:
        raise InvalidBackendError(
            f"backend {spec.backend!r} has been removed; configure 'her-v3' instead"
        )
    if not is_selectable_backend(backend):
        raise InvalidBackendError(f"backend {spec.backend!r} is not selectable")
    if creation_rows is not None:
        backend_row = _build_policy_backend_row(spec, creation_rows, catalogue or {})
    elif backend == HER_V2_ENGINE:
        backend_row = build_her_backend_row(
            str(spec.effort or DEFAULT_HER_EFFORT).strip(),
            provider_profiles,
            model=spec.model,
            provider=spec.provider,
        )
    else:
        if spec.provider:
            raise InvalidProviderError("provider is only supported for HERV3 creation")
        backend_row = build_ordinary_backend_row(backend, spec.model, spec.effort)
    return {
        "name": spec.name,
        "display_name": spec.display_name,
        "type": "flex",
        "workspace_dir": f"workspaces/{spec.name}",
        "is_active": bool(spec.is_active),
        "active_backend": backend,
        "allowed_backends": (
            _explicit_granted_rows(
                spec, creation_rows, catalogue or {}, backend_row, provider_profiles
            )
            if spec.allowed_backends is not None
            else (
                _granted_policy_rows(spec, creation_rows, catalogue or {}, backend_row)
                if creation_rows is not None and grant_mode == "template" and not spec.restricted
                else _selected_policy_rows(creation_rows or [], backend_row)
            )
        ),
        "default_mode": default_agent_mode_for_backend(backend),
    }


def _selected_policy_rows(rows, selected):
    result = [selected]
    providers = (selected.get("her_v2") or {}).get("v3_provider_allowlist", [])
    result.extend(deepcopy(row) for row in rows if row["engine"] in providers and not is_selectable_backend(row["engine"]))
    if providers:
        from orchestrator.agent_creation_policy import selection_row
        from orchestrator.runtime_effort_options import provider_backend_rows

        # A Provider may also offer a standalone Engine. Retain only its model
        # policy inside HER when that Engine was not selected for this Agent.
        retained = {canonical_model_provider(row.get("engine")) for row in result}
        policies = [
            selection_row(row) for row in provider_backend_rows(rows)
            if canonical_model_provider(row.get("engine")) in providers
            and canonical_model_provider(row.get("engine")) not in retained
        ]
        if policies:
            selected["her_v2"]["provider_policies"] = policies
    return result


def _granted_policy_rows(spec, rows, catalogue, selected):
    result = []
    active = canonical_backend_engine(spec.backend)
    for row in rows:
        engine = row["engine"]
        entry = catalogue.get(public_backend_engine(engine))
        if not entry or not entry.get("available"):
            continue
        if engine == active:
            result.append(deepcopy(selected))
        elif engine == HER_V2_ENGINE:
            providers = entry["providers"]
            configured = public_model_provider((row.get("her_v2") or {}).get("main", {}).get("provider"))
            provider = configured if providers.get(configured, {}).get("available") else next(key for key, value in providers.items() if value.get("available"))
            result.append(_build_policy_backend_row(AgentCreationSpec(
                name=spec.name, backend=engine, provider=provider,
            ), rows, catalogue))
        else:
            result.append(deepcopy(row))
    # Provider-only rows contain concrete model/effort policy, never top-level
    # Engine choices. Preserve those only for explicitly granted HERV3 Providers.
    granted_providers = set()
    for row in result:
        if row["engine"] == HER_V2_ENGINE:
            granted_providers.update(row["her_v2"]["v3_provider_allowlist"])
    result.extend(deepcopy(row) for row in rows if row["engine"] in granted_providers and not is_selectable_backend(row["engine"]))
    return result


def _build_policy_backend_row(spec, rows, catalogue):
    engine = canonical_backend_engine(spec.backend)
    entry = catalogue.get(public_backend_engine(engine))
    if not entry or not entry.get("available"):
        raise InvalidBackendError("backend is not allowed or available in the creation template")
    source = next(row for row in rows if row["engine"] == engine)
    result = deepcopy(source)
    if engine == HER_V2_ENGINE:
        providers = entry["providers"]
        default_provider = (result.get("her_v2") or {}).get("main", {}).get("provider")
        provider = canonical_model_provider(spec.provider or default_provider)
        option = providers.get(public_model_provider(provider))
        if not option or not option.get("available"):
            raise InvalidBackendError("HERV3 Provider is not allowed or available in the creation template")
        model = str(spec.model or option.get("default_model") or "").strip()
        if model not in option["models"]:
            raise InvalidModelError("model is not available from the selected HERV3 Provider")
        choices = option["model_efforts"].get(model, [])
        result["her_v2"]["main"] = {"provider": provider, "model": model}
        # Freeze the effective granted Provider set, including credentials and privacy.
        result["her_v2"]["v3_provider_allowlist"] = [
            canonical_model_provider(key) for key, value in providers.items() if value.get("available")
        ]
    else:
        model = str(spec.model or entry.get("default_model") or "").strip()
        if engine == "claude-cli":
            model = CLAUDE_MODEL_ALIASES.get(model.casefold(), model)
        if not model_is_allowed(engine, model, backend=source):
            raise InvalidModelError("model is not allowed by the creation template")
        choices = entry["model_efforts"].get(model, entry.get("efforts") or [])
    result["model"] = model
    result["default_model"] = model
    requested = str(spec.effort or source.get("effort") or entry.get("default_effort") or "").casefold()
    requested = {"extra": "xhigh", "extra_high": "xhigh", "zero": "off"}.get(requested, requested)
    if requested == "none" and "off" in choices:
        requested = "off"
    if spec.effort and requested not in choices:
        raise InvalidEffortError("effort is not allowed for the selected model")
    if choices:
        result["effort"] = requested if requested in choices else ("high" if "high" in choices else choices[0])
    else:
        result.pop("effort", None)
    return result


class AgentCreationService:
    """Safe public creation path.  See module docstring for the contract."""

    def __init__(
        self,
        paths: BridgePaths,
        global_config: Any = None,
        *,
        admin: ConfigAdmin | None = None,
    ):
        self.paths = paths
        self.global_config = global_config
        self.admin = admin or ConfigAdmin(paths)

    def _creation_view(self, raw, *, agent_name=""):
        from orchestrator.agent_creation_policy import (
            resolve_creation_policy, creation_availability, build_effective_backend_catalogue,
        )
        from orchestrator.config_json import read_config_json
        try:
            policy = resolve_creation_policy(raw)
        except (ValueError, TypeError, KeyError) as exc:
            raise CreationPolicyError(str(exc)) from exc
        profiles = _provider_profiles((raw.get("global") or {})) or _provider_profiles(self.global_config)
        rows = policy["rows"]
        if rows is None:
            from orchestrator.flexible_backend_registry import BACKEND_REGISTRY
            rows = [{"engine": engine} for engine in BACKEND_REGISTRY if is_selectable_backend(engine) and engine != HER_V2_ENGINE]
            if profiles:
                rows.append(build_her_backend_row(DEFAULT_HER_EFFORT, profiles))
        secrets = read_config_json(self.paths.secrets_path) if self.paths.secrets_path.exists() else {}
        global_values = dict(raw.get("global") or {})
        if self.global_config is not None:
            base = dict(self.global_config) if isinstance(self.global_config, dict) else vars(self.global_config)
            global_values = {**base, **global_values}
        try:
            availability = creation_availability(global_values, rows, profiles, secrets, agent_name=agent_name)
            backends = build_effective_backend_catalogue(rows, profiles, availability=availability)
        except (ValueError, TypeError, KeyError) as exc:
            raise CreationPolicyError("creation template model policy is invalid") from exc
        view = {key: value for key, value in policy.items() if key != "rows"}
        view.update(ok=True, backends=backends,
                    allowed_backends=[engine for engine, entry in backends.items() if entry.get("available")])
        return policy, profiles, view

    def creation_catalogue(self):
        try:
            return self._creation_view(self.admin.load_raw_config())[2]
        except AgentCreationError as exc:
            return {"ok": False, "error_code": exc.error_code, "backends": {}, "allowed_backends": []}

    def _name_collides(self, raw: dict, name: str) -> bool:
        existing = [
            str(agent.get("name") or "")
            for agent in raw.get("agents", [])
            if isinstance(agent, dict)
        ]
        normalized = {normalize_new_agent_name(value) for value in existing}
        return normalize_new_agent_name(name) in normalized

    def _agent_row_exists(self, name: str) -> bool:
        try:
            raw = self.admin.load_raw_config()
        except Exception:
            return False
        return self._name_collides(raw, name)

    def create(self, spec: AgentCreationSpec) -> AgentCreationResult:
        started = time.monotonic()
        name = validate_agent_name(spec.name)
        backend = canonical_backend_engine(str(spec.backend or "").strip())
        display_name = str(spec.display_name or "").strip() or name
        if len(display_name) > 160:
            raise InvalidDisplayNameError(
                "display name must be at most 160 characters"
            )

        logger.info(
            "agent_create.requested agent_name=%s backend=%s effort=%s is_active=%s",
            name,
            backend,
            (
                str(spec.effort or DEFAULT_HER_EFFORT)
                if backend == HER_V2_ENGINE
                else ""
            ),
            bool(spec.is_active),
        )

        workspaces_root = self.paths.workspaces_root.resolve()
        candidate = (workspaces_root / name).resolve()
        if candidate.parent != workspaces_root:
            raise InvalidAgentNameError(
                "agent name resolves outside the workspaces root"
            )
        raw = self.admin.load_raw_config()
        if self._name_collides(raw, name):
            raise AgentExistsError(f"agent '{name}' already exists")

        ws_dir = candidate
        if ws_dir.exists() or ws_dir.is_symlink():
            raise WorkspaceExistsError(
                f"workspace 'workspaces/{name}' already exists"
            )

        policy, provider_profiles, view = self._creation_view(raw, agent_name=name)
        available_entry = view["backends"].get(public_backend_engine(backend))
        if not available_entry or not available_entry.get("available"):
            raise InvalidBackendError("backend is not installed, allowed, or available for creation")
        agent_cfg = build_agent_config(
            AgentCreationSpec(
                name=name,
                backend=backend,
                display_name=display_name,
                model=spec.model,
                provider=spec.provider,
                effort=spec.effort,
                is_active=spec.is_active,
                restricted=spec.restricted,
                allowed_backends=spec.allowed_backends,
            ),
            provider_profiles,
            creation_rows=policy["rows"],
            catalogue=view["backends"],
            grant_mode=policy["grant_mode"],
        )
        logger.info("agent_create.config_built agent_name=%s", name)

        try:
            receipt = self.admin.add_agent_to_config(
                name,
                agent_cfg,
                raw_config=raw,
                return_receipt=True,
            )
        except AgentWorkspaceConflictError as exc:
            if self._agent_row_exists(name):
                raise AgentExistsError(f"agent '{name}' already exists") from exc
            raise WorkspaceExistsError(
                f"workspace 'workspaces/{name}' already exists"
            ) from exc
        except ConfigConflictError as exc:
            if self._agent_row_exists(name):
                raise ConfigConflictCreationError(
                    "configuration changed while the agent was being created; "
                    "an agent with this name now exists"
                ) from exc
            raise ConfigConflictCreationError(
                "configuration changed while the agent was being created; try again"
            ) from exc
        except ConfigDurabilityError as exc:
            # Publication already committed; never roll back blindly here.
            if self._agent_row_exists(name):
                logger.warning(
                    "agent_create.completed agent_name=%s durability=warning",
                    name,
                )
                return AgentCreationResult(
                    name=name,
                    display_name=display_name,
                    is_active=bool(spec.is_active),
                    active_backend=public_backend_engine(backend),
                    workspace_created=True,
                    config_published=True,
                    durability_warning=True,
                    config_revision=self.admin.load_raw_config().revision,
                )
            raise CreationFailedError(
                "configuration publication could not be confirmed"
            ) from exc

        if not isinstance(receipt, AgentScaffoldReceipt):
            raise CreationFailedError("Agent creation returned an invalid receipt")
        if not receipt.created:
            # Lost a duplicate race; the other request is authoritative.
            logger.info("agent_create.rejected agent_name=%s reason=agent_exists", name)
            raise AgentExistsError(f"agent '{name}' already exists")

        elapsed_ms = int((time.monotonic() - started) * 1000)
        logger.info(
            "agent_create.completed agent_name=%s backend=%s elapsed_ms=%s",
            name,
            backend,
            elapsed_ms,
        )
        return AgentCreationResult(
            name=name,
            display_name=display_name,
            is_active=bool(spec.is_active),
            active_backend=public_backend_engine(backend),
            workspace_created=True,
            config_published=True,
            durability_warning=not receipt.durability_confirmed,
            config_revision=receipt.config_revision,
        )

def _available_catalogue_providers(entry: dict, profiles: dict) -> list[tuple[str, dict]]:
    """Providers the creation catalogue marks available, in its own order."""

    providers = entry.get("providers") if isinstance(entry, dict) else None
    if not isinstance(providers, dict):
        return []
    configured = {canonical_model_provider(name) for name in (profiles or {})}
    return [
        # Keep the catalogue's own provider key: it is the configuration id the
        # runtime looks up, and it need not equal the adapter engine name.
        (name, value)
        for name, value in providers.items()
        if isinstance(value, dict)
        and value.get("available")
        # Only an instance Provider has a persistable identity; adapter-only
        # catalogue entries cannot carry an Agent's HERV3 route.  A Provider may
        # carry a custom configuration id (``team-deepseek``) whose adapter name
        # is what the instance actually configures, so the entry's own engine is
        # an equally valid identity.
        and (
            canonical_model_provider(name) in configured
            or canonical_model_provider(str(value.get("engine") or "")) in configured
        )
    ]


def _prefer_available_provider(row: dict, entry: dict, profiles: dict) -> dict:
    """Point a HERV3 row at a Provider this instance can actually use.

    A creation template's default Provider, or the row builder's first
    configured Provider, can lack credentials.  The catalogue's ``available``
    flag is the only evidence that a Provider authenticates, so it decides the
    default: keep the row's own Provider when the catalogue marks it available,
    otherwise take the first available one.
    """

    options = _available_catalogue_providers(entry, profiles)
    if not options:
        # No Provider this instance authenticates: storing one anyway would
        # create an Agent that only fails on first use, so refuse the grant.
        raise InvalidBackendError(
            f"no configured Provider of the HERV3 backend is available: {HER_V2_ENGINE}"
        )
    her_v2 = row.get("her_v2")
    if not isinstance(her_v2, dict):
        her_v2 = {}
        row["her_v2"] = her_v2
    main = dict(her_v2.get("main") or {})
    # Match on the configured Provider id first: Providers that share one adapter
    # are only distinguishable by it.  Older rows named the Provider in the
    # adapter field instead, so accept that spelling when it resolves.
    current = str(main.get("provider_id") or "").strip()
    if not current:
        declared = canonical_model_provider(str(main.get("provider") or "").strip())
        if declared:
            # Legacy rows name only the adapter; resolve it to a catalogue key
            # and store that original configuration id.
            current = next(
                (name for name, _ in options if canonical_model_provider(name) == declared),
                "",
            )
            if not current:
                # A Provider may carry a custom configuration id
                # (``team-deepseek``) whose adapter is what the template named.
                current = next(
                    (
                        name
                        for name, value in options
                        if canonical_model_provider(str(value.get("engine") or name)) == declared
                    ),
                    "",
                )
    kept = next(((name, value) for name, value in options if name == current), None)
    if kept is not None:
        name, option = kept
        # The row's own target stays authoritative only while the catalogue still
        # offers that model; a retired one would leave the new Agent unusable.
        offered = option.get("models")
        names = set()
        if isinstance(offered, (list, tuple)):
            for item in offered:
                if isinstance(item, dict):
                    names.add(str(item.get("id") or item.get("name") or ""))
                else:
                    names.add(str(item))
        model = str(main.get("model") or "").strip()
        if names and model not in names:
            model = ""
        model = model or str(option.get("default_model") or "").strip()
    else:
        name, option = options[0]
        model = str(option.get("default_model") or "").strip()
    profile = profiles.get(name) if isinstance(profiles, dict) else None
    engine = str(
        option.get("engine")
        or (profile.get("engine") if isinstance(profile, dict) else "")
        or main.get("provider")
        or name
    ).strip()
    her_v2["main"] = {
        # The adapter field names the engine; provider_id names the configured
        # Provider, which is what makes same-adapter Providers distinguishable.
        "provider": public_model_provider(engine),
        "model": model,
        "provider_id": name,
    }
    allow = her_v2.get("v3_provider_allowlist")
    if isinstance(allow, list) and name not in {
        canonical_model_provider(item) for item in allow
    }:
        allow.append(name)
    return row


def _explicit_granted_rows(spec, rows, catalogue, selected, provider_profiles=None):
    """Rows for the backends the caller named, with no per-model whitelist.

    The caller chooses backends, not models: every available model of a chosen
    engine stays reachable at runtime through ``/model`` or a backend switch.
    """
    active = canonical_backend_engine(spec.backend)
    granted = [active]
    for value in spec.allowed_backends or ():
        engine = canonical_backend_engine(str(value))
        if engine not in granted:
            granted.append(engine)
    sources = {
        canonical_backend_engine(row["engine"]): row
        for row in rows or ()
        if isinstance(row, dict) and row.get("engine")
    }
    result = []
    for engine in granted:
        if engine == active:
            result.append(deepcopy(selected))
            continue
        entry = catalogue.get(public_backend_engine(engine)) or {}
        if not entry.get("available"):
            raise InvalidBackendError(
                f"backend is not available for this creation: {engine}"
            )
        source = sources.get(engine)
        if engine == HER_V2_ENGINE:
            # HERV3 is granted through one of its configured Providers, using the
            # same row builder the selected backend goes through.  Either
            # default can name a Provider without credentials, so the creation
            # catalogue's availability result decides the default.
            result.append(
                _prefer_available_provider(
                    deepcopy(source)
                    if source is not None
                    else build_her_backend_row(DEFAULT_HER_EFFORT, provider_profiles or {}),
                    entry,
                    provider_profiles or {},
                )
            )
            continue
        if source is not None:
            # Keep the creation template: every model it allows, its effort
            # ranges and its default model survive for the granted backend.
            result.append(deepcopy(source))
            continue
        row = build_ordinary_backend_row(engine, None, None)
        # The generic registry is not the creation catalogue: hand the granted
        # row the instance's own limits instead of the wider runtime list.
        models = [str(item) for item in entry.get("models") or () if str(item).strip()]
        if models:
            row["models"] = models
        efforts = entry.get("model_efforts") or {}
        if efforts:
            row["model_efforts"] = {
                str(model): list(choices) for model, choices in efforts.items()
            }
        default_model = str(entry.get("default_model") or "").strip()
        if default_model:
            row["model"] = default_model
        result.append(row)
    return result
