"""Blackboard M1: persistence, tool contracts, API and TTS degradation.

No live Workbench, GPU or TTS provider is required: the API is exercised with
real aiohttp responses and the TTS bridge with a fake voice manager.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from orchestrator.blackboard import (
    BLACKBOARD_ID_RE,
    BlackboardApi,
    BlackboardError,
    BlackboardStore,
    BlackboardTts,
    execute_tool,
    markdown_link,
    register_routes,
    store_for,
)


def _config(tmp_path: Path, instance_id: str = "msi"):
    return SimpleNamespace(bridge_home=tmp_path, instance_id=instance_id)


class TestSchemaCopy:
    """A schema must not promise a field the answer omits."""

    def test_only_the_writing_tools_promise_a_ready_to_send_link(self):
        from tools.blackboard_schemas import BLACKBOARD_SCHEMAS

        described = {
            tool["function"]["name"]: tool["function"]["description"]
            for tool in BLACKBOARD_SCHEMAS
        }
        for name in ("blackboard_show", "blackboard_update"):
            assert "markdown_link" in described[name]
        observe = described["blackboard_observe"]
        assert "markdown_link" not in observe
        assert "127.0.0.1" not in observe


def _store(tmp_path: Path) -> BlackboardStore:
    return BlackboardStore(tmp_path / "state" / "blackboards")


class FakeRequest:
    def __init__(self, *, query=None, match_info=None, payload=None):
        self.query = dict(query or {})
        self.match_info = dict(match_info or {})
        self._payload = payload

    async def json(self):
        if self._payload is None:
            raise ValueError("no request body")
        return self._payload


def _body(response) -> dict:
    return json.loads(response.body.decode("utf-8"))


def _create(store: BlackboardStore, owner: str = "user:1", **overrides) -> dict:
    fields = {
        "instance": "msi",
        "agent": "yun",
        "session_id": "ses_1",
        "title": "Board",
        "html": "<h1>hello</h1>",
    }
    fields.update(overrides)
    return store.create(owner, **fields)


# ---- persistence ---------------------------------------------------------


def test_a_new_board_never_overwrites_an_earlier_one(tmp_path: Path):
    store = _store(tmp_path)
    first = _create(store, title="First", html="<p>one</p>")
    second = _create(store, title="Second", html="<p>two</p>")

    assert first["blackboard_id"] != second["blackboard_id"]
    assert BLACKBOARD_ID_RE.match(first["blackboard_id"])
    assert store.load("user:1", first["blackboard_id"])["html"] == "<p>one</p>"
    assert store.load("user:1", second["blackboard_id"])["html"] == "<p>two</p>"
    assert len(store.list("user:1")) == 2


def test_source_updates_and_state_only_updates_stay_distinct(tmp_path: Path):
    store = _store(tmp_path)
    record = _create(store)

    pure_state = store.update("user:1", record["blackboard_id"], state={"step": 2})
    assert pure_state["version"] == 2
    assert pure_state["html"] == "<h1>hello</h1>"
    assert pure_state["state"] == {"step": 2}

    source = store.update("user:1", record["blackboard_id"], html="<h1>bye</h1>")
    assert source["version"] == 3
    assert source["html"] == "<h1>bye</h1>"
    assert source["state"] == {"step": 2}

    with pytest.raises(BlackboardError) as empty:
        store.update("user:1", record["blackboard_id"])
    assert empty.value.code == "nothing_to_update"


def test_state_reports_dedupe_events_and_keep_only_the_recent_window(tmp_path: Path):
    store = _store(tmp_path)
    record = _create(store)
    first = [{"id": f"e{index}", "type": "step", "text": "moved"} for index in range(30)]
    _, added = store.record_state("user:1", record["blackboard_id"], events=first)
    # One report carries at most 20 events; the extra ten are not silently
    # dropped by the store later, they are simply not reported in that call.
    assert added == 20
    merged, added_again = store.record_state(
        "user:1",
        record["blackboard_id"],
        events=[{"id": "e1", "type": "step"}, {"id": "e30", "type": "step"}],
    )
    assert added_again == 1
    assert len(merged["recent_events"]) == 20
    assert merged["recent_events"][-1]["id"] == "e30"


def test_ids_from_another_owner_or_another_shape_are_unknown(tmp_path: Path):
    store = _store(tmp_path)
    record = _create(store, owner="user:1")

    assert store.list("user:2") == []
    with pytest.raises(BlackboardError) as other_owner:
        store.load("user:2", record["blackboard_id"])
    assert other_owner.value.status == 404

    for bad in ("../etc/passwd", "bb_zzzz", "bb_", ""):
        with pytest.raises(BlackboardError) as rejected:
            store.load("user:1", bad)
        assert rejected.value.status == 404


def test_oversized_documents_are_rejected_before_they_are_written(tmp_path: Path):
    store = _store(tmp_path)
    with pytest.raises(BlackboardError) as too_big:
        _create(store, html="x" * 2_000_001)
    assert too_big.value.code == "field_too_large"
    assert store.list("user:1") == []

# ---- tools ---------------------------------------------------------------


def _tool_context(tmp_path: Path, *, session_id: str = "ses_primary"):
    store = SimpleNamespace(
        resolve_primary_session=lambda **kwargs: {"session_id": session_id}
    )
    runtime = SimpleNamespace(
        name="yun",
        session_store=store,
        global_config=_config(tmp_path),
    )
    return {"agent_name": "yun", "global_config": _config(tmp_path), "_runtime": runtime}


def test_show_observe_and_update_round_trip_through_the_tools(tmp_path: Path):
    context = _tool_context(tmp_path)

    shown = json.loads(
        execute_tool(
            "blackboard_show",
            {"title": "Plan", "html": "<p>a</p>", "libraries": ["three@0.160"]},
            audit_context=context,
        )
    )
    assert shown["ok"] is True
    assert shown["url"] == f"/blackboard/msi/{shown['blackboard_id']}"
    assert "http" not in shown["url"]

    observed = json.loads(
        execute_tool(
            "blackboard_observe",
            {"blackboard_id": shown["blackboard_id"], "include_screenshot": True},
            audit_context=context,
        )
    )
    assert observed["ok"] is True
    assert observed["html"] == "<p>a</p>"
    assert observed["libraries"] == ["three@0.160"]
    assert observed["screenshot"] is None
    assert observed["session_id"] == "ses_primary"
    assert "owner" not in observed

    updated = json.loads(
        execute_tool(
            "blackboard_update",
            {"blackboard_id": shown["blackboard_id"], "state": {"page": 2}},
            audit_context=context,
        )
    )
    assert updated["ok"] is True
    assert updated["version"] == 2
    assert updated["html"] == "<p>a</p>"
    assert updated["state"] == {"page": 2}


def test_a_tool_call_without_instance_context_answers_cleanly(tmp_path: Path):
    payload = json.loads(
        execute_tool("blackboard_show", {"title": "t", "html": "<p/>"}, audit_context={})
    )
    assert payload["ok"] is False
    assert payload["error"] == "blackboard_unavailable"

    unknown = json.loads(
        execute_tool("blackboard_nope", {}, audit_context=_tool_context(tmp_path))
    )
    assert unknown["error"] == "unknown_tool"


def test_the_module_keeps_its_optional_imports_lazy():
    """A broken optional dependency must not break HASHI startup."""
    source = Path(__file__).resolve().parents[1] / "orchestrator" / "blackboard.py"
    for line in source.read_text(encoding="utf-8").splitlines():
        if line.startswith("import ") or line.startswith("from "):
            assert not line.startswith("import aiohttp"), line
            assert "workbench_api" not in line, line


# ---- wiring --------------------------------------------------------------


def test_the_shared_catalogue_exposes_the_three_blackboard_tools():
    from tools.schemas import ALL_TOOL_NAMES

    assert {"blackboard_show", "blackboard_observe", "blackboard_update"} <= set(
        ALL_TOOL_NAMES
    )


async def test_the_registry_executes_show_and_observe_end_to_end(tmp_path: Path):
    from tools.registry import ToolRegistry

    context = _tool_context(tmp_path)
    registry = ToolRegistry(
        allowed_tools=["*"],
        access_root=tmp_path,
        workspace_dir=tmp_path,
        secrets={},
        audit_context=context,
    )

    shown = await registry.execute("blackboard_show", {"title": "T", "html": "<p/>"})
    assert shown.is_error is False, shown.output
    payload = json.loads(shown.output)
    assert payload["url"].startswith("/blackboard/msi/bb_")

    observed = await registry.execute(
        "blackboard_observe", {"blackboard_id": payload["blackboard_id"]}
    )
    assert observed.is_error is False, observed.output
    assert json.loads(observed.output)["html"] == "<p/>"


def test_the_backend_api_registers_the_blackboard_routes(tmp_path: Path):
    from orchestrator.workbench_api import WorkbenchApiServer

    config_path = tmp_path / "agents.json"
    config_path.write_text(
        json.dumps(
            {
                "global": {"instance_id": "HASHI3", "deployment_profile": "personal"},
                "agents": [],
            }
        ),
        encoding="utf-8",
    )
    global_config = SimpleNamespace(
        instance_id="HASHI3",
        deployment_profile="personal",
        organization_id=None,
        bridge_home=tmp_path,
        project_root=tmp_path,
        workbench_port=18804,
    )
    server = WorkbenchApiServer(
        config_path,
        global_config,
        orchestrator=SimpleNamespace(runtimes=[], function_workers=None),
    )

    paths = {route.resource.canonical for route in server.app.router.routes()}
    assert {
        "/api/v1/blackboards",
        "/api/v1/blackboards/{bb_id}",
        "/api/v1/blackboards/{bb_id}/state",
        "/api/v1/blackboards/{bb_id}/tts",
    } <= paths


# ---- HTTP API ------------------------------------------------------------


class FakeAsset:
    def __init__(self, path: Path, provider: str = "kokoro", language=None):
        self.ogg_path = path
        self.provider = provider
        self.language = language
        self.notice = None


class FakeVoiceManager:
    def __init__(self, *, state=None, reply=None, configured_error=None, asset_path=None):
        self.state = state or {}
        self.reply = reply
        self.configured_error = configured_error
        self.asset_path = Path(asset_path) if asset_path else None
        self.reply_calls = 0
        self.configured_calls: list[dict] = []

    def get_state(self):
        return dict(self.state)

    async def synthesize_reply(self, agent_name, request_id, text, **kwargs):
        self.reply_calls += 1
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply

    async def synthesize_configured(self, **kwargs):
        self.configured_calls.append(kwargs)
        if self.configured_error is not None:
            raise self.configured_error
        return SimpleNamespace(asset=FakeAsset(self.asset_path))


def _api(tmp_path: Path, *, owner="user:1", manager=None, tts=None) -> BlackboardApi:
    store = _store(tmp_path)
    if tts is None:
        tts = BlackboardTts(store, voice_manager_lookup=lambda agent: manager)
    return BlackboardApi(
        store=store, instance="msi", owner_for=lambda request: owner, tts=tts
    )

async def test_the_contract_routes_answer_list_detail_state_and_update(tmp_path: Path):
    api = _api(tmp_path)
    created = await api.handle_create(
        FakeRequest(
            payload={
                "instance": "msi",
                "agent": "yun",
                "session_id": "ses_1",
                "title": "Plan",
                "html": "<p>x</p>",
            }
        )
    )
    assert created.status == 201
    board = _body(created)
    assert board["url"].startswith("/blackboard/msi/bb_")

    listed = await api.handle_list(FakeRequest(query={"agent": "yun"}))
    assert [row["blackboard_id"] for row in _body(listed)["blackboards"]] == [
        board["blackboard_id"]
    ]

    detail = await api.handle_get(FakeRequest(match_info={"bb_id": board["blackboard_id"]}))
    assert _body(detail)["html"] == "<p>x</p>"
    assert _body(detail)["screenshot"] is None
    assert "owner" not in _body(detail)

    reported = await api.handle_state(
        FakeRequest(
            match_info={"bb_id": board["blackboard_id"]},
            payload={
                "state": {"page": 3},
                "events": [{"id": "e1", "type": "click"}],
                "request_reply": True,
            },
        )
    )
    assert _body(reported)["events_recorded"] == 2  # the event plus reply_requested
    assert _body(reported)["agent_turn"] is None

    updated = await api.handle_update(
        FakeRequest(
            match_info={"bb_id": board["blackboard_id"]},
            payload={"html": "<p>y</p>"},
        )
    )
    assert _body(updated)["html"] == "<p>y</p>"
    assert _body(updated)["state"] == {"page": 3}


async def test_unauthenticated_and_cross_owner_requests_are_refused(tmp_path: Path):
    anonymous = _api(tmp_path, owner=None)
    refused = await anonymous.handle_list(FakeRequest())
    assert refused.status == 401

    owner = _api(tmp_path, owner="user:1")
    created = await owner.handle_create(FakeRequest(payload={"title": "t", "html": "<p/>"}))
    board_id = _body(created)["blackboard_id"]

    intruder = _api(tmp_path, owner="user:2")
    hidden = await intruder.handle_get(FakeRequest(match_info={"bb_id": board_id}))
    assert hidden.status == 404
    assert _body(hidden)["error"] == "blackboard_not_found"


async def test_tts_prefers_the_agent_voice_and_falls_back_to_local_kokoro(
    tmp_path: Path,
):
    ogg = tmp_path / "voice.ogg"
    ogg.write_bytes(b"OggS-fake")
    manager = FakeVoiceManager(
        state={"provider": "edge", "voice_name": "zh-CN-XiaoxiaoNeural"},
        reply=RuntimeError("edge provider is unavailable"),
        asset_path=ogg,
    )
    api = _api(tmp_path, manager=manager)
    created = await api.handle_create(
        FakeRequest(payload={"agent": "yun", "title": "t", "html": "<p/>"})
    )
    board_id = _body(created)["blackboard_id"]

    response = await api.handle_tts(
        FakeRequest(
            match_info={"bb_id": board_id},
            payload={"text": "你好，世界", "language": "zh"},
        )
    )
    assert response.status == 200
    payload = _body(response)
    assert payload["ok"] is True
    assert payload["degraded"] is False
    assert payload["provider"] == "kokoro"
    assert payload["language"] == "zh"
    assert payload["audio_url"].endswith(".ogg")
    assert manager.reply_calls == 1
    assert manager.configured_calls[0]["voice_name"] == "zf_xiaoxiao"
    assert manager.configured_calls[0]["provider_options"] == {"lang_code": "z"}

    again = await api.handle_tts(
        FakeRequest(
            match_info={"bb_id": board_id},
            payload={"text": "你好，世界", "language": "zh"},
        )
    )
    assert _body(again)["cached"] is True
    assert manager.reply_calls == 1
    assert len(manager.configured_calls) == 1


async def test_tts_failure_is_a_degraded_payload_not_a_fatal_error(tmp_path: Path):
    manager = FakeVoiceManager(reply=None, configured_error=RuntimeError("no kokoro"))
    api = _api(tmp_path, manager=manager)
    created = await api.handle_create(
        FakeRequest(payload={"agent": "yun", "title": "t", "html": "<p/>"})
    )
    board_id = _body(created)["blackboard_id"]

    response = await api.handle_tts(
        FakeRequest(match_info={"bb_id": board_id}, payload={"text": "hello"})
    )
    assert response.status == 200
    payload = _body(response)
    assert payload["ok"] is False
    assert payload["degraded"] is True
    assert payload["code"] == "tts_unavailable"


async def test_missing_audio_and_unknown_boards_answer_404(tmp_path: Path):
    api = _api(tmp_path)
    created = await api.handle_create(FakeRequest(payload={"title": "t", "html": "<p/>"}))
    board_id = _body(created)["blackboard_id"]

    missing = await api.handle_audio(
        FakeRequest(match_info={"bb_id": board_id, "audio_id": "0" * 32 + ".ogg"})
    )
    assert missing.status == 404

    unknown = await api.handle_tts(
        FakeRequest(match_info={"bb_id": "bb_" + "0" * 16}, payload={"text": "hi"})
    )
    assert unknown.status == 404


def test_routes_attach_to_an_existing_application(tmp_path: Path):
    from aiohttp import web

    app = web.Application()
    server = SimpleNamespace(
        app=app,
        global_config=_config(tmp_path),
        _v1_owner_id=lambda request: "user:1",
        _runtime_map=lambda: {},
    )
    api = register_routes(server)

    paths = {route.resource.canonical for route in app.router.routes()}
    assert {
        "/api/v1/blackboards",
        "/api/v1/blackboards/{bb_id}",
        "/api/v1/blackboards/{bb_id}/state",
        "/api/v1/blackboards/{bb_id}/tts",
        "/api/v1/blackboards/{bb_id}/audio/{audio_id}",
    } <= paths
    assert server.blackboard_api is api
    assert isinstance(store_for(_config(tmp_path)), BlackboardStore)


# ---- round 1 review ------------------------------------------------------


class _StubServer:
    """A server whose loose owner lookup answers even without a credential."""

    def __init__(self, app, config):
        self.app = app
        self.global_config = config

    def _runtime_map(self):
        return {}

    def _v1_owner_id(self, request):  # the pre-review wiring
        return "user:0"

    def _strict_authenticated_owner(self, request):  # the credential check
        return None


def test_the_routes_use_the_strict_authentication_entry(tmp_path: Path):
    from aiohttp import web

    app = web.Application()
    server = _StubServer(app, _config(tmp_path))
    api = register_routes(server)

    assert api._owner_for == server._strict_authenticated_owner


async def test_a_personal_request_without_a_credential_is_refused(tmp_path: Path):
    from aiohttp import web

    api = register_routes(_StubServer(web.Application(), _config(tmp_path)))
    refused = await api.handle_list(FakeRequest())
    assert refused.status == 401
    assert _body(refused)["error"] == "not_authenticated"


def test_the_registered_bridge_speaks_through_the_runtime_not_its_view(tmp_path: Path):
    """The wiring must hand over the runtime: a remote voice view cannot speak."""
    from aiohttp import web

    class _Runtime:
        voice_manager = object()  # stands in for _RemoteVoiceManagerView

    runtime = _Runtime()
    server = _StubServer(web.Application(), _config(tmp_path))
    server._runtime_map = lambda: {"yun": runtime}

    api = register_routes(server)
    assert api.tts is not None
    assert api.tts._lookup("yun") is runtime
    assert api.tts._lookup("YUN") is runtime


def test_the_real_server_hands_the_routes_the_strict_entry(tmp_path: Path):
    from orchestrator.workbench_api import WorkbenchApiServer

    config_path = tmp_path / "agents.json"
    config_path.write_text(
        json.dumps(
            {
                "global": {"instance_id": "HASHI3", "deployment_profile": "personal"},
                "agents": [],
            }
        ),
        encoding="utf-8",
    )
    global_config = SimpleNamespace(
        instance_id="HASHI3",
        deployment_profile="personal",
        organization_id=None,
        bridge_home=tmp_path,
        project_root=tmp_path,
        workbench_port=18804,
    )
    server = WorkbenchApiServer(
        config_path,
        global_config,
        orchestrator=SimpleNamespace(runtimes=[], function_workers=None),
    )
    assert server.blackboard_api._owner_for == server._strict_authenticated_owner


def test_the_tools_follow_the_runs_owner_and_session(tmp_path: Path):
    config = _config(tmp_path)
    runtime = SimpleNamespace(
        name="yun",
        session_store=SimpleNamespace(
            resolve_primary_session=lambda **kwargs: {"session_id": "ses_primary"}
        ),
        global_config=config,
    )
    context = {
        "agent_name": "yun",
        "global_config": config,
        "_runtime": runtime,
        "owner_id": "enterprise:42",
        "hashi_session_id": "ses_activity",
    }

    shown = json.loads(
        execute_tool(
            "blackboard_show", {"title": "Live", "html": "<p/>"}, audit_context=context
        )
    )
    observed = json.loads(
        execute_tool(
            "blackboard_observe",
            {"blackboard_id": shown["blackboard_id"]},
            audit_context=context,
        )
    )
    assert observed["session_id"] == "ses_activity"

    store = store_for(config)
    assert [
        row["blackboard_id"]
        for row in store.list("enterprise:42", session_id="ses_activity")
    ] == [shown["blackboard_id"]]
    # The Run's owner is the partition, not the instance default.
    assert store.list("user:0", session_id="ses_activity") == []
    assert store.list("enterprise:42", session_id="ses_primary") == []


def test_a_tool_update_and_an_http_update_do_not_lose_each_other(
    tmp_path: Path, monkeypatch
):
    # Two Stores over one directory is exactly what production builds: the Tool
    # registry makes its own, the API makes another.
    tool_store = _store(tmp_path)
    http_store = _store(tmp_path)
    board = _create(tool_store)
    board_id = board["blackboard_id"]

    original_read = BlackboardStore._read

    def slow_read(self, owner, blackboard_id):
        record = original_read(self, owner, blackboard_id)
        time.sleep(0.2)  # hold the snapshot so two cycles would interleave
        return record

    monkeypatch.setattr(BlackboardStore, "_read", slow_read)

    results: dict[str, int] = {}

    def run(key, delay, action):
        time.sleep(delay)
        results[key] = action()

    tool_thread = threading.Thread(
        target=run,
        args=("tool", 0.0, lambda: tool_store.update("user:1", board_id, title="Renamed")["version"]),
    )
    http_thread = threading.Thread(
        target=run,
        args=("http", 0.05, lambda: http_store.update("user:1", board_id, state={"page": 2})["version"]),
    )
    tool_thread.start()
    http_thread.start()
    tool_thread.join()
    http_thread.join()

    final = tool_store.load("user:1", board_id)
    assert sorted(results.values()) == [2, 3]
    assert final["version"] == 3
    assert final["title"] == "Renamed"
    assert final["state"] == {"page": 2}


async def test_audio_playback_needs_the_board_and_its_recorded_owner(tmp_path: Path):
    ogg = tmp_path / "voice.ogg"
    ogg.write_bytes(b"OggS-fake")
    manager = FakeVoiceManager(
        state={"provider": "edge", "voice_name": "v"},
        reply=RuntimeError("edge is unavailable"),
        asset_path=ogg,
    )
    api = _api(tmp_path, manager=manager)
    first = _body(
        await api.handle_create(FakeRequest(payload={"agent": "yun", "title": "a", "html": "<p/>"}))
    )["blackboard_id"]
    second = _body(
        await api.handle_create(FakeRequest(payload={"agent": "yun", "title": "b", "html": "<p/>"}))
    )["blackboard_id"]

    spoken = _body(
        await api.handle_tts(
            FakeRequest(
                match_info={"bb_id": first},
                payload={"text": "hello there", "language": "en"},
            )
        )
    )
    audio_id = spoken["audio_url"].rsplit("/", 1)[-1]

    played = await api.handle_audio(
        FakeRequest(match_info={"bb_id": first, "audio_id": audio_id})
    )
    assert played.status == 200

    other_board = await api.handle_audio(
        FakeRequest(match_info={"bb_id": second, "audio_id": audio_id})
    )
    assert other_board.status == 404

    stranger = _api(tmp_path, owner="user:2", manager=manager)
    foreign = await stranger.handle_audio(
        FakeRequest(match_info={"bb_id": first, "audio_id": audio_id})
    )
    assert foreign.status == 404


async def test_tts_uses_the_contract_voice_when_none_was_selected(tmp_path: Path):
    ogg = tmp_path / "voice.ogg"
    ogg.write_bytes(b"OggS-fake")
    # The platform would happily answer; the contract says Kokoro when the
    # Agent never picked a voice.
    manager = FakeVoiceManager(
        state={},
        reply=FakeAsset(ogg, provider="edge", language="en"),
        asset_path=ogg,
    )
    api = _api(tmp_path, manager=manager)
    board_id = _body(
        await api.handle_create(FakeRequest(payload={"agent": "yun", "title": "t", "html": "<p/>"}))
    )["blackboard_id"]

    payload = _body(
        await api.handle_tts(
            FakeRequest(match_info={"bb_id": board_id}, payload={"text": "hello there"})
        )
    )
    assert payload["ok"] is True
    assert payload["provider"] == "kokoro"
    assert manager.reply_calls == 0
    assert manager.configured_calls[0]["voice_name"] == "af_bella"


async def test_a_platform_answer_in_another_language_falls_back(tmp_path: Path):
    ogg = tmp_path / "voice.ogg"
    ogg.write_bytes(b"OggS-fake")
    manager = FakeVoiceManager(
        state={"provider": "edge", "voice_name": "en-US-AriaNeural"},
        reply=FakeAsset(ogg, provider="edge", language="en"),
        asset_path=ogg,
    )
    api = _api(tmp_path, manager=manager)
    board_id = _body(
        await api.handle_create(FakeRequest(payload={"agent": "yun", "title": "t", "html": "<p/>"}))
    )["blackboard_id"]

    payload = _body(
        await api.handle_tts(
            FakeRequest(
                match_info={"bb_id": board_id},
                payload={"text": "你好，世界", "language": "zh"},
            )
        )
    )
    assert payload["ok"] is True
    assert payload["provider"] == "kokoro"
    assert manager.reply_calls == 1
    assert manager.configured_calls[0]["voice_name"] == "zf_xiaoxiao"


async def test_an_unwritable_cache_degrades_instead_of_raising(tmp_path: Path):
    store = _store(tmp_path)
    store.root.mkdir(parents=True, exist_ok=True)
    # A file where the audio directory belongs: every cache write raises OSError.
    store.audio_root.write_text("not a directory", encoding="utf-8")
    ogg = tmp_path / "voice.ogg"
    ogg.write_bytes(b"OggS-fake")
    manager = FakeVoiceManager(
        state={"provider": "edge", "voice_name": "v"},
        reply=RuntimeError("edge is unavailable"),
        asset_path=ogg,
    )
    api = BlackboardApi(
        store=store,
        instance="msi",
        owner_for=lambda request: "user:1",
        tts=BlackboardTts(store, voice_manager_lookup=lambda agent: manager),
    )
    board_id = _body(
        await api.handle_create(FakeRequest(payload={"agent": "yun", "title": "t", "html": "<p/>"}))
    )["blackboard_id"]

    response = await api.handle_tts(
        FakeRequest(match_info={"bb_id": board_id}, payload={"text": "hello there"})
    )
    assert response.status == 200
    payload = _body(response)
    assert payload["ok"] is False
    assert payload["degraded"] is True
    assert payload["code"] == "tts_cache_unavailable"


# ---- Worker speech, cross-process writes and cache publication -----------

import base64
import os
import subprocess
import sys


class FakeWorkerClient:
    """The Core's private IPC peer, answered locally for one Agent."""

    generation_id = "gen-test"
    pid = 4242

    def __init__(self, agent_name: str, *, selected: bool, speech: list):
        self.agent_name = agent_name
        self.selected = selected
        self.speech = list(speech)
        self.calls: list[dict] = []
        self.voice_provider = "edge"
        self.voice_name = "zh-CN-XiaoxiaoNeural"

    async def call(self, method, params=None, *, timeout=None):
        if method == "runtime.tui_voice_state":
            return {
                "voice_selected": self.selected,
                "profile": "warm_female",
                "voice_provider": self.voice_provider,
                "voice_name": self.voice_name,
            }
        if method == "runtime.tui_speech":
            self.calls.append(dict(params or {}))
            reply = self.speech.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply
        raise AssertionError(f"unexpected Worker request {method}")


