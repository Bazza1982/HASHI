"""Replay synthetic traffic separately against Python Remote and the Go shadow listener."""
import argparse
import asyncio
from base64 import b64encode
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
import json
import os
from pathlib import Path
from queue import Queue
import site
import ssl
import socket
from statistics import median
import subprocess
import sys
import tempfile
from threading import Event, Thread
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import aiohttp
import httpx
import uvicorn

from bench_health import FIXTURE, endpoint_for, process_mib
from remote import local_http
from remote.api import server
from remote.audit import logger as audit
from remote.security.pairing import PairingManager
from remote.security.shared_token import HEADER_NONCE, build_auth_headers, canonical_request_target, verify_response_auth

TOKEN = "synthetic-phase-two-remote-wire-token"
PROXY = "/workbench/v1/proxy"
SSE = PROXY + "/api/v2/frontend/events/stream"
CHAT_SESSION = "shadow-session"
CHAT_RUN = "shadow-run"
CHAT_REQUEST = "shadow-request"
CHAT_ADMISSION = f"/api/v1/sessions/{CHAT_SESSION}/runs"
CHAT_FEED = f"/api/v2/frontend/sessions/{CHAT_SESSION}/feed"
CHAT_TAIL = "/api/v2/shadow/release-chat"
CHAT_PARTS = ("Hello ", "from the shadow fixture.")
RAW = PROXY + "/api/v2/shadow/echo?a=%2F&a=+&z=last"


