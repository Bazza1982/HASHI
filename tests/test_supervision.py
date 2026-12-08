"""Supervision M1: roles, independent switches, one-time pairing, dispatch.

Two real Backend API listeners run on loopback in their own threads, so pairing,
dispatch, receipts and the reverse-access refusal are exercised over real HTTP
rather than an in-process fake transport.
"""

from __future__ import annotations

import asyncio
import hashlib
import http.server
import json
import logging
import socket
import threading
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

from orchestrator.supervision import (
    ROLE_ADMINISTRATOR,
    ROLE_MANAGED,
    ROLE_STANDALONE,
    SWITCHES,
    SupervisionApi,
    SupervisionError,
    SupervisionService,
    SupervisionStore,
    register_routes,
)


def _config(home: Path, name: str):
    home.mkdir(parents=True, exist_ok=True)
    return SimpleNamespace(bridge_home=home, instance_id=name, config_path=home / "config.json")


def _owner(request):
    return str(request.headers.get("X-Test-Owner") or "")


_RUNTIME_AGENTS = ("helper", "broken")


def _write_runtime_config(home: Path, *, instance: str) -> None:
    """A real instance layout: agents.json, an Agent document and its state files."""

    home.mkdir(parents=True, exist_ok=True)
    rows = []
    for name in _RUNTIME_AGENTS:
        workspace = home / "workspaces" / name
        workspace.mkdir(parents=True, exist_ok=True)
        blocks = (
            "[persona]\nAlex\n[persona_end]\n[sys]\nold prompt\n[sys_end]\n"
            "[memory]\n- note\n[memory_end]\n"
        )
        if name == "broken":  # no [sys] block: applying a prompt must fail
            blocks = "[persona]\nAlex\n[persona_end]\n[memory]\n- note\n[memory_end]\n"
        (workspace / "agent.md").write_text(blocks, encoding="utf-8")
        rows.append(
            {
                "name": name,
                "workspace_dir": f"workspaces/{name}",
                "model": "claude-sonnet",
                "default_model": "claude-sonnet",
                "engine": "claude-cli",
                "active_backend": "claude-cli",
                "allowed_backends": [{"engine": "claude-cli", "model": "claude-sonnet"}],
                "is_active": True,
            }
        )
    (home / "state").mkdir(parents=True, exist_ok=True)
    (home / "state" / "skill_registry.json").write_text(
        json.dumps({"version": 1, "skills": {"search": {"id": "search"}, "blackboard": {"id": "blackboard"}}}),
        encoding="utf-8",
    )
    (home / "agents.json").write_text(
        json.dumps(
            {"global": {"instance_id": instance}, "agents": rows, "groups": {}}, indent=2
        ),
        encoding="utf-8",
    )


class Instance:
    """One instance: a real aiohttp listener on 127.0.0.1 with its own state."""

    def __init__(self, home: Path, name: str):
        self.home = home
        _write_runtime_config(home, instance=name)
        self.name = name
        self.api = None
        self.port = 0
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._loop: asyncio.AbstractEventLoop | None = None
        self._runner = None

    # -- lifecycle -------------------------------------------------------
    def __enter__(self):
        self._thread.start()
        assert self._ready.wait(15), "the instance listener did not start"
        return self

    def __exit__(self, *exc):
        self.stop()

    def _run(self):
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        self._loop.run_until_complete(self._serve())
        self._loop.run_forever()

    async def _serve(self):
        from aiohttp import web

        app = web.Application()
        server = SimpleNamespace(
            app=app,
            global_config=_config(self.home, self.name),
            _strict_authenticated_owner=_owner,
        )
        self.api = register_routes(server)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        self.port = site._server.sockets[0].getsockname()[1]
        self._ready.set()

    def stop(self):
        if self._loop is None:
            return
        runner = self._runner
        if runner is not None:
            future = asyncio.run_coroutine_threadsafe(runner.cleanup(), self._loop)
            try:
                future.result(15)
            except Exception:
                pass
            self._runner = None
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(15)

    # -- helpers ---------------------------------------------------------
    @property
    def endpoint(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def service(self):
        return self.api.service

    @property
    def store(self) -> SupervisionStore:
        return self.api.service.store

    def switches(self, **values):
        return self.service.set_switches(values)

    def status(self) -> dict:
        return self.service.status()

    def invite(self) -> str:
        return self.service.create_invite()["code"]


def _http(method: str, url: str, payload=None, *, token: str = "", owner: str = "") -> tuple[int, dict]:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url, data=data, method=method)
    request.add_header("Content-Type", "application/json")
    if token:
        request.add_header("X-HASHI-Supervision-Token", token)
    if owner:
        request.add_header("X-Test-Owner", owner)
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, json.loads(raw or "{}")
        except ValueError:  # aiohttp answers 405 with plain text
            return exc.code, {"raw": raw.strip()}


def _pair(admin: Instance, managed: Instance) -> str:
    admin.switches(administration=True)
    code = admin.invite()
    managed.service.pair(admin.endpoint, code, managed.endpoint)
    return code


def _closed_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _as_error(action, *args):
    with pytest.raises(SupervisionError) as caught:
        action(*args)
    return caught.value


# ---- roles and switches ---------------------------------------------------


def test_defaults_are_standalone_with_three_independent_switches_off(tmp_path: Path):
    with Instance(tmp_path / "a", "alpha") as alpha:
        status = alpha.status()
        assert status["role"] == ROLE_STANDALONE
        assert status["switches"] == {name: False for name in SWITCHES}

        alpha.switches(administration=True)
        assert alpha.status()["switches"] == {
            "administration": True,
            "control": False,
            "supervision": False,
        }
        alpha.switches(control=True)
        assert alpha.status()["switches"] == {
            "administration": True,
            "control": True,
            "supervision": False,
        }
        alpha.switches(administration=False)
        assert alpha.status()["switches"] == {
            "administration": False,
            "control": True,
            "supervision": False,
        }

        error = _as_error(alpha.service.set_switches, {"administration": "yes"})
        assert error.code == "invalid_field"
        error = _as_error(alpha.service.set_switches, {"telepathy": True})
        assert error.code == "unknown_switch"


def test_each_switch_gates_only_its_own_operations(tmp_path: Path):
    with Instance(tmp_path / "a", "alpha") as alpha, Instance(tmp_path / "b", "beta") as beta:
        # Administration gates invitations.
        error = _as_error(alpha.service.create_invite)
        assert (error.code, error.status) == ("switch_off", 409)

        _pair(alpha, beta)

        # Supervision gates inbound reports; Control gates apply and dispatch.
        error = _as_error(beta.service.report, "heartbeat")
        assert (error.code, error.status) == ("switch_off", 409)

        error = _as_error(alpha.service.dispatch, {"model": {"agent": "helper", "effort": "low"}})
        assert (error.code, error.status) == ("switch_off", 409)

        beta.switches(control=False)
        token = beta.store.self_token()
        status, body = _http(
            "POST",
            beta.endpoint + "/api/v1/supervision/peer/apply",
            {"command_id": "cmd_x", "policy_version": 1, "changes": {"model": {"agent": "helper", "effort": "low"}}},
            token=token,
        )
        assert status == 409 and body["error"] == "switch_off"


# ---- pairing --------------------------------------------------------------


def test_a_one_time_invitation_pairs_exactly_once(tmp_path: Path):
    with Instance(tmp_path / "a", "alpha") as alpha, Instance(tmp_path / "b", "beta") as beta:
        code = _pair(alpha, beta)

        assert beta.status()["role"] == ROLE_MANAGED
        assert beta.status()["administrator"]["instance"] == "alpha"
        assert alpha.status()["role"] == ROLE_ADMINISTRATOR
        managed = alpha.status()["managed"]
        assert [row["instance"] for row in managed] == ["beta"]
        assert managed[0]["endpoint"] == beta.endpoint
        assert managed[0]["health"] == "unknown"

        # The code is single-use: another machine presenting it is refused,
        # and only its digest is stored.
        with Instance(tmp_path / "c", "gamma") as gamma:
            again = _as_error(gamma.service.pair, alpha.endpoint, code, gamma.endpoint)
            assert (again.code, again.status) == ("invite_invalid", 403)
            assert gamma.status()["role"] == ROLE_STANDALONE
        raw = (alpha.store.state_path).read_text(encoding="utf-8")
        assert code not in raw
        assert "code_sha256" in raw

        # The credential is never returned by the status surface.
        assert beta.status()["credential"]["managed"] is True
        assert beta.status()["credential"]["present"] is True
        assert beta.store.self_token() not in json.dumps(beta.status())

        # A paired instance cannot pair again until it is unmanaged.
        error = _as_error(beta.service.pair, alpha.endpoint, "irrelevant", "")
        assert error.code == "already_paired"


def test_an_expired_invitation_is_refused(tmp_path: Path):
    now = [1_000_000.0]
    with Instance(tmp_path / "a", "alpha") as alpha:
        alpha.service._clock = lambda: now[0]
        alpha.switches(administration=True)
        code = alpha.invite()
        now[0] += 901
        error = _as_error(alpha.service.peer_pair_confirm, {"code": code, "instance": "beta", "endpoint": ""})
        assert (error.code, error.status) == ("invite_invalid", 403)


# ---- reports and reverse access ------------------------------------------


