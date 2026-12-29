"""Regression coverage for canonical audit exception paths (PR #472 review)."""

from __future__ import annotations

import os
import threading
from pathlib import Path

import pytest

from orchestrator import canonical_audit
from orchestrator.canonical_audit import (
    CanonicalAuditConfigurationError,
    CanonicalAuditStore,
)

RAW_AUTH = {
    "allow_raw_audit": True,
    "actor": "auditor",
    "purpose": "log diet exception-path verification",
}
CONFIRMATION = "DELETE CANONICAL AUDIT HASHI2/rika"


def _store(tmp_path: Path, **config) -> CanonicalAuditStore:
    return CanonicalAuditStore(
        tmp_path,
        instance_id="HASHI2",
        agent_id="rika",
        config=config or None,
    )


def _rotated_store(
    tmp_path: Path,
    *,
    max_bytes: int = 1024,
    backups: int = 2,
    records: int = 40,
):
    store = _store(tmp_path, events_max_bytes=max_bytes, events_backup_count=backups)
    event_ids = []
    for index in range(records):
        event_ids.append(
            store.record("tool_call", {"index": index, "value": "x" * 120})
        )
    return store, event_ids


def test_targeted_wipe_rolls_back_when_a_segment_move_fails(tmp_path, monkeypatch):
    monkeypatch.delenv("HASHI_VERBOSE_LOGS", raising=False)
    store, _ids = _rotated_store(tmp_path)
    backup_one = store.events_path.with_name("events.jsonl.1")
    assert backup_one.exists()
    assert store.events_path.with_name("events.jsonl.2").exists()
    before = store.read_events(RAW_AUTH)

    real_replace = os.replace

    def failing_replace(source, destination, *args, **kwargs):
        source_path = Path(os.fspath(source))
        destination_path = Path(os.fspath(destination))
        if source_path == backup_one and destination_path.name.endswith(".old"):
            raise PermissionError(13, "simulated Windows sharing violation")
        return real_replace(source, destination, *args, **kwargs)

    monkeypatch.setattr(canonical_audit.os, "replace", failing_replace)
    with pytest.raises(CanonicalAuditConfigurationError):
        store.audit_wipe(
            authorization=RAW_AUTH,
            confirmation=CONFIRMATION,
            event_ids=[before[-1]["event_id"]],
        )
    monkeypatch.setattr(canonical_audit.os, "replace", real_replace)

    after = store.read_events(RAW_AUTH)
    assert [event["event_id"] for event in after] == [
        event["event_id"] for event in before
    ]


@pytest.mark.skipif(os.name != "nt", reason="Windows sharing-violation semantics")
def test_wipe_failure_with_locked_oldest_backup_deletes_nothing(tmp_path, monkeypatch):
    monkeypatch.delenv("HASHI_VERBOSE_LOGS", raising=False)
    store, _ids = _rotated_store(tmp_path)
    backup_one = store.events_path.with_name("events.jsonl.1")
    backup_two = store.events_path.with_name("events.jsonl.2")
    assert backup_one.exists()
    assert backup_two.exists()
    before = store.read_events(RAW_AUTH)

    handle = backup_one.open("rb")
    try:
        with pytest.raises((CanonicalAuditConfigurationError, OSError)):
            store.audit_wipe(
                authorization=RAW_AUTH,
                confirmation=CONFIRMATION,
                event_ids=[before[-1]["event_id"]],
            )
    finally:
        handle.close()

    after = store.read_events(RAW_AUTH)
    assert [event["event_id"] for event in after] == [
        event["event_id"] for event in before
    ]
    assert backup_two.exists()


def test_wipe_aborts_when_a_retained_segment_is_unreadable(tmp_path, monkeypatch):
    monkeypatch.delenv("HASHI_VERBOSE_LOGS", raising=False)
    store, _ids = _rotated_store(tmp_path)
    oldest = store.events_path.with_name("events.jsonl.2")
    assert oldest.exists()
    before = store.read_events(RAW_AUTH)

    original_open = Path.open

    def failing_open(self, *args, **kwargs):
        if Path(self) == oldest and args and args[0] == "rb":
            raise PermissionError(13, "simulated unreadable oldest segment")
        return original_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", failing_open)
    try:
        with pytest.raises(CanonicalAuditConfigurationError):
            store.audit_wipe(
                authorization=RAW_AUTH,
                confirmation=CONFIRMATION,
                event_ids=[before[-1]["event_id"]],
            )
    finally:
        monkeypatch.setattr(Path, "open", original_open)

    after = store.read_events(RAW_AUTH)
    assert [event["event_id"] for event in after] == [
        event["event_id"] for event in before
    ]