class Backend(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        target = urlsplit(self.path)
        if target.path == CHAT_FEED:
            self.chat_feed(parse_qs(target.query))
            return
        if target.path == "/api/v2/frontend/events/stream" and parse_qs(target.query).get("session_id") == [CHAT_SESSION]:
            self.chat_stream()
            return
        if self.path.startswith("/api/v1/call/route?"):
            self.respond(b'{"ok":true,"route":"fixture-call"}', "application/json")
            return
        if not self.path.startswith("/api/v2/frontend/events/stream"):
            self.respond(b'{"ok":true,"instance_id":"FIXTURE"}', "application/json")
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        last = self.headers.get("Last-Event-ID", "")
        first = f"data: resume={last}\n\n".encode()
        self.write_event(first)
        tail = b"data: done\n\n" if self.server.resume_stream.wait(2) else b"data: deadline\n\n"
        self.write_event(tail)
        self.wfile.write(b"0\r\n\r\n")

    def chat_feed(self, query):
        if not self.server.chat_admitted.is_set() or query.get("run_id") != [CHAT_RUN] or query.get("request_id") != [CHAT_REQUEST]:
            self.send_error(404)
            return
        after = int(query.get("after_ephemeral_sequence", ["0"])[0])
        sequence = self.server.chat_sequence
        ephemeral = [{"sequence": n, "semantic_kind": "answer_preview", "presentation_channel": "answer",
                      "request_id": CHAT_REQUEST, "run_id": CHAT_RUN,
                      "content_blocks": [{"type": "text", "text": CHAT_PARTS[n - 1]}]}
                     for n in range(after + 1, min(sequence, len(CHAT_PARTS)) + 1)]
        durable = [{"sequence": 1, "kind": "run.completed", "state": "completed", "text": "".join(CHAT_PARTS)}] if sequence == 3 else []
        self.respond(json.dumps({"ok": True, "session_id": CHAT_SESSION, "connector_id": "backend_api",
                                 "ephemeral_events": ephemeral, "durable_events": durable}).encode(), "application/json")

    def chat_stream(self):
        if not self.server.chat_admitted.is_set():
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        for sequence in (1, 2, 3):
            # The client has to read the first answer before it can release the
            # rest. A buffering gateway cannot pass this scenario.
            if sequence == 2 and not self.server.resume_chat.wait(4):
                break
            self.server.chat_sequence = sequence
            payload = json.dumps({"session_id": CHAT_SESSION, "kind": "run.completed" if sequence == 3 else "run.activity",
                                  "seq": sequence})
            self.write_event(f"id: {sequence}\nevent: change\ndata: {payload}\n\n".encode())
        self.wfile.write(b"0\r\n\r\n")

    def write_event(self, event):
        self.wfile.write(f"{len(event):x}\r\n".encode() + event + b"\r\n")
        self.wfile.flush()

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        if self.path == CHAT_ADMISSION:
            payload = json.loads(body)
            if payload.get("message", {}).get("content") != [{"type": "text", "text": "Synthetic shadow chat"}]:
                self.send_error(400)
                return
            self.server.chat_admitted.set()
            self.respond(json.dumps({"ok": True, "accepted": True, "request_id": CHAT_REQUEST, "run_id": CHAT_RUN,
                                     "session_id": CHAT_SESSION}).encode(), "application/json", 202)
            return
        if self.path == "/api/tui/speech" and json.loads(body).get("text") == "shadow speech":
            self.respond(b"synthetic speech bytes", "audio/wav")
        else:
            self.respond(b"fixture route not found", "text/plain", 404)

    def do_PATCH(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        if self.path == CHAT_TAIL:
            self.server.resume_chat.set()
            self.respond(b'{"ok":true}', "application/json")
            return
        if self.path == "/api/v2/shadow/release":
            self.server.resume_stream.set()
            self.respond(b'{"ok":true}', "application/json")
            return
        self.respond(json.dumps({"ok": True, "target": self.path, "wire": b64encode(body).decode()}).encode(),
                     "application/json", 202)

    def respond(self, body, content_type, status=200):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


def serve(state, auto_approve):
    snapshot = json.loads(FIXTURE.read_text(encoding="utf-8"))[0]["snapshot"]
    protocol = SimpleNamespace(
        get_peer_view=lambda peer: peer,
        get_protocol_status=lambda: {"local_network_profile": snapshot["profile"],
                                     "discovery": snapshot["discovery"],
                                     "capabilities": snapshot["capabilities"],
                                     "credential": snapshot["credential"]},
    )
    audit._audit_logger_instance = audit.AuditLogger(state / "audit.jsonl")
    # Model the isolated owner inventory deterministically. The same-host LAN
    # client uses the physical interface; only the fixture loopback is local.
    local_http.local_http_hosts = lambda: ("127.0.0.1",)
    server.local_http_hosts = local_http.local_http_hosts
    pairing = PairingManager(storage_dir=state / "pairing", lan_mode=False, auto_approve=auto_approve)
    with ThreadingHTTPServer(("127.0.0.1", 0), Backend) as backend, socket.socket() as listener:
        backend.resume_stream = Event()
        backend.chat_admitted = Event()
        backend.resume_chat = Event()
        backend.chat_sequence = 0
        thread = Thread(target=backend.serve_forever, daemon=True)
        thread.start()
        listener.bind(("127.0.0.1", 0))
        app = server.create_app(
            snapshot["instance"], pairing, None, hashi_root=str(state),
            workbench_port=backend.server_port,
            peer_registry=SimpleNamespace(get_peers=lambda: snapshot["peers"]), protocol_manager=protocol,
        )
        server.record_hashi_liveness(hashi_state="active", health={"ok": True})
        print(f"http://127.0.0.1:{listener.getsockname()[1]}", flush=True)
        try:
            uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="warning", lifespan="off", ws="websockets-sansio")).run(
                sockets=[listener],
            )
        finally:
            backend.shutdown()
            thread.join()


@contextmanager
def fixture_process(command, cwd, env=None, announce=None):
    with subprocess.Popen(command, cwd=cwd, env=env, text=True, stdout=subprocess.PIPE) as proc:
        try:
            if announce:
                result = Queue(maxsize=1)

                def read_endpoint():
                    for line in proc.stdout:
                        if line.startswith(announce):
                            result.put(line.removeprefix(announce).strip())
                            return
                    result.put(None)

                Thread(target=read_endpoint, daemon=True).start()
                endpoint = result.get(timeout=10)
                if not endpoint:
                    raise RuntimeError("LAN shadow failed to announce a listener")
            else:
                endpoint = endpoint_for(proc)
            yield proc.pid, endpoint
        finally:
            if proc.poll() is None:
                proc.terminate()
            proc.wait(timeout=8)


def signed(method, target, body=b"", token=TOKEN):
    parsed = urlsplit(target)
    path = canonical_request_target(parsed.path, parsed.query)
    return build_auth_headers(shared_token=token, method=method, path=path, from_instance="SHADOW", body_bytes=body)


def stable(response, omit=()):
    body = response.json()
    return response.status_code, {k: v for k, v in body.items() if k not in omit}


