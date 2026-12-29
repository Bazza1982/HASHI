from __future__ import annotations

import json
import base64
import logging
import time
from pathlib import Path
from urllib.error import URLError

import pytest

from fastapi.testclient import TestClient

from orchestrator.message_context import (
    CONNECTOR_EVIDENCE_METADATA_KEY,
    NETWORK_INGRESS_SCOPE_CLAIM_KEY,
    REMOTE_WORKBENCH_INGRESS_SCOPE,
    verify_connector_evidence,
)
from remote.api import server as remote_server
from remote.api.server import create_app
from remote.security.pairing import PairingManager
from remote.security.shared_token import (
    HEADER_NONCE,
    build_auth_headers,
    canonical_request_target,
    verify_response_auth,
)
from remote.terminal.executor import TerminalExecutor


class _ProtocolStub:
    def get_protocol_status(self):
        return {"capabilities": []}


def _client(tmp_path: Path, *, lan_mode: bool = False) -> tuple[TestClient, str]:
    token = "shared-secret"
    (tmp_path / "secrets.json").write_text(
        json.dumps({"hashi_remote_shared_token": token}),
        encoding="utf-8",
    )
    app = create_app(
        {
            "instance_id": "HASHI1",
            "display_name": "HASHI One",
            "remote_port": 8766,
            "workbench_port": 18800,
        },
        PairingManager(storage_dir=tmp_path / "pairing", lan_mode=lan_mode),
        TerminalExecutor(),
        protocol_manager=_ProtocolStub(),
        hashi_root=str(tmp_path),
        workbench_port=18800,
    )
    return TestClient(app), token


def _signed_headers(
    token: str,
    *,
    method: str,
    path: str,
    query: str = "",
    body: bytes = b"",
) -> dict[str, str]:
    target = canonical_request_target(path, query)
    return build_auth_headers(
        shared_token=token,
        method=method,
        path=target,
        from_instance="WORKBENCH",
        body_bytes=body,
        timestamp=int(time.time()),
    )


def _gateway_events(caplog, event: str | None = None):
    rows = [
        json.loads(record.getMessage().removeprefix("workbench gateway "))
        for record in caplog.records
        if record.getMessage().startswith("workbench gateway ")
    ]
    return [row for row in rows if event is None or row["event"] == event]


@pytest.mark.parametrize(
    ("source", "target"),
    [("SOME-OTHER-SOURCE", "HASHI1"), ("WORKBENCH", "SOME-OTHER-TARGET")],
)
def test_hal_peer_rejects_wrong_source_or_target_before_forwarding(tmp_path, monkeypatch, source, target):
    client, token = _client(tmp_path)
    path = "/workbench/v1/proxy/api/v1/hal/peer"
    body = json.dumps({"source_instance": source, "target_instance": target}).encode()
    headers = _signed_headers(token, method="POST", path=path, body=body)

    def must_not_forward(**_kwargs):
        pytest.fail("incorrect HAL peer identity reached the local API")

    monkeypatch.setattr(remote_server, "_forward_workbench_gateway_request", must_not_forward)
    response = client.post(path, content=body, headers=headers)
    assert response.status_code == 403
    payload = response.json()
    auth = payload.pop("response_auth")
    assert payload["error_code"] == "hal_peer_identity_mismatch"
    assert verify_response_auth(
        shared_token=token, request_nonce=headers[HEADER_NONCE],
        payload=payload, response_auth=auth,
    )


def test_gateway_status_requires_shared_token_even_in_lan_mode(tmp_path, monkeypatch):
    client, token = _client(tmp_path, lan_mode=True)
    monkeypatch.setattr(
        remote_server, "_fetch_workbench_health", lambda timeout=1.0: {"ok": True}
    )

    unauthenticated = client.get("/workbench/v1/status")
    headers = _signed_headers(token, method="GET", path="/workbench/v1/status")
    authenticated = client.get("/workbench/v1/status", headers=headers)

    assert unauthenticated.status_code == 401
    assert authenticated.status_code == 200
    payload = authenticated.json()
    response_auth = payload.pop("response_auth")
    assert (
        verify_response_auth(
            shared_token=token,
            request_nonce=headers[HEADER_NONCE],
            payload=payload,
            response_auth=response_auth,
        )
        is True
    )
    assert payload["gateway"] == "workbench_v1"
    assert payload["authenticated_instance"] == "WORKBENCH"
    assert payload["instance"]["instance_id"] == "HASHI1"
    assert payload["workbench_online"] is True


def test_gateway_proxy_authenticates_exact_body_and_forwards_api_request(
    tmp_path, monkeypatch, caplog
):
    caplog.set_level(logging.DEBUG, logger=remote_server.logger.name)
    client, token = _client(tmp_path)
    captured: dict = {}

    def fake_forward(**kwargs):
        captured.update(kwargs)
        return 202, b'{"ok":true}', {"content-type": "application/json"}

    monkeypatch.setattr(
        remote_server, "_forward_workbench_gateway_request", fake_forward
    )
    body = b'{"agent":"lily","text":"hello"}'
    path = "/workbench/v1/proxy/api/chat"
    query = "z=2&a=hello+world"
    response = client.post(
        f"{path}?{query}",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-Hashi-Correlation-Id": "call-request-1",
            "X-Hashi-Trace-Id": "call-trace-1",
            "X-Hashi-Span-Id": "workbench-span-1",
            **_signed_headers(
                token,
                method="POST",
                path=path,
                query=query,
                body=body,
            ),
        },
    )

    assert response.status_code == 202
    assert response.json() == {"ok": True}
    assert captured["method"] == "POST"
    assert captured["api_path"] == "chat"
    assert captured["query"] == query
    assert captured["body_bytes"] == body
    assert captured["request_headers"]["x-hashi-correlation-id"] == "call-request-1"
    assert captured["request_headers"]["x-hashi-trace-id"] == "call-trace-1"
    assert response.headers["x-hashi-correlation-id"] == "call-request-1"
    assert response.headers["x-hashi-trace-id"] == "call-trace-1"
    names = [row["event"] for row in _gateway_events(caplog)]
    assert names.index("proxy_received") < names.index("proxy_authenticated")
    # Healthy fast 2xx per-request process logs are dropped entirely unless
    # HASHI_VERBOSE_LOGS=1 restores full diagnostics.
    assert "proxy_response_ready" not in names
    assert "asgi_response_completed" not in names
    info_names = [
        json.loads(record.getMessage().removeprefix("workbench gateway "))["event"]
        for record in caplog.records
        if record.levelno >= logging.INFO
        and record.getMessage().startswith("workbench gateway ")
    ]
    assert info_names == []


