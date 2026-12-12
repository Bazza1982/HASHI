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
import json
import logging
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Iterable

from orchestrator.config_json import read_config_json

LOGGER = logging.getLogger("BridgeU.LocalModelWarmup")
DEFAULT_ENABLED = False
STATE_FILENAME = "local_model_warmup.json"
SCHEMA_VERSION = 1
WARMUP_TIMEOUT_SECONDS = 900.0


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


def collect_warmup_targets(runtimes: Iterable[Any]) -> list[dict[str, str]]:
    """De-duplicated local HLI targets from the active Agents' configurations.

    A target is one ``base_url`` + ``model`` pair.  Both the hli-api backend
    entries and the her-v2 ``provider: hli`` main configuration count; anything
    without an explicit ``base_url`` is ignored (remote providers are not a
    cold-load problem).
    """

    targets: dict[tuple[str, str], dict[str, str]] = {}
    for runtime in runtimes:
        if runtime is None or getattr(runtime, "is_active", True) is False:
            continue
        entries = _agent_backends(runtime)
        if isinstance(entries, (str, bytes)) or not isinstance(entries, Iterable):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            base_url = str(entry.get("base_url") or "").strip()
            if not base_url:
                continue
            engine = str(entry.get("engine") or "").strip().casefold()
            if engine == "hli-api":
                candidates = [entry.get("model")]
                extra = entry.get("models")
                if isinstance(extra, (list, tuple)):
                    candidates.extend(extra)
                for model in candidates:
                    model = _clean_model(model)
                    if model:
                        targets.setdefault(
                            (base_url, model),
                            {"base_url": base_url, "model": model, "engine": "hli-api"},
                        )
            elif engine == "her-v2":
                her_v2 = entry.get("her_v2")
                main = her_v2.get("main") if isinstance(her_v2, dict) else None
                if not isinstance(main, dict):
                    continue
                if str(main.get("provider") or "").strip().casefold() != "hli":
                    continue
                model = _clean_model(main.get("model"))
                if model:
                    targets.setdefault(
                        (base_url, model),
                        {"base_url": base_url, "model": model, "engine": "her-v2"},
                    )
    return [targets[key] for key in sorted(targets)]


def warm_one(target: dict[str, str], *, timeout: float = WARMUP_TIMEOUT_SECONDS) -> None:
    """Send one lightweight completion request; raises on failure."""

    base_url = str(target["base_url"]).rstrip("/")
    payload = json.dumps(
        {
            "model": target["model"],
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 1,
            "stream": False,
        }
    ).encode("utf-8")
    request = urllib.request.Request(
        f"{base_url}/chat/completions",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    # Local HLI endpoints only; no redirects are needed or followed by policy.
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
        response.read(4096)


async def run_warmup(
    bridge_home: Any,
    runtimes: Iterable[Any],
    *,
    timeout: float = WARMUP_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Warm every distinct target; record the outcome; never raises."""

    targets = collect_warmup_targets(runtimes)
    started = time.monotonic()
    succeeded: list[str] = []
    failed: dict[str, str] = {}
    for target in targets:
        name = f"{target['model']} @ {target['base_url']}"
        try:
            await asyncio.to_thread(warm_one, target, timeout=timeout)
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


__all__ = [
    "DEFAULT_ENABLED",
    "STATE_FILENAME",
    "collect_warmup_targets",
    "record_warmup",
    "read_state",
    "run_warmup",
    "state_path",
    "warm_one",
]