def capture_chat(client):
    admission = PROXY + CHAT_ADMISSION
    payload = json.dumps({"idempotency_key": "shadow-chat", "client_id": "shadow-workbench",
                          "message": {"content": [{"type": "text", "text": "Synthetic shadow chat"}]}}).encode()
    reply = client.post(admission, content=payload,
                        headers={**signed("POST", admission, payload), "Content-Type": "application/json"})
    assert reply.status_code == 202 and reply.json()["accepted"], reply.text
    assert (reply.json()["run_id"], reply.json()["request_id"], reply.json()["session_id"]) == (
        CHAT_RUN, CHAT_REQUEST, CHAT_SESSION,
    )
    target = SSE + "?session_id=" + CHAT_SESSION

    def read_feed(after):
        url = PROXY + CHAT_FEED + f"?run_id={CHAT_RUN}&request_id={CHAT_REQUEST}&after_ephemeral_sequence={after}"
        result = client.get(url, headers=signed("GET", url))
        assert result.status_code == 200, result.text
        view = result.json()
        assert view["connector_id"] == "backend_api" and view["session_id"] == CHAT_SESSION
        return view["ephemeral_events"], view["durable_events"]

    with client.stream("GET", target, headers=signed("GET", target)) as stream:
        assert stream.status_code == 200 and stream.headers["Content-Type"].startswith("text/event-stream")
        frames = (json.loads(line[6:]) for line in stream.iter_lines() if line.startswith("data: "))
        first = next(frames)
        assert first == {"session_id": CHAT_SESSION, "kind": "run.activity", "seq": 1}
        increments, terminal = read_feed(0)
        assert [item["content_blocks"][0]["text"] for item in increments] == [CHAT_PARTS[0]] and terminal == []
        release = PROXY + CHAT_TAIL
        client.patch(release, headers=signed("PATCH", release)).raise_for_status()
        timeline = [first, *frames]
    assert [notice["seq"] for notice in timeline] == [1, 2, 3]
    tail, terminal = read_feed(increments[-1]["sequence"])
    increments += tail
    assert [item["sequence"] for item in increments] == [1, 2]
    assert [item["content_blocks"][0]["text"] for item in increments] == list(CHAT_PARTS)
    assert all(item["request_id"] == CHAT_REQUEST and item["run_id"] == CHAT_RUN for item in increments)
    assert terminal == [{"sequence": 1, "kind": "run.completed", "state": "completed", "text": "".join(CHAT_PARTS)}]
    return {"notices": timeline, "increments": increments, "terminal": terminal}


async def capture_websocket(url):
    # FastAPI's Remote gateway exposes this path as HTTP today. A future
    # WebSocket route may negotiate instead; record both wire outcomes.
    target = SSE
    endpoint = url.replace("http://", "ws://", 1) + target
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=4), trust_env=False) as client:
        try:
            async with client.ws_connect(endpoint, headers=signed("GET", target),
                                         timeout=aiohttp.ClientWSTimeout(ws_receive=3, ws_close=2)) as stream:
                message = await stream.receive()
                if message.type == aiohttp.WSMsgType.BINARY:
                    frame = b64encode(message.data).decode()
                elif message.type in {aiohttp.WSMsgType.TEXT, aiohttp.WSMsgType.CLOSE}:
                    frame = message.data
                else:
                    raise AssertionError(f"unexpected first WebSocket frame: {message.type}")
                await stream.close()
                return {"handshake": 101, "first_frame": [message.type.name, frame], "close": stream.close_code}
        except aiohttp.WSServerHandshakeError as error:
            return {"handshake": error.status, "first_frame": None, "close": None}