def _worker_handle(client: FakeWorkerClient):
    """The real Core handle: its voice view is remote and cannot synthesize."""
    from orchestrator.function_worker_supervisor import AgentRuntimeHandle

    return AgentRuntimeHandle(
        kernel=SimpleNamespace(global_cfg=None), client=client, metadata={}
    )


def _speech_result(
    content: bytes,
    *,
    provider: str = "edge",
    voice: str = "zh-CN-XiaoxiaoNeural",
    language: str = "zh",
    adapted_from: str | None = None,
    adaptation: str | None = None,
) -> dict:
    return {
        "content_b64": base64.b64encode(content).decode("ascii"),
        "size_bytes": len(content),
        "sha256": "0" * 64,
        "media_type": "audio/ogg",
        "provider": provider,
        "voice_name": voice,
        "language": language,
        "notice": None,
        "adapted_from_voice": adapted_from,
        "adaptation_reason": adaptation,
    }


async def _board_for(api: BlackboardApi, agent: str = "yun") -> str:
    created = await api.handle_create(
        FakeRequest(payload={"agent": agent, "session_id": "ses_1", "title": "t", "html": "<p/>"})
    )
    return _body(created)["blackboard_id"]


async def test_a_worker_runtime_speaks_through_the_handle_speech_rpc(tmp_path: Path):
    client = FakeWorkerClient(
        "yun", selected=True, speech=[_speech_result(b"OggS-worker-voice")]
    )
    api = _api(tmp_path, manager=_worker_handle(client))
    board_id = await _board_for(api)

    payload = _body(
        await api.handle_tts(
            FakeRequest(
                match_info={"bb_id": board_id},
                payload={"text": "你好，世界", "language": "zh"},
            )
        )
    )
    assert payload["ok"] is True
    assert payload["degraded"] is False
    assert payload["provider"] == "edge"
    assert payload["bytes"] == len(b"OggS-worker-voice")
    call = client.calls[0]
    assert "voice" not in call, "an explicit Agent choice speaks through the Agent"
    assert call["publish"] is False, "a narration is not mirrored as a chat reply"
    assert call["source_language"] == "zh"

    played = await api.handle_audio(
        FakeRequest(
            match_info={"bb_id": board_id, "audio_id": payload["audio_id"] + ".ogg"}
        )
    )
    assert played.status == 200


