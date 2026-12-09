"""Round-5 regressions for card 1a56b422 (Shadow inbox delivery).

Review points (round 4, PR #387 @ 50bcc557):
  P1 a canonical ``@home/`` workspace path still resolved next to the instance,
     so the delivery landed in a literal ``@home`` directory and the record was
     marked ``scheduled`` anyway;
  P1 a delivery whose inbox write succeeded but whose ``mark_scheduled`` failed
     was retried after the Shadow watcher archived the file into ``processed/``;
     dedupe only looked at the live inbox, so the same letter was written twice.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from orchestrator.exchange_shadow import deliver_shadow_inbox, shadow_inbox_dir

DELIVERY = {
    "message_id": "mid-1",
    "recipient": {"agent_id": "angie"},
    "agent": "angie",
    "request_id": "req-1",
    "received_at": "2026-12-09T03:00:00Z",
    "is_retry": False,
    "silent": True,
}


def _listen(inbox) -> None:
    """Stand in for a working Shadow watcher: it publishes a live marker."""
    inbox.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())
    (inbox / ".presence.json").write_text(
        json.dumps({"state": "processing", "updated_at": stamp}), encoding="utf-8"
    )


def _root_with_workspace(tmp_path: Path, workspace: str) -> Path:
    root = tmp_path / "hashi"
    (root / "state").mkdir(parents=True, exist_ok=True)
    document = {
        "agents": [
            {
                "name": "angie",
                "type": "flex",
                "active_backend": "shadow",
                "allowed_backends": ["shadow"],
                "workspace_dir": workspace,
                "extra": {},
            }
        ]
    }
    (root / "agents.json").write_text(json.dumps(document), encoding="utf-8")
    resolved = shadow_inbox_dir(root, "angie")
    if resolved is not None:
        _listen(resolved)
    return root


def test_an_home_prefixed_workspace_resolves_inside_the_instance(tmp_path: Path) -> None:
    root = _root_with_workspace(tmp_path, "@home/workspaces/reviewer")

    inbox = shadow_inbox_dir(root, "angie")

    assert inbox == (root / "workspaces" / "reviewer" / "inbox").resolve()
    assert not (root / "@home").exists()

    name = deliver_shadow_inbox(root, DELIVERY, "hello", identity="inbox-key-1")

    assert name is not None
    assert (root / "workspaces" / "reviewer" / "inbox" / name).is_file()


def test_an_archived_delivery_is_not_written_again(tmp_path: Path) -> None:
    root = _root_with_workspace(tmp_path, "@home/workspaces/reviewer")
    inbox = root / "workspaces" / "reviewer" / "inbox"

    first = deliver_shadow_inbox(root, DELIVERY, "hello", identity="inbox-key-1")
    assert first is not None

    # The Shadow watcher handles a letter by moving it into processed/.
    archived = inbox / "processed"
    archived.mkdir(parents=True, exist_ok=True)
    (inbox / first).rename(archived / first)

    # The recovery loop retries the same delivery after the state commit failed.
    again = deliver_shadow_inbox(root, DELIVERY, "hello", identity="inbox-key-1")

    assert again == first
    assert list(inbox.glob("message_*.md")) == []
    assert [p.name for p in archived.glob("message_*.md")] == [first]
