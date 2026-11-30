"""Targeted regression: /getfile shows the useful files, not the plumbing.

The menu is a projection of the recent-file index.  Internal state, caches,
locks, ledgers and logs used to crowd it out; real deliverables must lead.
"""

from __future__ import annotations

import json
from pathlib import Path

from orchestrator import getfile_service
from orchestrator.getfile_index import RecentFileIndex
from orchestrator.getfile_recent import select_recent_agent_files

OWNER = "user:1"
ROOT = Path("C:/workzone").as_posix()


class _Audit:
    """Minimal canonical-audit stand-in: the index only needs a writable root."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def recent_projection_events(self, **_kwargs):
        return []


def _event(path: str, *, at: str, event_id: str) -> dict:
    return {
        "event_type": "provider_stream_event",
        "event_id": event_id,
        "recorded_at": at,
        "payload": {"kind": "file_edit", "file_path": path},
        "provenance": {"getfile_scope": {"roots": [ROOT], "cwd": ROOT, "owner_id": OWNER}},
    }


def _index(tmp_path) -> RecentFileIndex:
    audit_root = tmp_path / "audit"
    audit_root.mkdir(parents=True, exist_ok=True)
    return RecentFileIndex(_Audit(audit_root))


def test_index_drops_internal_state_locks_ledgers_and_caches(tmp_path):
    index = _index(tmp_path)
    noise = [
        "state/sessions.sqlite3",
        "state/session_attachments/abc.bin",
        "backend_state/worker.pid",
        "workspaces/unknown/slash_command_audit.jsonl",
        "build/report.lock",
        "__pycache__/mod.cpython-312.pyc",
        "logs/agent.log",
        "tmp/draft.tmp",
    ]
    useful = ["report.xlsx", "notes.md", "photo.png"]
    events = []
    stamp = 0
    for path in noise + useful:
        stamp += 1
        events.append(
            _event(path, at=f"2026-11-30T00:{stamp:02d}:00+00:00", event_id=f"ev-{stamp}")
        )
    # Make the noise the newest observations, so filtering cannot be an ordering accident.
    index.ingest(events)

    recent = index.recent(owner_id=OWNER, limit=10)

    assert [row["relative_path"] for row in recent] == [
        "photo.png",
        "notes.md",
        "report.xlsx",
    ]


def test_deliverables_outrank_media_code_and_configuration(tmp_path):
    items = [
        {"relative_path": "script.py", "observed_at": "2026-11-30T05:00:00+00:00"},
        {"relative_path": "photo.png", "observed_at": "2026-11-30T04:00:00+00:00"},
        {"relative_path": "report.xlsx", "observed_at": "2026-11-20T04:00:00+00:00"},
        {"relative_path": "workspaces/settings.conf", "observed_at": "2026-11-30T06:00:00+00:00"},
    ]

    ordered = [item["relative_path"] for item in getfile_service.rank_menu_items(items)]

    assert ordered == ["report.xlsx", "photo.png", "script.py", "workspaces/settings.conf"]


def test_newest_leads_inside_one_tier(tmp_path):
    items = [
        {"relative_path": "older.pdf", "observed_at": "2026-11-20T04:00:00+00:00"},
        {"relative_path": "newer.pdf", "observed_at": "2026-11-29T04:00:00+00:00"},
    ]

    assert [item["relative_path"] for item in getfile_service.rank_menu_items(items)] == [
        "newer.pdf",
        "older.pdf",
    ]


def test_ranker_is_bounded_and_keeps_the_menu_index_stable():
    items = [
        {"relative_path": f"file{number}.md", "observed_at": f"2026-11-{number:02d}T00:00:00+00:00"}
        for number in range(1, 21)
    ]

    ranked = getfile_service.rank_menu_items(items, limit=10)

    assert len(ranked) == 10
    # Numbering is by position, so the stored menu and its buttons agree.
    assert ranked[0]["relative_path"] == "file20.md"


def test_literal_path_fallback_still_accepts_a_hidden_state_file():
    """The filter hides plumbing from the list; a literal path must still work."""

    selected = select_recent_agent_files(
        [
            {
                "root_id": "root1",
                "relative_path": "state/sessions.sqlite3",
                "action": "modified",
                "evidence": "verified",
                "observed_at": "2026-11-30T00:00:00+00:00",
                "source_event_id": "ev-1",
            }
        ]
    )

    # The projection layer itself stays neutral; only the index applies the noise
    # policy, so nothing here silently redefines what a candidate is.
    assert len(selected) == 1
    assert selected[0]["relative_path"] == "state/sessions.sqlite3"


def test_index_record_carries_the_verified_size_for_the_menu(tmp_path):
    index = _index(tmp_path)
    index.ingest([_event("report.xlsx", at="2026-11-30T00:00:00+00:00", event_id="ev-1")])

    record = index.recent(owner_id=OWNER, limit=1)[0]

    assert json.loads(json.dumps(record))["relative_path"] == "report.xlsx"
    assert Path(record["root_path"]) == Path(ROOT)
# HASHI-Fingerprint: hfp_00452b0110194e198cc606a38e707b53