def test_targeted_wipe_never_truncates_unselected_history(tmp_path, monkeypatch):
    monkeypatch.delenv("HASHI_VERBOSE_LOGS", raising=False)
    writer = _store(
        tmp_path,
        events_max_bytes=100_000,
        events_backup_count=1,
    )
    event_ids = [
        writer.record("tool_call", {"index": index, "value": "v" * 400})
        for index in range(15)
    ]
    assert not writer.events_path.with_name("events.jsonl.1").exists()
    # Re-open with a much smaller rotation policy, simulating a legacy large
    # live file migrated into a bounded rotation configuration.
    store = _store(
        tmp_path,
        events_max_bytes=1200,
        events_backup_count=1,
    )
    assert store.events_path.stat().st_size > 1200 * 4

    removed = store.audit_wipe(
        authorization=RAW_AUTH,
        confirmation=CONFIRMATION,
        event_ids=[event_ids[13]],
    )
    assert removed == 1

    events = store.read_events(RAW_AUTH)
    indexes = [
        event["payload"]["index"]
        for event in events
        if event["event_type"] == "tool_call"
    ]
    assert indexes == [index for index in range(15) if index != 13]
    assert events[-1]["event_type"] == "audit_wipe"
    assert events[-1]["payload"]["deleted_event_ids"] == [event_ids[13]]