def capture(url, state):
    with httpx.Client(base_url=url, timeout=4, trust_env=False) as client:
        health = stable(client.get("/health"), ("ts",))
        assert health[0] == 200 and health[1]["trusted_view"]
        invalid_headers = signed("PATCH", RAW, b"bad", token="synthetic-wrong-token")
        denied = stable(client.patch(RAW, content=b"bad", headers=invalid_headers))
        assert denied[0] == 401 and denied[1]["error_code"] == "auth_failed"

        payload = b"\x00\xff\x10shadow"
        headers = signed("PATCH", RAW, payload)
        headers["Content-Type"] = "application/octet-stream"
        good = client.patch(RAW, content=payload, headers=headers)
        assert good.status_code == 202, good.text
        good_body = good.json()
        assert good_body["target"] == RAW.removeprefix(PROXY) and good_body["wire"] == b64encode(payload).decode()
        status_route = "/workbench/v1/status"
        status_headers = signed("GET", status_route)
        signed_status = client.get(status_route, headers=status_headers)
        assert signed_status.status_code == 200 and signed_status.json()["workbench_online"], signed_status.text
        status_payload = signed_status.json()
        receipt = status_payload.pop("response_auth")
        assert verify_response_auth(shared_token=TOKEN, request_nonce=status_headers[HEADER_NONCE],
                                    payload=status_payload, response_auth=receipt)
        assert status_payload["instance"].pop("workbench_port") > 0
        replay = stable(client.patch(RAW, content=payload, headers=headers))
        assert replay[0] == 401 and replay[1]["error_code"] == "auth_failed"

        pairing = client.post("/pair/request", json={"client_id": "test-client", "client_name": "Shadow Fixture"})
        assert pairing.status_code == 200 and pairing.json()["auto_approved"]
        bearer = {"Authorization": "Bearer " + pairing.json()["token"]}
        pair_status = stable(client.get("/pair/status/test-client"), ("expires_at",))
        assert pair_status[0] == 200 and pair_status[1]["state"] == "approved"

        raw_attachment = b"local shadow attachment"
        attachment = json.dumps({
            "message_id": "fixture-message", "from_instance": "SHADOW", "attachment_id": "fixture-attachment",
            "filename": "fixture.txt", "mime_type": "text/plain", "content_b64": b64encode(raw_attachment).decode(),
            "sha256": sha256(raw_attachment).hexdigest(),
        }).encode()
        denied_attachment = stable(client.post("/attachments/upload", content=attachment,
                                               headers={"Content-Type": "application/json"}))
        assert denied_attachment[0] == 401
        uploaded = client.post("/attachments/upload", content=attachment,
                               headers={**bearer, "Content-Type": "application/json"})
        assert uploaded.status_code == 200, uploaded.text
        attachment_meta = uploaded.json()["attachment"]
        assert attachment_meta["sha256"] == sha256(raw_attachment).hexdigest()
        assert datetime.fromisoformat(attachment_meta.pop("created_at")).tzinfo
        upload_id = attachment_meta.pop("pending_upload_id")
        stored = Path(attachment_meta.pop("spool_path")).resolve()
        assert upload_id and stored.is_relative_to(state.resolve()) and stored.read_bytes() == raw_attachment

        speech = PROXY + "/api/tui/speech"
        speech_input = b'{"text":"shadow speech"}'
        spoken = client.post(speech, content=speech_input,
                             headers={**signed("POST", speech, speech_input), "Content-Type": "application/json"})
        assert spoken.status_code == 200 and spoken.content == b"synthetic speech bytes", spoken.content
        assert spoken.headers["Content-Type"] == "audio/wav"
        call = PROXY + "/api/v1/call/route?session_id=fixture"
        call_route = stable(client.get(call, headers=signed("GET", call)))
        assert call_route == (200, {"ok": True, "route": "fixture-call"})

        stream_headers = {**signed("GET", SSE), "Last-Event-ID": "42"}
        with client.stream("GET", SSE, headers=stream_headers) as stream:
            assert stream.status_code == 200, stream.read()
            assert stream.headers["Content-Type"].startswith("text/event-stream")
            lines = stream.iter_lines()
            first = next(lines)
            # Existing Python gateway drops Last-Event-ID on its backend hop.
            assert first == "data: resume=", first
            release = PROXY + "/api/v2/shadow/release"
            client.patch(release, headers=signed("PATCH", release)).raise_for_status()
            events = [first, *(line for line in lines if line.startswith("data:"))]
        assert events == ["data: resume=", "data: done"], events
        return {"health": health, "bad_signature": denied, "signed_binary": good_body, "replay": replay,
                "pair_status": pair_status, "missing_bearer": denied_attachment, "paired_attachment": attachment_meta, "signed_status": status_payload,
                "sse": events, "speech_bytes": spoken.content, "call_route": call_route, "streaming_chat": capture_chat(client),
                "websocket": asyncio.run(capture_websocket(url))}


def measure(direct, shadow):
    samples = [[], []]
    with ExitStack() as stack:
        clients = [stack.enter_context(httpx.Client(base_url=url, timeout=4, trust_env=False))
                   for url in (direct, shadow)]
        for round_number in range(140):
            for index in (round_number % 2, (round_number + 1) % 2):
                start = time.perf_counter()
                response = clients[index].get("/health")
                response.raise_for_status()
                if round_number >= 20:
                    samples[index].append((time.perf_counter() - start) * 1000)
    return [{"median_ms": round(median(values), 4), "p95_ms": round(sorted(values)[113], 4)}
            for values in samples]


