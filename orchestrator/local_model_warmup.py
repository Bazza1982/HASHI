"""Opt-in local HLI model warm-up behind ``/localmodelwarmup``.

Cold-starting a large local model on first use can take minutes.  When the
instance owner turns this switch on, HASHI sends one lightweight
``max_tokens: 1`` request per distinct local HLI target after startup (or
immediately after ``/localmodelwarmup on``) so the first real message no longer
pays the load.  The switch defaults to off: a machine with little free memory
never preloads anything it did not ask for.

Warm-up is strictly best effort: failures are recorded in the instance state
file and logged, and can never block or crash the main flow.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Iterable, Iterator

from orchestrator.config_json import read_config_json

LOGGER = logging.getLogger("BridgeU.LocalModelWarmup")
DEFAULT_ENABLED = False
STATE_FILENAME = "local_model_warmup.json"
LOCK_FILENAME = "local_model_warmup.lock"
SCHEMA_VERSION = 1
WARMUP_TIMEOUT_SECONDS = 900.0
DEFAULT_HLI_BASE_URL = "http://127.0.0.1:19446/v1"
_CONNECTOR_ID = "localmodelwarmup"
_PREFERENCE_KEY = "enabled"
_ACTIVE_TASKS: dict[str, asyncio.Task[Any]] = {}


def _instance_key(bridge_home: Any) -> str:
    return str(Path(bridge_home).resolve()).casefold()


def _normalize_completions_url(base_url: str) -> str:
    cleaned = str(base_url or "").strip().rstrip("/")
    if not cleaned:
        return ""
    if cleaned.casefold().endswith("/chat/completions"):
        return cleaned
    return f"{cleaned}/chat/completions"


def _normalize_base_url(base_url: str) -> str:
    cleaned = str(base_url or "").strip().rstrip("/")
    if cleaned.casefold().endswith("/chat/completions"):
        return cleaned[: -len("/chat/completions")]
    return cleaned


def _active_backend_name(runtime: Any) -> str:
    metadata = getattr(runtime, "metadata", None)
    if isinstance(metadata, dict):
        for key in ("active_backend", "engine"):
            val = str(metadata.get(key) or "").strip().casefold()
            if val:
                return val
    config = getattr(runtime, "config", None)
    for attr in ("active_backend", "engine"):
        val = str(getattr(config, attr, None) or "").strip().casefold()
        if val:
            return val
    return ""


def state_path(bridge_home: Any) -> Path:
    return Path(bridge_home) / "state" / STATE_FILENAME


def _empty_state() -> dict[str, Any]:
    return {"schema_version": SCHEMA_VERSION, "last": None}


def read_state(bridge_home: Any) -> dict[str, Any]:
    """Return the persisted warm-up state; a damaged file reads as empty."""

    try:
        raw = json.loads(state_path(bridge_home).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _empty_state()
    if not isinstance(raw, dict):
        return _empty_state()
    last = raw.get("last")
    return {
        "schema_version": SCHEMA_VERSION,
        "last": last if isinstance(last, dict) else None,
    }


def record_warmup(
    bridge_home: Any,
    *,
    succeeded: list[str],
    failed: dict[str, str],
    duration_seconds: float,
) -> dict[str, Any]:
    """Persist the most recent warm-up attempt; never raises."""

    try:
        path = state_path(bridge_home)
        path.parent.mkdir(parents=True, exist_ok=True)
        state = {
            "schema_version": SCHEMA_VERSION,
            "last": {
                "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "duration_seconds": round(float(duration_seconds), 2),
                "succeeded": [str(name) for name in succeeded],
                "failed": {str(name): str(reason) for name, reason in failed.items()},
            },
        }
        path.write_text(
            json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        return state
    except OSError as exc:
        LOGGER.warning("Local model warm-up state could not be saved: %s", exc)
        return _empty_state()


def _clean_model(value: Any) -> str:
    model = str(value or "").strip()
    return model if model and model.casefold() != "role-configured" else ""


def _agent_backends(runtime: Any) -> list[Any]:
    """The Agent's configured backends, from its metadata or its own config."""

    metadata = getattr(runtime, "metadata", None)
    if isinstance(metadata, dict):
        entries = metadata.get("allowed_backends")
        if isinstance(entries, list):
            return entries
    config = getattr(runtime, "config", None)
    entries = getattr(config, "allowed_backends", None) or []
    return entries if isinstance(entries, list) else []


def _named_hli_url(runtime: Any, provider_id: str, model: str) -> str:
    """Use the selected Provider only. A Worker proxy has no adapter manager."""
    from orchestrator.agent_creation import _provider_profiles
    from orchestrator.endpoint_identity import chat_completions_url, endpoint_scope
    from orchestrator.her_v2.v3_config import HERv3ModelTarget

    manager = getattr(runtime, "backend_manager", None)
    config = getattr(manager, "global_config", None) or getattr(runtime, "global_config", None)
    profile = _provider_profiles(config).get(provider_id)
    if not profile or profile.get("engine") != "hli-api" or profile.get("status") == "disabled":
        return ""

    try:
        # Require an explicit address even if inference would use a default.
        url = chat_completions_url(
            profile.get("hli_url") or profile.get("chat_completions_url") or profile.get("base_url")
        )
        expected = endpoint_scope(url)
        resolve = getattr(manager, "get_her_v3_hli_endpoint", None)
        if callable(resolve):
            target = HERv3ModelTarget("hli-api", model, provider_id=provider_id)
            if resolve(target) != expected:
                return ""  # Do not warm a conflicting inherited Agent address.
        return _normalize_base_url(url)
    except (TypeError, ValueError):
        return ""