def test_gateway_success_completion_skips_serialization_at_info(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=remote_server.logger.name)
    calls = []

    def unexpected_serialization(*args, **kwargs):
        calls.append((args, kwargs))
        return "unexpected"

    monkeypatch.setattr(remote_server.json, "dumps", unexpected_serialization)

    remote_server._workbench_gateway_log(
        "asgi_response_completed",
        status=200,
        method="GET",
        api_path="health",
        duration_ms=1,
    )

    assert calls == []
    assert _gateway_events(caplog) == []


def test_gateway_verbose_stage_keeps_failure_at_info(caplog):
    caplog.set_level(logging.INFO, logger=remote_server.logger.name)

    remote_server._workbench_gateway_log(
        "proxy_response_ready", status=503, error_code="workbench_unavailable"
    )

    assert _gateway_events(caplog) == [
        {
            "error_code": "workbench_unavailable",
            "event": "proxy_response_ready",
            "status": 503,
        }
    ]


def test_gateway_proxy_seals_remote_scope_for_session_run_after_authentication(
    tmp_path, monkeypatch
):
    client, token = _client(tmp_path)
    captured: dict = {}

    def fake_forward(**kwargs):
        captured.update(kwargs)
        return 202, b'{"ok":true}', {"content-type": "application/json"}

    monkeypatch.setattr(
        remote_server, "_forward_workbench_gateway_request", fake_forward
    )
    prompt = "delayed remote message"
    payload = {
        "idempotency_key": "remote-delay-idempotency",
        "originated_at": "2026-10-16T00:00:00Z",
        "message": {"content": [{"type": "text", "text": prompt}]},
        "request_metadata": {
            "client_fact": "preserved",
            CONNECTOR_EVIDENCE_METADATA_KEY: {"claims": {"forged": True}},
        },
    }
    body = json.dumps(payload).encode("utf-8")
    path = "/workbench/v1/proxy/api/v1/sessions/ses-1/runs"
    response = client.post(
        path,
        content=body,
        headers={
            "Content-Type": "application/json",
            **_signed_headers(token, method="POST", path=path, body=body),
        },
    )

    assert response.status_code == 202
    forwarded = json.loads(captured["body_bytes"])
    assert forwarded["request_metadata"]["client_fact"] == "preserved"
    evidence = forwarded["request_metadata"][CONNECTOR_EVIDENCE_METADATA_KEY]
    assert evidence != payload["request_metadata"][CONNECTOR_EVIDENCE_METADATA_KEY]
    claims = verify_connector_evidence(tmp_path, evidence=evidence, prompt=prompt)
    assert claims == {
        NETWORK_INGRESS_SCOPE_CLAIM_KEY: REMOTE_WORKBENCH_INGRESS_SCOPE,
        "_origin_instance_evidence": {
            "id": "WORKBENCH",
            "assurance": "shared_network_hmac",
        },
    }


def test_gateway_proxy_authenticates_bridge_transfer_response(tmp_path, monkeypatch):
    client, token = _client(tmp_path)
    captured = {}
    body = b'{"transfer_id":"trf-1"}'
    path = "/workbench/v1/proxy/api/bridge/transfer"
    headers = {
        "Content-Type": "application/json",
        **_signed_headers(token, method="POST", path=path, body=body),
    }

    def forward(**kwargs):
        captured.update(kwargs)
        return (
            200,
            b'{"ok":true,"status":"accepted"}',
            {"content-type": "application/json"},
        )

    monkeypatch.setattr(remote_server, "_forward_workbench_gateway_request", forward)

    response = client.post(path, content=body, headers=headers)

    assert response.status_code == 200
    payload = response.json()
    response_auth = payload.pop("response_auth")
    assert payload == {"ok": True, "status": "accepted"}
    assert (
        verify_response_auth(
            shared_token=token,
            request_nonce=headers[HEADER_NONCE],
            payload=payload,
            response_auth=response_auth,
        )
        is True
    )
    assert captured["timeout"] == remote_server._BRIDGE_HANDOFF_PROXY_TIMEOUT_SECONDS
    assert captured["timeout"] < 3600


def test_gateway_proxy_uses_agent_lifecycle_budget_for_active_route(
    tmp_path, monkeypatch
):
    from orchestrator.agent_lifecycle import AGENT_LIFECYCLE_REQUEST_TIMEOUT_SECONDS

    client, token = _client(tmp_path)
    captured: dict = {}

    def fake_forward(**kwargs):
        captured.update(kwargs)
        return 200, b'{"ok":true}', {"content-type": "application/json"}

    monkeypatch.setattr(
        remote_server, "_forward_workbench_gateway_request", fake_forward
    )
    body = b'{"is_active":true}'
    path = "/workbench/v1/proxy/api/agents/phd_1/active"
    response = client.post(
        path,
        content=body,
        headers={
            "Content-Type": "application/json",
            **_signed_headers(
                token,
                method="POST",
                path=path,
                body=body,
            ),
        },
    )

    assert response.status_code == 200
    assert captured["timeout"] == AGENT_LIFECYCLE_REQUEST_TIMEOUT_SECONDS
    assert captured["timeout"] > remote_server._workbench_gateway_timeout()


def test_gateway_proxy_keeps_generic_requests_on_generic_budget(tmp_path, monkeypatch):
    client, token = _client(tmp_path)
    captured: dict = {}

    def fake_forward(**kwargs):
        captured.update(kwargs)
        return 200, b'{"ok":true}', {"content-type": "application/json"}

    monkeypatch.setattr(
        remote_server, "_forward_workbench_gateway_request", fake_forward
    )
    path = "/workbench/v1/proxy/api/agents"
    response = client.get(
        path,
        headers=_signed_headers(token, method="GET", path=path),
    )

    assert response.status_code == 200
    assert captured["timeout"] is None


def _admin_command_call(client, token, *, declared: str | None, method: str = "POST"):
    body = json.dumps({"command": "/hashideploy"}).encode()
    path = "/workbench/v1/proxy/api/admin/command"
    headers = {
        "Content-Type": "application/json",
        **_signed_headers(token, method=method, path=path, body=body),
    }
    if declared is not None:
        headers[remote_server._WORKBENCH_GATEWAY_BUDGET_HEADER] = declared
    return client.post(path, content=body, headers=headers)


