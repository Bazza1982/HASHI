"""Replay synthetic traffic separately against Python Remote and the Go shadow listener."""
import argparse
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
from urllib.parse import urlsplit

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
RAW = PROXY + "/api/v2/shadow/echo?a=%2F&a=+&z=last"


class Backend(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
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

    def write_event(self, event):
        self.wfile.write(f"{len(event):x}\r\n".encode() + event + b"\r\n")
        self.wfile.flush()

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        if self.path == "/api/tui/speech" and json.loads(body).get("text") == "shadow speech":
            self.respond(b"synthetic speech bytes", "audio/wav")
        else:
            self.respond(b"fixture route not found", "text/plain", 404)

    def do_PATCH(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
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
            uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="warning", lifespan="off")).run(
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
                "sse": events, "speech_bytes": spoken.content, "call_route": call_route}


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
        env["PYTHONPATH"] = os.pathsep.join(site.getsitepackages())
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
        print(json.dumps({"matched": list(direct_contract), "lan": lan, "health_requests_per_endpoint": 120,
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
