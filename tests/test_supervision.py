"""Supervision M1: roles, independent switches, one-time pairing, dispatch.

Two real Backend API listeners run on loopback in their own threads, so pairing,
dispatch, receipts and the reverse-access refusal are exercised over real HTTP
rather than an in-process fake transport.
"""

from __future__ import annotations

import asyncio
import json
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
    SupervisionStore,
    register_routes,
)


def _config(home: Path, name: str):
    home.mkdir(parents=True, exist_ok=True)
    return SimpleNamespace(bridge_home=home, instance_id=name, config_path=home / "config.json")


def _owner(request):
    return str(request.headers.get("X-Test-Owner") or "")


class Instance:
    """One instance: a real aiohttp listener on 127.0.0.1 with its own state."""

    def __init__(self, home: Path, name: str):
        self.home = home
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

        error = _as_error(alpha.service.dispatch, {"model": {"effort": "low"}})
        assert (error.code, error.status) == ("switch_off", 409)

        beta.switches(control=False)
        token = beta.store.self_token()
        status, body = _http(
            "POST",
            beta.endpoint + "/api/v1/supervision/peer/apply",
            {"command_id": "cmd_x", "policy_version": 1, "changes": {"model": {"effort": "low"}}},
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
                "model": {"default_model": "claude", "effort": "high"},
                "agent": {"prompt": "be brief", "skills": ["search"]},
            }
        )
        assert result["applied_to"] == 2
        assert [row["ok"] for row in result["receipts"]] == [True, True]
        assert result["policy_version"] == 1

        for instance in (beta, gamma):
            overlay = instance.status()["overlay"]
            assert overlay["model"] == {"default_model": "claude", "effort": "high"}
            assert overlay["agent"] == {"prompt": "be brief", "skills": ["search"]}
            assert instance.status()["policy_version"] == 1

        # A newer version applies; an older or repeated one is refused.
        second = alpha.service.dispatch({"compute_voice": {"preferred_gpu": "0"}})
        assert second["policy_version"] == 2
        assert beta.status()["overlay"]["compute_voice"] == {"preferred_gpu": "0"}

        token = beta.store.self_token()
        stale = _as_error(
            beta.service.peer_apply,
            token,
            {"command_id": "cmd_old", "policy_version": 1, "changes": {"model": {"effort": "low"}}},
        )
        assert (stale.code, stale.status) == ("stale_policy", 409)

        duplicate = _as_error(
            beta.service.peer_apply,
            token,
            {
                "command_id": second["command_id"],
                "policy_version": 3,
                "changes": {"model": {"effort": "low"}},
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

        result = alpha.service.dispatch({"model": {"effort": "medium"}})

        receipts = {row["instance"]: row for row in result["receipts"]}
        assert receipts["beta"]["ok"] is True
        assert receipts["gamma"]["ok"] is False
        assert receipts["gamma"]["error"] == "peer_unreachable"
        assert result["applied_to"] == 1
        assert beta.status()["overlay"]["model"] == {"effort": "medium"}

        managed = {row["instance"]: row for row in alpha.status()["managed"]}
        assert managed["beta"]["last_receipt"]["ok"] is True
        assert managed["gamma"]["last_receipt"]["error"] == "peer_unreachable"


def test_a_dispatch_to_an_instance_without_an_endpoint_reports_it(tmp_path: Path):
    with Instance(tmp_path / "a", "alpha") as alpha, Instance(tmp_path / "b", "beta") as beta:
        alpha.switches(administration=True)
        code = alpha.invite()
        beta.service.pair(alpha.endpoint, code, "")  # no advertised endpoint
        alpha.switches(control=True)

        result = alpha.service.dispatch({"model": {"effort": "low"}})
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
            {"command_id": "cmd_ok", "policy_version": 1, "changes": {"model": {"effort": "high"}}},
        )
        assert beta.status()["policy_version"] == 1

        real_publish = supervision.write_config_json
        calls = {"n": 0}

        def failing_publish(path, payload, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:  # the first write truncates the file, then dies
                Path(path).write_bytes(json.dumps(dict(payload)).encode("utf-8")[:20])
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
                    "changes": {"model": {"effort": "low"}},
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
        assert document["overlay"]["model"] == {"effort": "high"}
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
        alpha.service.dispatch({"model": {"default_model": "local"}})

        alpha.stop()

        status = beta.status()
        assert status["role"] == ROLE_MANAGED
        assert status["overlay"]["model"] == {"default_model": "local"}
        assert status["policy_version"] == 1

        offline = _as_error(beta.service.report, "heartbeat")
        assert (offline.code, offline.status) == ("peer_unreachable", 502)
        # A failed report changes nothing locally.
        assert beta.status()["overlay"]["model"] == {"default_model": "local"}
        assert beta.status()["policy_version"] == 1

        # Local management still works with the Administrator gone.
        assert beta.service.unmanage()["role"] == ROLE_STANDALONE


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
        "/api/v1/supervision/management",
        "/api/v1/supervision/managed/{instance}/removal",
        "/api/v1/supervision/peer/pair-confirm",
        "/api/v1/supervision/peer/report",
        "/api/v1/supervision/peer/apply",
        "/api/v1/supervision/peer/unpair",
    } <= paths
