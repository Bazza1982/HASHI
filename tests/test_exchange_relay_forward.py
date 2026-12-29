"""Exchange relay forward: path allow-list, target handler and loopback route."""

from __future__ import annotations

import base64
import json
from types import SimpleNamespace

import httpx
import pytest

from remote import exchange_relay
from remote.api import server
from remote.exchange_protocol import hello_frame, RELAY_CAPABILITY
from remote.security.shared_token import (
    build_auth_headers,
    verify_response_auth,
)

TOKEN = "relay-fixture-shared-token-123456"
LOCAL = "LOCAL"

PEER_CONFIG = {
    "exchange": {
        "enabled": True,
        "authority_id": "authority1",
        "url": "ws://127.0.0.1:9/v1/connect",
        "registered_instance_id": "local_reg",
        "instance_alias": "local",
        "credential_ref": "exchange_cred",
        "connectivity_peers": [
            {
                "registered_instance_id": "PEER_REG",
                "actor_id": "actor_peer",
                "remote_instance_id": "PEERB",
            }
        ],
    }
}


def _app(tmp_path, transport=None, monkeypatch=None):
    if monkeypatch is not None:
        monkeypatch.delenv("HASHI_REMOTE_SHARED_TOKEN", raising=False)
    (tmp_path / "secrets.json").write_text(
        json.dumps({"hashi_remote_shared_token": TOKEN}), encoding="utf-8"
    )
    (tmp_path / "agents.json").write_text(json.dumps(PEER_CONFIG), encoding="utf-8")
    return server.create_app(
        {"instance_id": LOCAL, "display_name": "Local"},
        SimpleNamespace(lan_mode=False),
        None,
        exchange_transport=transport,
        workbench_port=18800,
        hashi_root=str(tmp_path),
    )


class FakeTransport:
    def __init__(self, *, result: bytes = b"", error: Exception | None = None):
        self.result = result
        self.error = error
        self.calls: list[dict] = []
        self.handler = None

    def set_relay_request_handler(self, handler) -> None:
        self.handler = handler

    async def relay_forward(self, *, target_instance, request_bytes, timeout=30.0):
        self.calls.append(
            {
                "target_instance": target_instance,
                "request_bytes": request_bytes,
                "timeout": timeout,
            }
        )
        if self.error is not None:
            raise self.error
        return self.result


class ExchangeError(Exception):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _signed(token: str, path: str, body: bytes, *, from_instance: str = LOCAL,
            nonce: str = "nonce0123456789ab"):
    return build_auth_headers(
        shared_token=token,
        method="POST",
        path=path,
        from_instance=from_instance,
        body_bytes=body,
        nonce=nonce,
    )


def _envelope(**overrides) -> bytes:
    value = {
        "v": 1,
        "target_instance": "peerb",
        "method": "GET",
        "path": "/workbench/v1/proxy/api/v1/status",
        "headers": {"accept": "application/json"},
        "body_b64": base64.b64encode(b"").decode("ascii"),
    }
    value.update(overrides)
    return json.dumps(value).encode("utf-8")


# -- path allow-list -------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "/workbench/v1/status",
        "/workbench/v1/proxy/api/v1/status",
        "/workbench/v1/proxy/api/agents?refresh=1",
        "/workbench/v1/proxy/api/v1/sessions/ses-1/runs",
    ],
)
def test_allowed_relay_paths(path):
    assert exchange_relay.relay_path_allowed(path) is True


@pytest.mark.parametrize(
    "path",
    [
        "",
        "/",
        "/health",
        "/workbench/v1/proxy/api",
        "/workbench/v1/proxy/api/../admin",
        "/workbench/v1/proxy/api/%2e%2e/admin",
        "/workbench/v1/proxy/api/v1/%2e%2e/%2e%2e/admin",
        "/workbench/v1/proxy/api/..%2f..%2fadmin",
        "http://127.0.0.1:8766/workbench/v1/proxy/api/x",
        "//evil.example/workbench/v1/proxy/api/x",
        "/workbench/v1/proxy/api/x#fragment",
        "/workbench/v1/proxy/api/x\r\nHost: evil.example",
        "/workbench/v1/proxy/api\\..\\admin",
        "/workbench/v1/status/../../etc/passwd",
    ],
)
def test_disallowed_or_ssrf_relay_paths(path):
    assert exchange_relay.relay_path_allowed(path) is False