async def test_an_unselected_agent_speaks_the_contract_kokoro_over_the_rpc(
    tmp_path: Path,
):
    client = FakeWorkerClient(
        "yun",
        selected=False,
        speech=[
            _speech_result(b"OggS-kokoro", provider="kokoro", voice="zf_xiaoxiao")
        ],
    )
    api = _api(tmp_path, manager=_worker_handle(client))
    board_id = await _board_for(api)

    payload = _body(
        await api.handle_tts(
            FakeRequest(
                match_info={"bb_id": board_id},
                payload={"text": "你好，世界", "language": "zh"},
            )
        )
    )
    assert payload["ok"] is True
    assert payload["provider"] == "kokoro"
    assert client.calls[0]["voice"] == {
        "provider": "kokoro",
        "voice_name": "zf_xiaoxiao",
        "provider_options": {"lang_code": "z"},
    }


async def test_a_worker_answer_in_another_language_falls_back_over_the_rpc(
    tmp_path: Path,
):
    client = FakeWorkerClient(
        "yun",
        selected=True,
        speech=[
            _speech_result(b"OggS-en", provider="edge", language="en"),
            _speech_result(b"OggS-zh", provider="kokoro", voice="zf_xiaoxiao"),
        ],
    )
    api = _api(tmp_path, manager=_worker_handle(client))
    board_id = await _board_for(api)

    payload = _body(
        await api.handle_tts(
            FakeRequest(
                match_info={"bb_id": board_id},
                payload={"text": "你好，世界", "language": "zh"},
            )
        )
    )
    assert payload["ok"] is True
    assert payload["provider"] == "kokoro"
    assert len(client.calls) == 2
    assert client.calls[1]["voice"]["voice_name"] == "zf_xiaoxiao"