def test_gateway_proxy_gives_a_long_command_the_budget_it_declares(
    tmp_path, monkeypatch
):
    """Workbench waits 120 s for /hashideploy; this hop must not cut it at 30."""

    client, token = _client(tmp_path)
    captured: dict = {}

    def fake_forward(**kwargs):
        captured.update(kwargs)
        return 200, b'{"ok":true,"command_ui_version":1}', {"content-type": "application/json"}

    monkeypatch.setattr(
        remote_server, "_forward_workbench_gateway_request", fake_forward
    )
    response = _admin_command_call(client, token, declared="120000")

    assert response.status_code == 200
    assert captured["timeout"] == remote_server._WORKBENCH_GATEWAY_MAX_TIMEOUT_SECONDS
    assert captured["timeout"] > remote_server._workbench_gateway_timeout()


def test_gateway_proxy_keeps_an_undeclared_command_on_the_generic_budget(
    tmp_path, monkeypatch
):
    client, token = _client(tmp_path)
    captured: dict = {}

    def fake_forward(**kwargs):
        captured.update(kwargs)
        return 200, b'{"ok":true,"command_ui_version":1}', {"content-type": "application/json"}

    monkeypatch.setattr(
        remote_server, "_forward_workbench_gateway_request", fake_forward
    )
    response = _admin_command_call(client, token, declared=None)

    assert response.status_code == 200
    assert captured["timeout"] is None


def test_gateway_proxy_clamps_and_ignores_bad_budget_declarations(
    tmp_path, monkeypatch
):
    client, token = _client(tmp_path)
    captured: dict = {}

    def fake_forward(**kwargs):
        captured.update(kwargs)
        return 200, b'{"ok":true,"command_ui_version":1}', {"content-type": "application/json"}

    monkeypatch.setattr(
        remote_server, "_forward_workbench_gateway_request", fake_forward
    )

    assert _admin_command_call(client, token, declared="900000").status_code == 200
    assert captured["timeout"] == remote_server._WORKBENCH_GATEWAY_MAX_TIMEOUT_SECONDS

    for bad in ("", "abc", "0", "-5", "12000.5"):
        captured.clear()
        assert _admin_command_call(client, token, declared=bad).status_code == 200
        assert captured["timeout"] is None, bad

    # A large but sane declaration still reaches the ceiling rather than being
    # thrown away by the length guard.
    captured.clear()
    assert _admin_command_call(client, token, declared="9999999999").status_code == 200
    assert captured["timeout"] == remote_server._WORKBENCH_GATEWAY_MAX_TIMEOUT_SECONDS


def test_a_malformed_budget_header_falls_back_instead_of_raising():
    """A digit that is not ASCII, or an absurdly long run, must not reach int().

    "\u00b2" passes str.isdigit() but int() refuses it, and 4000 digits trip
    CPython's int-string limit. Both arrive on a real HTTP/1.1 header (latin-1),
    so the parser itself has to fall back rather than raise inside the hop.
    """

    header = remote_server._WORKBENCH_GATEWAY_BUDGET_HEADER
    for raw in ("\u00b2", "9" * 4000, "\u0661\u0662\u0663"):
        timeout = remote_server._workbench_gateway_declared_timeout(
            method="POST",
            api_path="admin/command",
            request_headers={header: raw},
        )
        assert timeout is None, raw[:8]

    # The same parser still honours a well-formed declaration.
    assert remote_server._workbench_gateway_declared_timeout(
        method="POST",
        api_path="admin/command",
        request_headers={header: "120000"},
    ) == 120.0


def test_gateway_proxy_ignores_a_declaration_on_routes_it_does_not_pace(
    tmp_path, monkeypatch
):
    """A declaration buys nothing where this hop owns the budget."""

    client, token = _client(tmp_path)
    captured: dict = {}

    def fake_forward(**kwargs):
        captured.update(kwargs)
        return 200, b'{"ok":true}', {"content-type": "application/json"}

    monkeypatch.setattr(
        remote_server, "_forward_workbench_gateway_request", fake_forward
    )
    body = b'{"name":"phd"}'
    path = "/workbench/v1/proxy/api/agents"
    response = client.post(
        path,
        content=body,
        headers={
            "Content-Type": "application/json",
            **_signed_headers(token, method="POST", path=path, body=body),
            remote_server._WORKBENCH_GATEWAY_BUDGET_HEADER: "120000",
        },
    )

    assert response.status_code == 200
    assert captured["timeout"] is None

    assert (
        remote_server._workbench_gateway_declared_timeout(
            method="GET",
            api_path="admin/command",
            request_headers={remote_server._WORKBENCH_GATEWAY_BUDGET_HEADER: "120000"},
        )
        is None
    )


def test_gateway_declared_budget_never_reaches_the_loopback_workbench():
    headers = remote_server._workbench_gateway_upstream_headers(
        {
            remote_server._WORKBENCH_GATEWAY_BUDGET_HEADER: "120000",
            "content-type": "application/json",
        },
        preserve_caller_credential=False,
    )

    assert remote_server._WORKBENCH_GATEWAY_BUDGET_HEADER not in {
        name.lower() for name in headers
    }


def test_gateway_proxy_rejects_missing_or_wrong_shared_token(tmp_path, monkeypatch):
    client, token = _client(tmp_path, lan_mode=True)
    monkeypatch.setattr(
        remote_server,
        "_forward_workbench_gateway_request",
        lambda **_kwargs: (200, b"{}", {"content-type": "application/json"}),
    )
    path = "/workbench/v1/proxy/api/agents"

    assert client.get(path).status_code == 401
    wrong = _signed_headers("wrong-token", method="GET", path=path)
    assert client.get(path, headers=wrong).status_code == 401
    valid = _signed_headers(token, method="GET", path=path)
    assert client.get(path, headers=valid).status_code == 200


