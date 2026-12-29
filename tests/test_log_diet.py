from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from orchestrator.bootstrap_logging import cleanup_old_logs, setup_bridge_file_logging
from orchestrator.canonical_audit import CanonicalAuditStore
from orchestrator.log_controls import verbose_logs_enabled
from remote.api import server as remote_server
from tools.smart_tools import SmartToolRuntime
from tools.tool_audit import append_tool_audit_record

RAW_AUTH = {
    "allow_raw_audit": True,
    "actor": "auditor",
    "purpose": "log diet verification",
}


def _store(tmp_path: Path, **config) -> CanonicalAuditStore:
    return CanonicalAuditStore(
        tmp_path,
        instance_id="HASHI2",
        agent_id="rika",
        config=config or None,
    )


def test_verbose_switch_defaults_off_and_reads_environment(monkeypatch):
    monkeypatch.delenv("HASHI_VERBOSE_LOGS", raising=False)
    assert verbose_logs_enabled() is False
    monkeypatch.setenv("HASHI_VERBOSE_LOGS", "1")
    assert verbose_logs_enabled() is True
    monkeypatch.setenv("HASHI_VERBOSE_LOGS", "0")
    assert verbose_logs_enabled() is False


def test_non_verbose_audit_truncates_large_text_with_digest_receipt(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("HASHI_VERBOSE_LOGS", raising=False)
    monkeypatch.setenv("HASHI_AUDIT_TEXT_LIMIT_BYTES", "512")
    store = _store(tmp_path)
    big = "A" * 4096
    expected_sha = hashlib.sha256(big.encode("utf-8")).hexdigest()
    store.record(
        "provider_request",
        {"engine": "test", "final_prompt": big, "effective_user_prompt": big},
        request_id="req-1",
    )
    store.record(
        "tool_call",
        {
            "tool_name": "bash",
            "output": big,
            "content": big,
            "details": {"stdout": big, "small": "kept"},
        },
        request_id="req-1",
    )

    events = store.read_events(RAW_AUTH)
    assert len(events) == 2
    for key in ("final_prompt", "effective_user_prompt"):
        receipt = events[0]["payload"][key]
        assert receipt["$truncated"] is True
        assert receipt["original_bytes"] == len(big.encode("utf-8"))
        assert receipt["sha256"] == expected_sha
        assert len(receipt["preview"].encode("utf-8")) <= 512
    tool_payload = events[1]["payload"]
    assert tool_payload["output"]["$truncated"] is True
    assert tool_payload["content"]["original_bytes"] == 4096
    assert tool_payload["details"]["stdout"]["sha256"] == expected_sha
    assert tool_payload["details"]["small"] == "kept"
    # Truncated text must never create an artifact copy in non-verbose mode.
    assert [path for path in store.artifact_dir.rglob("*") if path.is_file()] == []
    # The hash chain stays intact and readable.
    assert events[1]["previous_record_digest"]


def test_verbose_switch_restores_full_audit_text(tmp_path, monkeypatch):
    monkeypatch.setenv("HASHI_VERBOSE_LOGS", "1")
    store = _store(tmp_path)
    big = "B" * 8192
    store.record("provider_request", {"final_prompt": big})
    store.record("tool_call", {"tool_name": "bash", "output": big})
    events = store.read_events(RAW_AUTH)
    assert events[0]["payload"]["final_prompt"] == big
    assert events[1]["payload"]["output"] == big


def test_events_jsonl_rotates_by_size_and_keeps_backup_cap(tmp_path, monkeypatch):
    monkeypatch.delenv("HASHI_VERBOSE_LOGS", raising=False)
    monkeypatch.setenv("HASHI_CANONICAL_AUDIT_MAX_BYTES", "1024")
    monkeypatch.setenv("HASHI_CANONICAL_AUDIT_BACKUPS", "2")
    store = _store(tmp_path)
    for index in range(80):
        store.record("tool_call", {"index": index, "value": "x" * 120})
    assert store.events_path.exists()
    assert store.events_path.with_name("events.jsonl.1").exists()
    assert store.events_path.with_name("events.jsonl.2").exists()
    assert not store.events_path.with_name("events.jsonl.3").exists()
    assert store.events_path.stat().st_size <= 2048
    # The live file remains a valid hash chain.
    events = store.read_events(RAW_AUTH)
    assert events and events[-1]["payload"]["index"] == 79


def test_artifacts_sha256_is_bounded_by_age_and_size(tmp_path, monkeypatch):
    monkeypatch.delenv("HASHI_VERBOSE_LOGS", raising=False)
    monkeypatch.setenv("HASHI_CANONICAL_AUDIT_ARTIFACT_MAX_BYTES", "4096")
    monkeypatch.setenv("HASHI_CANONICAL_AUDIT_ARTIFACT_MAX_AGE_DAYS", "1")
    store = _store(tmp_path)
    old_dir = store.artifact_dir / "aa"
    old_dir.mkdir(parents=True, exist_ok=True)
    old = old_dir / "old.bin"
    old.write_bytes(b"o" * 1024)
    old_time = time.time() - 5 * 24 * 60 * 60
    os.utime(old, (old_time, old_time))
    store.enforce_artifact_retention()
    assert not old.exists()

    fresh = []
    for index in range(4):
        directory = store.artifact_dir / f"b{index}"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"fresh-{index}.bin"
        path.write_bytes(b"f" * 2048)
        fresh.append(path)
    store.enforce_artifact_retention()
    remaining = [path for path in fresh if path.exists()]
    assert 0 < len(remaining) < len(fresh)
    assert sum(path.stat().st_size for path in remaining) <= 4096

    monkeypatch.setenv("HASHI_VERBOSE_LOGS", "1")
    assert store.enforce_artifact_retention() == 0


def test_pcm_forget_retained_evidence_stays_lossless_in_non_verbose(tmp_path, monkeypatch):
    monkeypatch.delenv("HASHI_VERBOSE_LOGS", raising=False)
    store = _store(tmp_path)
    value = {"memory": "wrong idea " * 400}
    store.record(
        "pcm_forget.retained",
        {"kind": "memory", "identity": "id-1", "value": value},
        provenance={"component": "pcm_forget"},
    )
    events = store.read_events(RAW_AUTH)
    assert events[0]["payload"]["value"] == value


def _gateway_events(caplog, event: str | None = None) -> list[dict]:
    rows = []
    for record in caplog.records:
        message = record.getMessage()
        if not message.startswith("workbench gateway "):
            continue
        payload = json.loads(message.removeprefix("workbench gateway "))
        if event is None or payload.get("event") == event:
            rows.append(payload)
    return rows


PROCESS_EVENTS = (
    "asgi_response_started",
    "local_response_headers",
    "local_response_body_started",
    "local_response_body_completed",
    "proxy_response_ready",
    "asgi_response_completed",
)


def test_gateway_fast_success_process_logs_are_silent_at_info(monkeypatch, caplog):
    monkeypatch.delenv("HASHI_VERBOSE_LOGS", raising=False)
    caplog.set_level(logging.INFO, logger=remote_server.logger.name)
    for event in PROCESS_EVENTS:
        remote_server._workbench_gateway_log(
            event, status=200, method="GET", api_path="v1/attachment-catalogue",
            duration_ms=25,
        )
    assert _gateway_events(caplog) == []


def test_gateway_slow_or_failed_or_verbose_requests_are_logged_at_info(
    monkeypatch, caplog
):
    caplog.set_level(logging.INFO, logger=remote_server.logger.name)
    monkeypatch.delenv("HASHI_VERBOSE_LOGS", raising=False)
    for event in PROCESS_EVENTS:
        remote_server._workbench_gateway_log(
            event, status=200, method="GET", api_path="v1/attachment-catalogue",
            duration_ms=1500,
        )
    assert {row["event"] for row in _gateway_events(caplog)} == set(PROCESS_EVENTS)
    caplog.clear()

    remote_server._workbench_gateway_log(
        "proxy_response_ready", status=503, error_code="workbench_unavailable",
        duration_ms=5,
    )
    remote_server._workbench_gateway_log(
        "local_request_failed", method="GET", api_path="health", attempt=2,
        exception_type="ConnectionRefusedError",
    )
    remote_server._workbench_gateway_log(
        "operation_failed", method="POST", api_path="restart",
        error_code="restart_failed",
    )
    assert {row["event"] for row in _gateway_events(caplog)} == {
        "proxy_response_ready",
        "local_request_failed",
        "operation_failed",
    }
    caplog.clear()

    monkeypatch.setenv("HASHI_VERBOSE_LOGS", "1")
    for event in PROCESS_EVENTS:
        remote_server._workbench_gateway_log(
            event, status=200, method="GET", api_path="v1/attachment-catalogue",
            duration_ms=5,
        )
    assert {row["event"] for row in _gateway_events(caplog)} == set(PROCESS_EVENTS)


def test_startup_log_cleanup_removes_expired_and_protects_active(tmp_path):
    logs = tmp_path / "logs"
    workers = logs / "function-workers"
    workers.mkdir(parents=True)
    now = time.time()
    old = now - 20 * 24 * 60 * 60
    recent = now - 120

    expired_worker = workers / "worker-111.log"
    expired_worker.write_text("old worker", encoding="utf-8")
    os.utime(expired_worker, (old, old))

    current_worker = workers / f"worker-{os.getpid()}.log"
    current_worker.write_text("current worker", encoding="utf-8")
    os.utime(current_worker, (old, old))

    fresh_worker = workers / "worker-222.log"
    fresh_worker.write_text("fresh worker", encoding="utf-8")
    os.utime(fresh_worker, (recent, recent))

    session_old = logs / "lily" / "2026-01-01_000000"
    session_old.mkdir(parents=True)
    (session_old / "session.log").write_text("old session", encoding="utf-8")
    os.utime(session_old / "session.log", (old, old))
    os.utime(session_old, (old, old))

    session_recent = logs / "lily" / "2026-12-28_000000"
    session_recent.mkdir(parents=True)
    (session_recent / "session.log").write_text("recent session", encoding="utf-8")
    os.utime(session_recent / "session.log", (recent, recent))
    os.utime(session_recent, (recent, recent))

    session_active = logs / "lily" / "2026-01-02_010101"
    session_active.mkdir(parents=True)
    (session_active / "session.log").write_text("still writing", encoding="utf-8")
    os.utime(session_active / "session.log", (old, old))
    os.utime(session_active, (old, old))

    # Non-session directories must never be pruned, however old they look.
    notes_dir = logs / "lily" / "notes"
    notes_dir.mkdir(parents=True)
    (notes_dir / "memo.txt").write_text("keep me", encoding="utf-8")
    os.utime(notes_dir / "memo.txt", (old, old))
    os.utime(notes_dir, (old, old))
    malformed_dir = logs / "lily" / "20260101_000000"
    malformed_dir.mkdir(parents=True)
    (malformed_dir / "session.log").write_text("legacy name", encoding="utf-8")
    os.utime(malformed_dir / "session.log", (old, old))
    os.utime(malformed_dir, (old, old))

    # A session directory holding an open (busy) file is skipped entirely.
    session_busy = logs / "lily" / "2026-01-03_020202"
    session_busy.mkdir(parents=True)
    busy_file = session_busy / "session.log"
    busy_file.write_text("busy session", encoding="utf-8")
    os.utime(busy_file, (old, old))
    os.utime(session_busy, (old, old))

    handle = busy_file.open("rb")
    try:
        result = cleanup_old_logs(
            logs,
            max_age_days=14,
            now=now,
            active_paths=(session_active,),
        )
    finally:
        handle.close()
    assert result == {"files": 1, "dirs": 1}
    assert not expired_worker.exists()
    assert current_worker.exists()
    assert fresh_worker.exists()
    assert not session_old.exists()
    assert session_recent.exists()
    assert session_active.exists()
    assert notes_dir.exists() and (notes_dir / "memo.txt").exists()
    assert malformed_dir.exists()
    assert busy_file.exists()


def test_bridge_log_uses_bounded_rotating_handler(tmp_path, monkeypatch):
    monkeypatch.setenv("HASHI_BRIDGE_LOG_MAX_BYTES", "1024")
    monkeypatch.setenv("HASHI_BRIDGE_LOG_BACKUPS", "3")
    logs = tmp_path / "logs"
    config = SimpleNamespace(base_logs_dir=logs)
    logger = logging.getLogger("TestBridgeLogDiet")
    logger.handlers.clear()
    handler = setup_bridge_file_logging(config, logger)
    try:
        for index in range(80):
            logger.info("bridge line %s %s", index, "x" * 80)
    finally:
        handler.close()
        logger.handlers.clear()
    assert (logs / "bridge.log").exists()
    assert (logs / "bridge.log.1").exists()
    assert not (logs / "bridge.log.4").exists()
    backups = sorted(logs.glob("bridge.log.[0-9]*"))
    assert 1 <= len(backups) <= 3


def test_workspace_tool_audit_jsonl_rotates(tmp_path, monkeypatch):
    monkeypatch.setenv("HASHI_WORKSPACE_AUDIT_MAX_BYTES", "1024")
    monkeypatch.setenv("HASHI_WORKSPACE_AUDIT_BACKUPS", "2")
    path = tmp_path / "tool_action_audit.jsonl"
    for index in range(50):
        append_tool_audit_record(
            path,
            {
                "ts": index,
                "kind": "tool_action",
                "tool_name": "bash",
                "tool_call_id": f"call-{index}",
                "output_snippet": "y" * 120,
            },
        )
    assert path.exists()
    assert path.with_name("tool_action_audit.jsonl.1").exists()
    assert path.with_name("tool_action_audit.jsonl.2").exists()
    assert not path.with_name("tool_action_audit.jsonl.3").exists()
    assert path.stat().st_size <= 2048
    last = json.loads(path.read_text(encoding="utf-8").splitlines()[-1])
    assert last["tool_call_id"] == "call-49"


def test_smart_tool_ledger_jsonl_rotates(tmp_path, monkeypatch):
    monkeypatch.setenv("HASHI_WORKSPACE_AUDIT_MAX_BYTES", "1024")
    monkeypatch.setenv("HASHI_WORKSPACE_AUDIT_BACKUPS", "2")
    runtime = SmartToolRuntime(tmp_path, {"ledger_path": "tool_ledger.jsonl"})
    for index in range(60):
        runtime._append_record({"index": index, "tool": "bash", "summary": "z" * 100})
    path = runtime.ledger_path
    assert path.exists()
    assert path.with_name("tool_ledger.jsonl.1").exists()
    assert path.with_name("tool_ledger.jsonl.2").exists()
    assert not path.with_name("tool_ledger.jsonl.3").exists()
    last = json.loads(path.read_text(encoding="utf-8").splitlines()[-1])
    assert last["index"] == 59


# --- P0-1: rotated segments stay part of the audit chain ---------------------


def _segment_files(store: CanonicalAuditStore) -> list[Path]:
    segments = sorted(
        store.root.glob("events.jsonl.*"),
        key=lambda item: int(item.name.rsplit(".", 1)[-1]),
        reverse=True,
    )
    if store.events_path.exists():
        segments.append(store.events_path)
    return segments


def test_rotated_segments_are_read_and_wiped(tmp_path, monkeypatch):
    monkeypatch.delenv("HASHI_VERBOSE_LOGS", raising=False)
    monkeypatch.setenv("HASHI_CANONICAL_AUDIT_MAX_BYTES", "3000")
    monkeypatch.setenv("HASHI_CANONICAL_AUDIT_BACKUPS", "3")
    store = _store(tmp_path)
    event_ids = []
    for index in range(40):
        event_type = "fingerprint_prepared" if 20 <= index <= 24 else "tool_call"
        event_ids.append(
            store.record(event_type, {"index": index, "value": "x" * 100})
        )
    assert store.events_path.with_name("events.jsonl.1").exists()
    assert store.events_path.with_name("events.jsonl.2").exists()

    events = store.read_events(RAW_AUTH)
    indexes = [event["payload"]["index"] for event in events]
    # The retained chain spans backups and live and keeps every newer record.
    assert indexes[-1] == 39
    assert indexes == list(range(indexes[0], 40))
    assert indexes[0] <= 20
    assert any(event["event_type"] == "fingerprint_prepared" for event in events)

    # An event stored in a rotated backup is still found and wiped.
    first_id = events[0]["event_id"]
    backup_texts = {
        segment.name: segment.read_text(encoding="utf-8")
        for segment in _segment_files(store)
    }
    hosting = [
        name for name, text in backup_texts.items() if first_id in text
    ]
    assert hosting and hosting[0] != "events.jsonl"

    removed = store.audit_wipe(
        authorization=RAW_AUTH,
        confirmation="DELETE CANONICAL AUDIT HASHI2/rika",
        event_ids=[first_id],
    )
    assert removed == 1
    after = store.read_events(RAW_AUTH)
    assert first_id not in {event["event_id"] for event in after}
    remaining = [event["payload"]["index"] for event in after if event["event_type"] == "tool_call"]
    assert remaining[-1] == 39
    assert after[-1]["event_type"] == "audit_wipe"
    assert after[-1]["payload"]["deleted_event_ids"] == [first_id]
    remaining_ids = []
    for segment in _segment_files(store):
        for line in segment.read_text(encoding="utf-8").splitlines():
            if line.strip():
                remaining_ids.append(json.loads(line)["event"]["event_id"])
    assert first_id not in remaining_ids


def test_backup_tail_digest_is_bounded_and_never_reads_the_whole_segment(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("HASHI_VERBOSE_LOGS", raising=False)
    monkeypatch.setenv("HASHI_CANONICAL_AUDIT_MAX_BYTES", "1024")
    monkeypatch.setenv("HASHI_CANONICAL_AUDIT_BACKUPS", "2")
    store = _store(tmp_path)
    for index in range(150):
        store.record("tool_call", {"index": index, "value": "y" * 120})
    backup = store.events_path.with_name("events.jsonl.1")
    assert backup.exists()
    expected = json.loads(backup.read_bytes().rstrip().rsplit(b"\n", 1)[-1])[
        "record_digest"
    ]

    def forbidden(_self):
        raise AssertionError("rotated tail lookup read the whole segment")

    monkeypatch.setattr(Path, "read_bytes", forbidden)
    monkeypatch.setattr(Path, "read_text", forbidden)
    assert store._backup_tail_digest_unlocked() == expected


# --- P0-2: /forget evidence is never truncated -------------------------------


def test_pcm_forget_retained_event_is_exempt_from_generic_truncation(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("HASHI_VERBOSE_LOGS", raising=False)
    monkeypatch.setenv("HASHI_AUDIT_TEXT_LIMIT_BYTES", "256")
    store = _store(tmp_path)
    from orchestrator.pcm_forget_audit import audit_scope, payload_digest, protect

    long_text = "forget-evidence-" + ("Z" * 4096)
    value = {"id": 1, "role": "user", "text": long_text}
    with audit_scope(store):
        receipt = protect("message", "msg-1", value)
    assert receipt["sha256"] == payload_digest(value)

    events = store.read_events(RAW_AUTH)
    assert events[0]["event_type"] == "pcm_forget.retained"
    assert events[0]["payload"]["value"] == value
    assert events[0]["payload"]["value"]["text"] == long_text


@pytest.mark.asyncio
async def test_real_forget_keeps_a_long_message_text_in_canonical_audit(
    tmp_path, monkeypatch
):
    from unittest.mock import AsyncMock

    from orchestrator import runtime_session
    from orchestrator.admin_local_testing import execute_local_command
    from orchestrator.canonical_audit import CanonicalAuditStore
    from orchestrator.session_store import SessionStore
    from tests.test_forget_command import Runtime as ForgetRuntime
    from tests.test_session_store import _complete

    monkeypatch.delenv("HASHI_VERBOSE_LOGS", raising=False)
    home = tmp_path / "agent"
    home.mkdir()
    (home / "agent.md").write_text(
        "[persona]\nPersona\n[persona_end]\n[sys]\nRules\n[sys_end]\n",
        encoding="utf-8",
    )
    store = SessionStore(tmp_path / "state" / "sessions.sqlite3", instance_id="HASHI3")
    session = store.create_session(owner_id="user:7", agent_id="lily")
    long_text = "forgotten-evidence-" + ("L" * 4096)
    _complete(
        store,
        session_id=session["session_id"],
        owner_id="user:7",
        agent_id="lily",
        request_id="old",
        key="old",
        text=long_text,
        answer="short answer",
    )
    runtime = ForgetRuntime(home, store)
    monkeypatch.setenv("HASHI_CANONICAL_AUDIT_KEY", "test-only-key-for-forget")
    runtime.canonical_audit = CanonicalAuditStore(
        tmp_path / "audit-home",
        instance_id="HASHI3",
        agent_id="lily",
        config={"text_limit_bytes": 512},
    )
    metadata = {
        "_hashi_owner_id": "user:7",
        "_hashi_forget_authenticated": True,
        "session_surface": "workbench",
        "session_id": session["session_id"],
    }
    preview = await execute_local_command(runtime, "/forget 2h", session_metadata=metadata)
    token = re.search(r"/forget confirm ([A-Za-z0-9_-]+)", str(preview["messages"])).group(1)
    monkeypatch.setattr(runtime_session, "_reset_cli_backend", AsyncMock(return_value="session"))
    monkeypatch.setattr(runtime_session, "_bind_session", AsyncMock())
    monkeypatch.setattr(runtime_session, "_discard_session_transients", lambda runtime: None)
    monkeypatch.setattr(runtime_session, "_prepare_clean_context", lambda *a, **k: None)
    completed = await execute_local_command(
        runtime, f"/forget confirm {token}", session_metadata=metadata
    )
    assert completed["ok"]

    events = runtime.canonical_audit.read_events(
        {"actor": "test", "purpose": "verify retention", "allow_raw_audit": True}
    )
    retained_texts = [
        event["payload"]["value"].get("text")
        for event in events
        if event["event_type"] == "pcm_forget.retained"
        and event["payload"].get("kind") == "message"
    ]
    assert long_text in retained_texts


# --- P1-1: rotation safety, cross-process locking, backup_count=0 ------------


def test_rotation_degrades_safely_when_the_live_segment_is_locked(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("HASHI_VERBOSE_LOGS", raising=False)
    monkeypatch.setenv("HASHI_CANONICAL_AUDIT_MAX_BYTES", "1024")
    monkeypatch.setenv("HASHI_CANONICAL_AUDIT_BACKUPS", "2")
    store = _store(tmp_path)
    for index in range(3):
        store.record("tool_call", {"index": index, "value": "q" * 120})
    handle = store.events_path.open("rb")
    try:
        for index in range(3, 12):
            store.record("tool_call", {"index": index, "value": "q" * 120})
        events = store.read_events(RAW_AUTH)
        if os.name == "nt":
            # WinError 32 on rename: rotation is skipped, nothing is lost.
            assert [event["payload"]["index"] for event in events] == list(range(12))
        else:
            assert events[-1]["payload"]["index"] == 11
    finally:
        handle.close()


def test_workspace_audit_jsonl_appends_are_cross_process_safe(tmp_path):
    path = tmp_path / "tool_action_audit.jsonl"
    script = (
        "import json, sys\n"
        "from pathlib import Path\n"
        "from orchestrator.jsonl_rotation import append_jsonl_line\n"
        "path = Path(sys.argv[1]); worker = sys.argv[2]\n"
        "for index in range(60):\n"
        "    append_jsonl_line(path, json.dumps({'worker': worker, 'index': index, 'pad': 'p' * 80}),"
        " max_bytes=2048, backup_count=40)\n"
    )
    repo = Path(__file__).resolve().parents[1]
    environment = dict(os.environ)
    environment["PYTHONPATH"] = str(repo) + os.pathsep + environment.get("PYTHONPATH", "")
    processes = [
        subprocess.Popen(
            [sys.executable, "-c", script, str(path), worker],
            cwd=repo,
            env=environment,
        )
        for worker in ("a", "b")
    ]
    for process in processes:
        assert process.wait(timeout=120) == 0

    segments = [path] + sorted(
        path.parent.glob("tool_action_audit.jsonl.*"),
        key=lambda item: int(item.name.rsplit(".", 1)[-1]),
    )
    rows = []
    for segment in segments:
        for line in segment.read_text(encoding="utf-8").splitlines():
            if line.strip():
                rows.append(json.loads(line))
    assert sorted((row["worker"], row["index"]) for row in rows) == sorted(
        (worker, index) for worker in ("a", "b") for index in range(60)
    )


def test_zero_backup_rotation_keeps_a_valid_chain(tmp_path, monkeypatch):
    monkeypatch.delenv("HASHI_VERBOSE_LOGS", raising=False)
    monkeypatch.setenv("HASHI_CANONICAL_AUDIT_MAX_BYTES", "1024")
    monkeypatch.setenv("HASHI_CANONICAL_AUDIT_BACKUPS", "0")
    store = _store(tmp_path)
    for index in range(40):
        store.record("tool_call", {"index": index, "value": "w" * 120})
    assert not store.events_path.with_name("events.jsonl.1").exists()
    events = store.read_events(RAW_AUTH)
    assert events[-1]["payload"]["index"] == 39
    assert store.anchor_path.exists()

    reopened = _store(tmp_path)
    reopened.record("tool_call", {"index": 40, "value": "w" * 120})
    assert reopened.read_events(RAW_AUTH)[-1]["payload"]["index"] == 40


# --- P1-2: more truncatable fields and referenced artifacts survive ----------


def test_thinking_volume_fields_are_truncated_in_non_verbose(tmp_path, monkeypatch):
    monkeypatch.delenv("HASHI_VERBOSE_LOGS", raising=False)
    monkeypatch.setenv("HASHI_AUDIT_TEXT_LIMIT_BYTES", "512")
    store = _store(tmp_path)
    big = "R" * 4096
    expected = hashlib.sha256(big.encode("utf-8")).hexdigest()
    store.record(
        "provider_reasoning",
        {
            "availability": "available",
            "raw_delta": big,
            "summary": big,
            "detail": big,
        },
    )
    payload = store.read_events(RAW_AUTH)[0]["payload"]
    for key in ("raw_delta", "summary", "detail"):
        assert payload[key]["$truncated"] is True
        assert payload[key]["original_bytes"] == 4096
        assert payload[key]["sha256"] == expected


def test_artifact_retention_keeps_referenced_artifacts_and_refreshes_duplicates(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("HASHI_VERBOSE_LOGS", raising=False)
    monkeypatch.setenv("HASHI_CANONICAL_AUDIT_ARTIFACT_MAX_BYTES", "0")
    monkeypatch.setenv("HASHI_CANONICAL_AUDIT_ARTIFACT_MAX_AGE_DAYS", "1")
    store = _store(tmp_path, artifact_threshold_bytes=1024)
    payload = {"large": "K" * 4096}
    store.record("chat_exchange", payload)
    event = store.read_events(RAW_AUTH)[0]
    referenced = store.root / event["payload"]["large"]["$artifact"]["relative_path"]
    assert referenced.exists()

    old = time.time() - 10 * 24 * 60 * 60
    os.utime(referenced, (old, old))
    stray = store.artifact_dir / "zz" / "stray.bin"
    stray.parent.mkdir(parents=True, exist_ok=True)
    stray.write_bytes(b"s" * 1024)
    os.utime(stray, (old, old))

    removed = store.enforce_artifact_retention()
    assert removed == 1
    assert referenced.exists()
    assert not stray.exists()

    os.utime(referenced, (old, old))
    store.record("chat_exchange", payload)
    assert referenced.stat().st_mtime > old + 60


# --- P1-4: unified verbosity across bridge, scheduler and Remote -------------


def test_bridge_and_scheduler_loggers_follow_the_unified_verbose_switch(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("HASHI_VERBOSE_LOGS", raising=False)
    logs = tmp_path / "logs"
    config = SimpleNamespace(base_logs_dir=logs)
    bridge = logging.getLogger("TestBridgeLevelDiet")
    scheduler = logging.getLogger("TestSchedulerLevelDiet")
    for logger in (bridge, scheduler):
        logger.handlers.clear()
    handler = setup_bridge_file_logging(config, bridge, scheduler)
    try:
        assert bridge.level == logging.INFO
        assert scheduler.level == logging.INFO
        bridge.debug("hidden debug line")
        bridge.info("visible info line")
        scheduler.debug("hidden scheduler debug")
    finally:
        handler.close()
        bridge.handlers.clear()
        scheduler.handlers.clear()
    text = (logs / "bridge.log").read_text(encoding="utf-8")
    assert "visible info line" in text
    assert "hidden debug line" not in text
    assert "hidden scheduler debug" not in text

    monkeypatch.setenv("HASHI_VERBOSE_LOGS", "1")
    handler = setup_bridge_file_logging(config, bridge, scheduler)
    try:
        assert bridge.level == logging.DEBUG
        assert scheduler.level == logging.DEBUG
        bridge.debug("verbose debug line")
    finally:
        handler.close()
        bridge.handlers.clear()
        scheduler.handlers.clear()
    assert "verbose debug line" in (logs / "bridge.log").read_text(encoding="utf-8")


def test_gateway_process_logs_are_dropped_even_when_logger_is_at_debug(
    monkeypatch, caplog
):
    monkeypatch.delenv("HASHI_VERBOSE_LOGS", raising=False)
    caplog.set_level(logging.DEBUG, logger=remote_server.logger.name)
    for event in PROCESS_EVENTS:
        remote_server._workbench_gateway_log(
            event,
            status=200,
            method="GET",
            api_path="v1/attachment-catalogue",
            duration_ms=10,
        )
    assert _gateway_events(caplog) == []

    remote_server._workbench_gateway_log(
        "local_response_headers", status=503, method="GET", api_path="health",
        duration_ms=10,
    )
    remote_server._workbench_gateway_log(
        "asgi_response_completed", status=200, method="GET", api_path="health",
        duration_ms=1500,
    )
    gateway_records = [
        record
        for record in caplog.records
        if record.getMessage().startswith("workbench gateway ")
    ]
    assert [json.loads(record.getMessage().removeprefix("workbench gateway "))["event"] for record in gateway_records] == [
        "local_response_headers",
        "asgi_response_completed",
    ]
    assert all(record.levelno == logging.INFO for record in gateway_records)


def test_remote_setup_logging_follows_unified_verbose_switch(tmp_path, monkeypatch):
    from remote.main import HashiRemoteApplication

    calls = []
    monkeypatch.setattr(logging, "basicConfig", lambda **kwargs: calls.append(kwargs))
    monkeypatch.delenv("HASHI_VERBOSE_LOGS", raising=False)
    application = HashiRemoteApplication(hashi_root=tmp_path, use_tls=False)
    application._setup_logging()
    assert calls[-1]["level"] == logging.INFO
    monkeypatch.setenv("HASHI_VERBOSE_LOGS", "1")
    application._setup_logging()
    assert calls[-1]["level"] == logging.DEBUG
