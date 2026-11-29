"""Single authoritative HERV3 Provider configuration backend.

Both the admin HTTP API and the ``/config her`` command use this service, so a
Provider edit has exactly one implementation.  Provider identity is the
configuration key (``provider_id``); ``engine`` only selects the inference
adapter, which lets several custom OpenAI-compatible Providers coexist.

Credentials never leave ``secrets.json``: a Provider profile stores only the
secret *reference* it uses, and every public view reports
``secret_configured`` instead of the value.
"""

from __future__ import annotations

import logging
import re
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable, Mapping
from urllib.parse import urlsplit, urlunsplit

import aiohttp

from orchestrator.agent_config_json import write_agent_config_json
from orchestrator.config_json import (
    ConfigConflictError,
    ConfigDocument,
    ConfigDurabilityError,
    read_config_json,
)
from orchestrator.flexible_backend_registry import (
    BACKEND_REGISTRY,
    canonical_model_provider,
)
from orchestrator.secret_config_json import write_secrets_json

logger = logging.getLogger(__name__)

PROVIDER_ENGINES: tuple[str, ...] = tuple(
    sorted(
        engine
        for engine, entry in BACKEND_REGISTRY.items()
        if engine.endswith("-api") and not entry.get("removed")
    )
)
REASONING_STYLES: tuple[str, ...] = (
    "openai_effort",
    "deepseek_thinking",
    "model_native",
    "none",
)
PROVIDER_STATUSES: tuple[str, ...] = ("stable", "provisional", "disabled")

_NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]{1,63}$")
_SECRET_SUFFIX = "_api_key"
# Slot names HERV3 owns.  Anything outside this namespace belongs to another
# consumer (plain engines resolve conventional slots such as
# ``deepseek-api_key``) and must never be deleted by Provider administration.
_SECRET_NAMESPACE = "her-provider-"
_REFERENCE_KEYS = frozenset({"secret", "api_key_secret", "credential_ref", "secret_ref"})
_MAX_MODELS = 500
_MAX_TEXT = 400


class HerProviderError(RuntimeError):
    """Stable public error for Provider administration."""

    def __init__(self, message: str, *, error_code: str, status_code: int):
        super().__init__(message)
        self.error_code = error_code
        self.status_code = status_code


def secret_key_for(provider_id: str) -> str:
    """Return the credential slot a Provider owns in ``secrets.json``."""

    return f"her-provider-{provider_id}{_SECRET_SUFFIX}"


def staged_secret_key(provider_id: str) -> str:
    """Return a fresh credential slot to rotate a Provider key into.

    Writing the new key into its own slot leaves the superseded credential
    untouched until the new address is on disk, so a save that never publishes
    cannot leave the original address paired with the new key.
    """

    return f"{secret_key_for(provider_id)}-{uuid.uuid4().hex[:10]}"


def _document_references(document: Any, reference: str) -> bool:
    """Return True when any credential field in the document names ``reference``.

    Walks the whole instance document because a credential slot is shared: an
    agent backend block (``secret`` / ``api_key_secret``) or any other engine
    config may resolve the same slot the HERV3 Provider used to own.
    """

    stack: list[Any] = [document]
    while stack:
        node = stack.pop()
        if isinstance(node, Mapping):
            for key, value in node.items():
                if (
                    isinstance(key, str)
                    and key.strip() in _REFERENCE_KEYS
                    and isinstance(value, str)
                    and value.strip() == reference
                ):
                    return True
                if isinstance(value, (Mapping, list, tuple)):
                    stack.append(value)
        elif isinstance(node, (list, tuple)):
            stack.extend(node)
    return False


def _text(value: Any, field: str, *, required: bool = False, limit: int = _MAX_TEXT) -> str:
    raw = "" if value is None else str(value).strip()
    if required and not raw:
        raise HerProviderError(
            f"{field} is required", error_code="invalid_provider", status_code=400
        )
    if len(raw) > limit:
        raise HerProviderError(
            f"{field} is too long", error_code="invalid_provider", status_code=400
        )
    return raw