def test_signed_file_content_survives_the_actual_gateway_and_rejects_policy_tampering(
    tmp_path, monkeypatch
):
    client, token = _client(tmp_path)
    captured = []
    body = json.dumps(
        {
            "filename": "fixture.wav",
            "operation": "transcribe",
            "allow_compute": False,
            "payload": base64.b64encode(b"synthetic audio").decode("ascii"),
        },
        separators=(",", ":"),
    ).encode("utf-8")

    class Response:
        status = 200
        headers = {"Content-Type": "application/json"}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return b'{"ok":true}'

    def forward(request, timeout):
        captured.append(
            {
                "body": request.data,
                "headers": {
                    key.lower(): value for key, value in request.header_items()
                },
            }
        )
        return Response()

    monkeypatch.setattr(remote_server, "local_http_hosts", lambda: ("127.0.0.1",))
    monkeypatch.setattr(
        remote_server, "_workbench_admin_token", lambda: "synthetic-admin"
    )
    monkeypatch.setattr(remote_server.urllib_request, "urlopen", forward)
    path = "/workbench/v1/proxy/api/v1/file-content"

    def headers():
        return {
            "Content-Type": "application/json",
            "X-Allow-Configured-Compute": "1",
            **_signed_headers(token, method="POST", path=path, body=body),
        }

    response = client.post(path, content=body, headers=headers())
    assert response.status_code == 200
    assert captured[0]["body"] == body
    assert captured[0]["headers"]["content-type"] == "application/json"
    assert "x-allow-configured-compute" not in captured[0]["headers"]
    tampered = body.replace(b'"allow_compute":false', b'"allow_compute":true')
    assert tampered != body
    response = client.post(path, content=tampered, headers=headers())
    assert response.status_code == 401
    assert len(captured) == 1


def test_forwarder_keeps_gateway_auth_out_of_loopback_and_injects_local_admin(
    monkeypatch,
):
    captured: dict = {}

    class _Response:
        status = 200
        headers = {
            "Content-Type": "application/json",
            "Server": "hidden",
            "X-Hashi-Correlation-Id": "call-request-2",
            "X-Hashi-Gateway-Request-Id": "gateway-request-2",
        }

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self):
            return b'{"ok":true}'

    def fake_urlopen(request, timeout):
        captured["url"] = request.full_url
        captured["method"] = request.get_method()
        captured["body"] = request.data
        captured["headers"] = {
            key.lower(): value for key, value in request.header_items()
        }
        captured["timeout"] = timeout
        if request.full_url.endswith("/admin/start-agent") and timeout < 35:
            raise TimeoutError("worker still starting after 30 seconds")
        return _Response()

    monkeypatch.setattr(remote_server, "local_http_hosts", lambda: ("127.0.0.1",))
    monkeypatch.setattr(remote_server, "_workbench_admin_token", lambda: "local-admin")
    monkeypatch.setattr(remote_server.urllib_request, "urlopen", fake_urlopen)

    status, body, headers = remote_server._forward_workbench_gateway_request(
        method="POST",
        api_path="chat",
        query="source=workbench",
        body_bytes=b'{"text":"hello"}',
        request_headers={
            "content-type": "application/json",
            "x-hashi-correlation-id": "call-request-2",
            "x-hashi-trace-id": "call-trace-2",
            "x-hashi-span-id": "remote-span-2",
            "x-hashi-digest": "must-not-leak",
        },
    )

    assert status == 200
    assert body == b'{"ok":true}'
    assert headers == {
        "content-type": "application/json",
        "x-hashi-correlation-id": "call-request-2",
        "x-hashi-gateway-request-id": "gateway-request-2",
    }
    assert captured["url"] == "http://127.0.0.1:18800/api/chat?source=workbench"
    assert captured["body"] == b'{"text":"hello"}'
    assert captured["headers"]["x-workbench-token"] == "local-admin"
    assert captured["headers"]["x-hashi-correlation-id"] == "call-request-2"
    assert captured["headers"]["x-hashi-trace-id"] == "call-trace-2"
    assert captured["headers"]["x-hashi-span-id"] == "remote-span-2"
    assert "x-hashi-digest" not in captured["headers"]
    started = remote_server._request_workbench_agent_lifecycle(
        "windows-fixture", action="start"
    )
    assert started["ok"] is True
    assert captured["timeout"] >= 35


def test_forwarder_records_safe_socket_cause_without_endpoint_or_message(
    monkeypatch, caplog
):
    caplog.set_level(logging.INFO, logger=remote_server.logger.name)
    cause = OSError(104, "PRIVATE loopback endpoint")
    cause.code = "ECONNRESET"
    cause.syscall = "read"

    def fail(_request, timeout):
        raise URLError(cause)

    monkeypatch.setattr(remote_server, "local_http_hosts", lambda: ("127.0.0.1",))
    monkeypatch.setattr(remote_server, "_workbench_admin_token", lambda: "local-admin")
    monkeypatch.setattr(remote_server.urllib_request, "urlopen", fail)

    with pytest.raises(ConnectionError):
        remote_server._forward_workbench_gateway_request(
            method="POST",
            api_path="call/operation",
            query="private=SECRET",
            body_bytes=b'{"private":"BODY"}',
            request_headers={
                "content-type": "application/json",
                "x-hashi-correlation-id": "call-request-3",
            },
        )

    failed = _gateway_events(caplog, "local_request_failed")[-1]
    assert failed["correlation_id"] == "call-request-3"
    assert failed["exception_type"] == "URLError"
    # Python specializes OSError(errno) on platforms that recognize that errno.
    assert failed["cause_type"] == type(cause).__name__
    assert failed["cause_errno"] == 104 and failed["cause_code"] == "ECONNRESET"
    assert failed["cause_syscall"] == "read"
    assert "PRIVATE" not in caplog.text and "SECRET" not in caplog.text


def test_desktop_gateway_selects_live_local_api_before_post(monkeypatch):
    class Response:
        status = 200
        headers = {"Content-Type": "application/json"}

        def __init__(self, body):
            self.body = body

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self, *_args):
            return self.body

    calls = []

    def urlopen(request, timeout):
        calls.append((request.get_method(), request.full_url))
        if request.full_url.startswith("http://10.255.255.254:"):
            raise URLError("connection refused")
        if request.get_method() == "GET":
            return Response(
                b'{"ok":true,"instance_id":"HASHI1","workbench_port":18800,"protocol":"hashi-instance-identity-v1"}'
            )
        return Response(b'{"ok":true,"targets":[{"instance_id":"HASHI1"}]}')

    monkeypatch.setattr(
        remote_server, "local_http_hosts", lambda: ("10.255.255.254", "127.0.0.1")
    )
    monkeypatch.setattr(remote_server, "_instance_info", {"instance_id": "HASHI1"})
    monkeypatch.setattr(remote_server, "_workbench_port", 18800)
    monkeypatch.setattr(
        remote_server, "_workbench_admin_token", lambda: "existing-token"
    )
    monkeypatch.setattr(remote_server.urllib_request, "urlopen", urlopen)

    status, body, _headers = remote_server._forward_workbench_gateway_request(
        method="POST",
        api_path="v1/desktop/operation",
        query="",
        body_bytes=b'{"operation":"targets","client_id":"client-a"}',
        request_headers={"content-type": "application/json"},
    )

    assert status == 200
    assert json.loads(body)["targets"] == [{"instance_id": "HASHI1"}]
    assert [url for method, url in calls if method == "POST"] == [
        "http://127.0.0.1:18800/api/v1/desktop/operation"
    ]