def lan_probe(binary, root, env, owner, lan_ip):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    address = ip_address(lan_ip)
    if address.version != 4 or not address.is_private or address.is_loopback:
        raise ValueError("LAN fixture needs an isolated private IPv4 address")
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Remote shadow fixture")])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=1)).not_valid_after(now + timedelta(minutes=10))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(address)]), critical=False)
            .sign(key, hashes.SHA256()))
    cert_file, key_file = root / "lan-cert.pem", root / "lan-key.pem"
    cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
    tls = ssl.create_default_context(cafile=str(cert_file))
    command = [str(binary), "-shadow-upstream", owner, "-shadow-listen", f"{address}:0",
               "-shadow-tls-cert", str(cert_file), "-shadow-tls-key", str(key_file)]
    no_tls = subprocess.run(command[:-4], cwd=root, env=env, text=True, capture_output=True, timeout=4)
    assert no_tls.returncode != 0 and "requires a TLS certificate and key" in no_tls.stderr
    with fixture_process(command, root, env, announce="Remote shadow endpoint: ") as (_, base):
        with httpx.Client(base_url=base, timeout=4, trust_env=False, verify=tls) as client:
            public = client.get("/health", headers={"X-Forwarded-For": "127.0.0.1"})
            assert public.status_code == 200 and not public.json()["trusted_view"], public.text
            valid = client.get("/health", headers=signed("GET", "/health"))
            assert valid.status_code == 200 and valid.json()["trusted_view"], valid.text
            pending = client.post("/pair/request", json={"client_id": "lan-probe", "client_name": "LAN Fixture"})
            assert pending.status_code == 200 and not pending.json()["auto_approved"]
            assert "token" not in pending.json()
    return ["cleartext_lan_refused", "tls_certificate_verified", "forged_loopback_rejected", "signed_trusted_view", "pairing_stays_pending"]


def run(binary, scratch, lan_ip):
    with tempfile.TemporaryDirectory(dir=scratch) as directory, ExitStack() as stack:
        root = Path(directory)
        env = {key: value for key, value in os.environ.items() if not key.upper().startswith("HASHI_")}
        env["HASHI_REMOTE_SHARED_TOKEN"] = TOKEN
        env["PYTHONPATH"] = os.pathsep.join(filter(None, [*site.getsitepackages(), env.get("PYTHONPATH")]))
        env["NO_PROXY"] = "localhost,127.0.0.1"

        def start_python(label, manual_pairing=False):
            state = root / label
            state.mkdir()
            command = [sys._base_executable, "-B", __file__, "--serve", str(state)]
            if manual_pairing:
                command.append("--manual-pairing")
            return stack.enter_context(fixture_process(command, state, env))

        direct_pid, direct = start_python("direct")
        owner_pid, owner = start_python("shadow-owner")
        shadow_pid, shadow = stack.enter_context(fixture_process([str(binary), "-shadow-upstream", owner], root, env))
        direct_contract = capture(direct, root / "direct")
        shadow_contract = capture(shadow, root / "shadow-owner")
        for name, result in direct_contract.items():
            assert result == shadow_contract[name], f"{name}: {result!r} versus {shadow_contract[name]!r}"
        direct_latency, shadow_latency = measure(direct, shadow)
        lan = []
        if lan_ip:
            _, lan_owner = start_python("lan-owner", manual_pairing=True)
            lan = lan_probe(binary, root, env, lan_owner, lan_ip)
        print(json.dumps({"matched": list(direct_contract), "websocket": direct_contract["websocket"], "lan": lan, "health_requests_per_endpoint": 120,
                          "direct_python": {**direct_latency, **process_mib(direct_pid)},
                          "go_shadow": {**shadow_latency, **process_mib(shadow_pid)},
                          "shadow_python_owner": process_mib(owner_pid)}, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--serve", type=Path)
    parser.add_argument("--manual-pairing", action="store_true")
    parser.add_argument("--lan-ip")
    parser.add_argument("--go-binary", type=Path)
    parser.add_argument("--scratch", type=Path)
    args = parser.parse_args()
    if args.serve:
        serve(args.serve, not args.manual_pairing)
    elif args.go_binary and args.scratch:
        run(args.go_binary.resolve(), args.scratch.resolve(), args.lan_ip)
    else:
        parser.error("--go-binary and --scratch are required")