# -- envelope and framing --------------------------------------------------


def test_envelope_rejects_bad_path_before_any_relay_work(tmp_path, monkeypatch):
    app = _app(tmp_path, FakeTransport(), monkeypatch)

    async def run():
        body = _envelope(path="/workbench/v1/proxy/api/../admin")
        headers = _signed(TOKEN, "/exchange/relay/forward", body)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app, client=("127.0.0.1", 44000)),
            base_url="http://local",
        ) as client:
            response = await client.post("/exchange/relay/forward", content=body, headers=headers)
        return response

    import asyncio

    response = asyncio.run(run())
    assert response.status_code == 403
    assert response.json()["code"] == "relay_path_not_allowed"


def test_envelope_drops_headers_that_could_carry_another_credential():
    envelope = exchange_relay.decode_forward_envelope(
        _envelope(
            headers={
                "accept": "application/json",
                "authorization": "Bearer stolen",
                "x-workbench-token": "stolen",
                "x-hashi-gateway-budget-ms": "5000",
            }
        )
    )
    assert envelope["headers"] == {
        "accept": "application/json",
        "x-hashi-gateway-budget-ms": "5000",
    }


def test_assember_reads_length_prefixed_messages_across_chunks():
    first = exchange_relay.frame_relay_message(b"first")
    second = exchange_relay.frame_relay_message(b"second")
    assembler = exchange_relay.MessageAssembler()
    assert assembler.feed(first[:3]) == []
    assert assembler.feed(first[3:] + second[:2]) == [b"first"]
    assert assembler.feed(second[2:]) == [b"second"]


# -- target handler --------------------------------------------------------


def _request_message(**overrides) -> bytes:
    value = {
        "v": 1,
        "kind": "relay_forward_request",
        "request_id": "req_1",
        "method": "GET",
        "path": "/workbench/v1/proxy/api/v1/status",
        "headers": {"accept": "application/json"},
        "body_b64": "",
    }
    value.update(overrides)
    return json.dumps(value).encode("utf-8")


def test_target_refuses_a_peer_that_is_not_configured(tmp_path, monkeypatch):
    _app(tmp_path, None, monkeypatch)

    import asyncio

    answer = asyncio.run(
        server.serve_exchange_relay_request("STRANGER_REG", _request_message())
    )
    decoded = exchange_relay.decode_relay_response(answer)
    assert decoded["error"] == "relay_peer_not_allowed"


def test_target_refuses_a_disallowed_path_even_if_peer_is_configured(tmp_path, monkeypatch):
    _app(tmp_path, None, monkeypatch)
    calls = []
    monkeypatch.setattr(
        server,
        "_forward_workbench_gateway_request",
        lambda **kwargs: calls.append(kwargs) or (200, b"{}", {}),
    )

    import asyncio

    answer = asyncio.run(
        server.serve_exchange_relay_request(
            "PEER_REG",
            _request_message(path="/workbench/v1/proxy/api/../../../admin"),
        )
    )
    decoded = exchange_relay.decode_relay_response(answer)
    assert decoded["error"] == "relay_path_not_allowed"
    assert calls == []


def test_target_refuses_a_disallowed_method(tmp_path, monkeypatch):
    _app(tmp_path, None, monkeypatch)

    import asyncio

    answer = asyncio.run(
        server.serve_exchange_relay_request(
            "PEER_REG", _request_message(method="CONNECT")
        )
    )
    assert exchange_relay.decode_relay_response(answer)["error"] == "relay_method_not_allowed"