def test_desktop_input_unknown_outcome_is_never_retried(monkeypatch):
    class Response:
        status = 200
        headers = {"Content-Type": "application/json"}

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self, *_args):
            return b'{"ok":true,"instance_id":"HASHI1","workbench_port":18800,"protocol":"hashi-instance-identity-v1"}'

    posted = []

    def urlopen(request, timeout):
        if request.get_method() == "GET":
            if request.full_url.startswith("http://10.255.255.254:"):
                raise URLError("connection refused")
            return Response()
        posted.append(request.full_url)
        raise TimeoutError("response lost after input")

    monkeypatch.setattr(
        remote_server, "local_http_hosts", lambda: ("10.255.255.254", "127.0.0.1")
    )
    monkeypatch.setattr(remote_server, "_instance_info", {"instance_id": "HASHI1"})
    monkeypatch.setattr(remote_server, "_workbench_port", 18800)
    monkeypatch.setattr(
        remote_server, "_workbench_admin_token", lambda: "existing-token"
    )
    monkeypatch.setattr(remote_server.urllib_request, "urlopen", urlopen)

    with pytest.raises(
        remote_server.WorkbenchGatewayError, match="request_outcome_unknown"
    ) as outcome:
        remote_server._forward_workbench_gateway_request(
            method="POST",
            api_path="v1/desktop/operation",
            query="",
            body_bytes=b'{"operation":"input","client_id":"client-a"}',
            request_headers={"content-type": "application/json"},
        )

    assert outcome.value.accepted is None
    assert outcome.value.retryable is False
    assert posted == ["http://127.0.0.1:18800/api/v1/desktop/operation"]


def test_desktop_identity_preflight_is_small_authenticated_and_exact(monkeypatch):
    class Response:
        status = 200
        headers = {"Content-Type": "application/json"}

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self, *_args):
            return b'{"ok":true,"instance_id":"HASHI1","workbench_port":18800,"protocol":"hashi-instance-identity-v1"}'

    calls = []

    def urlopen(request, timeout):
        calls.append(request)
        if request.get_method() == "GET":
            assert request.full_url.endswith("/api/v1/instance/identity")
            assert request.get_header("X-workbench-token") == "local-admin"
        return Response()

    monkeypatch.setattr(remote_server, "local_http_hosts", lambda: ("127.0.0.1",))
    monkeypatch.setattr(remote_server, "_workbench_admin_token", lambda: "local-admin")
    monkeypatch.setattr(remote_server.urllib_request, "urlopen", urlopen)
    assert remote_server._desktop_workbench_host("HASHI1", 18800) == "127.0.0.1"
    assert len(calls) == 1


@pytest.mark.parametrize(
    "identity",
    [
        {
            "ok": True,
            "instance_id": "HASHI2",
            "workbench_port": 18800,
            "protocol": "hashi-instance-identity-v1",
        },
        {
            "ok": True,
            "instance_id": "HASHI1",
            "workbench_port": 18801,
            "protocol": "hashi-instance-identity-v1",
        },
        {"ok": True, "instance_id": "HASHI1", "workbench_port": 18800},
    ],
)
def test_desktop_identity_unverified_is_rejected_before_input(monkeypatch, identity):
    class Response:
        status = 200
        headers = {}

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self, *_args):
            return json.dumps(identity).encode()

    posts = []

    def urlopen(request, timeout):
        if request.get_method() != "GET":
            posts.append(request)
        return Response()

    monkeypatch.setattr(remote_server, "local_http_hosts", lambda: ("127.0.0.1",))
    monkeypatch.setattr(remote_server, "_instance_info", {"instance_id": "HASHI1"})
    monkeypatch.setattr(remote_server, "_workbench_port", 18800)
    monkeypatch.setattr(remote_server, "_workbench_admin_token", lambda: "local-admin")
    monkeypatch.setattr(remote_server.urllib_request, "urlopen", urlopen)
    with pytest.raises(ConnectionError):
        remote_server._forward_workbench_gateway_request(
            method="POST",
            api_path="v1/desktop/operation",
            query="",
            body_bytes=b'{"operation":"input"}',
            request_headers={},
        )
    assert posts == []


def test_desktop_error_envelope_distinguishes_preflight_from_unknown_outcome(
    tmp_path, monkeypatch
):
    client, token = _client(tmp_path)
    path = "/workbench/v1/proxy/api/v1/desktop/operation"
    body = b'{"operation":"input"}'
    for code, accepted, retryable, status in [
        ("local_workbench_identity_unverified", False, True, 503),
        ("request_outcome_unknown", None, False, 502),
    ]:

        def fail(**_kwargs):
            raise remote_server.WorkbenchGatewayError(
                code, accepted=accepted, retryable=retryable, status=status
            )

        monkeypatch.setattr(remote_server, "_forward_workbench_gateway_request", fail)
        response = client.post(
            path,
            content=body,
            headers=_signed_headers(token, method="POST", path=path, body=body),
        )
        assert response.status_code == status
        assert response.json()["code"] == code
        assert response.json()["accepted"] is accepted
        assert response.json()["retryable"] is retryable

def test_gateway_extended_discovery_finds_workbench_on_late_interface_alias(
    tmp_path, monkeypatch
):
    """The fast path only visits the cached host plus two fallbacks; when the
    API is actually bound to a later interface (e.g. the 6th alias), a bounded
    extended pass finds it without making every request walk all aliases."""
    _client(tmp_path)
    remote_server.reset_local_workbench_transport_state()
    import httpx

    # The gateway stops walking aliases when the local HASHI process is dead;
    # the test simulates a live process so failover logic is exercised.
    monkeypatch.setattr(remote_server, "_read_hashi_pid_state", lambda: {"pid_alive": True})
    hosts = [f"127.0.0.{i}" for i in range(1, 8)]
    monkeypatch.setattr(remote_server, "local_http_hosts", lambda: hosts)
    visited: list[str] = []

    def handler(request):
        host = request.url.host
        visited.append(host)
        if host == "127.0.0.6":
            return httpx.Response(200, json={"ok": True}, headers={"content-type": "application/json"})
        raise httpx.ConnectError("connection refused", request=request)

    monkeypatch.setattr(
        remote_server,
        "_LOCAL_HTTP_CLIENT",
        httpx.Client(transport=httpx.MockTransport(handler)),
    )

    status, body, _headers = remote_server._forward_workbench_gateway_request(
        method="GET",
        api_path="/api/v1/agents",
        query="",
        body_bytes=b"",
        request_headers={},
        timeout=6.0,
    )
    assert status == 200
    assert json.loads(body.decode("utf-8")).get("ok") is True
    # Cached host first, then two fallbacks, then the bounded extended pass.
    assert visited == ["127.0.0.1", "127.0.0.2", "127.0.0.3", "127.0.0.4", "127.0.0.5", "127.0.0.6"]
    # The gateway relays the recovered host, but must not promote an unverified
    # address into the identity-verified cache; that stays the health probe's job.
    assert remote_server._CACHED_LOCAL_WORKBENCH_HOST is None


