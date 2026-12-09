"""Round-6 regressions for card 1a56b422 (Shadow inbox delivery / transport stop).

Remaining review points kept open on the card:

  P1 a schedule task still waiting on a slot semaphore started its ingress call
     after ``stop()``, so work began during/after shutdown;
  P2 the direct mailbox write skipped the Shadow watcher's own liveness rule:
     with no ``.presence.json`` (or a stale one) the file was written and the
     record advanced to ``scheduled`` while nothing was listening.

The fix reuses ``adapters.shadow_inbox._presence_detail`` (one rule, not two)
and gates the slot waiter on the transport's stop event.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os

import pytest
import types
import unittest
from datetime import datetime, timezone
from pathlib import Path

from adapters.shadow_inbox import _safe_id
from orchestrator.exchange_shadow import (
    ShadowInboxOffline,
    deliver_shadow_inbox,
    presence_online,
    shadow_inbox_dir,
)
from remote import exchange_transport as ET

DELIVERY = {
    "message_id": "mid-1",
    "recipient": {"agent_id": "angie"},
    "agent": "angie",
    "request_id": "req-1",
    "received_at": "2026-12-09T03:00:00Z",
    "is_retry": False,
    "silent": True,
}


def _root_with_workspace(tmp_path: Path) -> Path:
    root = tmp_path / "hashi"
    (root / "state").mkdir(parents=True, exist_ok=True)
    document = {
        "agents": [
            {
                "name": "angie",
                "type": "flex",
                "active_backend": "shadow",
                "allowed_backends": ["shadow"],
                "workspace_dir": "workspaces/reviewer",
                "extra": {},
            }
        ]
    }
    (root / "agents.json").write_text(json.dumps(document), encoding="utf-8")
    return root


def _write_presence(inbox: Path, *, state: str = "listening", age_s: float = 0.0) -> None:
    inbox.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).timestamp() - age_s
    payload = {
        "state": state,
        "updated_at": datetime.fromtimestamp(stamp, timezone.utc).isoformat(),
        "pid": os.getpid(),
    }
    (inbox / ".presence.json").write_text(json.dumps(payload), encoding="utf-8")


def _delivered_name(identity: str) -> str:
    digest = hashlib.sha256(identity.encode()).hexdigest()[:12]
    return f"{_safe_id(identity)}-{digest}"


# --------------------------------------------------------------- presence gate


def test_an_inbox_without_a_presence_marker_is_not_written(tmp_path: Path) -> None:
    root = _root_with_workspace(tmp_path)

    with pytest.raises(ShadowInboxOffline):
        deliver_shadow_inbox(root, DELIVERY, "hello", identity="inbox-key-1")

    inbox = shadow_inbox_dir(root, "angie")
    assert inbox is not None
    assert not list(inbox.glob("message_*.md"))


def test_a_stale_presence_marker_is_not_written(tmp_path: Path) -> None:
    root = _root_with_workspace(tmp_path)
    inbox = shadow_inbox_dir(root, "angie")
    _write_presence(inbox, age_s=600.0)  # ttl for "listening" is 45s

    with pytest.raises(ShadowInboxOffline):
        deliver_shadow_inbox(root, DELIVERY, "hello", identity="inbox-key-1")

    assert not list(inbox.glob("message_*.md"))


def test_a_listening_watcher_still_receives_the_delivery(tmp_path: Path) -> None:
    root = _root_with_workspace(tmp_path)
    inbox = shadow_inbox_dir(root, "angie")
    _write_presence(inbox)

    name = deliver_shadow_inbox(root, DELIVERY, "hello", identity="inbox-key-1")

    assert name is not None
    assert (inbox / name).is_file()


def test_an_already_delivered_letter_is_reported_even_when_the_watcher_stopped(
    tmp_path: Path,
) -> None:
    """Dedupe has to win: the file exists, so the record may advance."""
    root = _root_with_workspace(tmp_path)
    inbox = shadow_inbox_dir(root, "angie")
    identity = "inbox-key-1"
    processed = inbox / "processed"
    processed.mkdir(parents=True, exist_ok=True)
    held = f"message_20261209_030000_000000_{_delivered_name(identity)}.md"
    (processed / held).write_text("---\nagent: angie\n---\nhi\n", encoding="utf-8")

    name = deliver_shadow_inbox(root, DELIVERY, "hello", identity=identity)

    assert name == held
    assert not list(inbox.glob("message_*.md"))


def test_presence_online_uses_the_adapter_rule(tmp_path: Path) -> None:
    root = _root_with_workspace(tmp_path)
    inbox = shadow_inbox_dir(root, "angie")

    online, reason = presence_online(inbox)
    assert online is False
    assert "presence" in reason

    _write_presence(inbox)
    assert presence_online(inbox)[0] is True


# --------------------------------------------------------------- stop contract


class _AsyncCases(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        # The semaphore is module level and binds to the running loop; a fresh
        # loop per case needs a fresh one.
        ET._SCHEDULE_SLOTS = None

    def tearDown(self) -> None:
        ET._SCHEDULE_SLOTS = None

    async def _park_waiter(self, *, stop: bool) -> list[str]:
        started: list[str] = []

        async def post(path, *, prompt, evidence, timeout_total=0.0):
            started.append(prompt)
            return 200, {"ok": True}

        fake = types.SimpleNamespace(
        _post_ingress=post,
        _stop_event=asyncio.Event(),
        _run_generation=0,
    )
        fake._schedule_acked_slot = lambda **kw: ET.ExchangeTransport._schedule_acked_slot(
            fake, **kw
        )

        slots = ET._schedule_slots()
        for _ in range(ET.SCHEDULE_CONCURRENCY):
            await slots.acquire()
        waiter = asyncio.create_task(
            ET.ExchangeTransport._schedule_acked(fake, prompt="queued", evidence={})
        )
        await asyncio.sleep(0)  # the task is now parked on the semaphore
        if stop:
            fake._stop_event.set()
        for _ in range(ET.SCHEDULE_CONCURRENCY):
            slots.release()
        await asyncio.wait_for(waiter, timeout=2.0)
        return started

    async def test_a_slot_waiter_never_starts_work_after_stop(self) -> None:
        assert await self._park_waiter(stop=True) == []

    async def test_a_slot_waiter_still_runs_when_not_stopped(self) -> None:
        assert await self._park_waiter(stop=False) == ["queued"]