def test_target_forwards_an_allowed_gateway_request(tmp_path, monkeypatch):
    _app(tmp_path, None, monkeypatch)
    captured = {}

    def fake_forward(**kwargs):
        captured.update(kwargs)
        return 201, b'{"ok":true}', {"content-type": "application/json", "transfer-encoding": "chunked"}

    monkeypatch.setattr(server, "_forward_workbench_gateway_request", fake_forward)

    import asyncio

    answer = asyncio.run(
        server.serve_exchange_relay_request(
            "PEER_REG",
            _request_message(
                method="POST",
                path="/workbench/v1/proxy/api/v1/sessions/ses-1/runs?x=1",
                headers={"content-type": "application/json", "authorization": "Bearer x"},
                body_b64=base64.b64encode(b'{"text":"hi"}').decode("ascii"),
            ),
        )
    )
    decoded = exchange_relay.decode_relay_response(answer)
    assert decoded["status"] == 201
    assert decoded["body"] == b'{"ok":true}'
    assert decoded["headers"] == {"content-type": "application/json"}
    assert captured["method"] == "POST"
    assert captured["api_path"] == "v1/sessions/ses-1/runs"
    assert captured["query"] == "x=1"
    assert captured["body_bytes"] == b'{"text":"hi"}'
    # Authorization from the peer never reaches the local Workbench hop.
    assert "authorization" not in captured["request_headers"]


def test_target_answers_the_status_path_locally(tmp_path, monkeypatch):
    _app(tmp_path, None, monkeypatch)
    monkeypatch.setattr(server, "_fetch_workbench_health", lambda timeout=1.0: {"status": "ok"})

    import asyncio

    answer = asyncio.run(
        server.serve_exchange_relay_request(
            "PEER_REG", _request_message(path="/workbench/v1/status")
        )
    )
    decoded = exchange_relay.decode_relay_response(answer)
    assert decoded["status"] == 200
    payload = json.loads(decoded["body"].decode("utf-8"))
    assert payload["ok"] is True
    assert payload["gateway"] == "workbench_v1"
    assert payload["workbench_online"] is True


# -- loopback route --------------------------------------------------------


def test_route_refuses_non_loopback_callers(tmp_path, monkeypatch):
    transport = FakeTransport(
        result=exchange_relay.encode_relay_response(
            request_id="x", status=200, headers={}, body=b"{}"
        )
    )
    app = _app(tmp_path, transport, monkeypatch)
    body = _envelope()
    headers = _signed(TOKEN, "/exchange/relay/forward", body)

    import asyncio

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app, client=("192.168.1.9", 44000)),
            base_url="http://local",
        ) as client:
            return await client.post("/exchange/relay/forward", content=body, headers=headers)

    response = asyncio.run(run())
    assert response.status_code == 403
    assert transport.calls == []


@pytest.mark.parametrize(
    "headers_kind, expected_status",
    [("missing", 401), ("wrong_token", 401), ("other_instance", 403)],
)
def test_route_refuses_missing_or_invalid_shared_token(
    tmp_path, monkeypatch, headers_kind, expected_status
):
    transport = FakeTransport(
        result=exchange_relay.encode_relay_response(
            request_id="x", status=200, headers={}, body=b"{}"
        )
    )
    app = _app(tmp_path, transport, monkeypatch)
    body = _envelope()
    if headers_kind == "missing":
        headers = {"content-type": "application/json"}
    elif headers_kind == "wrong_token":
        headers = _signed("wrong-token-value-000000000", "/exchange/relay/forward", body)
    else:
        headers = _signed(
            TOKEN, "/exchange/relay/forward", body, from_instance="OTHER_INSTANCE"
        )

    import asyncio

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app, client=("127.0.0.1", 44000)),
            base_url="http://local",
        ) as client:
            return await client.post("/exchange/relay/forward", content=body, headers=headers)

    response = asyncio.run(run())
    assert response.status_code == expected_status
    assert transport.calls == []


class EchoTransport(FakeTransport):
    async def relay_forward(self, *, target_instance, request_bytes, timeout=30.0):
        self.calls.append(
            {"target_instance": target_instance, "request_bytes": request_bytes}
        )
        request = exchange_relay.decode_relay_request(request_bytes)
        return exchange_relay.encode_relay_response(
            request_id=request["request_id"],
            status=200,
            headers={"content-type": "application/json", "connection": "keep-alive"},
            body=b'{"ok":true,"via":"relay"}',
        )