def _string_list(value: Any, field: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        items: Iterable[Any] = [part for part in value.replace(",", " ").split()]
    elif isinstance(value, (list, tuple)):
        items = value
    else:
        raise HerProviderError(
            f"{field} must be a list of strings",
            error_code="invalid_provider",
            status_code=400,
        )
    result: list[str] = []
    for item in items:
        if isinstance(item, bool) or not isinstance(item, (str, int, float)):
            raise HerProviderError(
                f"{field} must contain only strings",
                error_code="invalid_provider",
                status_code=400,
            )
        text = str(item).strip()
        if text and text not in result:
            result.append(text[:200])
    if len(result) > _MAX_MODELS:
        raise HerProviderError(
            f"{field} has too many entries",
            error_code="invalid_provider",
            status_code=400,
        )
    return result


def _effort_map(value: Any) -> dict[str, list[str]]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise HerProviderError(
            "model_efforts must be an object",
            error_code="invalid_provider",
            status_code=400,
        )
    result: dict[str, list[str]] = {}
    for model, efforts in value.items():
        name = str(model or "").strip()
        if not name:
            continue
        result[name] = _string_list(efforts, f"model_efforts[{name}]")
    return result


def normalize_provider_name(value: Any) -> str:
    name = str(value or "").strip().casefold()
    if not _NAME_PATTERN.fullmatch(name):
        raise HerProviderError(
            "Provider name must be 2-64 characters of a-z, 0-9, '.', '_' or '-'",
            error_code="invalid_provider_name",
            status_code=400,
        )
    return name


def normalize_engine(value: Any) -> str:
    engine = canonical_model_provider(_text(value, "engine", required=True, limit=64))
    if engine not in PROVIDER_ENGINES:
        raise HerProviderError(
            f"Unsupported Provider engine: {engine or 'empty'}",
            error_code="invalid_provider_engine",
            status_code=400,
        )
    return engine


def normalize_base_url(value: Any, engine: str) -> str:
    """Accept ``host:port`` or a full URL and return one canonical HTTP(S) URL."""

    raw = _text(value, "base_url", required=True, limit=2048)
    if "://" not in raw:
        raw = f"http://{raw}"
    parts = urlsplit(raw)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise HerProviderError(
            "base_url must be an http(s) URL or host:port",
            error_code="invalid_provider_base_url",
            status_code=400,
        )
    if any(char.isspace() for char in parts.netloc):
        raise HerProviderError(
            "base_url must not contain spaces",
            error_code="invalid_provider_base_url",
            status_code=400,
        )
    path = parts.path.rstrip("/")
    if engine == "openai-compatible-api" and not path:
        path = "/v1"
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


def same_endpoint(left: Any, right: Any, engine: str) -> bool:
    """True when both values name the same inference endpoint."""

    try:
        return normalize_base_url(left, engine) == normalize_base_url(right, engine)
    except HerProviderError:
        return False


def _public_view(name: str, profile: Mapping[str, Any], secrets: Mapping[str, Any]) -> dict[str, Any]:
    reference = str(profile.get("secret") or "").strip()
    return {
        "name": name,
        "engine": canonical_model_provider(str(profile.get("engine") or name)),
        "base_url": str(profile.get("base_url") or ""),
        "models": list(profile.get("models") or []),
        "default_model": profile.get("default_model"),
        "fast_model": profile.get("fast_model"),
        "pro_model": profile.get("pro_model"),
        "efforts": list(profile.get("efforts") or []),
        "model_efforts": {model: list(values) for model, values in (profile.get("model_efforts") or {}).items()},
        "default_reasoning": profile.get("default_reasoning") or profile.get("default_effort"),
        "reasoning_style": profile.get("reasoning_style"),
        "status": str(profile.get("status") or "stable"),
        "secret_configured": bool(reference and str(secrets.get(reference) or "").strip()),
    }


def _clean_profile(payload: Mapping[str, Any], *, existing: Mapping[str, Any] | None, engine: str) -> dict[str, Any]:
    """Validate one Provider profile without ever storing the API key."""

    profile: dict[str, Any] = dict(existing or {})
    profile["engine"] = engine
    base_url = payload.get("base_url")
    if base_url not in (None, "") or "base_url" not in profile:
        profile["base_url"] = normalize_base_url(
            base_url if base_url not in (None, "") else profile.get("base_url"), engine
        )

    models = _string_list(payload.get("models"), "models") if "models" in payload else list(profile.get("models") or [])
    if models:
        profile["models"] = models
    else:
        profile.pop("models", None)

    for field in ("default_model", "fast_model", "pro_model"):
        if field in payload:
            value = _text(payload.get(field), field, limit=200)
            if value:
                profile[field] = value
            else:
                profile.pop(field, None)
    default_model = str(profile.get("default_model") or "").strip()
    if models and default_model and default_model not in models:
        raise HerProviderError(
            "default_model must be one of the configured models",
            error_code="invalid_provider",
            status_code=400,
        )

    if "efforts" in payload:
        efforts = _string_list(payload.get("efforts"), "efforts")
        if efforts:
            profile["efforts"] = [value.casefold() for value in efforts]
        else:
            profile.pop("efforts", None)
    if "model_efforts" in payload:
        mapped = _effort_map(payload.get("model_efforts"))
        if mapped:
            profile["model_efforts"] = {
                model: [value.casefold() for value in values] for model, values in mapped.items()
            }
        else:
            profile.pop("model_efforts", None)

    if "default_reasoning" in payload or "default_effort" in payload:
        raw = payload.get("default_reasoning", payload.get("default_effort"))
        value = _text(raw, "default_reasoning", limit=40).casefold()
        profile.pop("default_effort", None)
        if value:
            profile["default_reasoning"] = value
        else:
            profile.pop("default_reasoning", None)

    if "reasoning_style" in payload:
        style = _text(payload.get("reasoning_style"), "reasoning_style", limit=40).casefold()
        if not style:
            profile.pop("reasoning_style", None)
        elif style not in REASONING_STYLES:
            raise HerProviderError(
                "reasoning_style must be one of: " + ", ".join(REASONING_STYLES),
                error_code="invalid_provider",
                status_code=400,
            )
        else:
            profile["reasoning_style"] = style

    if "status" in payload:
        status = _text(payload.get("status"), "status", limit=20).casefold() or "stable"
        if status not in PROVIDER_STATUSES:
            raise HerProviderError(
                "status must be one of: " + ", ".join(PROVIDER_STATUSES),
                error_code="invalid_provider",
                status_code=400,
            )
        profile["status"] = status
    else:
        profile["status"] = str(profile.get("status") or "stable")

    unknown = set(payload) - {
        "name",
        "engine",
        "base_url",
        "models",
        "default_model",
        "fast_model",
        "pro_model",
        "efforts",
        "model_efforts",
        "default_reasoning",
        "default_effort",
        "reasoning_style",
        "status",
        "api_key",
        "clear_secret",
    }
    if unknown:
        raise HerProviderError(
            f"unknown field: {sorted(unknown)[0]}",
            error_code="invalid_provider",
            status_code=400,
        )
    return profile


def _model_ids(payload: Any) -> list[str]:
    """Extract model ids from an OpenAI-compatible ``/models`` response."""

    data = payload.get("data") if isinstance(payload, Mapping) else None
    if not isinstance(data, list):
        data = payload.get("models") if isinstance(payload, Mapping) else None
    if not isinstance(data, list):
        return []
    models: list[str] = []
    for item in data:
        if isinstance(item, Mapping):
            value = item.get("id") or item.get("name") or item.get("model")
        else:
            value = item
        text = str(value or "").strip()
        if text and text not in models:
            models.append(text[:200])
    return models[:500]


class HerProviderAdminService:
    """Revision-checked CRUD over ``agents.json`` plus isolated credentials."""

    def __init__(
        self,
        config_path: str | Path,
        secrets_path: str | Path,
        *,
        global_config: Any = None,
        private_full_control_sids: Iterable[str] = (),
        instance_root: str | Path | None = None,
        instance_id: str | None = None,
    ):
        self.config_path = Path(config_path).expanduser()
        self.secrets_path = Path(secrets_path).expanduser()
        self.global_config = global_config
        self.private_full_control_sids = tuple(private_full_control_sids)
        # The instance these credentials serve — never the directory the file
        # happens to sit in. The supported legacy layout keeps secrets.json
        # outside the instance directory, where resolving Remote from the
        # file's own directory names a task that does not exist and the
        # publication silently misses the running account.
        configured_root = instance_root or getattr(global_config, "bridge_home", None)
        self.instance_root = (
            Path(configured_root).expanduser()
            if configured_root
            else self.config_path.parent
        )
        self.instance_id = (
            instance_id
            if instance_id is not None
            else getattr(global_config, "instance_id", None)
        )

    # -- documents -------------------------------------------------------
    def _read_secrets(self) -> ConfigDocument:
        if not self.secrets_path.exists():
            return ConfigDocument(
                {}, source=self.secrets_path.resolve(), revision=None
            )
        return read_config_json(self.secrets_path)

    @staticmethod
    def _providers(config: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
        global_section = config.get("global") if isinstance(config, Mapping) else None
        her = (global_section or {}).get("her_providers")
        providers = her.get("providers") if isinstance(her, Mapping) else None
        return dict(providers) if isinstance(providers, Mapping) else {}

    def _write_secrets(self, document: ConfigDocument) -> None:
        # Only a publication resolves the Remote runtime principal, and only
        # here: reading the configuration (list, get, test) never publishes and
        # must not wait on a Task Scheduler query.
        write_secrets_json(
            self.secrets_path,
            document,
            instance_root=self.instance_root,
            instance_id=self.instance_id,
            private_full_control_sids=self.private_full_control_sids,
        )

    def apply_runtime_state(self, secrets_mapping: dict | None = None) -> bool:
        """Refresh the caller's in-memory view after a successful save."""

        updated = False
        try:
            config = read_config_json(self.config_path)
        except Exception:
            return False
        providers = self._providers(config)
        cfg = self.global_config
        if cfg is not None:
            try:
                current = dict(getattr(cfg, "her_providers", None) or {})
                current["providers"] = providers
                cfg.her_providers = current
                updated = True
            except Exception:
                updated = False
        if isinstance(secrets_mapping, dict):
            try:
                secrets_mapping.clear()
                secrets_mapping.update(self._read_secrets())
                updated = True
            except Exception:
                pass
        return updated

    @contextmanager
    def _mutation(self):
        """Rely on the revision-checked writer for serialization.

        `write_config_json` takes the file lock itself, so wrapping the whole
        read-modify-write in `file_write_lock` would attempt a second,
        non-reentrant lock on the same file.  Concurrency is enforced by the
        snapshot revision instead.
        """

        yield

    # -- reads -----------------------------------------------------------
    def list_providers(self) -> list[dict[str, Any]]:
        config = read_config_json(self.config_path)
        secrets = self._read_secrets()
        providers = self._providers(config)
        return [
            _public_view(name, providers[name], secrets)
            for name in sorted(providers)
            if isinstance(providers[name], Mapping)
        ]

    def get_provider(self, name: str) -> dict[str, Any]:
        provider_id = normalize_provider_name(name)
        config = read_config_json(self.config_path)
        providers = self._providers(config)
        profile = providers.get(provider_id)
        if not isinstance(profile, Mapping):
            raise HerProviderError(
                f"Provider '{provider_id}' was not found",
                error_code="provider_not_found",
                status_code=404,
            )
        return _public_view(provider_id, profile, self._read_secrets())

    # -- writes ----------------------------------------------------------
    def create_provider(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        provider_id = normalize_provider_name(payload.get("name"))
        engine = normalize_engine(payload.get("engine"))
        profile = _clean_profile(payload, existing=None, engine=engine)
        api_key = _text(payload.get("api_key"), "api_key", limit=4096)
        with self._mutation():
            config = read_config_json(self.config_path)
            providers = self._providers(config)
            if provider_id in providers:
                raise HerProviderError(
                    f"Provider '{provider_id}' already exists",
                    error_code="provider_exists",
                    status_code=409,
                )
            secrets = self._read_secrets()
            reference = secret_key_for(provider_id)
            if api_key and (
                reference in secrets
                or self._reference_in_use(config, providers, reference)
            ):
                # The slot this name owns already holds a credential something
                # else may still resolve — typically an Agent's
                # ``api_key_secret`` left behind by a Provider deleted under
                # the same name.  Claim a fresh slot instead of overwriting a
                # key that is still in service.
                reference = staged_secret_key(provider_id)
            previous_secret = secrets.get(reference)
            if api_key:
                profile["secret"] = reference
            self._commit(
                config,
                providers,
                provider_id,
                profile,
                secrets,
                api_key,
                previous_secret,
                reference,
            )
        return self._result(provider_id, created=True)

    def update_provider(self, name: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        provider_id = normalize_provider_name(name)
        supplied = dict(payload)
        supplied.pop("name", None)
        with self._mutation():
            config = read_config_json(self.config_path)
            providers = self._providers(config)
            existing = providers.get(provider_id)
            if not isinstance(existing, Mapping):
                raise HerProviderError(
                    f"Provider '{provider_id}' was not found",
                    error_code="provider_not_found",
                    status_code=404,
                )
            engine = (
                normalize_engine(supplied.get("engine"))
                if "engine" in supplied
                else canonical_model_provider(str(existing.get("engine") or provider_id))
            )
            profile = _clean_profile(supplied, existing=existing, engine=engine)
            api_key = _text(supplied.get("api_key"), "api_key", limit=4096)
            clear_secret = supplied.get("clear_secret")
            if clear_secret is not None and not isinstance(clear_secret, bool):
                raise HerProviderError(
                    "clear_secret must be a boolean",
                    error_code="invalid_provider",
                    status_code=400,
                )
            if clear_secret and api_key:
                raise HerProviderError(
                    "clear_secret cannot be combined with api_key",
                    error_code="invalid_provider",
                    status_code=400,
                )
            if clear_secret:
                # An explicit clear publishes a Provider with no credential and
                # the slot is retired afterwards, only when nothing else still
                # resolves it.  An empty ``api_key`` is not a clear: it means
                # "keep the stored key".
                profile.pop("secret", None)
            if (
                "base_url" in supplied
                and not api_key
                and profile.get("secret")
                and not same_endpoint(
                    existing.get("base_url"), profile.get("base_url"), engine
                )
            ):
                # The saved key belongs to the old address; keeping it would
                # send it to the new host on every later request.
                raise HerProviderError(
                    "Changing base_url requires the new api_key in the same request",
                    error_code="credential_address_mismatch",
                    status_code=400,
                )
            secrets = self._read_secrets()
            previous_reference = str(existing.get("secret") or "").strip()
            previous_secret = (
                secrets.get(previous_reference) if previous_reference else None
            )
            if api_key:
                # Rotate into a fresh slot: the superseded credential stays
                # usable until the new address is actually published.
                profile["secret"] = staged_secret_key(provider_id)
            elif "api_key" in supplied and not api_key and not profile.get("secret"):
                profile.pop("secret", None)
            self._commit(
                config,
                providers,
                provider_id,
                profile,
                secrets,
                api_key,
                previous_secret,
                previous_reference,
            )
        return self._result(provider_id, created=False)

    def delete_provider(self, name: str) -> dict[str, Any]:
        provider_id = normalize_provider_name(name)
        with self._mutation():
            config = read_config_json(self.config_path)
            providers = self._providers(config)
            profile = providers.get(provider_id)
            if not isinstance(profile, Mapping):
                raise HerProviderError(
                    f"Provider '{provider_id}' was not found",
                    error_code="provider_not_found",
                    status_code=404,
                )
            providers.pop(provider_id, None)
            self._store_providers(config, providers)
            # Publish before touching the credential: if another writer moved
            # the file, this raises and the Provider still exists, so its key
            # must still exist too.
            try:
                self._publish(config)
            except ConfigConflictError:
                raise HerProviderError(
                    "Configuration changed while deleting; reload and try again",
                    error_code="config_conflict",
                    status_code=409,
                ) from None
            reference = str(profile.get("secret") or "").strip()
            if reference and not self._reference_in_use(config, providers, reference):
                self._discard_secret(reference)
        return {
            "ok": True,
            "deleted": provider_id,
            "requires_worker_restart": True,
        }

    def _discard_secret(self, reference: str) -> None:
        """Drop one now-unreferenced credential after the Provider is gone.

        The Provider profile is already published away, so a failure here can
        only leave an orphan secret behind — never a Provider that lost its
        key.  Report it instead of raising.
        """

        try:
            secrets = self._read_secrets()
            if reference not in secrets:
                return
            secrets.pop(reference, None)
            self._write_secrets(secrets)
        except Exception as exc:  # noqa: BLE001 - orphan secret is not data loss
            logger.warning(
                "HERV3 Provider credential %s left in place after delete: %s",
                reference,
                exc,
            )

    def _commit(
        self,
        config: ConfigDocument,
        providers: dict[str, dict[str, Any]],
        provider_id: str,
        profile: dict[str, Any],
        secrets: ConfigDocument,
        api_key: str,
        previous_secret: Any,
        previous_reference: str = "",
    ) -> None:
        reference = str(profile.get("secret") or "").strip()
        providers[provider_id] = profile
        # In-memory only, and it can still reject the payload: do it before a
        # credential is written so a rejected save changes nothing on disk.
        self._store_providers(config, providers)
        secret_written = False
        if api_key and reference:
            secrets[reference] = api_key
            self._write_secrets(secrets)
            secret_written = True
        superseded = previous_reference.strip()
        try:
            self._publish(config)
        except Exception as exc:
            # "Published, durability unconfirmed" means os.replace already
            # happened: the new credential belongs to the address now on disk,
            # so it must stay.  Every other failure published nothing, and the
            # pair must go back to the state it had before this call.
            if getattr(exc, "error_code", "") == "config_durability_unconfirmed":
                if (
                    superseded
                    and superseded != reference
                    and not self._reference_in_use(config, providers, superseded)
                ):
                    self._discard_secret(superseded)
            elif secret_written:
                self._restore_secret(reference, previous_reference, previous_secret)
            if isinstance(exc, ConfigConflictError):
                raise HerProviderError(
                    "Configuration changed while saving; reload and try again",
                    error_code="config_conflict",
                    status_code=409,
                ) from None
            raise
        if (
            superseded
            and superseded != reference
            and not self._reference_in_use(config, providers, superseded)
        ):
            # The rotation landed; the slot it replaced is now unreferenced.
            self._discard_secret(superseded)

    def _restore_secret(
        self, reference: str, previous_reference: str, previous_secret: Any
    ) -> None:
        """Undo the credential written by a save that never published.

        A rotation writes into a fresh slot, so dropping that slot puts the
        pair back exactly as it was: the old address keeps the old key.
        """

        try:
            secrets = self._read_secrets()
            if reference != previous_reference or previous_secret is None:
                if reference not in secrets:
                    return
                secrets.pop(reference, None)
            else:
                secrets[reference] = previous_secret
            self._write_secrets(secrets)
        except Exception as exc:  # noqa: BLE001 - the save error must surface
            logger.warning(
                "HERV3 Provider credential %s could not be restored after a "
                "failed save: %s",
                reference,
                exc,
            )

    def _publish(self, config: ConfigDocument) -> None:
        try:
            # agents.json: publish through the Agent declaration policy so the
            # Remote runtime keeps its read-only access to the Agent directory.
            write_agent_config_json(self.config_path, config)
        except ConfigDurabilityError as exc:
            raise HerProviderError(
                f"Provider configuration was published but durability is unconfirmed: {exc}",
                error_code="config_durability_unconfirmed",
                status_code=500,
            ) from None

    @staticmethod
    def _store_providers(config: ConfigDocument, providers: Mapping[str, Any]) -> None:
        global_section = config.setdefault("global", {})
        if not isinstance(global_section, dict):
            raise HerProviderError(
                "global configuration is not an object",
                error_code="invalid_configuration",
                status_code=500,
            )
        her = global_section.get("her_providers")
        if not isinstance(her, dict):
            her = {}
        her = dict(her)
        her["providers"] = {name: dict(value) for name, value in providers.items()}
        global_section["her_providers"] = her

    def _reference_in_use(
        self, config: Mapping[str, Any], providers: Mapping[str, Any], reference: str
    ) -> bool:
        """Return True when a credential slot must survive this change.

        A slot may only be discarded when nothing else can resolve it.  Three
        ways a slot stays in use:

        1. another HERV3 Provider profile still points at it;
        2. anything else in the instance document points at it (agent backend
           blocks use ``secret`` / ``api_key_secret``, e.g. a non-HERV3 engine
           keeping the same credential);
        3. the slot is not one HERV3 created.  Legacy and conventional slots
           (``deepseek-api_key``, ``openrouter-api_key``) are resolved by the
           plain engines through ``get_secret_lookup_order``, so rotating the
           HERV3 Provider must never delete them.
        """

        if not reference:
            return True
        if any(
            str((profile or {}).get("secret") or "").strip() == reference
            for profile in providers.values()
            if isinstance(profile, Mapping)
        ):
            return True
        if _document_references(config, reference):
            return True
        return not reference.startswith(_SECRET_NAMESPACE)



    def _result(self, provider_id: str, *, created: bool) -> dict[str, Any]:
        view = self.get_provider(provider_id)
        return {
            "ok": True,
            "created": created,
            "provider": view,
            "requires_worker_restart": True,
        }

    # -- connectivity ----------------------------------------------------
    async def test_connection(
        self,
        *,
        engine: str | None = None,
        base_url: str | None = None,
        api_key: str | None = None,
        provider: str | None = None,
        default_model: str | None = None,
    ) -> dict[str, Any]:
        """Probe one endpoint and, when supported, discover its models."""

        reference = ""
        if provider:
            existing = self.get_provider(provider)
            engine = engine or existing.get("engine")
            base_url = base_url or existing.get("base_url")
            default_model = default_model or existing.get("default_model")
        engine_value = normalize_engine(engine) if engine else "openai-compatible-api"
        url = normalize_base_url(base_url, engine_value)
        # A stored key belongs to the address it was saved with. Editing the
        # address and pressing Test must never hand that key to the new host;
        # the caller has to supply the new key (or probe without one).
        credential_source = "request" if api_key else "none"
        if provider and not api_key:
            profile = self._providers(read_config_json(self.config_path)).get(
                normalize_provider_name(provider)
            ) or {}
            stored_url = ""
            try:
                stored_url = normalize_base_url(profile.get("base_url"), engine_value)
            except HerProviderError:
                stored_url = ""
            if stored_url and stored_url == url:
                reference = str(profile.get("secret") or "").strip()
                if reference:
                    api_key = str(self._read_secrets().get(reference) or "")
                    if api_key:
                        credential_source = "stored"
            elif stored_url:
                credential_source = "address_changed"
        key = str(api_key or "").strip()
        started = time.monotonic()
        headers = {"Accept": "application/json"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        timeout = aiohttp.ClientTimeout(total=10)
        attempts: list[dict[str, Any]] = []
        models: list[str] = []
        source = ""
        try:
            async with aiohttp.ClientSession(timeout=timeout, trust_env=False) as session:
                candidates: list[tuple[str, str]] = []
                if engine_value == "ollama-api":
                    root = url[:-3] if url.endswith("/v1") else url
                    candidates.append((f"{root}/api/tags", "ollama_tags"))
                candidates.append((f"{url}/models", "openai_models"))
                for target, label in candidates:
                    try:
                        async with session.get(target, headers=headers, allow_redirects=False) as response:
                            body: Any = None
                            try:
                                body = await response.json(content_type=None)
                            except Exception:
                                body = None
                            if response.status != 200:
                                attempts.append({"source": label, "status": response.status})
                                continue
                            found = _model_ids(body)
                            if label == "ollama_tags":
                                found = _model_ids({"models": (body or {}).get("models")})
                            attempts.append({"source": label, "status": 200, "models": len(found)})
                            if found:
                                models = found
                                source = label
                                break
                    except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
                        attempts.append({"source": label, "error": type(exc).__name__})
                rejected = [item for item in attempts if item.get("status") in {401, 403}]
                if rejected:
                    return {
                        "ok": False,
                        "reachable": True,
                        "verified": False,
                        "base_url": url,
                        "engine": engine_value,
                        "credential_source": credential_source,
                        "error": "Endpoint rejected the credential",
                        "error_code": "provider_auth_rejected",
                        "attempts": attempts,
                        "latency_ms": int((time.monotonic() - started) * 1000),
                    }
                if not models:
                    root_status = await self._probe_root(
                        session, url, headers, attempts
                    )
                    if root_status is None or root_status >= 500:
                        return {
                            "ok": False,
                            "reachable": False,
                            "verified": False,
                            "base_url": url,
                            "engine": engine_value,
                            "credential_source": credential_source,
                            "error": (
                                "Endpoint did not answer"
                                if root_status is None
                                else f"Endpoint answered HTTP {root_status}"
                            ),
                            "error_code": "provider_unreachable",
                            "attempts": attempts,
                            "latency_ms": int((time.monotonic() - started) * 1000),
                        }
                    # An answer on the root address proves the socket is open,
                    # not that this is an inference service: a static file
                    # server answering 404 everywhere lands here.
                    return {
                        "ok": False,
                        "reachable": True,
                        "verified": False,
                        "base_url": url,
                        "engine": engine_value,
                        "credential_source": credential_source,
                        "models": [],
                        "error": (
                            f"Endpoint answered HTTP {root_status} but offered no "
                            "model list; the inference service is unverified"
                        ),
                        "error_code": "provider_not_verified",
                        "attempts": attempts,
                        "latency_ms": int((time.monotonic() - started) * 1000),
                    }
        except (aiohttp.ClientError, TimeoutError) as exc:
            return {
                "ok": False,
                "reachable": False,
                "verified": False,
                "base_url": url,
                "engine": engine_value,
                "credential_source": credential_source,
                "error": f"Connection failed: {type(exc).__name__}",
                "error_code": "provider_unreachable",
                "attempts": attempts,
                "latency_ms": int((time.monotonic() - started) * 1000),
            }
        return {
            "ok": True,
            "reachable": True,
            "verified": True,
            "base_url": url,
            "engine": engine_value,
            "credential_source": credential_source,
            "models": models,
            "model_source": source,
            "discovered": True,
            "attempts": attempts,
            "latency_ms": int((time.monotonic() - started) * 1000),
        }

    @staticmethod
    async def _probe_root(
        session: aiohttp.ClientSession,
        url: str,
        headers: Mapping[str, str],
        attempts: list[dict[str, Any]],
    ) -> int | None:
        """Return the root address status, or ``None`` when nothing answered."""

        try:
            async with session.get(url, headers=headers, allow_redirects=False) as response:
                attempts.append({"source": "root", "status": response.status})
                return int(response.status)
        except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
            attempts.append({"source": "root", "error": type(exc).__name__})
            return None
# HASHI-Fingerprint: hfp_2998a109725542fdb280688c3664b2fb