async def test_the_worker_speech_call_uses_the_requested_voice(tmp_path: Path):
    """The Worker half of the same RPC: an explicit voice bypasses the Agent's."""
    from orchestrator.flexible_agent_runtime import FlexibleAgentRuntime
    from orchestrator.voice_synthesizer import VoiceAsset

    ogg = tmp_path / "worker-asset.ogg"
    ogg.write_bytes(b"OggS-worker-asset")

    class _Manager:
        def __init__(self):
            self.calls = []

        def get_voice_profile_id(self):
            return "warm_female"

        async def synthesize_configured(self, **kwargs):
            self.calls.append(kwargs)
            return SimpleNamespace(
                asset=VoiceAsset(
                    provider="kokoro",
                    text="t",
                    spoken_text="t",
                    wav_path=None,
                    ogg_path=ogg,
                    voice_name="zf_xiaoxiao",
                    language="zh",
                )
            )

    manager = _Manager()
    runtime = SimpleNamespace(name="yun", voice_manager=manager)
    result = await FlexibleAgentRuntime.synthesize_tui_speech(
        runtime,
        "你好，世界",
        "req-1",
        "zh",
        voice={
            "provider": "kokoro",
            "voice_name": "zf_xiaoxiao",
            "provider_options": {"lang_code": "z"},
        },
        publish=False,
    )
    assert manager.calls[0]["provider"] == "kokoro"
    assert manager.calls[0]["voice_name"] == "zf_xiaoxiao"
    assert manager.calls[0]["provider_options"] == {"lang_code": "z"}
    assert result["provider"] == "kokoro"
    assert base64.b64decode(result["content_b64"]) == b"OggS-worker-asset"