def collect_warmup_targets(runtimes: Iterable[Any]) -> list[dict[str, str]]:
    """De-duplicated active local HLI targets from live Agents' configurations.

    Only warms an Agent whose currently active backend is ``hli-api`` or
    HERV3 using HLI (live target or legacy ``her-v2`` main), or when no
    ``active_backend`` is set and only HLI entries exist.  If an Agent's active
    backend is a remote engine (e.g. ``openrouter-api``), standby HLI entries
    are never preloaded. A named Provider requires its own endpoint.
    When an unnamed local HLI backend omits ``base_url``, it falls
    back to the adapter default (``DEFAULT_HLI_BASE_URL``), and full
    ``.../chat/completions`` URLs are normalized so paths are never doubled.
    """

    targets: dict[tuple[str, str], dict[str, str]] = {}
    for runtime in runtimes:
        if runtime is None or getattr(runtime, "is_active", True) is False:
            continue
        entries = _agent_backends(runtime)
        if isinstance(entries, (str, bytes)) or not isinstance(entries, Iterable):
            continue
        entry_list = [e for e in entries if isinstance(e, dict)]
        active_backend = _active_backend_name(runtime)
        if active_backend and active_backend not in {"hli-api", "her-v2", "her-v3"}:
            continue

        hli_base_url = ""
        hli_primary_model = ""
        her_target: tuple[str, str, str] | None = None
        for entry in entry_list:
            engine = str(entry.get("engine") or "").strip().casefold()
            raw_url = str(entry.get("base_url") or "").strip()
            base_url = _normalize_base_url(raw_url) if raw_url else ""
            if engine == "hli-api":
                if base_url and not hli_base_url:
                    hli_base_url = base_url
                if not hli_primary_model:
                    candidates = [entry.get("default_model"), entry.get("model")]
                    extra = entry.get("models")
                    if isinstance(extra, (list, tuple)) and extra:
                        candidates.append(extra[0])
                    for cand in candidates:
                        model = _clean_model(cand)
                        if model:
                            hli_primary_model = model
                            break
            elif engine in {"her-v2", "her-v3"}:
                current = getattr(getattr(runtime, "backend_manager", None), "get_her_v3_target", None)
                if active_backend in {"her-v2", "her-v3"} and callable(current):
                    # A local runtime can have switched since the startup row was read.
                    try:
                        main = current().to_dict()
                    except (TypeError, ValueError):
                        continue
                elif engine == "her-v3":
                    main = entry
                else:
                    # Older Workers paired a public engine with a startup row.
                    # That row cannot identify the currently selected Provider.
                    if active_backend == "her-v3":
                        continue
                    her_v2 = entry.get("her_v2")
                    main = her_v2.get("main") if isinstance(her_v2, dict) else None
                if not isinstance(main, dict):
                    continue
                provider = str(main.get("provider") or main.get("engine") or "").strip().casefold()
                if provider not in {"hli", "hli-api"}:
                    continue
                model = _clean_model(main.get("model"))
                provider_id = str(main.get("provider_id") or "").strip()
                if model:
                    her_target = (base_url, model, provider_id)

        if active_backend != "hli-api" and her_target is not None:
            url, model, provider_id = her_target
            if provider_id:
                resolved_url = _named_hli_url(runtime, provider_id, model)
                if not resolved_url:
                    continue
            else:
                resolved_url = url or hli_base_url or DEFAULT_HLI_BASE_URL
            engine = "her-v2"
        elif active_backend in {"", "hli-api"} and hli_primary_model:
            resolved_url = hli_base_url or DEFAULT_HLI_BASE_URL
            model = hli_primary_model
            engine = "hli-api"
        else:
            continue
        targets.setdefault(
            (resolved_url, model),
            {"base_url": resolved_url, "model": model, "engine": engine},
        )
    return [targets[key] for key in sorted(targets)]


