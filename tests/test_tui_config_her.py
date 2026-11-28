"""``/config her`` from the terminal: masked input, admin API, no chat leak."""

from __future__ import annotations

import pytest

pytest.importorskip("textual")

from textual.widgets import Input, Select  # noqa: E402

from tui.app import ChatHistory, ChatInput, HASHITuiApp  # noqa: E402
from tui.her_providers import (  # noqa: E402
    HerProviderScreen,
    parse_tokens,
    provider_payload,
    redact_secrets,
)


class _QuietTui(HASHITuiApp):
    async def _run_startup_sequence(self):
        return


class _ProviderClient:
    proxied = False

    def __init__(self):
        self.created: list[dict] = []
        self.probes: list[dict] = []
        self.agents = []

    async def her_providers(self):
        return {
            "ok": True,
            "providers": [
                {
                    "name": "vllm-lab",
                    "engine": "openai-compatible-api",
                    "status": "stable",
                    "secret_configured": True,
                    "models": ["qwen"],
                    "default_model": "qwen",
                    "base_url": "http://10.0.0.5:8000/v1",
                }
            ],
            "engines": ["openai-compatible-api", "ollama-api"],
            "reasoning_styles": ["openai_effort", "none"],
        }

    async def her_provider_test(self, payload):
        self.probes.append(dict(payload))
        return {
            "ok": True,
            "reachable": True,
            "verified": True,
            "models": ["qwen-72b"],
            "latency_ms": 12,
        }

    async def her_provider_create(self, payload):
        self.created.append(dict(payload))
        return {
            "ok": True,
            "created": True,
            "provider": {
                "name": payload.get("name"),
                "engine": payload.get("engine"),
                "base_url": payload.get("base_url"),
                "secret_configured": bool(payload.get("api_key")),
            },
        }


def _chat_text(app: HASHITuiApp) -> str:
    return "\n".join(line.text for line in app.query_one(ChatHistory).lines)


def test_redaction_hides_secret_pairs():
    assert "sk-secret" not in redact_secrets("api_key=sk-secret other")
    assert "api_key=***" in redact_secrets("api_key=sk-secret other")
    assert redact_secrets("token=abc123") == "token=***"
    assert redact_secrets("name=vllm engine=ollama") == "name=vllm engine=ollama"


def test_payload_parsing_matches_the_admin_contract():
    positional, options = parse_tokens(
        ["add", "name=vllm", "models=a,b", "model_efforts=a:low|high;b:low"]
    )
    assert positional == ["add"]
    payload = provider_payload(options)
    assert payload["name"] == "vllm"
    assert payload["models"] == ["a", "b"]
    assert payload["model_efforts"] == {"a": ["low", "high"], "b": ["low"]}


@pytest.mark.asyncio
async def test_inline_add_never_echoes_the_key_and_calls_the_admin_api(tmp_path):
    app = _QuietTui(bridge_home=tmp_path, launch_instance_id="HASHI1")
    client = _ProviderClient()
    sent: list[tuple] = []

    async def _record_send(*args, **kwargs):
        sent.append((args, kwargs))

    app._send_message = _record_send
    app.api = client
    async with app.run_test() as pilot:
        await pilot.pause()
        app._known_command_names = [*app._known_command_names, "/config"]
        composer = app.query_one("#chat-input", ChatInput)
        await app._submit_composer(
            composer,
            "/config her add name=vllm-lab engine=openai-compatible-api "
            "base_url=http://10.0.0.5:8000/v1 api_key=sk-secret-value",
        )
        await pilot.pause()
        rendered = _chat_text(app)

    assert "sk-secret-value" not in rendered
    assert not sent, "a provider command must never be sent to an Agent"
    assert client.created, "the admin API must receive the create call"
    assert client.created[0]["api_key"] == "sk-secret-value"
    assert client.created[0]["models"] == ["qwen-72b"]


