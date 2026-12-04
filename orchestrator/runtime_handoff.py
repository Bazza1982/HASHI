"""PAO owner of durable shared-process handoff and recovery metadata."""

from __future__ import annotations

import json
import logging
from pathlib import Path

from orchestrator.kernel_process import instance_runtime_dir, write_record
from orchestrator.runtime_contract import compare_runtime_fingerprints
from orchestrator.telegram_delivery_state import telegram_bot_fingerprint

LOGGER = logging.getLogger("BridgeU.Orchestrator")


def worker_is_serviceable(handle, startup_state: str | None = None) -> bool:
    """Whether this handle's Worker can still serve a request right now.

    A handle outlives its Worker: when one exits the supervisor keeps the handle
    and its route so in-flight calls fail explicitly. The runtimes table alone
    therefore proves nothing about what was running, and a replacement must only
    require what could actually serve before it started.

    Being alive is not the same as serving either: a Worker that is paused,
    refusing work or whose backend never became ready still has a live process.
    The startup readiness rule already draws that line, so the Worker's own
    phase/accepting/backend verdict is delegated to it instead of restated here.
    """

    if handle is None:
        return False
    client = getattr(handle, "client", None)
    if client is None:
        # Non-Worker runtimes (standalone flexible Agents) keep today's answer.
        return True
    if bool(getattr(client, "closed", False)):
        return False
    process = getattr(client, "process", None)
    is_alive = getattr(process, "is_alive", None)
    if callable(is_alive):
        try:
            if not bool(is_alive()):
                return False
        except Exception:
            return False
    if getattr(handle, "_offline_error", None):
        return False
    metadata = dict(getattr(handle, "metadata", {}) or {})
    phase = str(metadata.get("worker_phase") or "").upper()
    if phase or metadata.get("worker_accepting") is not None:
        # Imported here so module import order cannot make a cycle.
        from orchestrator.startup_manager import StartupManager

        return StartupManager._runtime_is_online(handle, startup_state or "")
    if startup_state is not None:
        return startup_state in {"online", "local"}
    return True


def live_agent_names(app, startup_states=None) -> list[str]:
    """Names of the Agents whose Worker actually serves right now."""

    states = startup_states or {}
    return [
        handle.name
        for handle in getattr(app, "runtimes", ())
        if worker_is_serviceable(handle, states.get(handle.name))
    ]


def snapshot(app, *, serving_only: bool = False, serving_names=None) -> dict:
    """Handoff metadata for this shared process.

    ``serving_only`` builds the hot-replacement baseline: only Agents whose
    Worker still answers. A crash-recovery checkpoint keeps every retained handle
    instead, so an Agent that had already failed before the crash is still
    retried when the instance comes back.

    ``serving_names`` is that same baseline recorded *before* the Workers were
    drained. Draining deliberately leaves every Worker DRAINING/QUIESCED, so a
    readiness probe taken afterwards could not tell an Agent that never served
    from one this cutover just paused.
    """

    recorded = None if serving_names is None else set(serving_names)
    generations = {}
    agents = {}
    for handle in app.runtimes:
        if recorded is not None:
            serving = handle.name in recorded
        elif serving_only:
            serving = worker_is_serviceable(handle)
        else:
            serving = True
        if not serving:
            # An offline or paused Worker keeps its handle and route, but it was
            # not serving: requiring the candidate to restore it would let one
            # already-failed Agent decide the whole replacement.
            LOGGER.warning(
                "Agent %s was not serving before the handover; leaving it out "
                "of the replacement baseline",
                getattr(handle, "name", "?"),
            )
            continue
        client = handle.client
        generation_id = client.generation_id
        agents[handle.name] = generation_id
        generations[generation_id] = {
            "generation": client.generation.to_dict(),
            "root": str(client.generation_root),
        }
    return {
        "agents": list(agents),
        "manually_stopped_agents": sorted(
            getattr(getattr(app, "agent_lifecycle", None), "manually_stopped_agents", ())
        ),
        "agent_generations": agents,
        "generations": generations,
        "telegram_offsets": {
            name: getattr(ingress, "acknowledged_offset", ingress.offset)
            for name, ingress in app.function_workers._telegram_ingress.items()
        },
        "telegram_bot_offsets": {
            name: {"offset": getattr(ingress, "acknowledged_offset", ingress.offset), "bot_fingerprint": fingerprint}
            for name, ingress in app.function_workers._telegram_ingress.items()
            if (fingerprint := telegram_bot_fingerprint(getattr(ingress, "token", None)))
        },
        "services": [
            name
            for name in ("workbench_api", "api_gateway")
            if getattr(app, name, None) is not None
        ],
    }