def test_gateway_does_not_mark_foreign_401_as_active(tmp_path, monkeypatch):
    """Scenario B: a foreign HASHI answering 401 on the loopback port is not
    evidence that the controlled instance is online — the gateway relays the
    status but never records active nor caches the address."""
    _client(tmp_path)
    remote_server.reset_local_workbench_transport_state()
    import httpx

    monkeypatch.setattr(remote_server, "_read_hashi_pid_state", lambda: {"pid_alive": True})
    monkeypatch.setattr(remote_server, "local_http_hosts", lambda: ["127.0.0.1"])

    def handler(request):
        return httpx.Response(
            401,
            json={"ok": False, "error": "unauthorized"},
            headers={"content-type": "application/json"},
        )

    monkeypatch.setattr(
        remote_server,
        "_LOCAL_HTTP_CLIENT",
        httpx.Client(transport=httpx.MockTransport(handler)),
    )

    status, _body, _headers = remote_server._forward_workbench_gateway_request(
        method="GET",
        api_path="/api/v1/agents",
        query="",
        body_bytes=b"",
        request_headers={},
        timeout=6.0,
    )
    assert status == 401
    with remote_server._HASHI_LIVENESS_LOCK:
        assert remote_server._HASHI_LIVENESS_STATE["hashi_state"] != "active"
    assert remote_server._CACHED_LOCAL_WORKBENCH_HOST is None


def test_gateway_does_not_cache_foreign_200_as_target(tmp_path, monkeypatch):
    """Scenario C: a foreign HASHI answering 200 on the loopback port must not
    become the cached target for the controlled instance."""
    _client(tmp_path)
    remote_server.reset_local_workbench_transport_state()
    import httpx

    monkeypatch.setattr(remote_server, "_read_hashi_pid_state", lambda: {"pid_alive": True})
    monkeypatch.setattr(remote_server, "local_http_hosts", lambda: ["127.0.0.1"])

    def handler(request):
        return httpx.Response(
            200,
            json={"ok": True, "instance_id": "HASHI4"},
            headers={"content-type": "application/json"},
        )

    monkeypatch.setattr(
        remote_server,
        "_LOCAL_HTTP_CLIENT",
        httpx.Client(transport=httpx.MockTransport(handler)),
    )

    status, _body, _headers = remote_server._forward_workbench_gateway_request(
        method="GET",
        api_path="/api/v1/agents",
        query="",
        body_bytes=b"",
        request_headers={},
        timeout=6.0,
    )
    assert status == 200
    # A foreign 200 is relayed, but never cached as this instance's target.
    assert remote_server._CACHED_LOCAL_WORKBENCH_HOST is None
    with remote_server._HASHI_LIVENESS_LOCK:
        assert remote_server._HASHI_LIVENESS_STATE["hashi_state"] != "active"


def test_gateway_shared_deadline_bounds_silent_hosts(tmp_path, monkeypatch):
    """A port that accepts the connection but never answers must not multiply
    the wait across candidates: the whole operation shares one deadline."""
    _client(tmp_path)
    remote_server.reset_local_workbench_transport_state()
    import httpx

    monkeypatch.setattr(remote_server, "_read_hashi_pid_state", lambda: {"pid_alive": True})
    monkeypatch.setattr(
        remote_server, "local_http_hosts", lambda: ["127.0.0.1", "127.0.0.2", "127.0.0.3"]
    )
    attempts = 0

    def handler(request):
        nonlocal attempts
        attempts += 1
        # Simulate "port connected, no response": the per-attempt budget is
        # the remaining slice of the shared deadline, then the read times out.
        timeout_ext = (request.extensions or {}).get("timeout") or {}
        read_budget = float(timeout_ext.get("read") or 60.0)
        time.sleep(min(read_budget + 0.02, 5.0))
        raise httpx.ReadTimeout("no response", request=request)

    monkeypatch.setattr(
        remote_server,
        "_LOCAL_HTTP_CLIENT",
        httpx.Client(transport=httpx.MockTransport(handler)),
    )

    started = time.monotonic()
    with pytest.raises(remote_server.WorkbenchGatewayError) as err:
        remote_server._forward_workbench_gateway_request(
            method="GET",
            api_path="/api/v1/agents",
            query="",
            body_bytes=b"",
            request_headers={},
            timeout=1.5,
        )
    elapsed = time.monotonic() - started
    assert err.value.code == "local_workbench_unavailable"
    assert attempts >= 1
    # The shared deadline holds: nowhere near 3 x 1.5s stacking.
    assert elapsed < 2.4