def test_artifact_retention_cannot_delete_a_concurrently_committed_artifact(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("HASHI_VERBOSE_LOGS", raising=False)
    store = _store(tmp_path, artifact_threshold_bytes=512, artifact_max_bytes=1)
    original_scan = store._referenced_artifact_paths
    scan_calls: list[int] = []
    scan_started = threading.Event()
    writer_done = threading.Event()

    def hooked_scan():
        references = original_scan()
        scan_calls.append(1)
        scan_started.set()
        writer_done.wait(0.6)
        return references

    monkeypatch.setattr(store, "_referenced_artifact_paths", hooked_scan)

    result: dict[str, str] = {}

    def writer():
        scan_started.wait(5.0)
        result["event_id"] = store.record(
            "chat_exchange", {"blob": "C" * 4096}
        )
        writer_done.set()

    thread = threading.Thread(target=writer)
    thread.start()
    store.enforce_artifact_retention()
    thread.join(timeout=15.0)
    assert not thread.is_alive()
    assert scan_calls

    events = store.read_events(RAW_AUTH)
    event = next(
        item for item in events if item["event_id"] == result["event_id"]
    )
    reference = event["payload"]["blob"]
    assert store.read_artifact(reference, RAW_AUTH) == ("C" * 4096).encode()


def test_canonical_rotation_preserves_history_when_a_backup_move_fails(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("HASHI_VERBOSE_LOGS", raising=False)
    store, _ids = _rotated_store(tmp_path)
    backup_one = store.events_path.with_name("events.jsonl.1")
    backup_two = store.events_path.with_name("events.jsonl.2")
    assert backup_one.exists()
    assert backup_two.exists()
    before = store.read_events(RAW_AUTH)

    real_replace = os.replace

    def failing_replace(source, destination, *args, **kwargs):
        if Path(os.fspath(source)) == backup_one:
            raise PermissionError(13, "simulated Windows sharing violation")
        return real_replace(source, destination, *args, **kwargs)

    monkeypatch.setattr(canonical_audit.os, "replace", failing_replace)
    store.record("tool_call", {"index": 999, "value": "z" * 120})
    monkeypatch.setattr(canonical_audit.os, "replace", real_replace)

    after = store.read_events(RAW_AUTH)
    assert [event["event_id"] for event in after[: len(before)]] == [
        event["event_id"] for event in before
    ]
    assert after[-1]["payload"]["index"] == 999
    assert backup_one.exists()
    assert backup_two.exists()


def test_zero_backup_rotation_keeps_chain_when_anchor_cannot_be_written(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("HASHI_VERBOSE_LOGS", raising=False)
    store = _store(tmp_path, events_max_bytes=1024, events_backup_count=0)
    for index in range(10):
        store.record("tool_call", {"index": index, "value": "w" * 120})
    before = store.read_events(RAW_AUTH)
    assert before

    anchor_target = store.anchor_path
    real_atomic_write = canonical_audit._atomic_write_bytes

    def failing_atomic_write(path, content):
        if Path(path) == anchor_target:
            raise OSError(13, "simulated locked anchor")
        return real_atomic_write(path, content)

    monkeypatch.setattr(canonical_audit, "_atomic_write_bytes", failing_atomic_write)
    for index in range(10, 30):
        store.record("tool_call", {"index": index, "value": "w" * 120})
    monkeypatch.setattr(canonical_audit, "_atomic_write_bytes", real_atomic_write)

    after = store.read_events(RAW_AUTH)
    assert [event["event_id"] for event in after[: len(before)]] == [
        event["event_id"] for event in before
    ]
    indexes = [
        event["payload"]["index"]
        for event in after
        if event["event_type"] == "tool_call"
    ]
    assert indexes[-1] == 29
    assert indexes == list(range(indexes[0], 30))


def test_workspace_rotation_keeps_evicted_backup_when_a_move_fails(
    tmp_path, monkeypatch
):
    from orchestrator import jsonl_rotation

    path = tmp_path / "audit.jsonl"
    live_content = "live\n" * 20
    path.write_text(live_content, encoding="utf-8")
    backup_one = tmp_path / "audit.jsonl.1"
    backup_two = tmp_path / "audit.jsonl.2"
    backup_one.write_text("b1\n" * 10, encoding="utf-8")
    backup_two.write_text("b2\n" * 10, encoding="utf-8")

    real_replace = os.replace

    def failing_replace(source, destination, *args, **kwargs):
        if Path(os.fspath(source)) == backup_one:
            raise PermissionError(13, "simulated Windows sharing violation")
        return real_replace(source, destination, *args, **kwargs)

    monkeypatch.setattr(jsonl_rotation.os, "replace", failing_replace)
    rotated = jsonl_rotation.rotate_if_needed(
        path, 50, max_bytes=100, backup_count=2
    )
    monkeypatch.setattr(jsonl_rotation.os, "replace", real_replace)

    assert rotated is False
    assert path.read_text(encoding="utf-8") == live_content
    assert backup_one.exists()
    assert backup_one.read_text(encoding="utf-8") == "b1\n" * 10
    assert backup_two.exists()
    assert backup_two.read_text(encoding="utf-8") == "b2\n" * 10


def test_store_construction_never_scans_events_for_artifact_cleanup(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("HASHI_VERBOSE_LOGS", raising=False)
    first = _store(tmp_path, artifact_threshold_bytes=512)
    first.record("chat_exchange", {"blob": "A" * 4096})

    calls: list[int] = []
    original_scan = CanonicalAuditStore._referenced_artifact_paths

    def spy(self):
        calls.append(1)
        return original_scan(self)

    monkeypatch.setattr(CanonicalAuditStore, "_referenced_artifact_paths", spy)

    reopened = _store(tmp_path, artifact_threshold_bytes=512)
    assert calls == []

    # Under both the byte cap and the age cap: no full segment scan.
    reopened.record("chat_exchange", {"blob": "B" * 4096})
    assert calls == []

    # Explicit maintenance still reconciles references and removes orphans.
    reopened._maybe_enforce_artifact_retention(force=True)
    assert calls


def _iterdir_failure(monkeypatch, root: Path):
    real_iterdir = Path.iterdir

    def failing_iterdir(self):
        if Path(self) == root:
            raise PermissionError(13, "simulated directory enumeration failure")
        return real_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", failing_iterdir)
    return real_iterdir


def test_wipe_reports_failure_and_retry_cleans_locked_staging_residue(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("HASHI_VERBOSE_LOGS", raising=False)
    store, _ids = _rotated_store(tmp_path)
    before = store.read_events(RAW_AUTH)
    target_id = before[-1]["event_id"]

    real_unlink = Path.unlink

    def failing_unlink(self, *args, **kwargs):
        path = Path(self)
        if path.name.startswith(".events.jsonl.") and path.name.endswith(".old"):
            raise PermissionError(13, "simulated locked staging file")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", failing_unlink)
    with pytest.raises(CanonicalAuditConfigurationError):
        store.audit_wipe(
            authorization=RAW_AUTH,
            confirmation=CONFIRMATION,
            event_ids=[target_id],
        )
    residue = [path for path in store.root.iterdir() if path.name.endswith(".old")]
    assert residue
    monkeypatch.setattr(Path, "unlink", real_unlink)

    # Retrying the wipe cleans the leftover staging files and reports success.
    store.audit_wipe(
        authorization=RAW_AUTH,
        confirmation=CONFIRMATION,
        event_ids=[target_id],
    )
    assert not [path for path in store.root.iterdir() if path.name.endswith(".old")]
    after = store.read_events(RAW_AUTH)
    assert target_id not in [event["event_id"] for event in after]


def test_wipe_never_reports_success_when_a_deleted_attachment_cannot_be_removed(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("HASHI_VERBOSE_LOGS", raising=False)
    store = _store(tmp_path, artifact_threshold_bytes=1024)
    event_id = store.record("chat_exchange", {"blob": "A" * 4096})
    events = store.read_events(RAW_AUTH)
    reference = events[-1]["payload"]["blob"]["$artifact"]
    artifact_path = store.root / reference["relative_path"]
    assert artifact_path.exists()

    real_unlink = Path.unlink

    def failing_unlink(self, *args, **kwargs):
        name = Path(self).name
        if name == artifact_path.name or name.startswith(f".{artifact_path.name}."):
            raise PermissionError(13, "simulated locked attachment")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", failing_unlink)
    with pytest.raises(CanonicalAuditConfigurationError):
        store.audit_wipe(
            authorization=RAW_AUTH,
            confirmation=CONFIRMATION,
            event_ids=[event_id],
        )
    assert [path for path in store.artifact_dir.rglob("*") if path.is_file()]
    monkeypatch.setattr(Path, "unlink", real_unlink)

    # Retrying after the lock is released sweeps the residual attachment.
    store.audit_wipe(
        authorization=RAW_AUTH,
        confirmation=CONFIRMATION,
        event_ids=[event_id],
    )
    assert not [path for path in store.artifact_dir.rglob("*") if path.is_file()]
    assert event_id not in [
        event["event_id"] for event in store.read_events(RAW_AUTH)
    ]


@pytest.mark.skipif(os.name != "nt", reason="Windows sharing-violation semantics")
def test_wipe_aborts_before_commit_when_deleted_attachment_is_held_open(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("HASHI_VERBOSE_LOGS", raising=False)
    store = _store(tmp_path, artifact_threshold_bytes=1024)
    event_id = store.record("chat_exchange", {"blob": "B" * 4096})
    events = store.read_events(RAW_AUTH)
    reference = events[-1]["payload"]["blob"]["$artifact"]
    artifact_path = store.root / reference["relative_path"]

    handle = artifact_path.open("rb")
    try:
        with pytest.raises(CanonicalAuditConfigurationError):
            store.audit_wipe(
                authorization=RAW_AUTH,
                confirmation=CONFIRMATION,
                event_ids=[event_id],
            )
        # Nothing was committed: the selected record is still retained.
        assert [event["event_id"] for event in store.read_events(RAW_AUTH)] == [
            event_id
        ]
        assert artifact_path.exists()
    finally:
        handle.close()

    removed = store.audit_wipe(
        authorization=RAW_AUTH,
        confirmation=CONFIRMATION,
        event_ids=[event_id],
    )
    assert removed == 1
    assert not artifact_path.exists()
    assert event_id not in [
        event["event_id"] for event in store.read_events(RAW_AUTH)
    ]


def test_backup_enumeration_failure_is_reported_not_treated_as_empty(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("HASHI_VERBOSE_LOGS", raising=False)
    store = _store(
        tmp_path,
        events_max_bytes=1024,
        events_backup_count=2,
        artifact_max_bytes=1,
    )
    for index in range(40):
        store.record("tool_call", {"index": index, "value": "x" * 120})
    assert store._existing_backup_indexes()
    orphan_dir = store.artifact_dir / "aa"
    orphan_dir.mkdir(parents=True, exist_ok=True)
    orphan = orphan_dir / "orphan-artifact"
    orphan.write_bytes(b"unreferenced")

    real_iterdir = _iterdir_failure(monkeypatch, store.root)
    with pytest.raises(CanonicalAuditConfigurationError):
        store._existing_backup_indexes()
    with pytest.raises(CanonicalAuditConfigurationError):
        store.read_events(RAW_AUTH)
    # Artifact retention aborts instead of deleting with an incomplete view.
    with pytest.raises(CanonicalAuditConfigurationError):
        store.enforce_artifact_retention()
    assert orphan.exists()
    monkeypatch.setattr(Path, "iterdir", real_iterdir)

    assert store.enforce_artifact_retention() == 1
    assert not orphan.exists()


def test_rotation_abandons_when_backup_enumeration_fails(tmp_path, monkeypatch):
    monkeypatch.delenv("HASHI_VERBOSE_LOGS", raising=False)
    store, _ids = _rotated_store(tmp_path)
    backup_one = store.events_path.with_name("events.jsonl.1")
    backup_bytes = backup_one.read_bytes()
    before = store.read_events(RAW_AUTH)

    real_iterdir = _iterdir_failure(monkeypatch, store.root)
    store.record("tool_call", {"index": 999, "value": "y" * 120})
    monkeypatch.setattr(Path, "iterdir", real_iterdir)

    # Rotation was abandoned: no backup was overwritten and the record was
    # appended to the live segment with the chain intact.
    assert backup_one.read_bytes() == backup_bytes
    after = store.read_events(RAW_AUTH)
    assert [event["event_id"] for event in after[: len(before)]] == [
        event["event_id"] for event in before
    ]
    assert after[-1]["payload"]["index"] == 999


def test_workspace_rotation_abandons_when_directory_enumeration_fails(
    tmp_path, monkeypatch
):
    from orchestrator import jsonl_rotation

    path = tmp_path / "audit.jsonl"
    live_content = "live\n" * 20
    path.write_text(live_content, encoding="utf-8")
    backup_one = tmp_path / "audit.jsonl.1"
    backup_one.write_text("b1\n", encoding="utf-8")

    real_iterdir = _iterdir_failure(monkeypatch, tmp_path)
    rotated = jsonl_rotation.rotate_if_needed(path, 50, max_bytes=100, backup_count=2)
    monkeypatch.setattr(Path, "iterdir", real_iterdir)

    assert rotated is False
    assert path.read_text(encoding="utf-8") == live_content
    assert backup_one.read_text(encoding="utf-8") == "b1\n"
    assert not (tmp_path / "audit.jsonl.2").exists()


def test_zero_backup_rotation_after_targeted_wipe_keeps_the_chain_valid(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("HASHI_VERBOSE_LOGS", raising=False)
    writer = _store(tmp_path, events_max_bytes=100_000, events_backup_count=0)
    event_ids = [
        writer.record("tool_call", {"index": index, "value": "q" * 120})
        for index in range(12)
    ]
    assert not writer._existing_backup_indexes()
    # Re-open with the bounded policy: the wipe splits the historic chain into
    # extra segments even though the configured backup count is zero.
    store = _store(tmp_path, events_max_bytes=1024, events_backup_count=0)

    removed = store.audit_wipe(
        authorization=RAW_AUTH,
        confirmation=CONFIRMATION,
        event_ids=[event_ids[5]],
    )
    assert removed == 1
    # The targeted wipe retained unselected history in extra segments.
    assert store._existing_backup_indexes()
    retained = [
        event["payload"]["index"]
        for event in store.read_events(RAW_AUTH)
        if event["event_type"] == "tool_call"
    ]
    assert retained == [index for index in range(12) if index != 5]

    for index in range(12, 30):
        store.record("tool_call", {"index": index, "value": "q" * 120})

    # ``backup_count=0`` evicts history on rotation; whatever remains must
    # still form one readable chain that includes the newest record.
    events = store.read_events(RAW_AUTH)
    indexes = [
        event["payload"]["index"]
        for event in events
        if event["event_type"] == "tool_call"
    ]
    assert indexes[-1] == 29
    assert indexes == list(range(indexes[0], 30))