def persist(app) -> None:
    if (
        not getattr(app, "_shared_committed", False)
        or getattr(app, "_handoff_draining", False)
        or getattr(app, "is_stopping", False)
    ):
        return
    write_record(
        instance_runtime_dir(app.paths.bridge_home) / "function-topology.json",
        {
            "schema": 1,
            "shared_generation_id": app.shared_generation_id,
            "handoff": snapshot(app),
        },
    )


def checkpoint_offset(
    bridge_home, agent: str, offset: int | None, *, bot_fingerprint: str | None = None
) -> None:
    path = instance_runtime_dir(bridge_home) / "telegram-offsets.json"
    offsets = _read_cursor_file(path)
    offsets[agent] = offset
    write_record(path, offsets)
    if bot_fingerprint:
        # Keep the legacy numeric projection readable by rollback generations.
        # New generations restore this atomic identity/offset pair instead of
        # interpreting a cursor from a different Bot as an acknowledgement.
        identities_path = path.with_name("telegram-bot-offsets.json")
        identities = _read_cursor_file(identities_path)
        identities[agent] = {"offset": offset, "bot_fingerprint": bot_fingerprint}
        write_record(identities_path, identities)


def _later_offset(left, right):
    values = [value for value in (left, right) if type(value) is int]
    return max(values) if values else None


def _read_cursor_file(path: Path) -> dict:
    """A resume cursor is a hint: a torn file must never block recovery."""

    if not path.exists():
        return {}
    try:
        saved = json.loads(path.read_text())
    except (OSError, ValueError):
        LOGGER.warning(
            "Telegram cursor %s is unreadable; continuing without it",
            path.name,
            exc_info=True,
        )
        return {}
    if not isinstance(saved, dict):
        LOGGER.warning(
            "Telegram cursor %s is not an object; continuing without it",
            path.name,
        )
        return {}
    return saved


def load(app) -> dict:
    root = instance_runtime_dir(app.paths.bridge_home)
    record = json.loads((root / "function-topology.json").read_text())
    if (
        record.get("schema") != 1
        or record.get("shared_generation_id") != app.shared_generation_id
    ):
        raise ValueError(
            "shared recovery checkpoint does not match the committed generation"
        )
    handoff = record["handoff"]
    offsets = handoff.setdefault("telegram_offsets", {})
    for name, offset in _read_cursor_file(root / "telegram-offsets.json").items():
        offsets[name] = _later_offset(offsets.get(name), offset)
    saved_bots = _read_cursor_file(root / "telegram-bot-offsets.json")
    if saved_bots:
        pairs = handoff.setdefault("telegram_bot_offsets", {})
        for name, saved in saved_bots.items():
            if not isinstance(saved, dict):
                continue
            prior = pairs.get(name) or {}
            if prior.get("bot_fingerprint") == saved.get("bot_fingerprint"):
                saved = {**saved, "offset": _later_offset(prior.get("offset"), saved.get("offset"))}
            pairs[name] = saved
            offsets[name] = saved.get("offset")
    return handoff


def agent_artifacts(app, handoff: dict) -> dict:
    from orchestrator.function_worker_supervisor import (
        generation_from_dict,
        verify_generation_artifact,
    )

    result = {}
    for name in handoff["agents"]:
        try:
            # A missing per-Agent mapping is as local as a missing artifact:
            # this Agent starts from the current generation instead of aborting
            # recovery for every other Agent.
            generation_id = handoff["agent_generations"][name]
            stored = handoff["generations"][generation_id]
            generation = generation_from_dict(stored["generation"])
            root = Path(stored["root"]).resolve()
            artifact_generation_id = generation.manifest.generation_id
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            LOGGER.warning(
                "Agent %s has no usable recovery artifact (%s); starting it "
                "from the current generation",
                name,
                type(exc).__name__,
            )
            continue
        expected_root = (
            app.paths.bridge_home
            / "state"
            / "function_generations"
            / generation_id.removeprefix("sha256:")
        ).resolve()
        if root != expected_root or artifact_generation_id != generation_id:
            raise ValueError(
                "Agent recovery artifact is outside its instance or generation"
            )
        try:
            compare_runtime_fingerprints(
                app.runtime_fingerprint, generation.receipt.runtime
            )
            verify_generation_artifact(root, generation)
        except Exception as exc:
            # A deleted, torn or stale artifact is local to this Agent: start
            # it from the current generation instead of blocking recovery.
            LOGGER.warning(
                "Agent %s recovery artifact is unusable (%s: %s); starting "
                "it from the current generation",
                name,
                type(exc).__name__,
                exc,
            )
            continue
        result[name] = (generation, root)
    return result