def test_gateway_fast_fail_uses_fresh_evidence_after_probe_window(tmp_path, monkeypatch):
    """Confirmed-inactive HASHI fast-fails without TCP attempts; once the
    evidence ages past the probe window, one real probe re-judges startup."""
    _client(tmp_path)
    remote_server.reset_local_workbench_transport_state()
    import httpx

    monkeypatch.setattr(remote_server, "_read_hashi_pid_state", lambda: {"pid_alive": True})
    pool_calls = 0

    def handler(request):
        nonlocal pool_calls
        pool_calls += 1
        return httpx.Response(200, json={"ok": True}, headers={"content-type": "application/json"})

    monkeypatch.setattr(
        remote_server,
        "_LOCAL_HTTP_CLIENT",
        httpx.Client(transport=httpx.MockTransport(handler)),
    )

    # Fresh inactive evidence: no TCP attempt at all.
    with remote_server._HASHI_LIVENESS_LOCK:
        remote_server._HASHI_LIVENESS_STATE.update(
            {"hashi_state": "inactive", "checked_at": time.monotonic()}
        )
    with pytest.raises(remote_server.WorkbenchGatewayError) as err:
        remote_server._forward_workbench_gateway_request(
            method="GET", api_path="/api/v1/agents", query="", body_bytes=b"", request_headers={}
        )
    assert err.value.code == "local_workbench_unavailable"
    assert pool_calls == 0

    # Stale inactive evidence triggers one bounded fresh probe; the probe
    # observes HASHI started, so the request proceeds on real evidence.
    def fake_refresh(timeout=0.8):
        with remote_server._HASHI_LIVENESS_LOCK:
            remote_server._HASHI_LIVENESS_STATE.update(
                {"hashi_state": "active", "checked_at": time.monotonic()}
            )

    monkeypatch.setattr(remote_server, "refresh_hashi_liveness", fake_refresh)
    with remote_server._HASHI_LIVENESS_LOCK:
        remote_server._HASHI_LIVENESS_STATE.update(
            {"hashi_state": "inactive", "checked_at": time.monotonic() - 60.0}
        )
    status, _body, _headers = remote_server._forward_workbench_gateway_request(
        method="GET", api_path="/api/v1/agents", query="", body_bytes=b"", request_headers={}
    )
    assert status == 200
    assert pool_calls == 1

    # If the fresh probe still says inactive, fast-fail resumes (no TCP).
    with remote_server._HASHI_LIVENESS_LOCK:
        remote_server._HASHI_LIVENESS_STATE.update(
            {"hashi_state": "inactive", "checked_at": time.monotonic() - 60.0}
        )

    def fake_refresh_still_inactive(timeout=0.8):
        with remote_server._HASHI_LIVENESS_LOCK:
            remote_server._HASHI_LIVENESS_STATE.update(
                {"hashi_state": "inactive", "checked_at": time.monotonic()}
            )

    monkeypatch.setattr(remote_server, "refresh_hashi_liveness", fake_refresh_still_inactive)
    with pytest.raises(remote_server.WorkbenchGatewayError):
        remote_server._forward_workbench_gateway_request(
            method="GET", api_path="/api/v1/agents", query="", body_bytes=b"", request_headers={}
        )
    assert pool_calls == 1


# --- Workbench gateway credential precedence --------------------------------
#
# Workbench binds the admin token of the *target* instance and sends it as
# ``Authorization``. This gateway used to append its own ``X-Workbench-Token``
# beside it, and the instance reads that header first: it judged this hop's
# secret instead of the caller's and answered 403 to a request that was in fact
# authorised. On ``POST /api/admin/command`` only, the caller's credential now
# stands alone; callers that present none still get the local token there, and
# every other relayed route keeps this hop's token exactly as before.


def test_gateway_upstream_headers_keep_caller_authorization(monkeypatch):
    monkeypatch.setattr(remote_server, "_workbench_admin_token", lambda: "remote-hop-token")

    headers = remote_server._workbench_gateway_upstream_headers(
        {
            "authorization": "Bearer target-instance-token",
            "content-type": "application/json",
        },
        preserve_caller_credential=True,
    )

    assert headers["authorization"] == "Bearer target-instance-token"
    assert "X-Workbench-Token" not in headers
    assert headers["content-type"] == "application/json"


def test_gateway_upstream_headers_keep_hop_token_for_other_routes(monkeypatch):
    """The command list carries a login Authorization but is not the command proxy.

    Dropping this hop's token there demotes the request to an end-user
    credential the instance does not accept, so a working screen turns 403.
    """

    monkeypatch.setattr(remote_server, "_workbench_admin_token", lambda: "remote-hop-token")

    headers = remote_server._workbench_gateway_upstream_headers(
        {
            "authorization": "Bearer workbench-login",
            "content-type": "application/json",
        }
    )

    assert headers["X-Workbench-Token"] == "remote-hop-token"
    assert headers["authorization"] == "Bearer workbench-login"


def test_gateway_preserves_caller_credential_only_for_the_command_proxy():
    preserves = remote_server._workbench_gateway_preserves_caller_credential

    assert preserves(method="POST", upstream_path="/api/admin/command") is True
    assert preserves(method="post", upstream_path="/api/admin/command") is True
    assert preserves(method="POST", upstream_path="/api/admin/command?wait=1") is True
    assert preserves(method="GET", upstream_path="/api/admin/command") is False
    assert preserves(method="GET", upstream_path="/api/admin/commands") is False
    assert preserves(method="GET", upstream_path="/api/admin/commands/status") is False
    assert preserves(method="POST", upstream_path="/api/v1/sessions/s1/runs") is False


def test_gateway_upstream_headers_inject_local_token_without_caller_credential(monkeypatch):
    monkeypatch.setattr(remote_server, "_workbench_admin_token", lambda: "remote-hop-token")

    headers = remote_server._workbench_gateway_upstream_headers(
        {"content-type": "application/json"}
    )

    assert headers["X-Workbench-Token"] == "remote-hop-token"


def test_gateway_upstream_headers_treat_blank_authorization_as_absent(monkeypatch):
    monkeypatch.setattr(remote_server, "_workbench_admin_token", lambda: "remote-hop-token")

    headers = remote_server._workbench_gateway_upstream_headers(
        {"Authorization": "   "}, preserve_caller_credential=True
    )

    assert headers["X-Workbench-Token"] == "remote-hop-token"


def test_gateway_upstream_headers_follow_token_rotation(monkeypatch, tmp_path):
    secrets_path = tmp_path / "secrets.json"
    secrets_path.write_text(
        json.dumps({"workbench_admin_token": "old-token"}), encoding="utf-8"
    )
    monkeypatch.setattr(remote_server, "_control_hashi_root", str(tmp_path))

    first = remote_server._workbench_gateway_upstream_headers({})
    secrets_path.write_text(
        json.dumps({"workbench_admin_token": "new-token"}), encoding="utf-8"
    )
    rotated = remote_server._workbench_gateway_upstream_headers({})
    caller = remote_server._workbench_gateway_upstream_headers(
        {"authorization": "Bearer target-instance-token"},
        preserve_caller_credential=True,
    )

    assert first["X-Workbench-Token"] == "old-token"
    assert rotated["X-Workbench-Token"] == "new-token"
    # On the command proxy the caller's own credential is never displaced,
    # before or after rotation.
    assert caller["authorization"] == "Bearer target-instance-token"
    assert "X-Workbench-Token" not in caller