def test_the_real_voice_manager_hides_seeded_defaults_from_the_probe(tmp_path: Path):
    from orchestrator.voice_manager import VoiceManager

    workspace = tmp_path / "agent"
    workspace.mkdir()
    manager = VoiceManager(workspace_dir=workspace, media_dir=tmp_path / "media")

    # The merged state always names a provider, which is exactly why it cannot
    # answer "did this Agent choose anything?".
    assert str(manager.get_state().get("provider") or "")
    assert manager.explicit_selection() is None

    (workspace / "voice_state.json").write_text(
        json.dumps({"provider": "kokoro", "voice_name": "zf_xiaoxiao"}),
        encoding="utf-8",
    )
    assert manager.explicit_selection() == {
        "provider": "kokoro",
        "voice_name": "zf_xiaoxiao",
        "provider_options": {},
    }


_CHILD_WRITER = '''
import sys
import time
from pathlib import Path

from orchestrator.blackboard import BlackboardStore

root, owner, board, field, go = sys.argv[1:6]
store = BlackboardStore(Path(root))
original = BlackboardStore._write


def slow_write(self, board_owner, record):
    # A real write is a few milliseconds; this widens the read-then-write window
    # so an unserialised edge is visible instead of lucky.
    time.sleep(0.4)
    original(self, board_owner, record)


BlackboardStore._write = slow_write
deadline = time.time() + 30
while not Path(go).exists():
    if time.time() > deadline:
        raise SystemExit("the start signal never arrived")
    time.sleep(0.01)
if field == "title":
    store.update(owner, board, title="Renamed")
else:
    store.update(owner, board, state={"page": 2})
print("done", field)
'''