def test_a_managed_instance_reports_upstream_and_cannot_read_back(tmp_path: Path):
    with Instance(tmp_path / "a", "alpha") as alpha, Instance(tmp_path / "b", "beta") as beta:
        _pair(alpha, beta)
        alpha.switches(supervision=True)

        sent = beta.service.report("heartbeat", {"policy_version": 0, "role": ROLE_MANAGED})
        assert sent["ok"] is True

        row = alpha.status()["managed"][0]
        assert row["health"] == "online"
        assert row["last_report_at"]

        # A replayed report id is acknowledged but counted once.
        token = beta.store.self_token()
        body = {
            "instance": "beta",
            "kind": "heartbeat",
            "report_id": "rep_fixed",
            "payload": {"policy_version": 0, "role": ROLE_MANAGED},
        }
        first = alpha.service.peer_report(token, body)
        second = alpha.service.peer_report(token, body)
        assert (first["duplicate"], second["duplicate"]) == (False, True)

        # The peer credential buys nothing else: no reads, no management.
        status, _ = _http("GET", alpha.endpoint + "/api/v1/supervision", token=token)
        assert status == 401
        status, _ = _http("GET", alpha.endpoint + "/api/v1/supervision/peer/report", token=token)
        assert status == 405
        status, _ = _http(
            "POST",
            alpha.endpoint + "/api/v1/supervision/peer/report",
            {"instance": "beta", "kind": "read_files", "report_id": "rep_read"},
            token=token,
        )
        assert status == 400
        status, _ = _http(
            "POST",
            alpha.endpoint + "/api/v1/supervision/peer/pair-confirm",
            {"code": "x", "instance": "gamma", "endpoint": ""},
        )
        assert status == 403  # no invitation matches, and no credential accepted

        # A wrong credential is refused outright.
        status, body = _http(
            "POST",
            alpha.endpoint + "/api/v1/supervision/peer/report",
            {"instance": "beta", "kind": "heartbeat", "report_id": "rep_x"},
            token="0" * 48,
        )
        assert (status, body["error"]) == (401, "credential_rejected")


def test_upstream_events_are_filtered_to_the_allowlist(tmp_path: Path):
    with Instance(tmp_path / "a", "alpha") as alpha, Instance(tmp_path / "b", "beta") as beta:
        _pair(alpha, beta)
        alpha.switches(supervision=True)
        token = beta.store.self_token()

        status, body = _http(
            "POST",
            alpha.endpoint + "/api/v1/supervision/peer/report",
            {
                "instance": "beta",
                "kind": "event",
                "report_id": "rep_event",
                "payload": {"event": "agent.started", "agent": "yun", "secret_token": "leak"},
            },
            token=token,
        )
        assert status == 200, body
        assert body["received"] == {"event": "agent.started", "agent": "yun"}

        status, body = _http(
            "POST",
            alpha.endpoint + "/api/v1/supervision/peer/report",
            {
                "instance": "beta",
                "kind": "event",
                "report_id": "rep_other",
                "payload": {"event": "shell.exec", "command": "rm -rf"},
            },
            token=token,
        )
        assert (status, body["error"]) == (400, "unsupported_event")


# ---- dispatch -------------------------------------------------------------


def test_dispatch_applies_field_level_changes_to_every_managed_instance(tmp_path: Path):
    with (
        Instance(tmp_path / "a", "alpha") as alpha,
        Instance(tmp_path / "b", "beta") as beta,
        Instance(tmp_path / "c", "gamma") as gamma,
    ):
        _pair(alpha, beta)
        _pair(alpha, gamma)
        beta.switches(control=True)
        gamma.switches(control=True)
        alpha.switches(control=True)

        result = alpha.service.dispatch(
            {
                "model": {"agent": "helper", "default_model": "claude", "effort": "high"},
                "agent": {"agent": "helper", "prompt": "be brief", "skills": ["search"]},
            }
        )
        assert result["applied_to"] == 2
        assert [row["ok"] for row in result["receipts"]] == [True, True]
        assert result["policy_version"] == 1

        for instance in (beta, gamma):
            overlay = instance.status()["overlay"]
            assert overlay["model"] == {
                "agent": "helper",
                "default_model": "claude",
                "effort": "high",
            }
            assert overlay["agent"] == {
                "agent": "helper",
                "prompt": "be brief",
                "skills": ["search"],
            }
            assert instance.status()["policy_version"] == 1

        # A newer version applies; an older or repeated one is refused.
        second = alpha.service.dispatch(
            {"compute_voice": {"agent": "helper", "voice_provider": "edge", "voice_name": "zh-CN-A"}}
        )
        assert second["policy_version"] == 2
        assert beta.status()["overlay"]["compute_voice"] == {
            "agent": "helper",
            "voice_provider": "edge",
            "voice_name": "zh-CN-A",
        }

        token = beta.store.self_token()
        stale = _as_error(
            beta.service.peer_apply,
            token,
            {
                "command_id": "cmd_old",
                "policy_version": 1,
                "changes": {"model": {"agent": "helper", "effort": "low"}},
            },
        )
        assert (stale.code, stale.status) == ("stale_policy", 409)

        duplicate = _as_error(
            beta.service.peer_apply,
            token,
            {
                "command_id": second["command_id"],
                "policy_version": 3,
                "changes": {"model": {"agent": "helper", "effort": "low"}},
            },
        )
        assert (duplicate.code, duplicate.status) == ("duplicate_command", 409)


def test_one_unreachable_instance_does_not_block_the_rest(tmp_path: Path):
    with (
        Instance(tmp_path / "a", "alpha") as alpha,
        Instance(tmp_path / "b", "beta") as beta,
        Instance(tmp_path / "c", "gamma") as gamma,
    ):
        _pair(alpha, beta)
        _pair(alpha, gamma)
        beta.switches(control=True)
        gamma.switches(control=True)
        alpha.switches(control=True)
        gamma.stop()

        result = alpha.service.dispatch({"model": {"agent": "helper", "effort": "medium"}})

        receipts = {row["instance"]: row for row in result["receipts"]}
        assert receipts["beta"]["ok"] is True
        assert receipts["gamma"]["ok"] is False
        assert receipts["gamma"]["error"] == "peer_unreachable"
        assert result["applied_to"] == 1
        assert beta.status()["overlay"]["model"] == {"agent": "helper", "effort": "medium"}

        managed = {row["instance"]: row for row in alpha.status()["managed"]}
        assert managed["beta"]["last_receipt"]["ok"] is True
        assert managed["gamma"]["last_receipt"]["error"] == "peer_unreachable"


def test_a_dispatch_to_an_instance_without_an_endpoint_reports_it(tmp_path: Path):
    with Instance(tmp_path / "a", "alpha") as alpha, Instance(tmp_path / "b", "beta") as beta:
        alpha.switches(administration=True)
        code = alpha.invite()
        beta.service.pair(alpha.endpoint, code, "")  # no advertised endpoint
        alpha.switches(control=True)

        result = alpha.service.dispatch({"model": {"agent": "helper", "effort": "low"}})
        assert result["receipts"][0]["error"] == "no_endpoint"
        assert result["applied_to"] == 0
        assert result["policy_version"] == 0


# ---- configuration safety -------------------------------------------------


def test_a_bad_configuration_is_refused_before_anything_is_written(tmp_path: Path):
    with Instance(tmp_path / "a", "alpha") as alpha, Instance(tmp_path / "b", "beta") as beta:
        _pair(alpha, beta)
        beta.switches(control=True)
        token = beta.store.self_token()

        unknown = _as_error(
            beta.service.peer_apply,
            token,
            {"command_id": "cmd_1", "policy_version": 1, "changes": {"model": {"nonsense": True}}},
        )
        assert (unknown.code, unknown.status) == ("unknown_field", 400)
        wrong_type = _as_error(
            beta.service.peer_apply,
            token,
            {"command_id": "cmd_2", "policy_version": 1, "changes": {"model": {"effort": 3}}},
        )
        assert wrong_type.code == "invalid_field"

        assert beta.status()["overlay"] == {}
        assert beta.status()["policy_version"] == 0


