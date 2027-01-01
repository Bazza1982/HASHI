from __future__ import annotations

import json
import os
import time
from pathlib import Path

from orchestrator import jsonl_rotation
from orchestrator.bootstrap_logging import cleanup_old_logs
from orchestrator.canonical_audit import CanonicalAuditStore

RAW_AUTH = {
    "allow_raw_audit": True,
    "actor": "auditor",
    "purpose": "log diet review follow-up verification",
}


def _store(tmp_path: Path, **config) -> CanonicalAuditStore:
    return CanonicalAuditStore(
        tmp_path,
        instance_id="HASHI2",
        agent_id="rika",
        config=config or None,
    )


def _make_directory_link(target: Path, link: Path) -> bool:
    try:
        if os.name == "nt":
            import _winapi

            _winapi.CreateJunction(str(target), str(link))
        else:
            os.symlink(target, link, target_is_directory=True)
    except (OSError, ImportError):
        return False
    return True


def test_startup_cleanup_skips_junctions_symlinks_and_reparse_points(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("HASHI_VERBOSE_LOGS", raising=False)
    logs = tmp_path / "logs"
    agent = logs / "agentA"
    agent.mkdir(parents=True)

    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    victim_dir_file = outside_dir / "victim_dir.txt"
    victim_dir_file.write_text("keep dir", encoding="utf-8")

    outside_file = tmp_path / "outside_log.txt"
    outside_file.write_text("keep file", encoding="utf-8")

    # A junction named like an expired session directory must not be walked
    # or removed, and its external target must survive.
    junction_session = agent / "2020-01-01_000000"
    assert _make_directory_link(outside_dir, junction_session)

    # A linked worker log must be skipped instead of unlinking/traversing.
    workers = logs / "function-workers"
    workers.mkdir()
    linked_worker = workers / "worker-99999.log"
    try:
        os.symlink(outside_file, linked_worker)
        linked_worker_created = True
    except OSError:
        linked_worker_created = False

    # A normal expired directory must still be cleaned.
    expired = agent / "2020-01-02_000000"
    expired.mkdir()
    (expired / "old.log").write_text("old", encoding="utf-8")

    future = time.time() + 200 * 24 * 60 * 60
    result = cleanup_old_logs(logs, max_age_days=1, now=future)

    assert outside_dir.is_dir()
    assert victim_dir_file.read_text(encoding="utf-8") == "keep dir"
    assert outside_file.read_text(encoding="utf-8") == "keep file"
    assert junction_session.exists()
    if linked_worker_created:
        assert linked_worker.is_symlink() or linked_worker.exists()
    assert not expired.exists()
    assert result["dirs"] == 1


def test_workspace_rotation_stat_failure_restores_layout_and_appends(
    tmp_path, monkeypatch
):
    path = tmp_path / "workspace_audit.jsonl"
    path.write_text("live-line\n", encoding="utf-8")
    backup_one = jsonl_rotation._backup_path(path, 1)
    backup_one.write_text("old-backup\n", encoding="utf-8")

    real_stat = Path.stat

    def failing_backup_stat(self, *args, **kwargs):
        if Path(self) == backup_one:
            raise PermissionError(
                13, "simulated WinError 21 (device not ready)", None, 21
            )
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", failing_backup_stat)

    rotated = jsonl_rotation.rotate_if_needed(
        path, 4096, max_bytes=16, backup_count=2
    )

    assert rotated is False
    assert path.read_text(encoding="utf-8") == "live-line\n"
    assert backup_one.read_text(encoding="utf-8") == "old-backup\n"
    assert not path.with_name(f".{path.name}.rotating").exists()
    assert not list(tmp_path.glob("*.old"))

    # The append still degrades to the restored live file, never silently
    # overwriting the hidden backup.
    jsonl_rotation.append_jsonl_line(path, "next-line")
    assert path.read_text(encoding="utf-8") == "live-line\nnext-line\n"
    assert backup_one.read_text(encoding="utf-8") == "old-backup\n"


def test_oversized_history_defers_automatic_retention_and_keeps_references(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("HASHI_VERBOSE_LOGS", raising=False)
    config = {
        "events_max_bytes": 4096,
        "events_backup_count": 2,
        "artifact_threshold_bytes": 512,
        "artifact_max_bytes": 1,
    }
    store = _store(tmp_path, **config)
    event_id = store.record("chat_exchange", {"blob": "A" * 4096})
    assert event_id
    event = store.read_events(RAW_AUTH)[0]
    referenced = store.root / event["payload"]["blob"]["$artifact"]["relative_path"]
    assert referenced.exists()

    # Simulate a fresh process and an oversized legacy historical segment that
    # natural rotation has not retired yet.
    store.retention_stamp_path.unlink(missing_ok=True)
    orphan = store.artifact_dir / "zz" / "orphan.bin"
    orphan.parent.mkdir(parents=True, exist_ok=True)
    orphan.write_bytes(b"o" * 1024)
    legacy = store.events_path.with_name("events.jsonl.1")
    legacy.write_bytes(b"\n" * (300 * 1024))

    calls: list[int] = []
    original_scan = CanonicalAuditStore._referenced_artifact_paths

    def spy(self):
        calls.append(1)
        return original_scan(self)

    monkeypatch.setattr(CanonicalAuditStore, "_referenced_artifact_paths", spy)

    reopened = _store(tmp_path, **config)
    reopened.record("chat_exchange", {"blob": "B" * 120})
    # First write must neither hold the exclusive lock for a full historical
    # scan nor delete the referenced artifact.
    assert calls == []
    stamp = json.loads(reopened.retention_stamp_path.read_text(encoding="utf-8"))
    assert stamp["deferred_bytes"] > reopened._artifact_retention_scan_budget()
    assert orphan.exists()
    assert referenced.exists()

    # Once natural retirement shrinks the history, the deferred clean-up runs
    # and still protects referenced evidence.
    legacy.unlink()
    reopened.record("chat_exchange", {"blob": "C" * 120})
    assert calls
    assert not orphan.exists()
    assert referenced.exists()


def test_new_store_reuses_persisted_retention_clock_without_rescan(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("HASHI_VERBOSE_LOGS", raising=False)
    config = {"artifact_threshold_bytes": 512, "artifact_max_bytes": 1}
    first = _store(tmp_path, **config)
    first.record("chat_exchange", {"blob": "A" * 4096})
    assert first.retention_stamp_path.exists()

    calls: list[int] = []
    original_scan = CanonicalAuditStore._referenced_artifact_paths

    def spy(self):
        calls.append(1)
        return original_scan(self)

    monkeypatch.setattr(CanonicalAuditStore, "_referenced_artifact_paths", spy)

    reopened = _store(tmp_path, **config)
    reopened.record("chat_exchange", {"blob": "B" * 120})
    assert calls == []


def test_recent_projection_recovery_spans_rotated_segments(tmp_path, monkeypatch):
    monkeypatch.delenv("HASHI_VERBOSE_LOGS", raising=False)
    store = _store(tmp_path, events_max_bytes=2048, events_backup_count=2)
    for index in range(40):
        store.record("tool_call", {"index": index, "value": "x" * 120})
    assert store.events_path.with_name("events.jsonl.1").exists()

    expected = [
        event["payload"]["index"]
        for event in store.read_events(RAW_AUTH)
        if event["event_type"] == "tool_call"
    ]
    assert len(expected) > 4 and expected[-1] == 39

    projected = store.recent_projection_events(
        authorization=RAW_AUTH, max_bytes=1024 * 1024, limit=2000
    )
    indexes = [event["payload"]["index"] for event in projected]
    assert indexes == expected
    assert indexes == sorted(indexes)

    limited = store.recent_projection_events(
        authorization=RAW_AUTH, max_bytes=1024 * 1024, limit=3
    )
    assert [event["payload"]["index"] for event in limited] == expected[-3:]

    bounded = store.recent_projection_events(
        authorization=RAW_AUTH, max_bytes=600, limit=2000
    )
    bounded_indexes = [event["payload"]["index"] for event in bounded]
    assert bounded_indexes == expected[-len(bounded_indexes) :]
    assert bounded_indexes and bounded_indexes[-1] == 39


def _track_fsync(monkeypatch) -> list[int]:
    real_fsync = os.fsync
    fsync_calls: list[int] = []

    def tracked_fsync(fd: int) -> None:
        fsync_calls.append(fd)
        real_fsync(fd)

    monkeypatch.setattr("orchestrator.canonical_audit.os.fsync", tracked_fsync)
    return fsync_calls


def test_audit_batch_keeps_a_single_fsync_when_retention_maintenance_runs(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("HASHI_VERBOSE_LOGS", raising=False)
    store = _store(tmp_path, artifact_threshold_bytes=512, artifact_max_bytes=1)
    fsync_calls = _track_fsync(monkeypatch)

    event_ids = store.record_many(
        {
            "event_type": "provider_stream_event",
            "payload": {"raw_delta": f"chunk-{index}"},
            "request_id": "req-batch",
        }
        for index in range(50)
    )

    # Maintenance bookkeeping must never add a second fsync to the batch.
    assert len(event_ids) == 50
    assert len(fsync_calls) == 1


def test_consecutive_deferred_batches_write_the_stamp_once_and_keep_one_fsync(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("HASHI_VERBOSE_LOGS", raising=False)
    config = {
        "events_max_bytes": 4096,
        "events_backup_count": 2,
        "artifact_threshold_bytes": 512,
        "artifact_max_bytes": 1,
    }
    store = _store(tmp_path, **config)
    store.record("chat_exchange", {"blob": "A" * 4096})
    store.events_path.with_name("events.jsonl.1").write_bytes(b"\n" * (300 * 1024))
    store.retention_stamp_path.unlink(missing_ok=True)

    reopened = _store(tmp_path, **config)
    from orchestrator import canonical_audit

    stamp_writes: list[Path] = []
    real_replace = os.replace

    def recording_replace(source, target, *args, **kwargs):
        stamp_writes.append(Path(target))
        return real_replace(source, target, *args, **kwargs)

    monkeypatch.setattr(canonical_audit.os, "replace", recording_replace)
    fsync_calls = _track_fsync(monkeypatch)

    per_batch_fsync: list[int] = []
    for index in range(4):
        fsync_calls.clear()
        reopened.record("chat_exchange", {"blob": f"B{index}" * 30})
        per_batch_fsync.append(len(fsync_calls))

    # An unchanged deferral must not rewrite the stamp on every append.
    rewrites = [p for p in stamp_writes if p == reopened.retention_stamp_path]
    assert len(rewrites) == 1
    # ... and each batch keeps exactly the single fsync of its audit body.
    assert per_batch_fsync == [1, 1, 1, 1]
    stamp = json.loads(reopened.retention_stamp_path.read_text(encoding="utf-8"))
    assert stamp["deferred_bytes"] > reopened._artifact_retention_scan_budget()
