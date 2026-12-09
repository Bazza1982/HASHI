"""A public Exchange delivery for a Shadow agent must reach that agent's inbox.

The schedule path demanded a live runtime for every recipient.  A Shadow agent
runs no Worker of its own, so after a restart its delivery looped: claimed,
rejected as ``ExchangeIngressUnavailable``, released back to ``accepted``, and
retried by the recovery scanner forever while the sender saw a 503.

The fix writes Shadow deliveries straight into the inbox before the runtime
gate.  These cases drive the real ingress service (real inbox store, real
config files) with a runtime that disappears between accept and schedule, which
is the production sequence.
"""

import asyncio
import json
import time

import pytest

from orchestrator.exchange_ingress import (
    ExchangeIngressService,
    ExchangeIngressUnavailable,
)
from orchestrator.exchange_shadow import deliver_shadow_inbox
from orchestrator.session_store import SessionStore
from tests.test_exchange_ingress import _configure, _delivery, _evidence


class _Runtime:
    startup_success = True

    async def enqueue_api_text(self, text, **kwargs):  # pragma: no cover - not reached
        raise AssertionError("a Shadow delivery must not start a run")

    async def enqueue_api_text_blocking(self, *args, **kwargs):  # pragma: no cover
        raise AssertionError("a Shadow delivery must not start a run")


def _set_agent_backend(root, *, backend, allowed, extra=None):
    """Rewrite the configured agent row used by ``_delivery()``."""

    path = root / "agents.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    rows = document.setdefault("agents", [])
    for row in rows:
        if str(row.get("name") or "") == "reviewer":
            row["active_backend"] = backend
            row["allowed_backends"] = allowed
            row["extra"] = dict(extra or {})
            break
    else:  # pragma: no cover - the shared fixture always configures this agent
        raise AssertionError("reviewer row missing from the shared fixture")
    path.write_text(json.dumps(document), encoding="utf-8")


def _listen(inbox) -> None:
    """Stand in for a working Shadow watcher: it publishes a live marker."""
    inbox.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())
    (inbox / ".presence.json").write_text(
        json.dumps({"state": "processing", "updated_at": stamp}), encoding="utf-8"
    )


def _shadow_ingress(tmp_path):
    inbox = tmp_path / "workspaces" / "reviewer" / "inbox"
    _listen(inbox)
    _configure(tmp_path)
    _set_agent_backend(
        tmp_path,
        backend="shadow",
        allowed=[{"engine": "shadow"}],
        extra={"inbox_dir": str(inbox)},
    )
    delivery = _delivery()
    prompt, evidence = _evidence(tmp_path, delivery)
    runtimes = {"reviewer": _Runtime()}
    service = ExchangeIngressService(
        hashi_root=tmp_path,
        runtime_map=lambda: dict(runtimes),
        session_store=SessionStore(
            tmp_path / "state" / "sessions.sqlite3",
            instance_id="HASHI2",
        ),
    )
    return service, delivery, prompt, evidence, runtimes, inbox


def test_a_shadow_delivery_reaches_the_inbox_without_a_runtime(tmp_path):
    service, delivery, prompt, evidence, runtimes, inbox = _shadow_ingress(tmp_path)

    accepted = service.accept(evidence=evidence, prompt=prompt)
    assert accepted.state == "accepted"

    # The Worker restarted: the recipient runtime is gone, as in production.
    runtimes.clear()

    started = time.monotonic()
    scheduled = asyncio.run(service.schedule(evidence=evidence, prompt=prompt))
    elapsed = time.monotonic() - started

    assert scheduled.state == "scheduled"
    assert getattr(scheduled, "run_id", None) is None
    assert getattr(scheduled, "session_id", None) is None
    assert elapsed < 2.0, f"inbox write took {elapsed:.2f}s"

    files = sorted(inbox.glob("message_*.md"))
    assert len(files) == 1
    body = files[0].read_text(encoding="utf-8")
    assert body.startswith("---")
    assert str(delivery["message_id"]) in body
    assert "agent: \"reviewer\"" in body


def test_a_retried_shadow_delivery_does_not_add_a_second_file(tmp_path):
    service, delivery, prompt, evidence, runtimes, inbox = _shadow_ingress(tmp_path)
    service.accept(evidence=evidence, prompt=prompt)
    runtimes.clear()

    first = deliver_shadow_inbox(tmp_path, delivery, prompt)
    second = deliver_shadow_inbox(tmp_path, delivery, prompt)

    assert first is not None and first == second
    assert len(list(inbox.glob("message_*.md"))) == 1


def test_an_agent_with_a_runtime_backend_keeps_the_existing_rejection(tmp_path):
    _configure(tmp_path)
    _set_agent_backend(
        tmp_path,
        backend="her-v2",
        allowed=[{"engine": "her-v2"}],
    )
    delivery = _delivery()
    prompt, evidence = _evidence(tmp_path, delivery)
    runtimes = {"reviewer": _Runtime()}
    service = ExchangeIngressService(
        hashi_root=tmp_path,
        runtime_map=lambda: dict(runtimes),
        session_store=SessionStore(
            tmp_path / "state" / "sessions.sqlite3",
            instance_id="HASHI2",
        ),
    )
    service.accept(evidence=evidence, prompt=prompt)
    runtimes.clear()

    with pytest.raises(ExchangeIngressUnavailable):
        asyncio.run(service.schedule(evidence=evidence, prompt=prompt))

    assert not (tmp_path / "workspaces").exists()