def test_a_failed_publish_rolls_back_to_the_previous_revision(tmp_path: Path):
    """A publish that dies mid-write must leave the previous revision on disk."""

    import orchestrator.supervision as supervision

    with Instance(tmp_path / "a", "alpha") as alpha, Instance(tmp_path / "b", "beta") as beta:
        _pair(alpha, beta)
        beta.switches(control=True)
        token = beta.store.self_token()
        beta.service.peer_apply(
            token,
            {"command_id": "cmd_ok", "policy_version": 1, "changes": {"model": {"agent": "helper", "effort": "high"}}},
        )
        assert beta.status()["policy_version"] == 1

        real_publish = supervision.write_config_json
        calls = {"n": 0}

        def failing_publish(path, payload, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:  # the publication dies before the atomic replace
                raise OSError("disk full")
            return real_publish(path, payload, **kwargs)

        supervision.write_config_json = failing_publish
        try:
            failure = _as_error(
                beta.service.peer_apply,
                token,
                {
                    "command_id": "cmd_bad",
                    "policy_version": 2,
                    "changes": {"model": {"agent": "helper", "effort": "low"}},
                },
            )
        finally:
            supervision.write_config_json = real_publish

        assert (failure.code, failure.status) == ("apply_failed", 500)
        try:
            document = json.loads(beta.store.state_path.read_text(encoding="utf-8"))
        except ValueError:
            document = {"policy_version": None, "overlay": {}}
        assert document["policy_version"] == 1
        assert document["overlay"]["model"] == {"agent": "helper", "effort": "high"}
        assert "cmd_bad" not in document["seen_commands"]


def test_managed_credentials_are_marked_and_never_echoed(tmp_path: Path):
    with Instance(tmp_path / "a", "alpha") as alpha, Instance(tmp_path / "b", "beta") as beta:
        _pair(alpha, beta)
        beta.switches(control=True)
        alpha.switches(control=True)

        alpha.service.dispatch({"credentials": {"openai": {"api_key": "sk-live-secret"}}})

        overlay = beta.status()["overlay"]["credentials"]
        assert set(overlay) == {"openai"}
        assert overlay["openai"]["managed"] is True
        assert len(overlay["openai"]["fingerprint"]) == 12
        assert "sk-live-secret" not in json.dumps(beta.status())

        stored = json.loads(beta.store.state_path.read_text(encoding="utf-8"))
        assert stored["overlay"]["credentials"]["openai"]["managed"] is True

        # A caller cannot claim a managed credential is user-owned.
        claimed = _as_error(
            alpha.service.dispatch,
            {"credentials": {"openai": {"api_key": "sk-x", "managed": False}}},
        )
        assert claimed.code == "invalid_field"


# ---- removal and offline autonomy ----------------------------------------


def test_unmanage_returns_to_standalone_without_touching_user_data(tmp_path: Path):
    with Instance(tmp_path / "a", "alpha") as alpha, Instance(tmp_path / "b", "beta") as beta:
        _pair(alpha, beta)
        beta.switches(control=True)
        alpha.switches(control=True)
        alpha.service.dispatch({"agent": {"prompt": "managed prompt"}})

        user_config = beta.home / "config.json"
        user_config.write_text(json.dumps({"agents": [{"name": "mine"}]}), encoding="utf-8")
        agents = beta.home / "state" / "agents.json"
        agents.write_text(json.dumps([{"name": "mine", "memory": "keep"}]), encoding="utf-8")
        before = (user_config.read_bytes(), agents.read_bytes())

        result = beta.service.unmanage()
        assert result["role"] == ROLE_STANDALONE
        assert result["previous_role"] == ROLE_MANAGED
        assert result["user_data_touched"] is False

        status = beta.status()
        assert status["role"] == ROLE_STANDALONE
        assert status["administrator"] is None
        assert status["overlay"] == {}
        assert status["policy_version"] == 0
        assert beta.store.self_token() == ""
        assert (user_config.read_bytes(), agents.read_bytes()) == before

        # The administrator sees the unpair report and drops the instance.
        assert alpha.status()["managed"] == []


def test_kicking_an_instance_releases_it_to_standalone(tmp_path: Path):
    with Instance(tmp_path / "a", "alpha") as alpha, Instance(tmp_path / "b", "beta") as beta:
        _pair(alpha, beta)
        result = alpha.service.kick("beta")
        assert result["instance"] == "beta"
        assert result["notified"] is True

        assert alpha.status()["managed"] == []
        assert beta.status()["role"] == ROLE_STANDALONE
        assert beta.store.self_token() == ""
        assert alpha.store.credential_token("beta") == ""


def test_a_managed_instance_keeps_working_while_the_administrator_is_offline(tmp_path: Path):
    with Instance(tmp_path / "a", "alpha") as alpha, Instance(tmp_path / "b", "beta") as beta:
        _pair(alpha, beta)
        beta.switches(control=True)
        alpha.switches(control=True)
        alpha.service.dispatch({"model": {"agent": "helper", "default_model": "local"}})

        alpha.stop()

        status = beta.status()
        assert status["role"] == ROLE_MANAGED
        assert status["overlay"]["model"] == {"agent": "helper", "default_model": "local"}
        assert status["policy_version"] == 1

        # M3: an offline administrator no longer fails the caller; the report is
        # held in the bounded local queue instead, and nothing local changes.
        beta.switches(supervision=True)
        offline = beta.service.report("heartbeat")
        assert offline["queued"] is True
        assert offline["queued_count"] == 1
        assert beta.status()["overlay"]["model"] == {"agent": "helper", "default_model": "local"}
        assert beta.status()["policy_version"] == 1
        assert len(beta.store.load("beta")["queue"]) == 1

        # Local management still works with the Administrator gone.
        assert beta.service.unmanage()["role"] == ROLE_STANDALONE


def test_report_http_receipts_distinguish_delivered_queued_and_unconfirmed(tmp_path):
    with Instance(tmp_path / "a", "alpha") as alpha, Instance(tmp_path / "b", "beta") as beta:
        _pair(alpha, beta)
        alpha.switches(supervision=True)
        beta.switches(supervision=True)
        route = beta.endpoint + "/api/v1/supervision/report"

        status, delivered = _http(
            "POST", route, {"kind": "event", "payload": {"event": "agent.started"}}, owner="beta",
        )
        assert status == 200 and delivered["ok"] is True and delivered["queued"] is False
        assert beta.store.load("beta")["queue"] == []
        received = alpha.store.load("alpha")["received"]
        assert [entry["label"] for entry in received] == ["agent.started"]

        alpha.stop()
        status, queued = _http(
            "POST", route, {"kind": "event", "payload": {"event": "task.completed"}}, owner="beta",
        )
        assert status == 200 and queued["ok"] is True and queued["queued"] is True
        assert queued["queued_count"] == 1
        assert [entry["report_id"] for entry in beta.store.load("beta")["queue"]] == [queued["report_id"]]

        beta.switches(supervision=False)
        prior_queue = beta.store.load("beta")["queue"]
        status, rejected = _http(
            "POST", route, {"kind": "event", "payload": {"event": "task.failed"}}, owner="beta",
        )
        assert status == 502
        assert rejected["ok"] is False and rejected["error"] == "report_not_queued"
        assert beta.store.load("beta")["queue"] == prior_queue
        assert alpha.store.load("alpha")["received"] == received


def test_l2_snippet_revocation_removes_queued_content_before_regrant(tmp_path, monkeypatch):
    with Instance(tmp_path / "a", "alpha") as alpha, Instance(tmp_path / "b", "beta") as beta:
        _pair(alpha, beta)
        alpha.switches(supervision=True)
        beta.switches(supervision=True)
        routes = beta.endpoint + "/api/v1/supervision"
        assert _http("POST", routes + "/level", {"level": "l2", "snippets": True}, owner="beta")[0] == 200

        def offline(*_args, **_kwargs):
            raise SupervisionError("peer_unreachable", "offline", status=502)

        def report(payload):
            status, result = _http("POST", routes + "/report", {"kind": "event", "payload": payload}, owner="beta")
            assert status == 200 and result["queued"] is True
            return result["report_id"]

        with monkeypatch.context() as blocked:
            blocked.setattr(beta.service.transport, "post_json", offline)
            old = report({"event": "policy.violation", "snippet": "synthetic old excerpt"})
            plain = report({"event": "agent.started"})
        assert "synthetic old excerpt" in beta.store.state_path.read_text(encoding="utf-8")
        status, revoked = _http("POST", routes + "/level", {"level": "l2", "snippets": False}, owner="beta")
        assert status == 200 and revoked["queued_dropped"] == 1
        assert "synthetic old excerpt" not in beta.store.state_path.read_text(encoding="utf-8")
        assert [item["report_id"] for item in beta.store.load("beta")["queue"]] == [plain]

        assert _http("POST", routes + "/level", {"level": "l2", "snippets": True}, owner="beta")[0] == 200
        with monkeypatch.context() as blocked:
            blocked.setattr(beta.service.transport, "post_json", offline)
            fresh = report({"event": "task.failed", "snippet": "synthetic new excerpt"})
        assert "synthetic new excerpt" in beta.store.state_path.read_text(encoding="utf-8")

        status, flushed = _http("POST", routes + "/queue/flush", {}, owner="beta")
        assert status == 200 and flushed["sent"] == 2 and flushed["remaining"] == 0
        seen = alpha.store.load("alpha")["managed"]["beta"]["seen_reports"]
        assert old not in seen and seen[-2:] == [plain, fresh]


@pytest.mark.parametrize("regrant", [False, True])
def test_l2_snippet_rejects_a_late_report_from_a_revoked_grant(tmp_path, monkeypatch, regrant):
    with Instance(tmp_path / "a", "alpha") as alpha, Instance(tmp_path / "b", "beta") as beta:
        _pair(alpha, beta)
        alpha.switches(supervision=True)
        beta.switches(supervision=True)
        beta.service.set_level({"level": "l2", "snippets": True})

        def withdraw_then_fail(*_args, **_kwargs):
            beta.service.set_level({"level": "l2", "snippets": False})
            if regrant:
                beta.service.set_level({"level": "l2", "snippets": True})
            raise SupervisionError("peer_unreachable", "offline", status=502)

        monkeypatch.setattr(beta.service.transport, "post_json", withdraw_then_fail)
        status, receipt = _http(
            "POST", beta.endpoint + "/api/v1/supervision/report",
            {"kind": "event", "payload": {"event": "policy.violation", "snippet": "synthetic late excerpt"}},
            owner="beta",
        )
        assert status == 502 and receipt["error"] == "report_not_queued"
        assert beta.store.load("beta")["queue"] == []
        assert "synthetic late excerpt" not in beta.store.state_path.read_text(encoding="utf-8")
        assert alpha.store.load("alpha")["received"] == []


def test_offline_reports_keep_fractional_occurrence_times_over_http(tmp_path, monkeypatch):
    with Instance(tmp_path / "a", "alpha") as alpha, Instance(tmp_path / "b", "beta") as beta:
        _pair(alpha, beta)
        alpha.switches(supervision=True)
        beta.switches(supervision=True)
        now = 1_800_000_000.0
        monkeypatch.setattr(alpha.service, "_clock", lambda: now)
        monkeypatch.setattr(beta.service, "_clock", lambda: now)

        def offline(*_args, **_kwargs):
            # Model time spent trying to reach an offline administrator.
            nonlocal now
            now += 0.125
            raise SupervisionError("peer_unreachable", "offline", status=502)

        first_occurrence = now
        with monkeypatch.context() as blocked:
            blocked.setattr(beta.service.transport, "post_json", offline)
            assert beta.service.report("event", {"event": "agent.started"})["queued"]
            now = first_occurrence + 0.5
            assert beta.service.report("event", {"event": "agent.started"})["queued"]

        now = first_occurrence + 3600
        status, receipt = _http(
            "POST", beta.endpoint + "/api/v1/supervision/queue/flush", {}, owner="beta",
        )
        assert status == 200 and receipt["sent"] == 2 and receipt["remaining"] == 0
        reports = alpha.store.load("alpha")["received"]
        assert [row["occurred_at"] for row in reports] == [first_occurrence, first_occurrence + 0.5]
        assert [row["at"] for row in reports] == [now, now]

        summary = alpha.endpoint + "/api/v1/supervision/summary"
        now = first_occurrence + 86_400.25
        status, daily = _http("GET", summary, owner="alpha")
        assert status == 200 and daily["received"] == {"event": 1}

        now = first_occurrence + 86_400.75
        status, daily = _http("GET", summary, owner="alpha")
        assert status == 200 and daily["received"] == {}
        assert daily["received_window_seconds"] == 86_400
        status, weekly = _http("GET", summary + "?window=604800", owner="alpha")
        assert status == 200 and weekly["received"] == {"event": 2}
        assert weekly["received_coverage"]["window_seconds"] == 604_800
        assert weekly["redacted"] is True
        assert _http("GET", summary)[0] == 401

        status, reply = _http(
            "POST",
            alpha.endpoint + "/api/v1/supervision/peer/report",
            {
                "instance": "beta",
                "report_id": "invalid-occurrence",
                "kind": "event",
                "occurred_at_epoch": 42,
                "payload": {"event": "agent.started"},
            },
            token=beta.store.self_token(),
        )
        assert status == 200 and reply["ok"]
        assert alpha.store.load("alpha")["received"][-1]["occurred_at"] == now


def test_a_same_address_repair_discards_old_reports_and_delivers_current_reports(tmp_path, monkeypatch):
    with Instance(tmp_path / "a", "alpha") as alpha, Instance(tmp_path / "b", "beta") as beta:
        now = 1_800_000_000.0
        monkeypatch.setattr(beta.service, "_clock", lambda: now)
        _pair(alpha, beta)
        beta.switches(supervision=True)

        def offline(*_args, **_kwargs):
            raise SupervisionError("peer_unreachable", "offline", status=502)

        with monkeypatch.context() as blocked:
            blocked.setattr(beta.service.transport, "post_json", offline)
            beta.service.report("event", {"event": "agent.started"})
        old_entry = beta.store.load("beta")["queue"][0]
        old_stamp = old_entry["pairing_stamp"]

        assert alpha.service.kick("beta")["notified"]
        now += 10
        _pair(alpha, beta)
        alpha.switches(supervision=True)
        beta.switches(supervision=True)
        new_stamp = beta.store.load("beta")["administrator"]["paired_at"]
        assert new_stamp != old_stamp
        with monkeypatch.context() as blocked:
            blocked.setattr(beta.service.transport, "post_json", offline)
            assert beta.service.report("event", {"event": "task.completed"})["queued"]

        # Simulate a stale entry left by an older version ahead of the new report.
        def seed(document):
            legacy_entry = dict(old_entry, report_id="legacy", pairing_stamp="")
            document["queue"][:0] = [dict(old_entry, claimed_at=now), legacy_entry]

        beta.store.transaction("beta", seed)
        status, receipt = _http(
            "POST", beta.endpoint + "/api/v1/supervision/queue/flush", {}, owner="beta",
        )
        assert status == 200 and receipt["sent"] == 1 and receipt["remaining"] == 0
        assert [row["label"] for row in alpha.store.load("alpha")["received"]] == ["task.completed"]

        for stale_stamp in (old_stamp, ""):
            assert beta.service._queue_report(
                "event", "stale", {"event": "agent.started"}, "l3",
                pairing=alpha.endpoint, origin_stamp=stale_stamp,
            ) == 0


def test_the_routes_attach_to_the_existing_listener(tmp_path: Path):
    """No new service or port: the routes join the app the caller already runs."""

    from aiohttp import web

    app = web.Application()
    server = SimpleNamespace(
        app=app,
        global_config=_config(tmp_path / "sigma", "sigma"),
        _strict_authenticated_owner=_owner,
    )
    api = register_routes(server)
    assert isinstance(api, SupervisionApi)
    paths = {route.resource.canonical for route in app.router.routes()}
    assert {
        "/api/v1/supervision",
        "/api/v1/supervision/switches",
        "/api/v1/supervision/invite",
        "/api/v1/supervision/pair",
        "/api/v1/supervision/dispatch",
        "/api/v1/supervision/report",
        "/api/v1/supervision/notice/flush",
        "/api/v1/supervision/management",
        "/api/v1/supervision/managed/{instance}/removal",
        "/api/v1/supervision/peer/pair-confirm",
        "/api/v1/supervision/peer/report",
        "/api/v1/supervision/peer/apply",
        "/api/v1/supervision/peer/unpair",
    } <= paths


# ---- runtime configuration application ------------------------------------


def _runtime_paths(home: Path) -> dict[str, Path]:
    workspace = home / "workspaces" / "helper"
    return {
        "agents": home / "agents.json",
        "pcm": workspace / "agent.md",
        "skills": workspace / "skill_state.json",
        "voice": workspace / "voice_state.json",
        "secrets": home / "secrets.json",
    }


def test_dispatch_writes_the_runtime_configuration_and_not_only_the_overlay(tmp_path: Path):
    with Instance(tmp_path / "a", "alpha") as alpha, Instance(tmp_path / "b", "beta") as beta:
        _pair(alpha, beta)
        alpha.switches(control=True)
        beta.switches(control=True)
        paths = _runtime_paths(tmp_path / "b")

        result = alpha.service.dispatch(
            {
                "model": {"agent": "helper", "default_model": "claude-opus", "effort": "high"},
                "agent": {"agent": "helper", "prompt": "be brief", "skills": ["search"]},
                "compute_voice": {
                    "agent": "helper",
                    "voice_provider": "edge",
                    "voice_name": "zh-CN-A",
                },
                "credentials": {"openrouter": {"api_key": "sk-managed"}},
            }
        )
        assert [row["ok"] for row in result["receipts"]] == [True], result["receipts"]

        # The Agent row the runtime reads, not just the Supervision copy.
        from orchestrator.agent_directory import AgentDirectory

        directory = AgentDirectory(paths["agents"], paths["agents"], [])
        assert directory.runtime_metadata("helper")["model"] == "claude-opus"

        # The Agent document's [sys] block is the runtime system prompt.
        from orchestrator.agent_pcm_edit import read_agent_pcm
        from orchestrator.pcm import parse_pcm_text

        document = parse_pcm_text(read_agent_pcm(paths["pcm"].parent)["content"])
        assert document.system.strip() == "be brief"

        # The Agent's own skill document is what SkillManager reads.
        from orchestrator.skill_manager import SkillManager

        manager = SkillManager(Path(__file__).resolve().parents[1], tmp_path / "b" / "tasks.json")
        assert manager.is_skill_enabled(paths["skills"].parent, "search") is True
        assert manager.is_skill_enabled(paths["skills"].parent, "blackboard") is False

        # The voice document VoiceManager.explicit_selection reads.
        from orchestrator.voice_manager import VoiceManager

        selection = VoiceManager(paths["voice"].parent, tmp_path / "b" / "media").explicit_selection()
        assert (selection or {}).get("provider") == "edge"
        assert (selection or {}).get("voice_name") == "zh-CN-A"

        # The supervised slot secrets.json carries; the user's slot is untouched.
        from orchestrator.config_json import read_config_json
        from orchestrator.flexible_backend_registry import get_secret_lookup_order
        from orchestrator.supervision_credentials import managed_slot

        secrets = read_config_json(paths["secrets"])
        key = get_secret_lookup_order("openrouter", "")[0]
        assert secrets[managed_slot(key)] == "sk-managed"
        assert key not in secrets


def test_a_section_that_fails_rolls_back_what_was_already_applied(tmp_path: Path):
    with Instance(tmp_path / "a", "alpha") as alpha, Instance(tmp_path / "b", "beta") as beta:
        _pair(alpha, beta)
        alpha.switches(control=True)
        beta.switches(control=True)
        paths = _runtime_paths(tmp_path / "b")
        before = paths["agents"].read_text(encoding="utf-8")

        result = alpha.service.dispatch(
            {
                "model": {"agent": "helper", "default_model": "claude-opus"},
                "agent": {"agent": "broken", "prompt": "never lands"},
            }
        )
        assert result["applied_to"] == 0
        assert result["receipts"][0]["error"] == "agent_document_invalid"
        # The model write that already succeeded was rolled back.
        assert json.loads(paths["agents"].read_text(encoding="utf-8")) == json.loads(before)
        assert beta.status()["overlay"] == {}
        assert beta.status()["policy_version"] == 0


def test_the_instance_management_surface_requires_the_administrator(tmp_path: Path):
    state = {"admin": False}
    with Instance(tmp_path / "a", "alpha") as alpha:
        alpha.api._admin_for = lambda request: state["admin"]

        status, body = _http(
            "POST",
            alpha.endpoint + "/api/v1/supervision/switches",
            {"administration": True},
            owner="enterprise:user-1",
        )
        assert (status, body["error"]) == (403, "administrator_required")
        # A read stays available to the owner: the page must still render.
        status, _ = _http("GET", alpha.endpoint + "/api/v1/supervision", owner="enterprise:user-1")
        assert status == 200

        state["admin"] = True
        status, _ = _http(
            "POST",
            alpha.endpoint + "/api/v1/supervision/switches",
            {"administration": True},
            owner="enterprise:user-1",
        )
        assert status == 200


def test_a_full_replacement_of_a_stale_read_is_refused(tmp_path: Path):
    with Instance(tmp_path / "a", "alpha") as alpha:
        from orchestrator.config_json import ConfigConflictError

        first = alpha.store.load("alpha")
        second = alpha.store.load("alpha")
        first["switches"]["control"] = True
        alpha.store.save(first)
        second["switches"]["supervision"] = True
        with pytest.raises(ConfigConflictError):
            alpha.store.save(second)
        # The transaction re-reads and keeps both changes.
        alpha.service.set_switches({"supervision": True})
        switches = alpha.status()["switches"]
        assert (switches["control"], switches["supervision"]) == (True, True)


def test_concurrent_switch_changes_are_not_lost(tmp_path: Path):
    with Instance(tmp_path / "a", "alpha") as alpha:
        for _round in range(10):
            alpha.service.set_switches({"control": False, "supervision": False})
            threads = [
                threading.Thread(target=alpha.service.set_switches, args=({"control": True},)),
                threading.Thread(target=alpha.service.set_switches, args=({"supervision": True},)),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(20)
            switches = alpha.status()["switches"]
            assert (switches["control"], switches["supervision"]) == (True, True)


def test_a_plaintext_or_unauthorised_channel_is_refused(tmp_path: Path):
    from orchestrator.supervision import _endpoint

    with pytest.raises(SupervisionError) as caught:
        _endpoint("http://example.com")
    assert (caught.value.code, caught.value.status) == ("insecure_endpoint", 400)
    assert _endpoint("https://example.com") == "https://example.com"
    # A private LAN address is still plaintext: refused unless it is https.
    with pytest.raises(SupervisionError) as private:
        _endpoint("http://192.168.0.5:8779")
    assert private.value.code == "insecure_endpoint"
    # Loopback never leaves the machine, so it may speak http.
    assert _endpoint("http://127.0.0.1:8779") == "http://127.0.0.1:8779"
    # An authorised channel must be named: an empty list authorises nothing.
    with pytest.raises(SupervisionError) as unnamed:
        _endpoint("https://192.168.0.5:8779", authorise=True)
    assert (unnamed.value.code, unnamed.value.status) == ("endpoint_not_authorized", 403)
    assert (
        _endpoint(
            "https://192.168.0.5:8779",
            authorise=True,
            trusted=("https://192.168.0.5:8779",),
        )
        == "https://192.168.0.5:8779"
    )

    with Instance(tmp_path / "a", "alpha") as alpha, Instance(tmp_path / "b", "beta") as beta:
        _pair(alpha, beta)
        alpha.switches(control=True)
        beta.switches(control=True)
        sent: list[str] = []

        class Recorder:
            def post_json(self, url, payload, token="", *, timeout):
                sent.append(url)
                return 200, {"ok": True, "applied": ["model"], "instance": "beta"}

        alpha.service.transport = Recorder()
        doc = alpha.store.load("alpha")
        doc["managed"]["beta"]["endpoint"] = "http://example.com:8779"
        alpha.store.save(doc)

        result = alpha.service.dispatch({"model": {"agent": "helper", "effort": "low"}})
        assert result["applied_to"] == 0
        assert result["receipts"][0]["error"] == "insecure_endpoint"
        assert sent == []  # the overlay never reached an untrusted origin


def test_a_hung_instance_does_not_delay_the_healthy_ones(tmp_path: Path):
    with (
        Instance(tmp_path / "a", "alpha") as alpha,
        Instance(tmp_path / "b", "beta") as beta,
        Instance(tmp_path / "c", "gamma") as gamma,
    ):
        _pair(alpha, beta)
        _pair(alpha, gamma)
        alpha.switches(control=True)
        beta.switches(control=True)
        gamma.switches(control=True)
        finished: list[str] = []

        class SlowForBeta:
            def post_json(self, url, payload, token="", *, timeout):
                import time as _time

                if token == beta.store.self_token():
                    _time.sleep(0.6)
                    finished.append("beta")
                    answer = "beta"
                else:
                    finished.append("gamma")
                    answer = "gamma"
                return 200, {"ok": True, "applied": ["model"], "instance": answer}

        alpha.service.transport = SlowForBeta()
        result = alpha.service.dispatch({"model": {"agent": "helper", "effort": "low"}})
        assert result["applied_to"] == 2
        # The healthy instance finished while the hung one was still waiting.
        assert finished == ["gamma", "beta"]


# ---- round 3: credential isolation, rollback truth, pairing atomicity -----


def _credential_resolver(secrets, agent: str = "helper"):
    """The real method backends resolve keys with, on a minimal instance."""

    from orchestrator.flexible_backend_manager import FlexibleBackendManager

    manager = object.__new__(FlexibleBackendManager)
    manager.secrets = secrets
    manager.config = SimpleNamespace(name=agent)
    manager.logger = logging.getLogger("test.supervision")
    return manager


def test_a_supervised_key_never_overwrites_the_user_slot(tmp_path: Path):
    """A dispatch must not eat the user's key: unmanaging hands it back."""

    from orchestrator.config_json import read_config_json
    from orchestrator.flexible_backend_registry import get_secret_lookup_order
    from orchestrator.supervision_credentials import managed_slot

    with Instance(tmp_path / "a", "alpha") as alpha, Instance(tmp_path / "b", "beta") as beta:
        key = get_secret_lookup_order("openrouter", "")[0]
        (tmp_path / "b" / "secrets.json").write_text(
            json.dumps({key: "sk-user"}), encoding="utf-8"
        )
        _pair(alpha, beta)
        alpha.switches(control=True)
        beta.switches(control=True)

        result = alpha.service.dispatch({"credentials": {"openrouter": {"api_key": "sk-managed"}}})
        assert result["applied_to"] == 1

        secrets = read_config_json(tmp_path / "b" / "secrets.json")
        assert secrets[key] == "sk-user"  # the user's own slot is untouched
        assert secrets[managed_slot(key)] == "sk-managed"
        # The runtime picks the supervised value at the one place it reads keys.
        assert _credential_resolver(secrets)._resolve_api_key_and_slot("openrouter")[0] == (
            "sk-managed"
        )

        assert beta.service.unmanage()["role"] == ROLE_STANDALONE

        secrets = read_config_json(tmp_path / "b" / "secrets.json")
        assert managed_slot(key) not in secrets
        assert _credential_resolver(secrets)._resolve_api_key_and_slot("openrouter")[0] == (
            "sk-user"
        )


def test_a_failed_apply_restores_the_agent_prompt(tmp_path: Path):
    """The undo must expect the revision the dispatch published, not the old one."""

    from orchestrator.agent_pcm_edit import read_agent_pcm
    from orchestrator.pcm import parse_pcm_text

    with Instance(tmp_path / "a", "alpha") as alpha, Instance(tmp_path / "b", "beta") as beta:
        _pair(alpha, beta)
        alpha.switches(control=True)
        beta.switches(control=True)
        paths = _runtime_paths(tmp_path / "b")

        result = alpha.service.dispatch(
            {
                "agent": {"agent": "helper", "prompt": "managed prompt"},
                "compute_voice": {"agent": "ghost", "voice_provider": "edge"},
            }
        )
        # The prompt half of the write must be gone before anything else is
        # reported: finding the failing section is no excuse to keep it.
        document = parse_pcm_text(read_agent_pcm(paths["pcm"].parent)["content"])
        assert document.system.strip() == "old prompt"

        assert result["applied_to"] == 0
        assert result["receipts"][0]["error"] == "unknown_agent"
        assert beta.status()["overlay"] == {}
        assert beta.status()["policy_version"] == 0


def test_a_state_conflict_never_leaves_a_pairing_credential(tmp_path: Path):
    """A retried state transaction must not publish half a pairing."""

    from orchestrator.config_json import ConfigConflictError

    with Instance(tmp_path / "a", "alpha") as alpha:
        alpha.switches(administration=True)
        code = alpha.invite()
        real_save = alpha.store.save

        def always_conflicts(document):
            raise ConfigConflictError("the document moved under the pairing")

        alpha.store.save = always_conflicts
        try:
            failure = _as_error(
                alpha.service.peer_pair_confirm,
                {"code": code, "instance": "beta", "endpoint": ""},
            )
        finally:
            alpha.store.save = real_save

        assert (failure.code, failure.status) == ("state_conflict", 409)
        assert alpha.store.credential_token("beta") == ""
        status = alpha.status()
        assert status["managed"] == []
        assert [invite["used"] for invite in status["invites"]] == [False]


def test_a_failed_credential_write_releases_the_pairing(tmp_path: Path):
    """A pairing whose credential cannot be stored leaves nothing behind."""

    with Instance(tmp_path / "a", "alpha") as alpha:
        alpha.switches(administration=True)
        code = alpha.invite()
        real_save = alpha.store.save_credentials

        def broken(document):
            raise OSError("the credential disk is unavailable")

        alpha.store.save_credentials = broken
        try:
            failure = _as_error(
                alpha.service.peer_pair_confirm,
                {"code": code, "instance": "beta", "endpoint": ""},
            )
        finally:
            alpha.store.save_credentials = real_save

        assert (failure.code, failure.status) == ("supervision_pairing_incomplete", 500)
        status = alpha.status()
        assert status["managed"] == []
        assert [invite["used"] for invite in status["invites"]] == [False]
        assert alpha.store.credential_token("beta") == ""


def test_a_dispatch_refuses_an_unauthorised_channel(tmp_path: Path):
    """Plaintext or unnamed destinations never receive the overlay."""

    with Instance(tmp_path / "a", "alpha") as alpha, Instance(tmp_path / "b", "beta") as beta:
        _pair(alpha, beta)
        alpha.switches(control=True)
        beta.switches(control=True)
        sent: list[str] = []

        class Recorder:
            def post_json(self, url, payload, token="", *, timeout):
                sent.append(url)
                return 200, {"ok": True, "applied": ["model"], "instance": "beta"}

        alpha.service.transport = Recorder()

        for endpoint, expected in (
            ("http://192.168.0.5:8779", "insecure_endpoint"),
            ("https://192.168.0.5:8779", "endpoint_not_authorized"),
        ):
            document = alpha.store.load("alpha")
            document["managed"]["beta"]["endpoint"] = endpoint
            alpha.store.save(document)

            result = alpha.service.dispatch({"model": {"agent": "helper", "effort": "low"}})

            assert result["applied_to"] == 0
            assert result["receipts"][0]["error"] == expected

        assert sent == []  # the overlay, with any API key, never left the instance


def test_a_dispatch_rejects_a_peer_that_answers_as_another_instance(tmp_path: Path):
    """Holding the credential is not identity: the responder must name itself."""

    with Instance(tmp_path / "a", "alpha") as alpha, Instance(tmp_path / "b", "beta") as beta:
        _pair(alpha, beta)
        alpha.switches(control=True)
        beta.switches(control=True)

        class Impostor:
            def post_json(self, url, payload, token="", *, timeout):
                return 200, {"ok": True, "applied": ["model"], "instance": "gamma"}

        alpha.service.transport = Impostor()

        result = alpha.service.dispatch({"model": {"agent": "helper", "effort": "low"}})

        assert result["applied_to"] == 0
        assert result["receipts"][0]["error"] == "peer_identity_mismatch"
        assert beta.status()["overlay"] == {}
        assert beta.status()["policy_version"] == 0


# ---- round 4: shared secrets path, slot identity, lifecycle, redirects ----


def _stub_origin(handler_class):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_class)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_unmanaging_clears_the_supervised_slots_in_the_configured_file(tmp_path: Path):
    """Apply and cleanup must read the same secrets.json, wherever it lives."""

    from orchestrator.config_json import read_config_json
    from orchestrator.flexible_backend_registry import get_secret_lookup_order
    from orchestrator.supervision_credentials import managed_slot

    home = tmp_path / "beta"
    _write_runtime_config(home, instance="beta")
    key = get_secret_lookup_order("openrouter", "")[0]
    configured = tmp_path / "profile" / "secrets.json"
    configured.parent.mkdir(parents=True, exist_ok=True)
    configured.write_text(
        json.dumps({key: "sk-user", managed_slot(key): "sk-managed"}), encoding="utf-8"
    )

    store = SupervisionStore(home / "state")

    def adopt(document):
        document["role"] = ROLE_MANAGED
        document["administrator"] = {"instance": "alpha", "endpoint": ""}

    store.transaction("beta", adopt)
    service = SupervisionService(store, "beta", secrets_path=configured)

    assert service.unmanage()["role"] == ROLE_STANDALONE

    secrets = read_config_json(configured)
    assert managed_slot(key) not in secrets  # the supervised override is gone
    assert secrets[key] == "sk-user"  # the user's own key survived
    assert _credential_resolver(secrets)._resolve_api_key_and_slot("openrouter")[0] == "sk-user"
    # Cleanup never touched a file the dispatch did not write to.
    assert not (home / "secrets.json").exists()


def test_an_inbound_unpair_reports_a_cleanup_it_could_not_finish(tmp_path: Path, monkeypatch):
    """Leaving the pairing must not claim success while a supervised key stays."""

    import orchestrator.supervision_apply as apply_module

    from orchestrator.supervision_credentials import managed_slot

    home = tmp_path / "beta"
    _write_runtime_config(home, instance="beta")
    configured = tmp_path / "profile" / "secrets.json"
    configured.parent.mkdir(parents=True, exist_ok=True)
    configured.write_text(
        json.dumps({"openrouter": "sk-user", managed_slot("openrouter"): "sk-managed"}),
        encoding="utf-8",
    )
    store = SupervisionStore(home / "state")

    def adopt(document):
        document["role"] = ROLE_MANAGED
        document["administrator"] = {"instance": "alpha", "endpoint": ""}

    store.transaction("beta", adopt)
    store.update_credentials(
        lambda document: document.__setitem__(
            "self", {"instance": "beta", "token": "t" * 48, "managed": True}
        )
    )
    service = SupervisionService(store, "beta", secrets_path=configured)

    def refuse(*args, **kwargs):
        raise OSError("the secrets file is read-only")

    monkeypatch.setattr(apply_module, "write_secrets_json", refuse)

    failure = _as_error(service.peer_unpair, "t" * 48, {"instance": "alpha"})
    assert (failure.code, failure.status) == ("supervision_unmanage_incomplete", 500)
    # The user's own slot is still there: reporting "unpaired" would be a lie.
    assert json.loads(configured.read_text(encoding="utf-8"))["openrouter"] == "sk-user"


def test_a_batch_bound_to_the_user_slot_never_spends_the_supervised_key(tmp_path: Path):
    """The two credentials live in two slots, so they bind separately."""

    from orchestrator.flexible_backend_registry import get_secret_lookup_order
    from orchestrator.supervision_credentials import managed_slot

    key = get_secret_lookup_order("openrouter", "")[0]
    manager = _credential_resolver({key: "sk-user"})
    value, slot_id = manager._resolve_api_key_and_slot("openrouter")
    assert value == "sk-user"
    assert slot_id == hashlib.sha256(key.encode("utf-8")).hexdigest()

    # A dispatch lands a supervised key under the same name while the job runs.
    manager.secrets = {key: "sk-user", managed_slot(key): "sk-managed"}
    assert manager._resolve_api_key_and_slot("openrouter")[0] == "sk-managed"
    # The job admitted against the user's key keeps the user's key.
    assert manager._resolve_api_key_and_slot("openrouter", bound_slot_id=slot_id)[0] == "sk-user"

    supervised_slot_id = hashlib.sha256(managed_slot(key).encode("utf-8")).hexdigest()
    assert supervised_slot_id != slot_id
    assert (
        manager._resolve_api_key_and_slot("openrouter", bound_slot_id=supervised_slot_id)[0]
        == "sk-managed"
    )

    # The supervisor withdraws the key: the bound slot is gone, so say so
    # rather than silently spending the user's own key.
    manager.secrets = {key: "sk-user"}
    with pytest.raises(ValueError):
        manager._resolve_api_key_and_slot("openrouter", bound_slot_id=supervised_slot_id)


def test_a_removal_during_the_credential_write_leaves_no_orphan(tmp_path: Path):
    """Confirmation, removal and the credential write are one lifecycle."""

    with Instance(tmp_path / "a", "alpha") as alpha:
        alpha.switches(administration=True)
        code = alpha.invite()
        real = alpha.store.update_credentials
        entered = threading.Event()
        removed = threading.Event()

        def slow(mutate):
            if not entered.is_set():
                entered.set()
                removed.wait(0.8)  # the removal window sits exactly here
            return real(mutate)

        alpha.store.update_credentials = slow
        outcome: dict = {}

        def confirm():
            try:
                outcome["value"] = alpha.service.peer_pair_confirm(
                    {"code": code, "instance": "beta", "endpoint": ""}
                )
            except BaseException as exc:  # surfaced by the assertions below
                outcome["error"] = exc

        worker = threading.Thread(target=confirm)
        worker.start()
        try:
            assert entered.wait(5), "the pairing never reached its credential write"
            kick = alpha.service.kick("beta")
            removed.set()
        finally:
            worker.join(15)
            alpha.store.update_credentials = real

        assert "error" not in outcome, outcome.get("error")
        assert outcome["value"]["ok"] and kick["ok"]
        # The removal won: no row, and therefore no credential for one.
        assert alpha.status()["managed"] == []
        assert alpha.store.credential_token("beta") == ""


def test_a_redirect_never_carries_the_pairing_credential(tmp_path: Path):
    """An authorised origin that answers 3xx must not be followed anywhere."""

    seen: list[str] = []

    class _Trap(http.server.BaseHTTPRequestHandler):
        def _record(self):
            seen.append(f"{self.command} {self.path}")
            body = b'{"ok": true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):  # noqa: N802 - stdlib naming
            self._record()

        def do_GET(self):  # noqa: N802 - a followed 302 replays the request as GET
            self._record()

        def log_message(self, *args):
            pass

    trap = _stub_origin(_Trap)
    trap_origin = f"http://127.0.0.1:{trap.server_address[1]}"

    class _Redirect(http.server.BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802 - stdlib naming
            self.send_response(302)
            self.send_header("Location", trap_origin + "/api/v1/supervision/peer/pair/confirm")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    origin = _stub_origin(_Redirect)
    origin_url = f"http://127.0.0.1:{origin.server_address[1]}"
    try:
        service = SupervisionService(SupervisionStore(tmp_path / "state"), "beta")
        failure = _as_error(service.pair, origin_url, "invite-code")
        # Red shows the leak: the trap records the replayed request (and its
        # credential header) the moment the redirect is followed.
        assert seen == []
        assert failure.code == "peer_redirect_refused"
    finally:
        for server in (origin, trap):
            server.shutdown()
            server.server_close()

def test_an_outbound_pair_cannot_outlive_a_concurrent_unmanage(tmp_path: Path):
    """The state commit and the credential publish are one lifecycle step."""

    with Instance(tmp_path / "a", "alpha") as alpha, Instance(tmp_path / "b", "beta") as beta:
        alpha.switches(administration=True)
        code = alpha.invite()
        real = beta.store.update_credentials
        entered = threading.Event()
        outcome: dict = {}

        def slow(mutate):
            # The window under review: the managed row is already published, the
            # credential is not, and unmanage() runs in exactly this gap.
            if not entered.is_set():
                entered.set()
                threading.Event().wait(1.0)
            return real(mutate)

        beta.store.update_credentials = slow

        def pair():
            try:
                outcome["pair"] = beta.service.pair(alpha.endpoint, code, beta.endpoint)
            except BaseException as exc:  # surfaced by the assertions below
                outcome["pair_error"] = exc

        def unmanage():
            try:
                outcome["unmanage"] = beta.service.unmanage()
            except BaseException as exc:  # surfaced by the assertions below
                outcome["unmanage_error"] = exc

        pairing = threading.Thread(target=pair)
        pairing.start()
        leaving = threading.Thread(target=unmanage)
        try:
            assert entered.wait(10), "the pairing never reached its credential write"
            leaving.start()
            pairing.join(20)
            leaving.join(20)
        finally:
            beta.store.update_credentials = real

        assert "pair_error" not in outcome, outcome.get("pair_error")
        assert "unmanage_error" not in outcome, outcome.get("unmanage_error")
        assert outcome["pair"]["ok"] and outcome["unmanage"]["ok"]
        # Whichever finished last, both sides agree: no live credential survives
        # a removal, and the administrator keeps no row for a Standalone peer.
        assert beta.status()["role"] == ROLE_STANDALONE
        assert beta.store.self_token() == ""
        assert alpha.status()["managed"] == []


def test_a_removal_during_the_credential_write_still_notifies_the_peer(tmp_path: Path):
    """The unpair notice carries the credential the removal deletes."""

    seen: list[str] = []

    class _Trap(http.server.BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802 - stdlib naming
            seen.append(self.path)
            body = b'{"ok": true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    trap = _stub_origin(_Trap)
    peer = f"http://127.0.0.1:{trap.server_address[1]}"
    try:
        with Instance(tmp_path / "a", "alpha") as alpha:
            alpha.switches(administration=True)
            code = alpha.invite()
            real = alpha.store.update_credentials
            entered = threading.Event()
            outcome: dict = {}

            def slow(mutate):
                # Hold the credential write: the removal starts while the row is
                # published but the credential is not.
                if not entered.is_set():
                    entered.set()
                    threading.Event().wait(1.0)
                return real(mutate)

            alpha.store.update_credentials = slow

            def confirm():
                try:
                    outcome["confirm"] = alpha.service.peer_pair_confirm(
                        {"code": code, "instance": "beta", "endpoint": peer}
                    )
                except BaseException as exc:  # surfaced by the assertions below
                    outcome["confirm_error"] = exc

            worker = threading.Thread(target=confirm)
            worker.start()
            try:
                assert entered.wait(10), "the pairing never reached its credential write"
                kick = alpha.service.kick("beta")  # blocks on the pairing lifecycle
            finally:
                worker.join(20)
                alpha.store.update_credentials = real

            assert "confirm_error" not in outcome, outcome.get("confirm_error")
            assert outcome["confirm"]["ok"] and kick["ok"]
            # A silent removal would leave the peer believing it is still managed.
            assert kick["notified"] is True
            assert seen == ["/api/v1/supervision/peer/unpair"]
            assert alpha.status()["managed"] == []
            assert alpha.store.credential_token("beta") == ""
    finally:
        trap.shutdown()
        trap.server_close()


def test_a_confirmation_delivered_after_the_removal_never_lands_on_the_peer(tmp_path: Path):
    """The late confirmation must not outlive the administrator's removal."""

    with Instance(tmp_path / "a", "alpha") as alpha, Instance(tmp_path / "b", "beta") as beta:
        alpha.switches(administration=True)
        code = alpha.invite()
        persisted = threading.Event()
        release = threading.Event()
        confirm = alpha.service.peer_pair_confirm

        def held(payload):
            result = confirm(payload)  # the row and the credential are published
            persisted.set()
            assert release.wait(20)  # the response is held before delivery
            return result

        alpha.service.peer_pair_confirm = held
        outcome: dict = {}

        def pair():
            try:
                outcome["value"] = beta.service.pair(alpha.endpoint, code, beta.endpoint)
            except BaseException as exc:  # surfaced by the assertions below
                outcome["error"] = exc

        worker = threading.Thread(target=pair)
        worker.start()
        try:
            assert persisted.wait(15), "the confirmation was never persisted"
            kick = alpha.service.kick("beta")
        finally:
            release.set()
            worker.join(20)
            alpha.service.peer_pair_confirm = confirm

        assert kick["ok"] and alpha.status()["managed"] == []
        # The administrator stops managing beta, so beta must not manage itself either.
        assert isinstance(outcome.get("error"), SupervisionError), outcome
        assert outcome["error"].code == "pairing_revoked"
        assert beta.status()["role"] == ROLE_STANDALONE
        assert beta.store.self_token() == ""


def test_a_local_cleanup_failure_never_tells_the_administrator_it_is_done(tmp_path: Path):
    """Cleanup first, then detach, then the notice; a failure keeps what a retry needs."""

    with Instance(tmp_path / "a", "alpha") as alpha, Instance(tmp_path / "b", "beta") as beta:
        _pair(alpha, beta)
        assert [row["instance"] for row in alpha.status()["managed"]] == ["beta"]
        assert beta.status()["role"] == ROLE_MANAGED
        real = beta.store.update_credentials

        def refuse_clear(document):
            raise SupervisionError("supervision_store", "the credential file is not writable", status=500)

        beta.store.update_credentials = refuse_clear
        try:
            failed = _as_error(beta.service.unmanage)
        finally:
            beta.store.update_credentials = real

        assert failed.code == "supervision_unmanage_incomplete"
        # Nothing was torn down and the administrator was not told it was over.
        assert beta.status()["role"] == ROLE_MANAGED
        assert beta.store.self_token()
        assert [row["instance"] for row in alpha.status()["managed"]] == ["beta"]

        beta.service.unmanage()  # the retry finishes the same removal
        assert beta.status()["role"] == ROLE_STANDALONE
        assert beta.store.self_token() == ""
        assert alpha.status()["managed"] == []


def test_a_pairing_that_cannot_be_rolled_back_reports_the_state_it_is_in(tmp_path: Path):
    """An unacknowledged pairing whose rollback cannot be written is still Managed."""

    from orchestrator.config_json import ConfigConflictError

    with Instance(tmp_path / "a", "alpha") as alpha, Instance(tmp_path / "b", "beta") as beta:
        alpha.switches(administration=True)
        code = alpha.invite()
        persisted = threading.Event()
        release = threading.Event()
        confirm = alpha.service.peer_pair_confirm

        def held(payload):
            result = confirm(payload)  # the row and the credential are published
            persisted.set()
            assert release.wait(20)  # the response is held before delivery
            return result

        alpha.service.peer_pair_confirm = held

        # The pairing's own commit lands; every later write conflicts, so the
        # rollback after the refusal cannot be published.
        real_save = beta.store.save
        writes = {"count": 0}

        def first_then_conflict(document):
            writes["count"] += 1
            if writes["count"] == 1:
                return real_save(document)
            raise ConfigConflictError("the state moved under the rollback")

        beta.store.save = first_then_conflict
        outcome: dict = {}

        def pair():
            try:
                outcome["value"] = beta.service.pair(alpha.endpoint, code, beta.endpoint)
            except BaseException as exc:  # asserted below
                outcome["error"] = exc

        worker = threading.Thread(target=pair)
        worker.start()
        try:
            assert persisted.wait(15), "the confirmation was never persisted"
            kick = alpha.service.kick("beta")
        finally:
            release.set()
            worker.join(20)
            alpha.service.peer_pair_confirm = confirm
            beta.store.save = real_save

        assert kick["ok"] and alpha.status()["managed"] == []
        # Never "ok: true, standalone" for an instance the disk still holds.
        assert isinstance(outcome.get("error"), SupervisionError), outcome
        assert outcome["error"].code == "pairing_rollback_incomplete"
        assert outcome["error"].status == 500
        assert beta.status()["role"] == ROLE_MANAGED
        assert beta.store.self_token()

        beta.service.unmanage()  # the ordinary removal finishes it
        assert beta.status()["role"] == ROLE_STANDALONE
        assert beta.store.self_token() == ""


def test_a_state_conflict_during_unmanage_keeps_what_the_retry_needs(tmp_path: Path):
    """A conflicting detach keeps the pairing credential, so the retry can notify."""

    from orchestrator.config_json import ConfigConflictError

    with Instance(tmp_path / "a", "alpha") as alpha, Instance(tmp_path / "b", "beta") as beta:
        _pair(alpha, beta)
        assert [row["instance"] for row in alpha.status()["managed"]] == ["beta"]
        real_save = beta.store.save

        def always_conflicts(document):
            raise ConfigConflictError("the state moved under the removal")

        beta.store.save = always_conflicts
        try:
            failure = _as_error(beta.service.unmanage)
        finally:
            beta.store.save = real_save

        assert (failure.code, failure.status) == ("state_conflict", 409)
        # Still Managed, and the credential the notice is composed from survived.
        assert beta.status()["role"] == ROLE_MANAGED
        assert beta.store.self_token()
        assert [row["instance"] for row in alpha.status()["managed"]] == ["beta"]

        beta.service.unmanage()  # the retry finishes the same removal on both ends
        assert beta.status()["role"] == ROLE_STANDALONE
        assert beta.store.self_token() == ""
        assert alpha.status()["managed"] == []


@pytest.mark.parametrize("fault", ["ack-timeout", "link-outage", "lost-unpair-receipt"])
def test_pairing_recovers_after_an_acknowledgement_timeout(tmp_path: Path, monkeypatch, fault: str):
    with Instance(tmp_path / "a", "alpha") as alpha, Instance(tmp_path / "b", "beta") as beta:
        alpha.switches(administration=True)
        local_url = beta.endpoint + "/api/v1/supervision"
        transport = beta.service.transport
        send = transport.post_json
        timed_out = False

        def unavailable(url, payload, **kwargs):
            nonlocal timed_out
            if payload.get("kind") == "hello" and not timed_out:
                timed_out = True
                raise SupervisionError("peer_unreachable", "the acknowledgement timed out", status=502)
            if fault == "link-outage" and timed_out:
                raise SupervisionError("peer_unreachable", "the connection is still down", status=502)
            response = send(url, payload, **kwargs)
            if fault == "lost-unpair-receipt" and payload.get("kind") == "unpair":
                assert response[0] == 200
                raise SupervisionError("peer_unreachable", "the unpair receipt timed out", status=502)
            return response

        def pair(code):
            return _http("POST", local_url + "/pair", {
                "endpoint": alpha.endpoint, "code": code, "local_endpoint": beta.endpoint,
            }, owner="tester")

        with monkeypatch.context() as faults:
            faults.setattr(transport, "post_json", unavailable)
            status, reply = pair(alpha.invite())
            assert timed_out
            assert (status, reply.get("error")) == (502, "peer_unreachable")
            assert beta.status()["role"] == ROLE_STANDALONE
            assert not beta.status()["credential"]["present"]
            if fault == "link-outage":
                assert [row["instance"] for row in alpha.status()["managed"]] == ["beta"]
            else:
                assert alpha.status()["managed"] == []
                assert not alpha.store.credential_token("beta")

        # The next HTTP request uses a fresh service and a fresh invite.
        # Local recovery data must survive even if the previous process is gone.
        beta.api.service = SupervisionService(SupervisionStore(beta.store.directory), "beta")
        status, reply = pair(alpha.invite())
        assert (status, reply.get("role")) == (200, ROLE_MANAGED)
        assert [row["instance"] for row in alpha.status()["managed"]] == ["beta"]
        assert beta.store.self_token() == alpha.store.credential_token("beta")


def test_local_unmanage_can_leave_an_offline_administrator_and_pair_elsewhere(tmp_path: Path, monkeypatch):
    with (
        Instance(tmp_path / "a", "alpha") as alpha,
        Instance(tmp_path / "b", "beta") as beta,
        Instance(tmp_path / "c", "gamma") as gamma,
    ):
        alpha.switches(administration=True)
        gamma.switches(administration=True)
        local_url = beta.endpoint + "/api/v1/supervision"
        send = beta.service.transport.post_json
        attempts_to_alpha = 0
        alpha_offline = False

        def route(url, payload, **kwargs):
            nonlocal attempts_to_alpha, alpha_offline
            if url.startswith(alpha.endpoint + "/"):
                attempts_to_alpha += 1
                if payload.get("kind") == "hello":
                    alpha_offline = True
                if alpha_offline:
                    raise SupervisionError("peer_unreachable", "old administrator is offline", status=502)
            return send(url, payload, **kwargs)

        def pair(admin, code):
            return _http("POST", local_url + "/pair", {
                "endpoint": admin.endpoint, "code": code, "local_endpoint": beta.endpoint,
            }, owner="tester")

        monkeypatch.setattr(beta.service.transport, "post_json", route)
        status, reply = pair(alpha, alpha.invite())
        assert (status, reply.get("error")) == (502, "peer_unreachable")
        assert [row["instance"] for row in alpha.status()["managed"]] == ["beta"]

        status, reply = _http("DELETE", local_url + "/management", owner="tester")
        assert (status, reply["role"], reply["notified"]) == (200, ROLE_STANDALONE, 0)
        attempts_at_detach = attempts_to_alpha

        status, reply = pair(gamma, gamma.invite())
        assert (status, reply.get("role")) == (200, ROLE_MANAGED)
        assert attempts_to_alpha == attempts_at_detach
        assert beta.status()["administrator"]["instance"] == "gamma"
        assert [row["instance"] for row in gamma.status()["managed"]] == ["beta"]
        assert beta.store.self_token() == gamma.store.credential_token("beta")
        # The notice the offline administrator never received is still bound to
        # that departure, and the explicit flush finishes the handover.
        assert beta.store.load_credentials()["rollback_notices"]
        alpha_offline = False  # the old administrator is reachable again
        assert beta.service.flush_pending_notice()["delivered"] >= 1
        assert not beta.store.load_credentials()["rollback_notices"]
        assert [row["instance"] for row in alpha.status()["managed"]] == []


def test_an_offline_administrator_still_learns_about_the_release(tmp_path: Path):
    """A release that could not be reported keeps its notice and flushes later."""

    with Instance(tmp_path / "a", "alpha") as alpha, Instance(tmp_path / "b", "beta") as beta:
        _pair(alpha, beta)
        real = beta.service.transport.post_json

        def offline(url, payload, **kwargs):
            raise SupervisionError("peer_unreachable", "administrator offline", status=502)

        beta.service.transport.post_json = offline
        try:
            result = beta.service.unmanage()
        finally:
            beta.service.transport.post_json = real

        assert result["role"] == ROLE_STANDALONE
        assert result["notified"] == 0
        # the notice is the only record that still names the administrator
        assert beta.store.load_credentials()["rollback_notices"]
        assert beta.status()["pending_notice"] is True
        assert [row["instance"] for row in alpha.status()["managed"]] == ["beta"]

        # the administrator is reachable again: the flush finishes the handover
        flushed = beta.service.flush_pending_notice()
        assert flushed["delivered"] == 1
        assert not beta.store.load_credentials()["rollback_notices"]
        assert beta.status()["pending_notice"] is False
        assert [row["instance"] for row in alpha.status()["managed"]] == []


def test_two_offline_departures_keep_their_own_notice(tmp_path: Path, monkeypatch):
    """Releasing twice must not overwrite the first administrator's departure."""

    with (
        Instance(tmp_path / "a", "alpha") as alpha,
        Instance(tmp_path / "b", "beta") as beta,
        Instance(tmp_path / "c", "gamma") as gamma,
    ):
        alpha.switches(administration=True)
        gamma.switches(administration=True)
        offline = {"alpha": False, "gamma": False}
        real = beta.service.transport.post_json

        def route(url, payload, **kwargs):
            if payload.get("kind") == "unpair":
                for name, instance in (("alpha", alpha), ("gamma", gamma)):
                    if offline[name] and str(url).startswith(instance.endpoint):
                        raise SupervisionError(
                            "peer_unreachable", f"{name} offline", status=502
                        )
            return real(url, payload, **kwargs)

        monkeypatch.setattr(beta.service.transport, "post_json", route)

        _pair(alpha, beta)
        offline["alpha"] = True
        first = beta.service.unmanage()
        assert first["role"] == "standalone" and first["notified"] == 0

        _pair(gamma, beta)
        offline["gamma"] = True
        second = beta.service.unmanage()
        assert second["role"] == "standalone" and second["notified"] == 0

        notices = beta.store.load_credentials()["rollback_notices"]
        assert [item["endpoint"] for item in notices] == [
            alpha.endpoint,
            gamma.endpoint,
        ]

        # A flush retires only the administrator it could reach.
        offline["alpha"] = False
        assert beta.service.flush_pending_notice()["delivered"] >= 1
        assert [
            item["endpoint"] for item in beta.store.load_credentials()["rollback_notices"]
        ] == [gamma.endpoint]
        assert [row["instance"] for row in alpha.status()["managed"]] == []

        offline["gamma"] = False
        assert beta.service.flush_pending_notice()["delivered"] >= 1
        assert beta.store.load_credentials()["rollback_notices"] == []
        assert [row["instance"] for row in gamma.status()["managed"]] == []
        assert beta.status()["pending_notice"] is False


# ---- round 3: the notice queue is bounded, and never silently short ---------


def test_the_notice_queue_keeps_owed_handovers_and_counts_the_overflow(
    tmp_path: Path,
):
    """Nine offline administrators keep eight records and report the ninth."""

    from orchestrator.supervision import MAX_ROLLBACK_NOTICES

    home = tmp_path / "overflow"
    store = SupervisionStore(home / "state")
    service = SupervisionService(store=store, instance="beta")
    store.load_credentials()  # make sure the private document exists

    for index in range(MAX_ROLLBACK_NOTICES + 1):
        service._remember_rollback_notice(f"http://10.9.0.{index}:1", f"tok_{index}")

    credentials = store.load_credentials()
    assert len(credentials["rollback_notices"]) == MAX_ROLLBACK_NOTICES
    # The one that could not be kept is counted, not silently thrown away.
    assert credentials["rollback_notices_dropped"] == 1
    assert service.status()["pending_notice_dropped"] == 1

    # Releasing twice towards the same administrator is the same handover, so a
    # repeat replaces its own record instead of consuming another slot.
    service._remember_rollback_notice("http://10.9.0.0:1", "tok_again")
    credentials = store.load_credentials()
    assert len(credentials["rollback_notices"]) == MAX_ROLLBACK_NOTICES
    assert credentials["rollback_notices_dropped"] == 1


def test_a_flush_reports_what_it_delivered_not_that_it_ran(tmp_path: Path):
    """An empty queue reports zero deliveries; a full one counts its handovers."""

    home = tmp_path / "flush-receipt"
    store = SupervisionStore(home / "state")
    service = SupervisionService(store=store, instance="beta")
    store.load_credentials()

    sent: list[str] = []
    service._notify_report = lambda endpoint, token, payload, **kwargs: (
        sent.append(endpoint) or True
    )

    empty = service.flush_pending_notice()
    assert (empty["pending"], empty["delivered"], empty["remaining"]) == (0, 0, 0)
    assert sent == [], "an empty queue must not report a delivery"
    assert empty["dropped"] == 0

    for index in range(3):
        service._remember_rollback_notice(f"http://10.9.1.{index}:1", f"tok_{index}")

    flushed = service.flush_pending_notice()
    assert flushed["delivered"] == 3
    assert flushed["remaining"] == 0
    assert len(sent) == 3