def warm_one(target: dict[str, str], *, timeout: float = WARMUP_TIMEOUT_SECONDS) -> None:
    """Send one lightweight completion request; raises on failure."""

    endpoint_url = _normalize_completions_url(str(target["base_url"]))
    payload = json.dumps(
        {
            "model": target["model"],
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 1,
            "stream": False,
        }
    ).encode("utf-8")
    request = urllib.request.Request(
        endpoint_url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    # Local HLI endpoints only; no redirects are needed or followed by policy.
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
        response.read(4096)


def _is_enabled_for_instance(bridge_home: Any) -> bool:
    from orchestrator.connector_delivery_preferences import get_instance_preference

    return bool(
        get_instance_preference(
            bridge_home,
            _CONNECTOR_ID,
            _PREFERENCE_KEY,
            default=DEFAULT_ENABLED,
        )
    )


def lock_path(bridge_home: Any) -> Path:
    return Path(bridge_home) / "state" / LOCK_FILENAME


@contextlib.contextmanager
def _try_acquire_instance_lock(bridge_home: Any) -> Iterator[bool]:
    """Non-blocking cross-process, cross-thread lock for an instance's warm-up.

    Held for the entire lifetime of the active warm-up request (including
    inside the worker thread), so neither Core startup + Worker command nor a
    rapid `on -> off -> on` sequence while a blocking request is still in
    flight can ever fire two concurrent warm-ups for the same instance.
    """

    path = lock_path(bridge_home)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
    acquired = False
    try:
        if sys.platform == "win32":
            import msvcrt

            try:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                acquired = True
            except OSError:
                acquired = False
        else:
            import fcntl

            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
            except OSError:
                acquired = False
        yield acquired
    finally:
        if acquired:
            try:
                if sys.platform == "win32":
                    import msvcrt

                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        try:
            os.close(fd)
        except OSError:
            pass


def _run_warmup_sync(
    bridge_home: Any,
    targets: list[dict[str, str]],
    *,
    timeout: float,
    require_enabled: bool,
) -> dict[str, Any]:
    with _try_acquire_instance_lock(bridge_home) as acquired:
        if not acquired:
            LOGGER.debug(
                "Local model warm-up already in progress for %s; skipping duplicate",
                bridge_home,
            )
            return read_state(bridge_home)
        if require_enabled and not _is_enabled_for_instance(bridge_home):
            return read_state(bridge_home)
        started = time.monotonic()
        succeeded: list[str] = []
        failed: dict[str, str] = {}
        for target in targets:
            if require_enabled and not _is_enabled_for_instance(bridge_home):
                return read_state(bridge_home)
            name = f"{target['model']} @ {target['base_url']}"
            try:
                warm_one(target, timeout=timeout)
            except Exception as exc:  # warm-up is best effort, always
                failed[name] = f"{type(exc).__name__}: {exc}"
                LOGGER.warning("Local model warm-up failed for %s: %s", name, exc)
            else:
                succeeded.append(name)
                LOGGER.info("Local model warmed: %s", name)
        duration = time.monotonic() - started
        return record_warmup(
            bridge_home,
            succeeded=succeeded,
            failed=failed,
            duration_seconds=duration,
        )


async def run_warmup(
    bridge_home: Any,
    runtimes: Iterable[Any],
    *,
    timeout: float = WARMUP_TIMEOUT_SECONDS,
    require_enabled: bool = False,
) -> dict[str, Any]:
    """Warm every distinct target; record the outcome; never raises."""

    if require_enabled and not _is_enabled_for_instance(bridge_home):
        return read_state(bridge_home)
    targets = collect_warmup_targets(runtimes)
    return await asyncio.to_thread(
        _run_warmup_sync,
        bridge_home,
        targets,
        timeout=timeout,
        require_enabled=require_enabled,
    )


def schedule_instance_warmup(
    bridge_home: Any,
    runtimes: Iterable[Any],
    *,
    timeout: float = WARMUP_TIMEOUT_SECONDS,
) -> asyncio.Task[Any] | None:
    """Coalesce and schedule one instance-wide background warm-up task.

    If a warm-up task for `bridge_home` is already running, returns it instead
    of queuing a duplicate.  Re-checks the persisted `enabled` flag before
    issuing any HTTP request so a quick `on -> off` sequence never starts a
    stale warm-up.
    """

    key = _instance_key(bridge_home)
    existing = _ACTIVE_TASKS.get(key)
    if existing is not None and not existing.done():
        return existing

    runtime_list = list(runtimes)

    async def _runner() -> None:
        try:
            await run_warmup(
                bridge_home,
                runtime_list,
                timeout=timeout,
                require_enabled=True,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # warm-up must never surface as a crash
            LOGGER.warning("Local model warm-up task failed safely: %s", exc)

    task = asyncio.create_task(_runner(), name="local-model-warmup")
    _ACTIVE_TASKS[key] = task

    def _cleanup(done_task: asyncio.Task[Any]) -> None:
        if _ACTIVE_TASKS.get(key) is done_task:
            _ACTIVE_TASKS.pop(key, None)

    task.add_done_callback(_cleanup)
    return task


def cancel_instance_warmup(bridge_home: Any) -> bool:
    """Cancel any in-flight warm-up task for `bridge_home`."""

    key = _instance_key(bridge_home)
    task = _ACTIVE_TASKS.pop(key, None)
    if task is not None and not task.done():
        task.cancel()
        return True
    return False


__all__ = [
    "DEFAULT_ENABLED",
    "DEFAULT_HLI_BASE_URL",
    "STATE_FILENAME",
    "cancel_instance_warmup",
    "collect_warmup_targets",
    "record_warmup",
    "read_state",
    "run_warmup",
    "schedule_instance_warmup",
    "state_path",
    "warm_one",
]