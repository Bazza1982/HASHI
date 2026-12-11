"""Function-layer views of effective model and effort choices.

The qualified registry owns compatibility defaults. Native catalogue
observations and instance opt-ins derive views without mutating that registry.
"""

from collections.abc import Mapping

from adapters.codex_models import native_model_catalogue
from orchestrator.endpoint_identity import endpoint_scope, scope_from_config
from orchestrator.flexible_backend_registry import (
    HER_V2_ENGINE,
    canonical_backend_engine,
    canonical_model_provider,
    allows_custom_models,
    get_available_efforts as registry_efforts,
    get_available_models as registry_models,
    get_backend_entry,
    get_provider_reasoning_efforts as registry_provider_efforts,
    normalize_effort as registry_normalize,
)


# Model-level reasoning efforts reported by an upstream capability endpoint
# (Hashi Compute `/v1/model-capabilities`). A backend row's `model_efforts` still
# wins; this registry only widens/narrows the fallback for models the config does
# not pin, so an old node that reports no efforts keeps today's ladder.
HASHI_DISCOVERED_MODEL_EFFORTS: dict[tuple[str, str, str], tuple[str, ...]] = {}


def record_discovered_model_efforts(engine, model, efforts, endpoint=None) -> bool:
    """Remember upstream model-level efforts; True when the entry changed."""

    name = str(model or "").strip()
    if not name:
        return False
    values = tuple(
        dict.fromkeys(str(item).strip() for item in (efforts or ()) if str(item or "").strip())
    )
    if not values:
        return False
    # The same model ID can be served by several Compute endpoints with
    # different ladders; the record belongs to the endpoint that served it.
    key = (canonical_backend_engine(engine), name, endpoint_scope(endpoint))
    if HASHI_DISCOVERED_MODEL_EFFORTS.get(key) == values:
        return False
    HASHI_DISCOVERED_MODEL_EFFORTS[key] = values
    return True


def provider_backend_rows(allowed_backends) -> list[Mapping]:
    """Read HERV3 model policies without granting their standalone Engines."""
    rows = []
    for backend in allowed_backends:
        if canonical_backend_engine(backend.get("engine")) != HER_V2_ENGINE:
            rows.append(backend)
            continue
        raw = backend.get("her_v2") or {}
        policies = raw.get("provider_policies", [])
        if not isinstance(policies, list):
            raise ValueError("HERV3 provider_policies must be a list")
        allowlist = raw.get("v3_provider_allowlist")
        allowed = (
            {canonical_model_provider(value) for value in allowlist}
            if allowlist is not None else None
        )
        for policy in policies:
            if not isinstance(policy, Mapping):
                raise ValueError("HERV3 Provider policy must be an object")
            engine = canonical_model_provider(policy.get("engine"))
            if engine == HER_V2_ENGINE or not get_backend_entry(engine):
                raise ValueError("HERV3 Provider policy requires a concrete Provider")
            if allowed is not None and engine not in allowed:
                raise ValueError("HERV3 Provider policy is outside the Provider allowlist")
            rows.append({**policy, "engine": engine})
    return rows


def get_available_models(
    engine: str, *, backend: Mapping | None = None, allowed_backends=()
) -> list[str]:
    """Grant all known models by default; only an explicit allow-list narrows it.

    Selecting ``model`` or adding ``models`` is not a restriction. An optional
    ``available_models`` list in allowed_backends is an explicit restriction,
    including an empty list. Public projections are never written back to it.
    """
    engine = canonical_backend_engine(engine)
    if backend is None and allowed_backends:
        rows = [row for row in allowed_backends
                if canonical_backend_engine(row.get("engine")) == engine]
        if rows:
            return list(dict.fromkeys(
                model for row in rows
                for model in get_available_models(engine, backend=row)
            ))
    models = registry_models(engine)
    if engine == "codex-cli":
        models.extend(model for model in native_model_catalogue() if model not in models)
    if backend is not None:
        configured = backend.get("models")
        configured = list(configured) if isinstance(configured, list) else []
        configured.extend([backend.get("model"), backend.get("default_model")])
        for raw in configured:
            model = str(raw or "").strip()
            if model and model not in models:
                models.append(model)
        if "available_models" in backend:
            allowed = backend["available_models"]
            if not isinstance(allowed, list) or any(
                not isinstance(model, str) or not model.strip() for model in allowed
            ):
                raise ValueError("available_models must be a list of model strings")
            allowed = {value.strip() for value in allowed}
            models = [model for model in models if model in allowed]
    return models


def model_is_allowed(engine: str, model: str, *, backend: Mapping | None = None) -> bool:
    if model in get_available_models(engine, backend=backend):
        return True
    return (
        (backend is None or "available_models" not in backend)
        and allows_custom_models(canonical_backend_engine(engine))
    )


def backend_model_view(backend: Mapping) -> dict:
    """Derive public choices from the same owner as command validation."""
    row = dict(backend)
    engine = canonical_backend_engine(row.get("engine"))
    models = get_available_models(engine, backend=backend)
    row["models"] = models
    row["available_models"] = models
    row["model_efforts"] = {
        model: get_available_efforts(engine, model, allowed_backends=[backend])
        for model in models
    }
    return row


