"""Recovery path for a restart receipt whose original publication id conflicts.

A receipt written before the message-category release carries no ``kind``, so
replaying its publication id after the upgrade is refused as a category
conflict. The Remote notice recovery has to finish or stop in a verifiable way
instead of retrying the same refused id eight times.
"""

from __future__ import annotations

import pytest

from remote.api import server as remote_server


class _Protocol:
    def resolve_forward_urls(self, instance_id: str, path: str):
        return ["https://peer.example/api/forward"]


@pytest.fixture
def remote_peer(monkeypatch):
    monkeypatch.setattr(remote_server, "_instance_info", {"instance_id": "HASHI_LOCAL"})
    monkeypatch.setattr(
        remote_server, "_peer_has_completed_handshake", lambda source: (True, "", None)
    )
    monkeypatch.setattr(remote_server, "_protocol_manager", _Protocol())
    monkeypatch.setattr(remote_server, "get_shared_token", lambda: "shared-token")


def _record():
    return {
        "restart_id": "rst_1",
        "state": "completed",
        "notify_agent": "haruka",
        "notify_origin": {
            "instance_id": "HASHI_PEER",
            "surface": "session-api",
            "owner_id": "user:7",
            "session_id": "ses_1",
            "context_generation": 1,
            "notice_id": "restart-notice-1",
        },
        "notification": {"state": "pending", "attempts": 0},
    }


def test_a_conflicting_receipt_is_republished_once_under_a_derived_id(monkeypatch, remote_peer):
    seen = []

    def fake_post(url, payload, timeout=5):
        seen.append(payload["publication_id"])
        if payload["publication_id"] == "restart-notice-1":
            return {"ok": False, "__http_status": 409, "error": "conflict"}
        return {"ok": True}

    monkeypatch.setattr(remote_server, "_post_json_with_optional_hmac", fake_post)
    record = _record()
    result = remote_server._notify_restart_result(agent="haruka", record=record)
    assert result["state"] == "delivered"
    assert result["publication_id"] == "restart-notice-1-r2"
    assert seen == ["restart-notice-1", "restart-notice-1-r2"]

    # The derived id is remembered, so a later retry deduplicates on it instead
    # of conflicting again on the legacy notice id.
    record["notification"].update(result)
    later = []

    def fake_post_again(url, payload, timeout=5):
        later.append(payload["publication_id"])
        return {"ok": True}

    monkeypatch.setattr(remote_server, "_post_json_with_optional_hmac", fake_post_again)
    again = remote_server._notify_restart_result(agent="haruka", record=record)
    assert again["state"] == "delivered"
    assert later == ["restart-notice-1-r2"]


def test_a_persisting_conflict_records_a_verifiable_terminal_error(monkeypatch, remote_peer):
    monkeypatch.setattr(
        remote_server,
        "_post_json_with_optional_hmac",
        lambda url, payload, timeout=5: {
            "ok": False,
            "__http_status": 409,
            "error": "conflict",
        },
    )
    result = remote_server._notify_restart_result(agent="haruka", record=_record())
    assert result["state"] == "failed"
    assert result["error_code"] == "receipt_publication_conflict"
    assert result["publication_id"] == "restart-notice-1-r2"


def test_the_retry_loop_keeps_the_derived_publication_id(monkeypatch, remote_peer):
    seen = []

    def fake_post(url, payload, timeout=5):
        seen.append(payload["publication_id"])
        if payload["publication_id"] == "restart-notice-1":
            return {"ok": False, "__http_status": 409, "error": "conflict"}
        return {"ok": True}

    monkeypatch.setattr(remote_server, "_post_json_with_optional_hmac", fake_post)
    monkeypatch.setattr(remote_server, "_write_restart_record", lambda record: record)
    record = remote_server._retry_restart_notification(_record())
    assert record["notification"]["state"] == "delivered"
    assert record["notification"]["publication_id"] == "restart-notice-1-r2"
    assert seen == ["restart-notice-1", "restart-notice-1-r2"]

    # A later recovery attempt still speaks on the derived id.
    record["notification"] = {
        "state": "pending",
        "attempts": 1,
        "publication_id": "restart-notice-1-r2",
    }
    record = remote_server._retry_restart_notification(record)
    assert seen == ["restart-notice-1", "restart-notice-1-r2", "restart-notice-1-r2"]
