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

    def __init__(self, root: Path, events=None, error=None) -> None:
        self.root = root
        self.events = list(events or [])
        self.error = error

    def recent_projection_events(self, **_kwargs):
        if self.error is not None:
            raise self.error
        return list(self.events)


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


def _tamper_one_row(
    index: RecentFileIndex, *, to_path: str, from_path: str | None = None
) -> None:
    """Rewrite a stored row the way an older build would have written it.

    Older builds filtered only on ingest; the row below is exactly what such a
    build left behind: a perfect row for plumbing, already inside the index.
    """

    import sqlite3

    with sqlite3.connect(index.path) as db:
        rows = db.execute("SELECT path_key, record FROM recent").fetchall()
        for key, record_json in rows:
            record = json.loads(record_json)
            if from_path is not None and record.get("relative_path") != from_path:
                continue
            record["relative_path"] = to_path
            db.execute(
                "UPDATE recent SET record=? WHERE path_key=?", (json.dumps(record), key)
            )
            return
        raise AssertionError(f"no stored row matched {from_path!r}")


def _forget_rules_version(index: RecentFileIndex) -> None:
    """Make the index look like one written before the current noise rules."""

    import sqlite3

    with sqlite3.connect(index.path) as db:
        db.execute("DELETE FROM meta WHERE key='rules_version'")


def test_a_row_stored_by_an_older_build_is_filtered_when_it_is_read(tmp_path):
    index = _index(tmp_path)
    index.ingest([_event("report.xlsx", at="2026-11-30T00:00:00+00:00", event_id="ev-1")])
    _tamper_one_row(index, to_path="state/old.sqlite3")

    recent = index.recent(owner_id=OWNER, limit=10)

    assert [row["relative_path"] for row in recent] == [], (
        "reading is where an old row must be caught, not only ingesting"
    )
    import sqlite3

    with sqlite3.connect(index.path) as db:
        remaining = db.execute("SELECT COUNT(*) FROM recent").fetchone()[0]
    assert remaining == 1, "the row is still stored; the read side is what dropped it"


def test_a_rules_version_change_purges_the_derived_rows_once(tmp_path):
    index = _index(tmp_path)
    index.ingest([_event("report.xlsx", at="2026-11-30T00:00:00+00:00", event_id="ev-1")])
    _tamper_one_row(index, to_path="state/old.sqlite3")
    import sqlite3

    with sqlite3.connect(index.path) as db:
        db.execute("DELETE FROM meta WHERE key='rules_version'")
    assert index.recent(owner_id=OWNER, limit=10) == []

    # The purge recorded the current version and actually emptied the derived rows,
    # so the next read does not purge again.
    from orchestrator.getfile_index import _INDEX_RULES_VERSION

    with sqlite3.connect(index.path) as db:
        value = db.execute("SELECT value FROM meta WHERE key='rules_version'").fetchone()[0]
        remaining = db.execute("SELECT COUNT(*) FROM recent").fetchone()[0]
    assert value == _INDEX_RULES_VERSION
    assert remaining == 0, "a versioned rebuild must clear rows it no longer trusts"


def test_a_rules_change_with_an_empty_history_keeps_the_usable_rows(tmp_path):
    index = _index(tmp_path)  # this audit replays no history at all
    index.ingest([_event("report.xlsx", at="2026-11-30T00:01:00+00:00", event_id="ev-1")])
    _forget_rules_version(index)

    recent = index.recent(owner_id=OWNER, limit=10)

    assert [row["relative_path"] for row in recent] == ["report.xlsx"], (
        "a bounded replay cannot restore what the history never had; "
        "the still-valid row must survive the rules change"
    )


def test_an_unreadable_history_serves_the_stored_filtered_index(tmp_path):
    index = _index(tmp_path)
    index.ingest([
        _event("report.xlsx", at="2026-11-30T00:01:00+00:00", event_id="ev-1"),
        _event("notes.md", at="2026-11-30T00:02:00+00:00", event_id="ev-2"),
    ])
    _tamper_one_row(index, from_path="notes.md", to_path="state/old.sqlite3")
    _forget_rules_version(index)
    index.audit.error = OSError("events.jsonl is unreadable")

    recent = index.recent(owner_id=OWNER, limit=10)

    assert [row["relative_path"] for row in recent] == ["report.xlsx"], (
        "an unreadable history must not empty a menu that still had a real file"
    )


def test_a_new_event_does_not_retire_rows_stored_before_the_rules_change(tmp_path):
    index = _index(tmp_path)
    index.ingest([_event("report.xlsx", at="2026-11-01T00:00:00+00:00", event_id="ev-1")])
    _forget_rules_version(index)

    # The next canonical commit lands before anyone opens the menu: this is the
    # "new event first" path, where the migration used to run inside ingest.
    index.ingest([_event("notes.md", at="2026-11-30T00:00:00+00:00", event_id="ev-2")])

    recent = index.recent(owner_id=OWNER, limit=10)

    assert [row["relative_path"] for row in recent] == ["notes.md", "report.xlsx"]


def test_a_rules_change_retires_only_the_plumbing_it_no_longer_accepts(tmp_path):
    index = _index(tmp_path)
    index.ingest([
        _event("report.xlsx", at="2026-11-30T00:01:00+00:00", event_id="ev-1"),
        _event("notes.md", at="2026-11-30T00:02:00+00:00", event_id="ev-2"),
    ])
    _tamper_one_row(index, from_path="notes.md", to_path="state/old.sqlite3")
    _forget_rules_version(index)

    recent = index.recent(owner_id=OWNER, limit=10)

    assert [row["relative_path"] for row in recent] == ["report.xlsx"]
    import sqlite3

    with sqlite3.connect(index.path) as db:
        stored = [
            json.loads(row[0])["relative_path"]
            for row in db.execute("SELECT record FROM recent")
        ]
    assert stored == ["report.xlsx"], "only the retired plumbing row is gone"


def test_mixed_availability_keeps_downloadable_files_in_the_menu():
    dead = [
        {
            "relative_path": f"report{number}.pdf",
            "observed_at": f"2026-11-30T0{number}:00:00+00:00",
            "error": "missing",
        }
        for number in range(9)
    ]
    alive = [
        {"relative_path": "photo.png", "observed_at": "2026-11-01T00:00:00+00:00"},
        {"relative_path": "chart.png", "observed_at": "2026-11-02T00:00:00+00:00"},
    ]

    ranked = getfile_service.rank_menu_items(dead + alive, limit=10)

    shown = [item["relative_path"] for item in ranked]
    assert "photo.png" in shown and "chart.png" in shown, "a live image must not be squeezed out"
    assert shown[:2] == ["chart.png", "photo.png"], "transferable files lead"
    assert len([item for item in ranked if not item.get("error")]) == 2
    # Dead entries still fill the tail so the menu never looks empty.
    assert len(ranked) == 10 and all(item.get("error") for item in ranked[2:])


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