def test_a_tool_process_and_the_api_process_keep_both_writes(tmp_path: Path):
    store = _store(tmp_path)
    record = _store(tmp_path).create(
        "user:1",
        instance="msi",
        agent="yun",
        session_id="ses_1",
        title="start",
        html="<p/>",
    )
    board_id = record["blackboard_id"]
    script = tmp_path / "writer.py"
    script.write_text(_CHILD_WRITER, encoding="utf-8")
    go = tmp_path / "go"
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    env["PYTHONDONTWRITEBYTECODE"] = "1"

    children = [
        subprocess.Popen(
            [
                sys.executable,
                "-B",
                str(script),
                str(store.root),
                "user:1",
                board_id,
                field,
                str(go),
            ],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        for field in ("title", "state")
    ]
    time.sleep(0.6)
    go.write_text("go", encoding="utf-8")
    for child in children:
        out, err = child.communicate(timeout=120)
        assert child.returncode == 0, err.decode("utf-8", "replace")

    final = store.load("user:1", board_id)
    assert final["title"] == "Renamed"
    assert final["state"] == {"page": 2}
    assert final["version"] == 3


async def test_a_half_published_audio_is_not_a_cache_hit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import orchestrator.blackboard as module

    ogg = tmp_path / "voice.ogg"
    ogg.write_bytes(b"OggS-fake")
    manager = FakeVoiceManager(state={}, asset_path=ogg)
    store = _store(tmp_path)
    api = BlackboardApi(
        store=store,
        instance="msi",
        owner_for=lambda request: "user:1",
        tts=BlackboardTts(store, voice_manager_lookup=lambda agent: manager),
    )
    board_id = await _board_for(api)

    real_replace = module.os.replace
    fail_sidecar = [True]

    def flaky_replace(source, target, *args, **kwargs):
        if fail_sidecar[0] and str(target).endswith(".json"):
            raise OSError("the attribution sidecar could not be published")
        return real_replace(source, target, *args, **kwargs)

    monkeypatch.setattr(module.os, "replace", flaky_replace)
    first = _body(
        await api.handle_tts(
            FakeRequest(
                match_info={"bb_id": board_id},
                payload={"text": "你好，世界", "language": "zh"},
            )
        )
    )
    assert first["ok"] is False
    assert first["code"] == "tts_cache_unavailable"

    fail_sidecar[0] = False
    second = _body(
        await api.handle_tts(
            FakeRequest(
                match_info={"bb_id": board_id},
                payload={"text": "你好，世界", "language": "zh"},
            )
        )
    )
    assert second["ok"] is True
    assert second["degraded"] is False
    played = await api.handle_audio(
        FakeRequest(
            match_info={"bb_id": board_id, "audio_id": second["audio_id"] + ".ogg"}
        )
    )
    assert played.status == 200


# ---- round 3 review ------------------------------------------------------

import asyncio
import contextlib


async def test_a_board_lock_wait_does_not_freeze_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A Worker holding the board lock must not stall every other request.

    The write path waits on a cross-process file lock. That wait is blocking, so
    it has to happen off the event loop: the probe below is answered by the same
    loop while the write is still waiting for the lock.
    """

    import orchestrator.blackboard as module

    api = _api(tmp_path)
    board_id = await _board_for(api)
    real_lock = module._board_file_lock
    reached = threading.Event()
    release = threading.Event()

    @contextlib.contextmanager
    def held_lock(root):
        reached.set()  # the write is now waiting for the lock
        release.wait(2.0)  # a Worker holding the lock, capped so a red cannot hang
        with real_lock(root):
            yield

    monkeypatch.setattr(module, "_board_file_lock", held_lock)

    write = asyncio.create_task(
        api.handle_state(
            FakeRequest(
                match_info={"bb_id": board_id}, payload={"state": {"page": 2}}
            )
        )
    )
    try:
        await asyncio.sleep(0.05)  # let the write reach the lock
        assert reached.is_set(), "the write never reached the board lock"
        answered = await asyncio.wait_for(
            api.handle_get(FakeRequest(match_info={"bb_id": board_id})), timeout=2.0
        )
        assert not write.done(), "the read only ran once the write had finished"
    finally:
        release.set()
    written = await write

    assert answered.status == 200
    assert _body(written)["version"] == 2
    assert _body(answered)["state"] == {}


async def test_the_audio_cache_follows_the_selected_voice(tmp_path: Path):
    """Same style profile, another voice: the old audio must not replay."""

    client = FakeWorkerClient(
        "yun",
        selected=True,
        speech=[
            _speech_result(b"OggS-voice-a", voice="zh-CN-A"),
            _speech_result(b"OggS-voice-b", voice="zh-CN-B"),
        ],
    )
    client.voice_name = "zh-CN-A"
    api = _api(tmp_path, manager=_worker_handle(client))
    board_id = await _board_for(api)
    ask = FakeRequest(
        match_info={"bb_id": board_id}, payload={"text": "你好，世界", "language": "zh"}
    )

    first = _body(await api.handle_tts(ask))
    client.voice_name = "zh-CN-B"  # another voice inside the same profile
    second = _body(
        await api.handle_tts(
            FakeRequest(
                match_info={"bb_id": board_id},
                payload={"text": "你好，世界", "language": "zh"},
            )
        )
    )

    assert len(client.calls) == 2, "the cache replayed audio from the previous voice"
    assert second["cached"] is False
    assert second["voice"] == "zh-CN-B"
    assert second["audio_id"] != first["audio_id"]


async def test_an_adapted_agent_voice_falls_back_to_the_contract_kokoro(
    tmp_path: Path,
):
    """The platform switching voice is evidence, even when it reports the language."""

    client = FakeWorkerClient(
        "yun",
        selected=True,
        speech=[
            _speech_result(
                b"OggS-adapted",
                provider="edge",
                voice="zh-CN-YunxiNeural",
                language="zh",
                adapted_from="en-US-AriaNeural",
                adaptation="selected_voice_language_unsupported",
            ),
            _speech_result(b"OggS-contract", provider="kokoro", voice="zf_xiaoxiao"),
        ],
    )
    client.voice_name = "en-US-AriaNeural"
    api = _api(tmp_path, manager=_worker_handle(client))
    board_id = await _board_for(api)

    payload = _body(
        await api.handle_tts(
            FakeRequest(
                match_info={"bb_id": board_id},
                payload={"text": "你好，世界", "language": "zh"},
            )
        )
    )

    assert payload["ok"] is True
    assert payload["provider"] == "kokoro", "an adapted voice is not the Agent's choice"
    assert len(client.calls) == 2
    assert client.calls[1]["voice"] == {
        "provider": "kokoro",
        "voice_name": "zf_xiaoxiao",
        "provider_options": {"lang_code": "z"},
    }


async def test_a_native_agent_voice_is_kept(tmp_path: Path):
    """Control: an unadapted answer in the asked language stays the Agent's."""

    client = FakeWorkerClient(
        "yun",
        selected=True,
        speech=[_speech_result(b"OggS-native", provider="edge", voice="zh-CN-A")],
    )
    client.voice_name = "zh-CN-A"
    api = _api(tmp_path, manager=_worker_handle(client))
    board_id = await _board_for(api)

    payload = _body(
        await api.handle_tts(
            FakeRequest(
                match_info={"bb_id": board_id},
                payload={"text": "你好，世界", "language": "zh"},
            )
        )
    )

    assert payload["provider"] == "edge"
    assert payload["voice"] == "zh-CN-A"
    assert len(client.calls) == 1


def test_the_voice_state_rpc_reports_the_voice_that_speaks():
    from orchestrator.flexible_agent_runtime import FlexibleAgentRuntime

    manager = SimpleNamespace(
        native_policy={},
        get_voice_profile_id=lambda: "warm_female",
        get_voice_profiles=lambda: [("warm_female", {"label": "Warm"})],
        get_reply_mode=lambda: "audio_and_text",
        get_performance=lambda: False,
        get_manual_direction=lambda: {"enabled": False},
        explicit_selection=lambda: {
            "provider": "edge",
            "voice_name": "zh-CN-B",
            "provider_options": {},
        },
    )
    class _Runtime:
        """The real state accessors over a stub manager: no Worker needed."""

        _explicit_selection = FlexibleAgentRuntime._explicit_selection
        voice_selected = FlexibleAgentRuntime.voice_selected
        tui_voice_state = FlexibleAgentRuntime.tui_voice_state

        def __init__(self):
            self.voice_manager = manager

    state = _Runtime().tui_voice_state()

    assert state["voice_selected"] is True
    assert state["profile"] == "warm_female"
    assert state["voice_provider"] == "edge"
    assert state["voice_name"] == "zh-CN-B"


# ---- delete route (the board being erased) -------------------------------


def test_the_router_accepts_the_delete_verb(tmp_path: Path):
    import aiohttp.web as web

    server = _StubServer(web.Application(), _config(tmp_path))
    register_routes(server)
    routes = {(route.method, route.resource.canonical) for route in server.app.router.routes()}
    assert ("DELETE", "/api/v1/blackboards/{bb_id}") in routes


async def test_deleting_a_board_drops_its_narration_and_keeps_the_others(
    tmp_path: Path,
):
    api = _api(tmp_path)
    store = api.store
    doomed = _body(
        await api.handle_create(
            FakeRequest(
                payload={
                    "instance": "msi",
                    "agent": "yun",
                    "session_id": "ses_1",
                    "title": "Plan",
                    "html": "<p>x</p>",
                }
            )
        )
    )["blackboard_id"]
    kept = _body(
        await api.handle_create(
            FakeRequest(
                payload={
                    "instance": "msi",
                    "agent": "yun",
                    "session_id": "ses_2",
                    "title": "Keep",
                    "html": "<p>y</p>",
                }
            )
        )
    )["blackboard_id"]
    store.remember_audio(
        "key-doomed", b"OGG-DOOMED", {"owner": "user:1", "blackboard_id": doomed}
    )
    store.remember_audio(
        "key-kept", b"OGG-KEPT", {"owner": "user:1", "blackboard_id": kept}
    )

    removed = await api.handle_delete(FakeRequest(match_info={"bb_id": doomed}))
    assert removed.status == 200
    assert _body(removed)["deleted"] == doomed

    assert (await api.handle_get(FakeRequest(match_info={"bb_id": doomed}))).status == 404
    assert (await api.handle_get(FakeRequest(match_info={"bb_id": kept}))).status == 200
    listing = _body(await api.handle_list(FakeRequest()))["blackboards"]
    assert [row["blackboard_id"] for row in listing] == [kept]

    remaining = sorted(store.audio_root.glob("*.json"))
    narrations = [
        json.loads(entry.read_text(encoding="utf-8"))["blackboard_id"]
        for entry in remaining
    ]
    assert narrations == [kept], "only the deleted board's narration may be dropped"
    assert len(sorted(store.audio_root.glob("*.ogg"))) == len(remaining)


async def test_deleting_an_unknown_board_reports_not_found(tmp_path: Path):
    api = _api(tmp_path)
    missing = await api.handle_delete(FakeRequest(match_info={"bb_id": "bb_0000000000000000"}))
    assert missing.status == 404
    assert _body(missing)["error"] == "blackboard_not_found"


async def test_a_refused_delete_leaves_every_cached_narration_alone(tmp_path: Path):
    api = _api(tmp_path)
    store = api.store
    board = _body(
        await api.handle_create(
            FakeRequest(
                payload={
                    "instance": "msi",
                    "agent": "yun",
                    "session_id": "ses_1",
                    "title": "Plan",
                    "html": "<p>x</p>",
                }
            )
        )
    )["blackboard_id"]
    store.remember_audio(
        "key-a", b"OGG", {"owner": "user:1", "blackboard_id": board}
    )
    before = sorted(entry.name for entry in store.audio_root.glob("*"))
    refused = await api.handle_delete(FakeRequest(match_info={"bb_id": "bb_0000000000000000"}))
    assert refused.status == 404
    assert sorted(entry.name for entry in store.audio_root.glob("*")) == before


def test_a_deleted_board_never_gets_its_narration_rebuilt(tmp_path: Path):
    """Deletion and narration publishing are serialised: a clip finished after the
    board was removed must not resurrect its cache."""
    store = _store(tmp_path)
    record = _create(store, "user:1")
    store.delete("user:1", record["blackboard_id"])
    with pytest.raises(BlackboardError) as caught:
        store.remember_audio(
            "user:1|bb|may|en|voice|hello there",
            b"OggS" + b"\x00" * 64,
            {
                "owner": "user:1",
                "blackboard_id": record["blackboard_id"],
                "language": "en",
            },
        )
    assert caught.value.code == "blackboard_not_found"
    assert list(tmp_path.rglob("*.ogg")) == [], "a deleted board keeps no narration"


def test_a_live_board_still_remembers_its_narration(tmp_path: Path):
    store = _store(tmp_path)
    record = _create(store, "user:1")
    audio_id = store.remember_audio(
        "user:1|bb|may|en|voice|hello there",
        b"OggS" + b"\x00" * 64,
        {
            "owner": "user:1",
            "blackboard_id": record["blackboard_id"],
            "language": "en",
        },
    )
    assert store.cached_audio(audio_id) is not None


class TestMarkdownLink:
    """The link an agent sends is built here, never assembled by the model."""

    def test_show_carries_a_ready_to_send_markdown_link(self, tmp_path: Path):
        payload = json.loads(
            execute_tool(
                "blackboard_show",
                {"title": "Coverage", "html": "<p/>"},
                audit_context=_tool_context(tmp_path),
            )
        )
        assert payload["url"] == f"/blackboard/msi/{payload['blackboard_id']}"
        assert payload["markdown_link"] == f"[Coverage]({payload['url']})"
        assert "127.0.0.1" not in payload["markdown_link"]
        assert "localhost" not in payload["markdown_link"]

    def test_an_empty_title_falls_back_to_the_generic_label(self, tmp_path: Path):
        payload = json.loads(
            execute_tool(
                "blackboard_show",
                {"title": "   ", "html": "<p/>"},
                audit_context=_tool_context(tmp_path),
            )
        )
        assert payload["markdown_link"] == f"[Open Blackboard]({payload['url']})"

    def test_the_label_escapes_markdown_brackets(self, tmp_path: Path):
        payload = json.loads(
            execute_tool(
                "blackboard_show",
                {"title": "A [draft] board", "html": "<p/>"},
                audit_context=_tool_context(tmp_path),
            )
        )
        assert payload["markdown_link"].startswith("[A \\[draft\\] board](")

    def test_update_keeps_the_relative_url_and_the_same_link(self, tmp_path: Path):
        context = _tool_context(tmp_path)
        shown = json.loads(
            execute_tool(
                "blackboard_show", {"title": "Live", "html": "<p/>"}, audit_context=context
            )
        )
        updated = json.loads(
            execute_tool(
                "blackboard_update",
                {"blackboard_id": shown["blackboard_id"], "state": {"step": 2}},
                audit_context=context,
            )
        )
        assert updated["url"] == shown["url"]
        assert updated["markdown_link"] == shown["markdown_link"]

    def test_a_problematic_url_cannot_break_the_link(self):
        assert (
            markdown_link("T", "/blackboard/msi/(bb_1)")
            == "[T](/blackboard/msi/%28bb_1%29)"
        )