def test_route_returns_a_signed_response_for_a_valid_envelope(tmp_path, monkeypatch):
    transport = EchoTransport()
    app = _app(tmp_path, transport, monkeypatch)
    body = _envelope(method="POST", path="/workbench/v1/proxy/api/v1/echo")
    nonce = "route-nonce-0123456789"
    headers = _signed(TOKEN, "/exchange/relay/forward", body, nonce=nonce)

    import asyncio

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app, client=("127.0.0.1", 44000)),
            base_url="http://local",
        ) as client:
            return await client.post("/exchange/relay/forward", content=body, headers=headers)

    response = asyncio.run(run())
    assert response.status_code == 200
    payload = response.json()
    assert payload["v"] == 1
    assert payload["status"] == 200
    assert payload["headers"] == {"content-type": "application/json"}
    assert base64.b64decode(payload["body_b64"]) == b'{"ok":true,"via":"relay"}'
    proof = payload.pop("response_auth")
    assert verify_response_auth(
        shared_token=TOKEN,
        request_nonce=nonce,
        payload=payload,
        response_auth=proof,
    ) is True
    assert len(transport.calls) == 1
    sent = exchange_relay.decode_relay_request(transport.calls[0]["request_bytes"])
    assert sent["method"] == "POST"
    assert sent["path"] == "/workbench/v1/proxy/api/v1/echo"


@pytest.mark.parametrize(
    "error_code, expected_status",
    [
        ("RELAY_NOT_SUPPORTED", 501),
        ("RELAY_TARGET_UNKNOWN", 403),
        ("EXCHANGE_UNAVAILABLE", 503),
        ("RELAY_TIMEOUT", 504),
        ("RELAY_STREAM_CLOSED", 502),
    ],
)
def test_route_maps_transport_refusals_to_stable_status(
    tmp_path, monkeypatch, error_code, expected_status
):
    transport = FakeTransport(error=ExchangeError(error_code))
    app = _app(tmp_path, transport, monkeypatch)
    body = _envelope()
    headers = _signed(TOKEN, "/exchange/relay/forward", body)

    import asyncio

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app, client=("127.0.0.1", 44000)),
            base_url="http://local",
        ) as client:
            return await client.post("/exchange/relay/forward", content=body, headers=headers)

    response = asyncio.run(run())
    assert response.status_code == expected_status
    assert response.json()["code"] == error_code


def test_route_refuses_a_target_that_is_the_local_instance(tmp_path, monkeypatch):
    transport = FakeTransport()
    app = _app(tmp_path, transport, monkeypatch)
    body = _envelope(target_instance="local")
    headers = _signed(TOKEN, "/exchange/relay/forward", body)

    import asyncio

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app, client=("127.0.0.1", 44000)),
            base_url="http://local",
        ) as client:
            return await client.post("/exchange/relay/forward", content=body, headers=headers)

    response = asyncio.run(run())
    assert response.status_code == 400
    assert response.json()["code"] == "relay_target_invalid"
    assert transport.calls == []


def test_route_requires_an_exchange_transport(tmp_path, monkeypatch):
    app = _app(tmp_path, None, monkeypatch)
    body = _envelope()
    headers = _signed(TOKEN, "/exchange/relay/forward", body)

    import asyncio

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app, client=("127.0.0.1", 44000)),
            base_url="http://local",
        ) as client:
            return await client.post("/exchange/relay/forward", content=body, headers=headers)

    response = asyncio.run(run())
    assert response.status_code == 503
    assert response.json()["code"] == "EXCHANGE_DISABLED"


# -- protocol --------------------------------------------------------------


def test_hello_advertises_the_relay_capability_only_when_asked():
    assert RELAY_CAPABILITY not in hello_frame()["capabilities"]
    assert RELAY_CAPABILITY in hello_frame(relay=True)["capabilities"]