@pytest.mark.asyncio
async def test_add_without_arguments_opens_the_masked_form(tmp_path):
    app = _QuietTui(bridge_home=tmp_path, launch_instance_id="HASHI1")
    client = _ProviderClient()
    sent: list[tuple] = []

    async def _record_send(*args, **kwargs):
        sent.append((args, kwargs))

    app._send_message = _record_send
    app.api = client
    async with app.run_test() as pilot:
        await pilot.pause()
        app._known_command_names = [*app._known_command_names, "/config"]
        composer = app.query_one("#chat-input", ChatInput)
        await app._submit_composer(composer, "/config her add")
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, HerProviderScreen)
        key_field = screen.query_one("#her-api-key", Input)
        assert key_field.password is True
        screen.query_one("#her-name", Input).value = "vllm-form"
        screen.query_one("#her-engine", Select).value = "openai-compatible-api"
        screen.query_one("#her-base-url", Input).value = "http://10.0.0.7:8000/v1"
        key_field.value = "sk-form-secret"
        worker = screen.submit(verify=True)
        await worker.wait()
        await pilot.pause()
        models_field = screen.query_one("#her-models", Input)
        default_field = screen.query_one("#her-default-model", Input)
        # Discovery fills the form and stops: nothing is written until the
        # operator confirms the selection with Save.
        assert not client.created
        assert models_field.value == "qwen-72b"
        assert default_field.value == "qwen-72b"
        worker = screen.submit(verify=False)
        await worker.wait()
        await pilot.pause()
        rendered = _chat_text(app)

    assert "sk-form-secret" not in rendered
    assert key_field.value == ""
    assert not sent
    assert client.created and client.created[0]["name"] == "vllm-form"
    assert client.created[0]["api_key"] == "sk-form-secret"
    assert client.created[0]["models"] == ["qwen-72b"]
    assert client.created[0]["default_model"] == "qwen-72b"
    assert client.probes[-1]["api_key"] == "sk-form-secret"


@pytest.mark.asyncio
async def test_test_button_fills_the_form_and_writes_nothing(tmp_path):
    app = _QuietTui(bridge_home=tmp_path, launch_instance_id="HASHI1")
    client = _ProviderClient()
    sent: list[tuple] = []

    async def _record_send(*args, **kwargs):
        sent.append((args, kwargs))

    app._send_message = _record_send
    app.api = client
    async with app.run_test() as pilot:
        await pilot.pause()
        app._known_command_names = [*app._known_command_names, "/config"]
        composer = app.query_one("#chat-input", ChatInput)
        await app._submit_composer(composer, "/config her add")
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, HerProviderScreen)
        screen.query_one("#her-name", Input).value = "vllm-test"
        screen.query_one("#her-engine", Select).value = "openai-compatible-api"
        screen.query_one("#her-base-url", Input).value = "http://10.0.0.9:8000/v1"
        worker = screen.probe()
        await worker.wait()
        await pilot.pause()
        assert len(client.probes) == 1
        assert screen.query_one("#her-models", Input).value == "qwen-72b"
        assert screen.query_one("#her-default-model", Input).value == "qwen-72b"
        assert not client.created, "Test must never write a Provider"
        assert isinstance(app.screen, HerProviderScreen), "the form stays open"

    assert not sent


@pytest.mark.asyncio
async def test_bare_config_lists_the_providers(tmp_path):
    app = _QuietTui(bridge_home=tmp_path, launch_instance_id="HASHI1")
    client = _ProviderClient()
    sent: list[tuple] = []

    async def _record_send(*args, **kwargs):
        sent.append((args, kwargs))

    app._send_message = _record_send
    app.api = client
    async with app.run_test() as pilot:
        await pilot.pause()
        app._known_command_names = [*app._known_command_names, "/config"]
        composer = app.query_one("#chat-input", ChatInput)
        await app._submit_composer(composer, "/config")
        await pilot.pause()
        rendered = _chat_text(app)

    assert "HERV3 Providers (1)" in rendered
    assert "vllm-lab" in rendered
    assert not sent, "a bare /config must not be sent to an Agent"
# HASHI-Fingerprint: hfp_0c01e79cc09d48169b44019b5653ad33
