from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from pathlib import Path
from types import SimpleNamespace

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

    session_old = logs / "lily" / "20260101_000000"
    session_old.mkdir(parents=True)
    (session_old / "session.log").write_text("old session", encoding="utf-8")
    os.utime(session_old / "session.log", (old, old))
    os.utime(session_old, (old, old))

    session_recent = logs / "lily" / "20261228_000000"
    session_recent.mkdir(parents=True)
    (session_recent / "session.log").write_text("recent session", encoding="utf-8")
    os.utime(session_recent / "session.log", (recent, recent))
    os.utime(session_recent, (recent, recent))

    session_active = logs / "lily" / "active-session"
    session_active.mkdir(parents=True)
    (session_active / "session.log").write_text("still writing", encoding="utf-8")
    os.utime(session_active / "session.log", (old, old))
    os.utime(session_active, (old, old))

    result = cleanup_old_logs(
        logs,
        max_age_days=14,
        now=now,
        active_paths=(session_active,),
    )
    assert result == {"files": 1, "dirs": 1}
    assert not expired_worker.exists()
    assert current_worker.exists()
    assert fresh_worker.exists()
    assert not session_old.exists()
    assert session_recent.exists()
    assert session_active.exists()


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
