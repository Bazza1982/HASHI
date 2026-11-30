"""HERV3 Provider administration: service, admin API and /config command."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiohttp import web

from orchestrator.config_json import read_config_json
from orchestrator.her_provider_admin import (
    HerProviderAdminService,
    HerProviderError,
    secret_key_for,
)


def _write_config(tmp_path: Path, providers: dict | None = None) -> Path:
    config = {
        "global": {
            "her_providers": {
                "providers": {
                    "openrouter": {
                        "engine": "openrouter-api",
                        "base_url": "https://openrouter.ai/api/v1",
                        "secret": "openrouter-api_key",
                    }
                }
                if providers is None
                else providers
            }
        },
        "agents": [],
    }
    path = tmp_path / "agents.json"
    path.write_text(json.dumps(config, indent=2), encoding="utf-8")
    return path


def _service(tmp_path: Path, providers: dict | None = None) -> tuple[HerProviderAdminService, Path, Path]:
    config_path = _write_config(tmp_path, providers)
    secrets_path = tmp_path / "secrets.json"
    secrets_path.write_text(json.dumps({"openrouter-api_key": "sk-original"}), encoding="utf-8")
    service = HerProviderAdminService(config_path, secrets_path)
    return service, config_path, secrets_path


def test_create_writes_profile_and_isolates_the_key(tmp_path):
    service, config_path, secrets_path = _service(tmp_path)

    result = service.create_provider(
        {
            "name": "vllm-lab",
            "engine": "openai-compatible-api",
            "base_url": "http://10.0.0.5:8000",
            "api_key": "sk-lab-secret",
            "models": ["qwen-72b", "llama-405b"],
            "default_model": "qwen-72b",
            "default_reasoning": "high",
            "reasoning_style": "openai_effort",
        }
    )

    provider = result["provider"]
    assert provider["name"] == "vllm-lab"
    assert provider["engine"] == "openai-compatible-api"
    assert provider["base_url"] == "http://10.0.0.5:8000/v1"
    assert provider["secret_configured"] is True
    assert "sk-lab-secret" not in json.dumps(result)

    raw_config = config_path.read_text(encoding="utf-8")
    raw_secrets = json.loads(secrets_path.read_text(encoding="utf-8"))
    assert "sk-lab-secret" not in raw_config
    assert raw_secrets[secret_key_for("vllm-lab")] == "sk-lab-secret"
    profile = read_config_json(config_path)["global"]["her_providers"]["providers"]["vllm-lab"]
    assert profile["secret"] == secret_key_for("vllm-lab")


def test_update_without_key_keeps_the_existing_secret(tmp_path):
    service, _, secrets_path = _service(tmp_path)
    service.create_provider(
        {
            "name": "vllm-lab",
            "engine": "openai-compatible-api",
            "base_url": "http://10.0.0.5:8000/v1",
            "api_key": "sk-lab-secret",
            "models": ["qwen-72b"],
        }
    )

    service.update_provider("vllm-lab", {"models": ["qwen-72b", "qwen-32b"]})

    secrets = json.loads(secrets_path.read_text(encoding="utf-8"))
    assert secrets[secret_key_for("vllm-lab")] == "sk-lab-secret"
    provider = service.get_provider("vllm-lab")
    assert provider["models"] == ["qwen-72b", "qwen-32b"]
    assert provider["secret_configured"] is True


def test_two_custom_openai_compatible_providers_coexist(tmp_path):
    service, config_path, _ = _service(tmp_path, providers={})
    service.create_provider(
        {
            "name": "vllm-a",
            "engine": "openai-compatible-api",
            "base_url": "http://10.0.0.5:8000/v1",
            "models": ["a-model"],
        }
    )
    service.create_provider(
        {
            "name": "vllm-b",
            "engine": "openai-compatible-api",
            "base_url": "http://10.0.0.6:8000/v1",
            "models": ["b-model"],
        }
    )

    names = [provider["name"] for provider in service.list_providers()]
    assert names == ["vllm-a", "vllm-b"]
    providers = read_config_json(config_path)["global"]["her_providers"]["providers"]
    assert providers["vllm-a"]["base_url"] != providers["vllm-b"]["base_url"]

    # The effective HERV3 Provider catalogue keeps both, keyed by Provider id.
    from orchestrator.her_v2.v3_config import HERv3ModelTarget, build_v3_provider_options

    options = build_v3_provider_options(
        [], providers, HERv3ModelTarget(provider="vllm-a", model="a-model")
    )
    ids = {option["name"]: option for option in options}
    assert set(ids) == {"vllm-a", "vllm-b"}
    assert ids["vllm-a"]["models"] == ["a-model"]
    assert ids["vllm-b"]["models"] == ["b-model"]
    assert ids["vllm-a"]["engine"] == ids["vllm-b"]["engine"] == "openai-compatible-api"


def test_delete_removes_only_unreferenced_secret(tmp_path):
    service, _, secrets_path = _service(tmp_path)
    service.create_provider(
        {
            "name": "vllm-lab",
            "engine": "openai-compatible-api",
            "base_url": "http://10.0.0.5:8000/v1",
            "api_key": "sk-lab-secret",
            "models": ["qwen"],
        }
    )

    service.delete_provider("vllm-lab")

    secrets = json.loads(secrets_path.read_text(encoding="utf-8"))
    assert secret_key_for("vllm-lab") not in secrets
    assert secrets["openrouter-api_key"] == "sk-original"
    assert [provider["name"] for provider in service.list_providers()] == ["openrouter"]


def test_validation_rejects_unknown_engine_and_duplicate_name(tmp_path):
    service, _, _ = _service(tmp_path)

    with pytest.raises(HerProviderError) as bad_engine:
        service.create_provider(
            {"name": "weird", "engine": "not-an-engine", "base_url": "http://x:1"}
        )
    assert bad_engine.value.error_code == "invalid_provider_engine"

    with pytest.raises(HerProviderError) as duplicate:
        service.create_provider(
            {
                "name": "openrouter",
                "engine": "openrouter-api",
                "base_url": "https://example.invalid/v1",
            }
        )
    assert duplicate.value.error_code == "provider_exists"

    with pytest.raises(HerProviderError) as bad_name:
        service.create_provider(
            {"name": "Bad Name!", "engine": "openrouter-api", "base_url": "https://x/v1"}
        )
    assert bad_name.value.error_code == "invalid_provider_name"


def test_conflict_rolls_back_a_newly_written_secret(tmp_path):
    service, config_path, secrets_path = _service(tmp_path)
    observed = read_config_json(config_path)
    # Another writer publishes between our read and our write.
    config_path.write_text(
        json.dumps({"global": {"her_providers": {"providers": {}}}, "agents": []}),
        encoding="utf-8",
    )

    class _Racing(HerProviderAdminService):
        def _publish(self, config):  # noqa: D401 - test seam
            from orchestrator.config_json import ConfigConflictError

            raise ConfigConflictError("changed")

    racing = _Racing(config_path, secrets_path)
    with pytest.raises(HerProviderError) as conflict:
        racing.create_provider(
            {
                "name": "vllm-lab",
                "engine": "openai-compatible-api",
                "base_url": "http://10.0.0.5:8000/v1",
                "api_key": "sk-lab-secret",
                "models": ["qwen"],
            }
        )
    assert conflict.value.error_code == "config_conflict"
    secrets = json.loads(secrets_path.read_text(encoding="utf-8"))
    assert secret_key_for("vllm-lab") not in secrets
    assert observed.revision  # sanity: the snapshot carried a revision


@pytest.mark.asyncio
async def test_connection_discovers_models_and_reports_failures(tmp_path):
    service, _, _ = _service(tmp_path)

    async def models(request: web.Request) -> web.Response:
        token = request.headers.get("Authorization")
        if token != "Bearer sk-test":
            return web.json_response({"error": "unauthorized"}, status=401)
        return web.json_response({"data": [{"id": "qwen-72b"}, {"id": "llama-405b"}]})

    app = web.Application()
    app.router.add_get("/v1/models", models)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    try:
        ok = await service.test_connection(
            engine="openai-compatible-api",
            base_url=f"http://127.0.0.1:{port}/v1",
            api_key="sk-test",
        )
        assert ok["ok"] is True
        assert ok["verified"] is True
        assert ok["models"] == ["qwen-72b", "llama-405b"]
        assert ok["model_source"] == "openai_models"

        denied = await service.test_connection(
            engine="openai-compatible-api",
            base_url=f"http://127.0.0.1:{port}/v1",
            api_key="sk-wrong",
        )
        assert denied["ok"] is False
        assert denied["reachable"] is True
        assert denied["error_code"] == "provider_auth_rejected"
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
async def test_admin_api_crud_and_test_routes(tmp_path):
    from orchestrator.workbench_api import WorkbenchApiServer

    config_path = _write_config(tmp_path, providers={})
    server = WorkbenchApiServer(
        config_path=config_path,
        global_config=SimpleNamespace(her_providers={"providers": {}}),
        reconcile_session_runs=False,
    )

    class _Request:
        def __init__(self, payload=None, match=None):
            self._payload = payload
            self.match_info = match or {}
            self.headers = {}

        async def json(self):
            if self._payload is None:
                raise ValueError("no body")
            return self._payload

    created = await server.handle_admin_her_provider_create(
        _Request(
            {
                "name": "vllm-lab",
                "engine": "openai-compatible-api",
                "base_url": "http://10.0.0.5:8000/v1",
                "api_key": "sk-lab",
                "models": ["qwen"],
            }
        )
    )
    assert created.status == 201
    body = json.loads(created.text)
    assert body["provider"]["secret_configured"] is True
    assert "sk-lab" not in created.text
    assert body["runtime_state_refreshed"] is True

    listed = await server.handle_admin_her_providers(_Request())
    payload = json.loads(listed.text)
    assert [item["name"] for item in payload["providers"]] == ["vllm-lab"]

    updated = await server.handle_admin_her_provider_update(
        _Request({"status": "disabled"}, match={"name": "vllm-lab"})
    )
    assert json.loads(updated.text)["provider"]["status"] == "disabled"

    missing = await server.handle_admin_her_provider_update(
        _Request({"status": "stable"}, match={"name": "nope"})
    )
    assert missing.status == 404

    deleted = await server.handle_admin_her_provider_delete(
        _Request(match={"name": "vllm-lab"})
    )
    assert json.loads(deleted.text)["deleted"] == "vllm-lab"


@pytest.mark.asyncio
async def test_config_command_round_trip(tmp_path):
    from orchestrator.commands import config_her

    service, config_path, secrets_path = _service(tmp_path, providers={})
    global_config = SimpleNamespace(config_path=config_path, secrets_path=secrets_path)
    replies: list[str] = []

    class _Runtime:
        backend_manager = SimpleNamespace(secrets={})

        def __init__(self):
            self.global_config = global_config

        def _is_authorized_user(self, user_id):
            return True

        async def _reply_text(self, update, text, **kwargs):
            replies.append(text)

    runtime = _Runtime()
    update = SimpleNamespace(effective_user=SimpleNamespace(id=1))

    await config_her.config_command(
        runtime, update, SimpleNamespace(args=["her", "add"])
    )
    assert "Supported engines" in replies[-1]

    await config_her.config_command(
        runtime,
        update,
        SimpleNamespace(
            args=[
                "her",
                "add",
                "name=vllm-lab",
                "engine=openai-compatible-api",
                "base_url=http://10.0.0.5:8000/v1",
                "api_key=sk-lab",
                "models=qwen,llama",
                "default_model=qwen",
                "skip_test=yes",
            ]
        ),
    )
    assert "Saved Provider vllm-lab" in replies[-1]
    assert service.get_provider("vllm-lab")["models"] == ["qwen", "llama"]

    await config_her.config_command(runtime, update, SimpleNamespace(args=["her"]))
    assert "vllm-lab" in replies[-1]

    await config_her.config_command(
        runtime, update, SimpleNamespace(args=["her", "remove", "vllm-lab"])
    )
    assert "confirm=yes" in replies[-1]

    await config_her.config_command(
        runtime,
        update,
        SimpleNamespace(args=["her", "remove", "vllm-lab", "confirm=yes"]),
    )
    assert "Removed Provider vllm-lab" in replies[-1]
    assert service.list_providers() == []
# HASHI-Fingerprint: hfp_c5f5ba4139174f00bb72fe5f78fe938c


@pytest.mark.asyncio
async def test_admin_routes_are_registered(tmp_path):
    from aiohttp.test_utils import TestClient, TestServer

    from orchestrator.workbench_api import WorkbenchApiServer

    config_path = _write_config(tmp_path, providers={})
    server = WorkbenchApiServer(
        config_path=config_path,
        global_config=SimpleNamespace(her_providers={"providers": {}}),
        reconcile_session_runs=False,
    )
    async with TestClient(TestServer(server.app)) as client:
        listed = await client.get("/api/admin/her-providers")
        assert listed.status == 200
        assert (await listed.json())["providers"] == []
        created = await client.post(
            "/api/admin/her-providers",
            json={
                "name": "vllm-lab",
                "engine": "openai-compatible-api",
                "base_url": "http://10.0.0.5:8000/v1",
                "models": ["qwen"],
            },
        )
        assert created.status == 201
        tested = await client.post(
            "/api/admin/her-providers/test",
            json={"provider": "vllm-lab"},
        )
        assert tested.status == 200
        assert (await tested.json())["ok"] is False


def test_delete_conflict_keeps_the_provider_and_its_credential(tmp_path):
    """A concurrent write must not leave a Provider without its key."""

    service, config_path, secrets_path = _service(tmp_path)
    service.create_provider(
        {
            "name": "vllm-lab",
            "engine": "openai-compatible-api",
            "base_url": "http://10.0.0.5:8000/v1",
            "api_key": "sk-lab-secret",
            "models": ["qwen"],
        }
    )

    class _Racing(HerProviderAdminService):
        def _store_providers(self, config, providers):  # noqa: D401 - test seam
            super()._store_providers(config, providers)
            # Another writer publishes between our read and our write.
            document = json.loads(config_path.read_text(encoding="utf-8"))
            her = document["global"]["her_providers"]
            her["providers"]["racer"] = {
                "engine": "openai-compatible-api",
                "base_url": "http://10.0.0.9:8000/v1",
            }
            config_path.write_text(json.dumps(document), encoding="utf-8")

    racing = _Racing(config_path, secrets_path)
    with pytest.raises(HerProviderError) as conflict:
        racing.delete_provider("vllm-lab")
    assert conflict.value.error_code == "config_conflict"

    secrets = json.loads(secrets_path.read_text(encoding="utf-8"))
    assert secrets[secret_key_for("vllm-lab")] == "sk-lab-secret"
    providers = read_config_json(config_path)["global"]["her_providers"]["providers"]
    assert providers["vllm-lab"]["secret"] == secret_key_for("vllm-lab")


@pytest.mark.asyncio
async def test_plain_web_server_is_reachable_but_unverified(tmp_path):
    """HTTP 404 on every route proves a socket, not an inference service."""

    service, _, _ = _service(tmp_path)

    async def everything(request: web.Request) -> web.Response:
        return web.Response(status=404)

    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", everything)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    try:
        probe = await service.test_connection(
            engine="openai-compatible-api",
            base_url=f"http://127.0.0.1:{port}/v1",
        )
    finally:
        await runner.cleanup()

    assert probe["ok"] is False
    assert probe["verified"] is False
    assert probe["reachable"] is True
    assert probe["error_code"] == "provider_not_verified"
    assert probe["models"] == []


@pytest.mark.asyncio
async def test_command_refuses_to_save_an_unverified_endpoint(tmp_path):
    """The /config her add path must not treat a 404 as a healthy endpoint."""

    from orchestrator.commands import config_her

    service, config_path, secrets_path = _service(tmp_path, providers={})
    global_config = SimpleNamespace(config_path=config_path, secrets_path=secrets_path)
    replies: list[str] = []

    class _Runtime:
        backend_manager = SimpleNamespace(secrets={})

        def __init__(self):
            self.global_config = global_config

        def _is_authorized_user(self, user_id):
            return True

        async def _reply_text(self, update, text, **kwargs):
            replies.append(text)

    async def everything(request: web.Request) -> web.Response:
        return web.Response(status=404)

    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", everything)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    try:
        await config_her.config_command(
            _Runtime(),
            SimpleNamespace(effective_user=SimpleNamespace(id=1)),
            SimpleNamespace(
                args=[
                    "her",
                    "add",
                    "name=plain-web",
                    "engine=openai-compatible-api",
                    f"base_url=http://127.0.0.1:{port}/v1",
                    "models=hand-filled",
                ]
            ),
        )
    finally:
        await runner.cleanup()

    assert "nothing was saved" in replies[-1].casefold()
    assert "unverified" in replies[-1].casefold()
    assert service.list_providers() == []


@pytest.mark.asyncio
async def test_stored_key_follows_its_address_not_a_new_destination(tmp_path):
    """Editing the address must never hand the saved key to the new host."""

    seen: dict[str, list[str | None]] = {"saved": [], "other": []}

    def _handler(bucket: list[str | None]):
        async def handler(request: web.Request) -> web.Response:
            bucket.append(request.headers.get("Authorization"))
            return web.json_response({"data": [{"id": "qwen-72b"}]})

        return handler

    def _app(bucket):
        app = web.Application()
        app.router.add_get("/v1/models", _handler(bucket))
        return app

    runs = []
    for bucket_name in ("saved", "other"):
        runner = web.AppRunner(_app(seen[bucket_name]))
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        runs.append((runner, f"http://127.0.0.1:{port}/v1"))
    try:
        (_, saved_url), (_, other_url) = runs[0], runs[1]
        config_path = _write_config(
            tmp_path,
            providers={
                "lab": {
                    "engine": "openai-compatible-api",
                    "base_url": saved_url,
                    "secret": "lab-api_key",
                }
            },
        )
        secrets_path = tmp_path / "secrets.json"
        secrets_path.write_text(
            json.dumps({"lab-api_key": "sk-stored"}), encoding="utf-8"
        )
        service = HerProviderAdminService(config_path, secrets_path)

        moved = await service.test_connection(provider="lab", base_url=other_url)
        assert seen["other"][-1] is None, "the saved key must not reach the new host"
        assert moved["ok"] is True
        assert moved["credential_source"] == "address_changed"

        supplied = await service.test_connection(
            provider="lab", base_url=other_url, api_key="sk-fresh"
        )
        assert seen["other"][-1] == "Bearer sk-fresh"
        assert supplied["credential_source"] == "request"

        unchanged = await service.test_connection(provider="lab")
        assert seen["saved"][-1] == "Bearer sk-stored"
        assert unchanged["ok"] is True
        assert unchanged["credential_source"] == "stored"
    finally:
        for runner, _ in runs:
            await runner.cleanup()


def test_update_refuses_to_move_a_stored_key_to_a_new_address(tmp_path):
    """The save boundary enforces the same invariant as the probe."""

    service, config_path, secrets_path = _service(tmp_path)
    service.create_provider(
        {
            "name": "vllm-lab",
            "engine": "openai-compatible-api",
            "base_url": "http://10.0.0.5:8000/v1",
            "api_key": "sk-lab-secret",
            "models": ["qwen-72b"],
        }
    )
    before = config_path.read_text(encoding="utf-8")

    with pytest.raises(HerProviderError) as excinfo:
        service.update_provider(
            "vllm-lab", {"base_url": "http://10.9.9.9:8000/v1"}
        )
    assert excinfo.value.error_code == "credential_address_mismatch"
    assert config_path.read_text(encoding="utf-8") == before
    secrets = json.loads(secrets_path.read_text(encoding="utf-8"))
    assert secrets[secret_key_for("vllm-lab")] == "sk-lab-secret"

    updated = service.update_provider(
        "vllm-lab",
        {"base_url": "http://10.9.9.9:8000/v1", "api_key": "sk-new-host"},
    )
    assert updated["ok"] is True
    secrets = json.loads(secrets_path.read_text(encoding="utf-8"))
    # The rotated key lives in the slot the profile now points at, and the
    # superseded slot is retired instead of being overwritten in place.
    reference = read_config_json(config_path)["global"]["her_providers"][
        "providers"
    ]["vllm-lab"]["secret"]
    assert secrets[reference] == "sk-new-host"
    assert "sk-lab-secret" not in secrets.values()
    assert secret_key_for("vllm-lab") not in secrets


def test_failed_publish_keeps_the_original_address_and_its_key(tmp_path):
    """A save that never publishes must not swap the credential underneath."""

    service, config_path, secrets_path = _service(tmp_path)
    service.create_provider(
        {
            "name": "vllm-lab",
            "engine": "openai-compatible-api",
            "base_url": "http://10.0.0.5:8000/v1",
            "api_key": "sk-lab-secret",
            "models": ["qwen-72b"],
        }
    )
    before = config_path.read_text(encoding="utf-8")

    class _Failing(HerProviderAdminService):
        def _publish(self, config):  # noqa: D401 - test seam
            raise OSError("disk full")

    failing = _Failing(config_path, secrets_path)
    with pytest.raises(OSError):
        failing.update_provider(
            "vllm-lab",
            {"base_url": "http://10.9.9.9:8000/v1", "api_key": "sk-new-host"},
        )

    assert config_path.read_text(encoding="utf-8") == before
    providers = read_config_json(config_path)["global"]["her_providers"]["providers"]
    reference = providers["vllm-lab"]["secret"]
    assert reference == secret_key_for("vllm-lab")
    secrets = json.loads(secrets_path.read_text(encoding="utf-8"))
    assert secrets[reference] == "sk-lab-secret"
    assert "sk-new-host" not in secrets.values()


def test_durability_warning_keeps_the_key_that_matches_the_new_address(tmp_path):
    """os.replace already happened, so the new key belongs to the new address."""

    service, config_path, secrets_path = _service(tmp_path)
    service.create_provider(
        {
            "name": "vllm-lab",
            "engine": "openai-compatible-api",
            "base_url": "http://10.0.0.5:8000/v1",
            "api_key": "sk-lab-secret",
            "models": ["qwen-72b"],
        }
    )

    class _Unconfirmed(HerProviderAdminService):
        def _publish(self, config):  # noqa: D401 - test seam
            from orchestrator.config_json import write_config_json

            write_config_json(self.config_path, config)
            raise HerProviderError(
                "published, durability unconfirmed",
                error_code="config_durability_unconfirmed",
                status_code=500,
            )

    unconfirmed = _Unconfirmed(config_path, secrets_path)
    with pytest.raises(HerProviderError) as excinfo:
        unconfirmed.update_provider(
            "vllm-lab",
            {"base_url": "http://10.9.9.9:8000/v1", "api_key": "sk-new-host"},
        )
    assert excinfo.value.error_code == "config_durability_unconfirmed"

    providers = read_config_json(config_path)["global"]["her_providers"]["providers"]
    profile = providers["vllm-lab"]
    assert profile["base_url"].startswith("http://10.9.9.9")
    secrets = json.loads(secrets_path.read_text(encoding="utf-8"))
    assert secrets[profile["secret"]] == "sk-new-host"
    assert "sk-lab-secret" not in secrets.values()


def test_rotation_keeps_a_secret_shared_with_a_plain_engine(tmp_path):
    """Rotating the HERV3 key must not delete the slot a plain engine resolves.

    The documented DeepSeek setup stores the credential in ``deepseek-api_key``,
    which ``get_secret_lookup_order('deepseek-api')`` also reads.  Only the
    HERV3 Provider rotates; the plain engine keeps its key.
    """

    providers = {
        "deepseek": {
            "engine": "deepseek-api",
            "base_url": "https://api.deepseek.com/v1",
            "secret": "deepseek-api_key",
        }
    }
    service, config_path, secrets_path = _service(tmp_path, providers=providers)
    secrets = json.loads(secrets_path.read_text(encoding="utf-8"))
    secrets["deepseek-api_key"] = "sk-shared-deepseek"
    secrets_path.write_text(json.dumps(secrets), encoding="utf-8")

    service.update_provider("deepseek", {"api_key": "sk-rotated-herv3"})

    after = json.loads(secrets_path.read_text(encoding="utf-8"))
    assert after["deepseek-api_key"] == "sk-shared-deepseek"
    profile = read_config_json(config_path)["global"]["her_providers"]["providers"][
        "deepseek"
    ]
    assert profile["secret"].startswith(secret_key_for("deepseek"))
    assert after[profile["secret"]] == "sk-rotated-herv3"


def test_rotation_keeps_a_slot_referenced_by_an_agent_backend(tmp_path):
    """A slot another agent backend points at survives the rotation too."""

    providers = {}
    service, config_path, secrets_path = _service(tmp_path, providers=providers)
    service.create_provider(
        {
            "name": "vllm-lab",
            "engine": "openai-compatible-api",
            "base_url": "http://10.0.0.5:8000/v1",
            "api_key": "sk-old",
        }
    )
    document = read_config_json(config_path)
    providers = document["global"]["her_providers"]["providers"]
    slot = providers["vllm-lab"]["secret"]
    document["agents"] = [
        {
            "name": "helper",
            "engine": "openai-compatible-api",
            "api_key_secret": slot,
            "allowed_backends": [],
        }
    ]
    config_path.write_text(json.dumps(document, indent=2), encoding="utf-8")

    service.update_provider("vllm-lab", {"api_key": "sk-new"})

    after = json.loads(secrets_path.read_text(encoding="utf-8"))
    assert after[slot] == "sk-old"
    profile = read_config_json(config_path)["global"]["her_providers"]["providers"][
        "vllm-lab"
    ]
    assert after[profile["secret"]] == "sk-new"


def test_same_name_rebuild_keeps_the_slot_an_agent_still_resolves(tmp_path):
    """Recreating a deleted Provider must not overwrite a surviving slot.

    Deleting keeps a slot that an Agent backend still resolves.  Rebuilding a
    Provider under the same name used to claim that exact slot and write the
    new key into it, silently changing the credential the Agent reads.
    """

    service, config_path, secrets_path = _service(tmp_path, providers={})
    service.create_provider(
        {
            "name": "vllm-lab",
            "engine": "openai-compatible-api",
            "base_url": "http://10.0.0.5:8000/v1",
            "api_key": "sk-old",
        }
    )
    document = read_config_json(config_path)
    original_slot = document["global"]["her_providers"]["providers"]["vllm-lab"][
        "secret"
    ]
    assert original_slot == secret_key_for("vllm-lab")
    document["agents"] = [
        {
            "name": "helper",
            "engine": "openai-compatible-api",
            "api_key_secret": original_slot,
            "allowed_backends": [],
        }
    ]
    config_path.write_text(json.dumps(document, indent=2), encoding="utf-8")

    service.delete_provider("vllm-lab")
    assert (
        json.loads(secrets_path.read_text(encoding="utf-8"))[original_slot] == "sk-old"
    )

    service.create_provider(
        {
            "name": "vllm-lab",
            "engine": "openai-compatible-api",
            "base_url": "http://10.0.0.9:8000/v1",
            "api_key": "sk-rebuilt",
        }
    )

    after = json.loads(secrets_path.read_text(encoding="utf-8"))
    assert after[original_slot] == "sk-old"
    rebuilt = read_config_json(config_path)["global"]["her_providers"]["providers"][
        "vllm-lab"
    ]
    assert rebuilt["secret"] != original_slot
    assert rebuilt["secret"].startswith(secret_key_for("vllm-lab"))
    assert after[rebuilt["secret"]] == "sk-rebuilt"


def test_clear_secret_publishes_a_provider_without_a_credential(tmp_path):
    service, _, secrets_path = _service(tmp_path)
    service.create_provider(
        {
            "name": "vllm-lab",
            "engine": "openai-compatible-api",
            "base_url": "http://10.0.0.5:8000/v1",
            "api_key": "sk-lab-secret",
            "models": ["qwen"],
        }
    )

    service.update_provider("vllm-lab", {"clear_secret": True})

    assert service.get_provider("vllm-lab")["secret_configured"] is False
    secrets = json.loads(secrets_path.read_text(encoding="utf-8"))
    assert secret_key_for("vllm-lab") not in secrets


def test_clear_secret_keeps_a_slot_something_else_still_resolves(tmp_path):
    service, config_path, secrets_path = _service(tmp_path)
    service.create_provider(
        {
            "name": "vllm-lab",
            "engine": "openai-compatible-api",
            "base_url": "http://10.0.0.5:8000/v1",
            "api_key": "sk-lab-secret",
        }
    )
    slot = secret_key_for("vllm-lab")
    document = read_config_json(config_path)
    document["agents"] = [
        {"name": "helper", "api_key_secret": slot, "allowed_backends": []}
    ]
    config_path.write_text(json.dumps(document, indent=2), encoding="utf-8")

    service.update_provider("vllm-lab", {"clear_secret": True})

    assert service.get_provider("vllm-lab")["secret_configured"] is False
    # The Provider dropped its reference; the credential itself is shared and
    # must survive for the Agent that still resolves it.
    assert json.loads(secrets_path.read_text(encoding="utf-8"))[slot] == "sk-lab-secret"


def test_clear_secret_rejects_a_key_in_the_same_request(tmp_path):
    from orchestrator.her_provider_admin import HerProviderError

    service, _, secrets_path = _service(tmp_path)
    service.create_provider(
        {
            "name": "vllm-lab",
            "engine": "openai-compatible-api",
            "base_url": "http://10.0.0.5:8000/v1",
            "api_key": "sk-lab-secret",
        }
    )

    try:
        service.update_provider(
            "vllm-lab", {"clear_secret": True, "api_key": "sk-new"}
        )
    except HerProviderError as exc:
        assert exc.status_code == 400
    else:  # pragma: no cover - the guard must reject this shape
        raise AssertionError("clear_secret with api_key must be refused")

    assert service.get_provider("vllm-lab")["secret_configured"] is True
    assert (
        json.loads(secrets_path.read_text(encoding="utf-8"))[secret_key_for("vllm-lab")]
        == "sk-lab-secret"
    )