def configured_model_efforts(backend: Mapping, model: str | None) -> list[str] | None:
    configured = backend.get("model_efforts") or {}
    if not isinstance(configured, Mapping) or model not in configured:
        return None
    raw = configured[model]
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple)) or any(
        not isinstance(value, str) or not value.strip() for value in raw
    ):
        raise ValueError(f"model_efforts for '{model}' must contain effort strings")
    return list(dict.fromkeys(value.strip().casefold() for value in raw))


def _row_provider_identity(backend: Mapping) -> str:
    """Provider identity of a configuration row, when the row carries one."""

    for key in ("provider_id", "id", "name"):
        value = str(backend.get(key) or "").strip()
        if value:
            return value.casefold()
    raw = backend.get("her_v2")
    if isinstance(raw, Mapping):
        for key in ("provider_id", "id", "name"):
            value = str(raw.get(key) or "").strip()
            if value:
                return value.casefold()
        main = raw.get("main")
        if isinstance(main, Mapping):
            value = str(main.get("provider_id") or "").strip()
            if value:
                return value.casefold()
    return ""


def _serving_rows(
    allowed_backends, engine: str, *, provider_id: str = "", endpoint: str = ""
) -> list[Mapping]:
    """Rows that serve a lookup, narrowed to the Provider it names when possible."""

    rows = []
    for backend in allowed_backends or ():
        if not isinstance(backend, Mapping):
            continue
        owner = canonical_backend_engine(backend.get("engine"))
        if owner == engine or (
            engine == "hashi-api" and get_backend_entry(owner).get("gateway_enabled")
        ):
            rows.append(backend)
    wanted = str(provider_id or "").strip().casefold()
    if wanted:
        picked = [row for row in rows if _row_provider_identity(row) == wanted]
        if picked:
            return picked
    scope_wanted = str(endpoint or "").strip()
    if scope_wanted:
        picked = [
            row for row in rows if scope_from_config(row, engine=engine) == scope_wanted
        ]
        if picked:
            return picked
    return rows


def _backend_endpoint_scope(
    allowed_backends, engine: str, *, provider_id: str = "", endpoint: str = ""
) -> str:
    """Endpoint of the serving row, used to pick the ladder it reported.

    Two Providers can share one adapter engine.  When more than one row answers
    for that engine, a lookup that names no Provider cannot know whose ladder
    applies, so it answers unknown instead of handing back the first row.
    """

    scopes: list[str] = []
    for backend in _serving_rows(
        allowed_backends, engine, provider_id=provider_id, endpoint=endpoint
    ):
        scope = scope_from_config(backend, engine=engine)
        if not scope:
            continue
        scopes.append(scope)
    distinct = list(dict.fromkeys(scopes))
    return distinct[0] if len(distinct) == 1 else ""


def get_available_efforts(
    engine,
    model=None,
    *,
    allowed_backends=(),
    provider=False,
    provider_id: str = "",
    endpoint: str = "",
):
    engine = canonical_backend_engine(engine)
    if provider:
        allowed_backends = provider_backend_rows(allowed_backends)
    # HERV3 uses Provider/model reasoning levels; instance opt-ins still belong
    # to the selected concrete Provider rather than the compatibility Engine ID.
    if engine != HER_V2_ENGINE:
        candidates = []
        for backend in _serving_rows(
            allowed_backends, engine, provider_id=provider_id, endpoint=endpoint
        ):
            efforts = configured_model_efforts(backend, model)
            if efforts is not None:
                candidates.append(efforts)
        if candidates:
            if any(set(values) != set(candidates[0]) for values in candidates[1:]):
                raise ValueError(f"conflicting model_efforts for '{model}'")
            return list(candidates[0])
    model_key = str(model or "")
    scope = str(endpoint or "").strip() or _backend_endpoint_scope(
        allowed_backends, engine, provider_id=provider_id, endpoint=endpoint
    )
    discovered = HASHI_DISCOVERED_MODEL_EFFORTS.get((engine, model_key, scope))
    if discovered is None and scope:
        # A record written before endpoints were part of the key still
        # answers, and only when this row named no endpoint of its own.
        discovered = HASHI_DISCOVERED_MODEL_EFFORTS.get((engine, model_key, ""))
    if discovered is None and not scope:
        # No endpoint hint at all: one reported ladder is still the answer,
        # two disagreeing ladders are not (the default ladder stays).
        found = {
            values
            for (owner, name, _endpoint), values in HASHI_DISCOVERED_MODEL_EFFORTS.items()
            if owner == engine and name == model_key
        }
        if len(found) == 1:
            discovered = next(iter(found))
    if discovered:
        return list(discovered)
    if engine == "codex-cli" and not provider:
        native = native_model_catalogue().get(model)
        if native is not None:
            return list(native)
    fallback = registry_provider_efforts if provider else registry_efforts
    return fallback(engine, model)


def normalize_effort(engine, effort, model=None, *, allowed_backends=()):
    choices = get_available_efforts(engine, model, allowed_backends=allowed_backends)
    normalized = str(effort or "").strip().casefold()
    normalized = {"extra": "xhigh", "extra_high": "xhigh"}.get(normalized, normalized)
    if normalized in choices:
        return normalized
    default = registry_normalize(engine, effort, model)
    return default if default in choices else next(iter(choices), None)