def test_forwarder_sends_admin_command_with_the_caller_credential_only(monkeypatch):
    captured: dict = {}

    class _Response:
        status = 200
        headers = {"Content-Type": "application/json"}

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self, *_args):
            return b'{"ok":true}'

    def fake_urlopen(request, timeout):
        captured["url"] = request.full_url
        captured["headers"] = {
            key.lower(): value for key, value in request.header_items()
        }
        return _Response()

    monkeypatch.setattr(remote_server, "local_http_hosts", lambda: ("127.0.0.1",))
    monkeypatch.setattr(remote_server, "_workbench_admin_token", lambda: "remote-hop-token")
    monkeypatch.setattr(remote_server.urllib_request, "urlopen", fake_urlopen)

    status, body, _headers = remote_server._forward_workbench_gateway_request(
        method="POST",
        api_path="admin/command",
        query="",
        body_bytes=b'{"agent":"zhaojun","command":"/status"}',
        request_headers={
            "content-type": "application/json",
            "Authorization": "Bearer target-instance-token",
        },
    )

    assert status == 200
    assert body == b'{"ok":true}'
    assert captured["url"].endswith("/api/admin/command")
    assert captured["headers"]["authorization"] == "Bearer target-instance-token"
    assert "x-workbench-token" not in captured["headers"]


def test_forwarder_keeps_hop_token_for_the_command_list(tmp_path, monkeypatch):
    """The command list carries a login Authorization and must still work.

    Regression for the demotion: scoping caller-credential precedence to the
    command proxy alone. Workbench sends a logged-in ``Authorization`` on
    ``GET /api/admin/commands``; if that header stood alone the instance would
    judge an end-user credential and answer 403 to a screen that worked before.
    """

    from types import SimpleNamespace

    from orchestrator.workbench_api import WorkbenchApiServer

    captured: dict = {}

    class _Response:
        status = 200
        headers = {"Content-Type": "application/json"}

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self, *_args):
            return b'{"ok":true}'

    def fake_urlopen(request, timeout):
        captured["url"] = request.full_url
        captured["headers"] = {
            key.lower(): value for key, value in request.header_items()
        }
        return _Response()

    monkeypatch.setattr(remote_server, "local_http_hosts", lambda: ("127.0.0.1",))
    monkeypatch.setattr(remote_server, "_workbench_admin_token", lambda: "remote-hop-token")
    monkeypatch.setattr(remote_server.urllib_request, "urlopen", fake_urlopen)

    status, _body, _headers = remote_server._forward_workbench_gateway_request(
        method="GET",
        api_path="admin/commands",
        query="",
        body_bytes=b"",
        request_headers={
            "accept": "application/json",
            "Authorization": "Bearer workbench-login",
        },
    )

    assert status == 200
    assert captured["url"].endswith("/api/admin/commands")
    assert captured["headers"]["x-workbench-token"] == "remote-hop-token"

    config_path = tmp_path / "agents.json"
    config_path.write_text(json.dumps({"global": {}, "agents": []}), encoding="utf-8")
    instance = WorkbenchApiServer(
        config_path=config_path,
        global_config=SimpleNamespace(
            deployment_profile="personal",
            bridge_home=tmp_path,
            workbench_port=18800,
            project_root=tmp_path,
        ),
        secrets={"workbench_admin_token": "remote-hop-token"},
    )

    from multidict import CIMultiDict

    class _Request:
        def __init__(self, headers):
            # aiohttp hands the instance a case-insensitive header mapping.
            self.headers = CIMultiDict(headers)

    # The instance reads X-Workbench-Token first, so the hop's token decides.
    assert instance._check_admin_auth(_Request(captured["headers"])) is True
    # Without it the login credential alone would be rejected, which is the
    # 403 this scoping prevents.
    assert (
        instance._check_admin_auth(_Request({"Authorization": "Bearer workbench-login"}))
        is False
    )


@pytest.mark.asyncio
async def test_sse_gateway_keeps_the_hop_token(monkeypatch):
    import httpx

    captured: dict = {}

    class _Stream:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        async def __aenter__(self):
            raise httpx.ConnectError("local Workbench unreachable")

        async def __aexit__(self, *_args):
            return False

    class _Client:
        def stream(self, _method, _url, **kwargs):
            return _Stream(**kwargs)

    monkeypatch.setattr(
        remote_server, "_should_fast_fail_inactive_hashi", lambda **_kwargs: False
    )
    monkeypatch.setattr(
        remote_server, "_ordered_local_workbench_hosts", lambda **_kwargs: ("127.0.0.1",)
    )
    monkeypatch.setattr(remote_server, "local_http_hosts", lambda: ("127.0.0.1",))
    monkeypatch.setattr(
        remote_server, "_get_local_workbench_async_client", lambda: _Client()
    )
    monkeypatch.setattr(remote_server, "_workbench_admin_token", lambda: "remote-hop-token")

    response = await remote_server._stream_workbench_gateway_sse(
        api_path="v1/events",
        query="",
        request_headers={"authorization": "Bearer target-instance-token"},
        trace_headers={},
        trace_facts={},
        route_started=time.monotonic(),
        safe_api_path="v1/events",
    )

    # SSE is not the command proxy: credential selection stays as it always was.
    assert captured["headers"]["authorization"] == "Bearer target-instance-token"
    assert captured["headers"]["X-Workbench-Token"] == "remote-hop-token"
    assert response.status_code >= 500


def test_instance_admin_check_accepts_the_forwarded_credential(tmp_path, monkeypatch):
    """Decisive precedence case: the instance judges the caller's token only."""

    from types import SimpleNamespace

    from orchestrator.workbench_api import WorkbenchApiServer

    config_path = tmp_path / "agents.json"
    config_path.write_text(json.dumps({"global": {}, "agents": []}), encoding="utf-8")
    global_config = SimpleNamespace(
        deployment_profile="personal",
        bridge_home=tmp_path,
        workbench_port=18800,
        project_root=tmp_path,
    )
    server = WorkbenchApiServer(
        config_path=config_path,
        global_config=global_config,
        secrets={"workbench_admin_token": "target-instance-token"},
    )
    monkeypatch.setattr(remote_server, "_workbench_admin_token", lambda: "remote-hop-token")

    forwarded = remote_server._workbench_gateway_upstream_headers(
        {"authorization": "Bearer target-instance-token"},
        preserve_caller_credential=True,
    )

    class _Request:
        def __init__(self, headers):
            self.headers = headers

    accepted = _Request({"Authorization": forwarded["authorization"]})
    assert server._check_admin_auth(accepted) is True

    # The shape this change removes: this hop's token arriving beside the
    # caller's and winning the instance's precedence.
    clobbered = _Request(
        {
            "X-Workbench-Token": "remote-hop-token",
            "Authorization": forwarded["authorization"],
        }
    )
    assert server._check_admin_auth(clobbered) is False
