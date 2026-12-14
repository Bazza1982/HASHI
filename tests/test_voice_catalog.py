from __future__ import annotations

import json
import pathlib
from pathlib import Path

import pytest

from orchestrator.voice_catalog import (
    VoiceCatalog,
    VoiceCatalogError,
    catalog_path_resolver,
    resolve_catalog_path,
)
from orchestrator.voice_synthesizer import VoiceAsset
from orchestrator.voice_manager import VoiceManager
import orchestrator.voice_manager as voice_manager_module


def _write_catalog(path: Path, payload: dict) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _openai_compatible_catalog() -> dict:
    return {
        "version": 1,
        "services": [
            {
                "id": "lan-kokoro",
                "adapter": "openai_compatible",
                "label": "LAN Kokoro",
                "location": "lan",
                "base_url": "http://192.168.10.22:19446/v1",
                "model": "kokoro-82m",
                "audio_format": "wav",
                "style_support": "unsupported",
                "fallbacks": ["edge"],
            }
        ],
        "voices": [
            {
                "id": "lan_amy",
                "service": "lan-kokoro",
                "voice_name": "af_amy",
                "label": "Amy",
                "display_names": {"zh-CN": "艾米"},
                "language": "English",
                "language_labels": {
                    "en": "English (US)",
                    "zh-CN": "美式英语",
                },
                "locale": "en-US",
                "gender": "female",
                "provider_options": {"speed": 1.05},
            }
        ],
    }


def test_instance_catalog_adds_a_compatible_service_without_python_registration(
    tmp_path,
):
    path = tmp_path / "voice_catalog.json"
    _write_catalog(path, _openai_compatible_catalog())

    catalog = VoiceCatalog.load(
        instance_path=path,
        project_root=tmp_path,
        platform="win32",
    )

    assert "lan-kokoro" in catalog.service_ids
    assert catalog.service("lan-kokoro")["adapter"] == "openai_compatible"
    assert catalog.fallbacks("lan-kokoro") == ("edge",)
    assert catalog.presets["lan_amy"] == {
        "provider": "lan-kokoro",
        "voice_name": "af_amy",
        "label": "Amy",
        "display_names": {"zh-CN": "艾米"},
        "language": "English",
        "language_labels": {
            "en": "English (US)",
            "zh-CN": "美式英语",
        },
        "locale": "en-US",
        "gender": "female",
        "provider_options": {"speed": 1.05},
        "other_languages_unsupported": True,
    }


def test_published_instance_catalog_example_is_valid():
    root = Path(__file__).resolve().parents[1]

    catalog = VoiceCatalog.load(
        instance_path=root / "examples" / "voice_catalog.example.json",
        project_root=root,
        platform="win32",
    )

    assert {"lan-kokoro", "cloud-speech"} <= set(catalog.service_ids)
    assert {"lan_amy", "cloud_rachel"} <= set(catalog.presets)


def test_voice_manager_menu_and_selection_use_the_instance_catalog(tmp_path):
    path = tmp_path / "voice_catalog.json"
    _write_catalog(path, _openai_compatible_catalog())
    manager = VoiceManager(
        tmp_path / "workspace",
        tmp_path / "media",
        catalog_path=path,
        project_root=tmp_path,
    )

    rows = {alias: availability for alias, _preset, availability in manager.get_voice_presets()}
    assert rows["lan_amy"] == "ready"
    assert "艾米（美式英语" in manager.voice_preset_menu_label(
        "lan_amy", locale="zh-CN"
    )

    manager.apply_voice_preset("lan_amy")
    state = manager.get_state()
    assert state["provider"] == "lan-kokoro"
    assert state["voice_name"] == "af_amy"
    assert state["provider_options"] == {"speed": 1.05}


def test_voice_manager_refreshes_a_valid_catalog_revision_without_reboot(tmp_path):
    path = tmp_path / "voice_catalog.json"
    payload = _openai_compatible_catalog()
    _write_catalog(path, payload)
    manager = VoiceManager(
        tmp_path / "workspace",
        tmp_path / "media",
        catalog_path=path,
        project_root=tmp_path,
    )

    assert {alias for alias, _preset, _status in manager.get_voice_presets()} >= {
        "lan_amy"
    }
    payload["voices"].append(
        {
            **payload["voices"][0],
            "id": "lan_bella",
            "voice_name": "af_bella",
            "label": "Bella",
        }
    )
    _write_catalog(path, payload)

    assert {alias for alias, _preset, _status in manager.get_voice_presets()} >= {
        "lan_amy",
        "lan_bella",
    }


@pytest.mark.asyncio
async def test_shared_tts_uses_declared_same_node_fallback_and_can_lock_it(
    tmp_path, monkeypatch
):
    path = tmp_path / "voice_catalog.json"
    payload = _openai_compatible_catalog()
    payload["services"][0]["id"] = "compute-premium"
    payload["services"][0]["label"] = "Compute Premium"
    payload["services"][0]["model"] = "premium-voice"
    payload["services"][0]["fallbacks"] = ["compute-kokoro", "edge", "windows"]
    payload["services"].append(
        {
            **payload["services"][0],
            "id": "compute-kokoro",
            "label": "Compute Kokoro",
            "model": "kokoro-82m",
            "fallbacks": ["edge", "windows"],
        }
    )
    payload["voices"][0].update(
        {
            "id": "premium_one",
            "service": "compute-premium",
            "voice_name": "premium-1",
            "language": "Chinese",
            "locale": "zh-CN",
        }
    )
    payload["voices"].append(
        {
            **payload["voices"][0],
            "id": "kokoro_one",
            "service": "compute-kokoro",
            "voice_name": "zf_001",
        }
    )
    _write_catalog(path, payload)
    catalog = VoiceCatalog.load(
        instance_path=path, project_root=tmp_path, platform="win32"
    )
    manager = VoiceManager(
        tmp_path / "workspace",
        tmp_path / "media",
        catalog_path=path,
        project_root=tmp_path,
    )
    built = []

    class Provider:
        def __init__(self, name):
            self.name = name

        async def synthesize(self, **kwargs):
            built.append(self.name)
            if self.name == "compute-premium":
                error = RuntimeError("premium backend unavailable")
                error.code = "tts_provider_unavailable"
                error.retryable = False
                raise error
            output = Path(kwargs["output_dir"]) / f"{self.name}.ogg"
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_bytes(b"OggS-test")
            return VoiceAsset(
                provider=self.name,
                text=kwargs["text"],
                spoken_text=kwargs["text"],
                wav_path=None,
                ogg_path=output,
            )

    monkeypatch.setattr(
        voice_manager_module,
        "build_provider",
        lambda name, **_kwargs: Provider(name),
    )

    first = await manager.synthesize_configured(
        agent_name="call",
        request_id="segment-1",
        text="您好。",
        provider="compute-premium",
        voice_name="premium-1",
        catalog=catalog,
        max_retries=0,
        source_language="zh-CN",
        source_surface="call",
    )
    second = await manager.synthesize_configured(
        agent_name="call",
        request_id="segment-2",
        text="请讲。",
        provider=first.effective_provider,
        voice_name=first.effective_voice_name,
        provider_options=first.effective_provider_options,
        catalog=catalog,
        max_retries=0,
        source_language="zh-CN",
        source_surface="call",
    )

    assert built == ["compute-premium", "compute-kokoro", "compute-kokoro"]
    assert first.asset.fallback_from == "compute-premium"
    assert first.effective_provider == "compute-kokoro"
    assert second.effective_provider == "compute-kokoro"


@pytest.mark.asyncio
async def test_shared_tts_skips_cloud_candidates_outside_the_privacy_boundary(
    tmp_path, monkeypatch
):
    path = tmp_path / "voice_catalog.json"
    payload = _openai_compatible_catalog()
    service = payload["services"][0]
    service.update(
        {
            "id": "cloud-premium",
            "label": "Cloud Premium",
            "location": "cloud",
            "base_url": "https://speech.example/v1",
            "fallbacks": ["edge", "windows"],
        }
    )
    payload["voices"][0].update(
        {"id": "cloud_one", "service": "cloud-premium", "voice_name": "cloud-1"}
    )
    _write_catalog(path, payload)
    catalog = VoiceCatalog.load(
        instance_path=path, project_root=tmp_path, platform="win32"
    )
    manager = VoiceManager(
        tmp_path / "workspace",
        tmp_path / "media",
        catalog_path=path,
        project_root=tmp_path,
    )
    built = []

    class Provider:
        async def synthesize(self, **kwargs):
            output = Path(kwargs["output_dir"]) / "windows.ogg"
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_bytes(b"OggS-test")
            return VoiceAsset(
                provider="windows",
                text=kwargs["text"],
                spoken_text=kwargs["text"],
                wav_path=None,
                ogg_path=output,
            )

    def provider(name, **_kwargs):
        built.append(name)
        return Provider()

    monkeypatch.setattr(voice_manager_module, "build_provider", provider)
    result = await manager.synthesize_configured(
        agent_name="call",
        request_id="private-segment",
        text="隐私通话。",
        provider="cloud-premium",
        voice_name="cloud-1",
        catalog=catalog,
        max_retries=0,
        source_language="zh-CN",
        source_surface="call",
        provider_allowed=lambda _service_id, row: row["location"] != "cloud",
    )

    assert built == ["windows"]
    assert result.effective_provider == "windows"
    assert result.asset.fallback_reason_code == "tts_privacy_blocked"


def test_invalid_instance_catalog_fails_closed_without_rewriting_it(tmp_path):
    path = tmp_path / "voice_catalog.json"
    original = b'{"version":1,"services":['
    path.write_bytes(original)

    with pytest.raises(VoiceCatalogError, match="unreadable"):
        VoiceCatalog.load(instance_path=path, project_root=tmp_path)

    assert path.read_bytes() == original


@pytest.mark.parametrize(
    "mutation, error",
    [
        (lambda payload: payload.update({"unexpected": True}), "unsupported fields"),
        (
            lambda payload: payload["voices"][0].update({"id": "v" * 49}),
            "too long for menu callbacks",
        ),
    ],
)
def test_catalog_rejects_unsafe_schema_without_rewriting_it(
    tmp_path, mutation, error
):
    path = tmp_path / "voice_catalog.json"
    payload = _openai_compatible_catalog()
    mutation(payload)
    _write_catalog(path, payload)
    original = path.read_bytes()

    with pytest.raises(VoiceCatalogError, match=error):
        VoiceCatalog.load(instance_path=path, project_root=tmp_path)

    assert path.read_bytes() == original


def test_new_agent_defaults_to_configured_compute_kokoro(tmp_path):
    path = tmp_path / "voice_catalog.json"
    _write_catalog(
        path,
        {
            "version": 1,
            "services": [
                {
                    "id": "hashi-compute-kokoro",
                    "adapter": "openai_compatible",
                    "label": "Hashi Compute · Kokoro 82M",
                    "location": "lan",
                    "base_url": "http://10.23.45.67:19446/v1",
                    "model": "kokoro-82m",
                    "audio_format": "wav",
                    "style_support": "unsupported",
                }
            ],
            "voices": [
                {
                    "id": "hc_k_zf_001",
                    "service": "hashi-compute-kokoro",
                    "voice_name": "zf_001",
                    "label": "年轻4",
                    "language": "Chinese",
                    "locale": "zh-CN",
                    "gender": "female",
                }
            ],
        },
    )
    manager = VoiceManager(
        tmp_path / "workspace",
        tmp_path / "media",
        catalog_path=path,
        project_root=tmp_path,
    )
    state = manager.get_state()
    assert state["provider"] == "hashi-compute-kokoro"
    assert state["voice_name"] == "zf_001"
    assert state["enabled"] is False


def test_instance_default_voice_is_inherited_without_enabling_automatic_speech(tmp_path):
    path = tmp_path / "voice_catalog.json"
    payload = _openai_compatible_catalog()
    payload["default_voice"] = "lan_amy"
    _write_catalog(path, payload)
    manager = VoiceManager(tmp_path / "future-agent", tmp_path / "media",
                           catalog_path=path, project_root=tmp_path)
    state = manager.get_state()
    assert state["provider"] == "lan-kokoro"
    assert state["voice_name"] == "af_amy"
    assert state["provider_options"] == {"speed": 1.05}
    assert state["enabled"] is False
    assert state["native"]["mode"] == "off"
    assert not manager.state_path.exists()
    manager.set_rate(3)
    assert manager.get_state()["voice_name"] == "af_amy"


def test_saved_voice_selection_and_reply_policy_survive_instance_default(tmp_path):
    path = tmp_path / "voice_catalog.json"
    payload = _openai_compatible_catalog()
    payload["default_voice"] = "lan_amy"
    _write_catalog(path, payload)
    workspace = tmp_path / "existing-agent"
    workspace.mkdir()
    saved = {"provider": "windows", "voice_name": None, "rate": 2,
             "enabled": True, "native": {"mode": "tts", "reply_trigger": "all"}}
    _write_catalog(workspace / "voice_state.json", saved)
    manager = VoiceManager(workspace, tmp_path / "media",
                           catalog_path=path, project_root=tmp_path)
    state = manager.get_state()
    assert state["provider"] == "windows"
    assert state["voice_name"] is None
    assert state["provider_options"] == {}
    assert state["rate"] == 2
    assert state["enabled"] is True
    assert state["native"]["mode"] == "tts"
    assert state["native"]["reply_trigger"] == "all"
    assert json.loads(manager.state_path.read_text()) == saved


@pytest.mark.parametrize("selection", ["missing_voice", 17, {"voice": "lan_amy"}])
def test_instance_default_voice_must_reference_an_available_preset(tmp_path, selection):
    path = tmp_path / "voice_catalog.json"
    payload = _openai_compatible_catalog()
    payload["default_voice"] = selection
    _write_catalog(path, payload)
    with pytest.raises(VoiceCatalogError, match="default voice"):
        VoiceCatalog.load(instance_path=path, project_root=tmp_path)


def test_a_split_deployment_reads_the_catalogue_from_bridge_home(tmp_path):
    """Hub v2: code root is read-only, the instance catalogue lives in bridge_home."""
    code_root = tmp_path / "opt" / "hub" / "hashi"
    code_root.mkdir(parents=True)
    bridge_home = tmp_path / "var" / "lib" / "hub-data" / "hashi"
    bridge_home.mkdir(parents=True)
    example = Path(__file__).resolve().parents[1] / "examples" / "voice_catalog.example.json"
    _write_catalog(bridge_home / "voice_catalog.json", json.loads(example.read_text(encoding="utf-8")))

    path = resolve_catalog_path(bridge_home, code_root)
    assert path == bridge_home / "voice_catalog.json"
    assert path is not None and path.is_file()

    manager = VoiceManager(
        tmp_path / "agent",
        tmp_path / "media",
        catalog_path=path,
        project_root=code_root,
    )
    manager._require_voice_catalog()
    assert manager.voice_catalog.service_ids, "the instance catalogue must load"
    assert not (code_root / "voice_catalog.json").exists()

    # single-root installs keep working: no bridge copy means the code root wins
    (bridge_home / "voice_catalog.json").unlink()
    assert resolve_catalog_path(bridge_home, code_root) == code_root / "voice_catalog.json"
    assert resolve_catalog_path(None, code_root) == code_root / "voice_catalog.json"

    # wiring guard: every place that builds a TTS manager must resolve through
    # the helper instead of hardcoding the (read-only) code root again.
    for relative in (
        "orchestrator/flexible_agent_runtime.py",
        "orchestrator/frontend_call/routes.py",
        "orchestrator/frontend_call/settings.py",
    ):
        source = (Path(__file__).resolve().parents[1] / relative).read_text(encoding="utf-8")
        assert "resolve_catalog_path(" in source, relative
        assert '"voice_catalog.json"' not in source, relative


def test_unsaved_voice_defaults_refresh_when_instance_catalog_changes(tmp_path):
    path = tmp_path / "voice_catalog.json"
    payload = _openai_compatible_catalog()
    _write_catalog(path, payload)
    manager = VoiceManager(tmp_path / "future-agent", tmp_path / "media",
                           catalog_path=path, project_root=tmp_path)
    assert manager.get_state()["provider"] != "lan-kokoro"
    payload["default_voice"] = "lan_amy"
    _write_catalog(path, payload)
    assert manager.get_state()["provider"] == "lan-kokoro"

@pytest.mark.asyncio
async def test_catalog_service_input_limit_bounds_the_actual_speech_request(tmp_path, monkeypatch):
    from orchestrator.tts_providers.openai_compatible import OpenAICompatibleTTSProvider
    path = tmp_path / "voice_catalog.json"
    payload = _openai_compatible_catalog()
    payload["services"][0]["max_input_chars"] = 20
    _write_catalog(path, payload)
    service = VoiceCatalog.load(instance_path=path, project_root=tmp_path).service("lan-kokoro")
    provider = OpenAICompatibleTTSProvider(service_id="lan-kokoro", service=service)
    submitted = {}
    class Submitted(RuntimeError):
        pass
    async def request(body):
        submitted.update(body)
        raise Submitted()
    monkeypatch.setattr(provider, "_request", request)
    with pytest.raises(Submitted):
        await provider.synthesize("Hello world. " * 120, tmp_path, "limit",
                                  voice_name="af_amy", max_chars=1200)
    assert 0 < len(submitted["input"]) <= 20


def _catalog_with_label(label: str) -> dict:
    payload = _openai_compatible_catalog()
    payload["services"][0]["label"] = label
    return payload


def test_the_worker_repicks_the_catalogue_root_when_the_instance_copy_changes(tmp_path):
    bridge_home = tmp_path / "bridge"
    code_root = tmp_path / "code"
    bridge_home.mkdir()
    code_root.mkdir()
    resolving = catalog_path_resolver(bridge_home, code_root)

    manager = VoiceManager(
        tmp_path / "agent",
        tmp_path / "media",
        catalog_path=resolving(),
        catalog_resolver=resolving,
        project_root=code_root,
    )
    # Neither root holds a catalogue yet: the builtin one is in force.
    assert "lan-kokoro" not in manager.voice_catalog.service_ids

    # It appears while the worker is already running.
    _write_catalog(bridge_home / "voice_catalog.json", _catalog_with_label("Bridge Premium"))
    manager.get_state()
    assert manager.voice_catalog.service("lan-kokoro")["label"] == "Bridge Premium"

    # Removing it falls back to the compatibility catalogue, not the builtin one.
    _write_catalog(code_root / "voice_catalog.json", _catalog_with_label("Code Fallback"))
    (bridge_home / "voice_catalog.json").unlink()
    manager.get_state()
    assert manager.voice_catalog.service("lan-kokoro")["label"] == "Code Fallback"


def test_a_broken_bridge_catalogue_still_lets_the_api_start_and_fails_at_the_call_boundary(
    tmp_path,
):
    from types import SimpleNamespace

    from aiohttp import web

    from orchestrator.frontend_call.config import CallConfig
    from orchestrator.frontend_call.contract import CallError
    from orchestrator.frontend_call.routes import register_call_api

    bridge_home = tmp_path / "bridge"
    code_root = tmp_path / "code"
    bridge_home.mkdir()
    code_root.mkdir()
    (bridge_home / "voice_catalog.json").write_text("{ not json", encoding="utf-8")

    api = SimpleNamespace(
        app=web.Application(),
        config_path=bridge_home / "agents.json",
        admin_token="test-token",
        live_voice_manager=SimpleNamespace(),
        global_config=SimpleNamespace(
            bridge_home=str(bridge_home),
            project_root=str(code_root),
            base_media_dir=str(bridge_home / "media"),
        ),
        _is_governed_profile=lambda: False,
        _check_admin_auth=lambda request: False,
        _v1_owner_id=lambda request: "owner",
    )
    register_call_api(api)

    # Startup wrote the initial declaration instead of dying on the bad catalogue.
    assert (bridge_home / "call_profiles.json").is_file()

    config = CallConfig(
        bridge_home / "call_profiles.json",
        catalog_resolver=catalog_path_resolver(bridge_home, code_root),
        project_root=code_root,
    )
    with pytest.raises(CallError) as excinfo:
        config._voice_catalog()
    assert excinfo.value.code == "call_tts_catalog_invalid"


def _catalog_with_every_builtin_disabled(*extra_services: dict, voices: list) -> dict:
    from orchestrator.voice_catalog import DEFAULT_VOICE_CATALOG_PATH

    payload = json.loads(Path(DEFAULT_VOICE_CATALOG_PATH).read_text(encoding="utf-8"))
    for service in payload["services"]:
        service["enabled"] = False
    payload["services"] = list(payload["services"]) + [
        {**service, "enabled": True} for service in extra_services
    ]
    payload["voices"] = voices
    return payload


def _lan_service(service_id: str, voice_name: str) -> dict:
    return {
        "id": service_id,
        "adapter": "openai_compatible",
        "label": service_id,
        "menu_label": service_id,
        "location": "lan",
        "base_url": "http://192.168.10.9:8880/v1",
        "model": "kokoro",
    }


def _lan_voice(service_id: str, voice_id: str) -> dict:
    return {
        "id": voice_id,
        "service": service_id,
        "voice_name": "zf_001",
        "label": voice_id,
        "language": "Chinese",
        "locale": "zh-CN",
        "gender": "female",
    }


def _call_api(bridge_home: Path, code_root: Path):
    from types import SimpleNamespace

    from aiohttp import web

    return SimpleNamespace(
        app=web.Application(),
        config_path=bridge_home / "agents.json",
        admin_token="test-token",
        live_voice_manager=SimpleNamespace(),
        global_config=SimpleNamespace(
            bridge_home=str(bridge_home),
            project_root=str(code_root),
            base_media_dir=str(bridge_home / "media"),
        ),
        _is_governed_profile=lambda: False,
        _check_admin_auth=lambda request: False,
        _v1_owner_id=lambda request: "owner",
    )


def test_a_catalogue_that_disables_every_voice_still_registers_the_call_routes(tmp_path):
    from orchestrator.frontend_call.config import CallConfig
    from orchestrator.frontend_call.contract import CallError
    from orchestrator.frontend_call.routes import register_call_api

    bridge_home = tmp_path / "bridge"
    code_root = tmp_path / "code"
    bridge_home.mkdir()
    code_root.mkdir()
    silent = _catalog_with_every_builtin_disabled(voices=[])
    _write_catalog(bridge_home / "voice_catalog.json", silent)

    # Startup must survive a catalogue that legally offers no voice at all.
    register_call_api(_call_api(bridge_home, code_root))

    written = json.loads((bridge_home / "call_profiles.json").read_text(encoding="utf-8"))
    assert "tts" not in written["default_profile"]
    assert written["enabled"] is True

    config = CallConfig(
        bridge_home / "call_profiles.json",
        voice_catalog_path=bridge_home / "voice_catalog.json",
        project_root=code_root,
    )
    with pytest.raises(CallError) as excinfo:
        config.context("owner", "agent")
    assert excinfo.value.code == "call_tts_catalog_empty"
    assert excinfo.value.status == 503


def test_repairing_the_catalogue_restores_the_bootstrapped_default(tmp_path):
    from orchestrator.frontend_call.config import CallConfig
    from orchestrator.frontend_call.routes import register_call_api

    bridge_home = tmp_path / "bridge"
    code_root = tmp_path / "code"
    bridge_home.mkdir()
    code_root.mkdir()
    broken = bridge_home / "voice_catalog.json"
    broken.write_text("{ not json", encoding="utf-8")

    register_call_api(_call_api(bridge_home, code_root))
    bootstrapped = json.loads(
        (bridge_home / "call_profiles.json").read_text(encoding="utf-8")
    )
    assert bootstrapped["default_profile"]["tts"]["target_id"] == "openrouter-gemini-tts"

    # The operator repairs the catalogue in place: every builtin service stays
    # disabled, two LAN services become available.
    repaired = _catalog_with_every_builtin_disabled(
        _lan_service("lan-kokoro", "zf_001"),
        _lan_service("lan-alt", "zf_002"),
        voices=[_lan_voice("lan-kokoro", "lan_one"), _lan_voice("lan-alt", "alt_one")],
    )
    _write_catalog(broken, repaired)

    config = CallConfig(
        bridge_home / "call_profiles.json",
        voice_catalog_path=broken,
        project_root=code_root,
    )
    profile = config.profile("owner", "agent")
    assert profile["tts"]["target_id"] == "lan-kokoro"
    assert profile["tts"]["voice_id"] == "lan_one"
    assert config.context("owner", "agent")["profile"]["tts"]["target_id"] == "lan-kokoro"

    # The derived default follows the catalogue; the file keeps the bootstrapped
    # value and an explicit choice still wins over the derived default.
    assert (
        json.loads((bridge_home / "call_profiles.json").read_text(encoding="utf-8"))[
            "default_profile"
        ]["tts"]["target_id"]
        == "openrouter-gemini-tts"
    )
    document = json.loads(
        (bridge_home / "call_profiles.json").read_text(encoding="utf-8")
    )
    document["agent_defaults"] = {
        "agent": {
            "stt": {"target_id": "openrouter-whisper", "options": {}},
            "tts": {"target_id": "lan-alt", "voice_id": "alt_one", "options": {}},
            "vision": {"target_id": "openrouter-gemini-vision", "options": {}},
        }
    }
    (bridge_home / "call_profiles.json").write_text(
        json.dumps(document), encoding="utf-8"
    )
    assert config.profile("owner", "agent")["tts"]["target_id"] == "lan-alt"


def _call_config(bridge_home: Path, code_root: Path):
    from orchestrator.frontend_call.config import CallConfig

    return CallConfig(
        bridge_home / "call_profiles.json",
        voice_catalog_path=bridge_home / "voice_catalog.json",
        project_root=code_root,
    )


def test_a_catalogue_that_gains_a_voice_restores_the_bootstrapped_call(tmp_path):
    """An empty-catalogue bootstrap must serve Calls once a voice appears."""

    from aiohttp import web

    from orchestrator.frontend_call.contract import CallError
    from orchestrator.frontend_call.routes import register_call_api

    bridge_home = tmp_path / "bridge"
    code_root = tmp_path / "code"
    (bridge_home / "media").mkdir(parents=True)
    code_root.mkdir()
    _write_catalog(
        bridge_home / "voice_catalog.json",
        _catalog_with_every_builtin_disabled(voices=[]),
    )
    register_call_api(_call_api(bridge_home, code_root))

    declaration_path = bridge_home / "call_profiles.json"
    written = json.loads(declaration_path.read_text(encoding="utf-8"))
    assert "tts" not in written["default_profile"]

    config = _call_config(bridge_home, code_root)
    with pytest.raises(CallError) as excinfo:
        config.context("owner", "agent")
    assert excinfo.value.code == "call_tts_catalog_empty"

    # A LAN speaker comes online while the instance keeps running.
    _write_catalog(
        bridge_home / "voice_catalog.json",
        _catalog_with_every_builtin_disabled(
            _lan_service("lan-kokoro", "zf_001"),
            voices=[_lan_voice("lan-kokoro", "lan_one")],
        ),
    )

    served = config.context("owner", "agent")
    assert served["profile"]["tts"]["target_id"] == "lan-kokoro"
    # The derived default is read-time only: the document keeps the bootstrap.
    assert (
        json.loads(declaration_path.read_text(encoding="utf-8"))["default_profile"]
        == written["default_profile"]
    )


def test_an_explicit_instance_default_is_never_swapped_for_another_service(tmp_path):
    """An administrator's chosen service stays chosen when it disappears."""

    from orchestrator.frontend_call.contract import CallError
    from orchestrator.frontend_call.routes import register_call_api

    bridge_home = tmp_path / "bridge"
    code_root = tmp_path / "code"
    (bridge_home / "media").mkdir(parents=True)
    code_root.mkdir()
    both = _catalog_with_every_builtin_disabled(
        _lan_service("lan-chosen", "zf_001"),
        _lan_service("lan-other", "af_001"),
        voices=[
            _lan_voice("lan-chosen", "chosen_one"),
            _lan_voice("lan-other", "other_one"),
        ],
    )
    _write_catalog(bridge_home / "voice_catalog.json", both)
    register_call_api(_call_api(bridge_home, code_root))

    declaration_path = bridge_home / "call_profiles.json"
    document = json.loads(declaration_path.read_text(encoding="utf-8"))
    document["default_profile"]["tts"] = {
        "target_id": "lan-chosen",
        "voice_id": "chosen_one",
        "options": {},
    }
    declaration_path.write_text(
        json.dumps(document, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    config = _call_config(bridge_home, code_root)
    assert config.context("owner", "agent")["profile"]["tts"]["target_id"] == "lan-chosen"

    # The chosen service is retired while another one stays available.
    _write_catalog(
        bridge_home / "voice_catalog.json",
        _catalog_with_every_builtin_disabled(
            _lan_service("lan-other", "af_001"),
            voices=[_lan_voice("lan-other", "other_one")],
        ),
    )
    with pytest.raises(CallError) as excinfo:
        config.context("owner", "agent")
    assert excinfo.value.code == "call_target_unavailable"
    assert excinfo.value.status == 409
    # The instance default is still the administrator's choice.
    assert (
        json.loads(declaration_path.read_text(encoding="utf-8"))["default_profile"]["tts"][
            "target_id"
        ]
        == "lan-chosen"
    )


def test_saving_one_agent_profile_leaves_the_instance_default_alone(tmp_path):
    """A profile save writes the revision document, never the projection."""

    from orchestrator.frontend_call.contract import CallError
    from orchestrator.frontend_call.routes import register_call_api

    bridge_home = tmp_path / "bridge"
    code_root = tmp_path / "code"
    (bridge_home / "media").mkdir(parents=True)
    code_root.mkdir()
    (bridge_home / "voice_catalog.json").write_text("{ not json", encoding="utf-8")
    register_call_api(_call_api(bridge_home, code_root))

    declaration_path = bridge_home / "call_profiles.json"
    bootstrapped = json.loads(declaration_path.read_text(encoding="utf-8"))[
        "default_profile"
    ]
    assert bootstrapped["tts"]["target_id"] == "openrouter-gemini-tts"

    _write_catalog(
        bridge_home / "voice_catalog.json",
        _catalog_with_every_builtin_disabled(
            _lan_service("lan-kokoro", "zf_001"),
            voices=[_lan_voice("lan-kokoro", "lan_one")],
        ),
    )
    config = _call_config(bridge_home, code_root)
    assert config.context("owner", "agent")["profile"]["tts"]["target_id"] == "lan-kokoro"

    _doc, _targets, _catalog, revision = config._read_bundle()
    config.save(
        "owner",
        "agent",
        revision,
        {
            "stt": {"target_id": "openrouter-whisper", "options": {}},
            "tts": {"target_id": "lan-kokoro", "voice_id": "lan_one", "options": {}},
            "vision": {"target_id": "openrouter-gemini-vision", "options": {}},
        },
    )

    written = json.loads(declaration_path.read_text(encoding="utf-8"))
    assert written["default_profile"] == bootstrapped
    assert written["profiles"]

def test_a_concurrent_save_between_the_reads_is_refused(tmp_path, monkeypatch):
    """The write is checked against the revision this save validated."""

    from orchestrator.frontend_call import config as config_module
    from orchestrator.frontend_call.contract import CallError, digest
    from orchestrator.frontend_call.routes import register_call_api

    bridge_home = tmp_path / "bridge"
    code_root = tmp_path / "code"
    (bridge_home / "media").mkdir(parents=True)
    code_root.mkdir()
    _write_catalog(
        bridge_home / "voice_catalog.json",
        _catalog_with_every_builtin_disabled(
            _lan_service("lan-kokoro", "zf_001"),
            _lan_service("lan-alt", "af_001"),
            voices=[
                _lan_voice("lan-kokoro", "lan_one"),
                _lan_voice("lan-alt", "alt_one"),
            ],
        ),
    )
    register_call_api(_call_api(bridge_home, code_root))

    declaration_path = bridge_home / "call_profiles.json"
    config = _call_config(bridge_home, code_root)
    _doc, _targets, _catalog, revision = config._read_bundle()

    real_read = config_module.read_config_json
    real_write = config_module.write_config_json
    seen = {"reads": 0}

    def racing_read(path):
        # Read #1 validates the caller's revision. The second read inside
        # save() is exactly where a concurrent save of the same Agent lands.
        document = real_read(path)
        seen["reads"] += 1
        if seen["reads"] == 2:
            # Build the racing write from the file itself, not from the
            # ConfigDocument wrapper (it is not JSON-serialisable).
            concurrent = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
            concurrent.setdefault("profiles", {})[digest(["owner", "agent"])] = {
                "stt": {"target_id": "openrouter-whisper", "options": {}},
                "tts": {
                    "target_id": "lan-alt",
                    "voice_id": "alt_one",
                    "options": {},
                },
                "vision": {"target_id": "openrouter-gemini-vision", "options": {}},
            }
            real_write(path, concurrent, expected_revision=document.revision)
            document = real_read(path)
        return document

    monkeypatch.setattr(config_module, "read_config_json", racing_read)

    with pytest.raises(CallError) as excinfo:
        config.save(
            "owner",
            "agent",
            revision,
            {
                "stt": {"target_id": "openrouter-whisper", "options": {}},
                "tts": {
                    "target_id": "lan-kokoro",
                    "voice_id": "lan_one",
                    "options": {},
                },
                "vision": {"target_id": "openrouter-gemini-vision", "options": {}},
            },
        )

    assert excinfo.value.code == "call_configuration_changed"
    assert excinfo.value.status == 409
    # The concurrent selection is the one that survives.
    written = json.loads(declaration_path.read_text(encoding="utf-8"))
    shared = written["profiles"][digest(["owner", "agent"])]
    assert shared["tts"]["target_id"] == "lan-alt"


def test_a_chosen_openrouter_voice_does_not_follow_the_catalogue(tmp_path):
    """Only the exact bootstrapped slot is repaired from the catalogue."""

    from orchestrator.frontend_call.contract import CallError
    from orchestrator.frontend_call.routes import register_call_api

    bridge_home = tmp_path / "bridge"
    code_root = tmp_path / "code"
    (bridge_home / "media").mkdir(parents=True)
    code_root.mkdir()
    (bridge_home / "voice_catalog.json").write_text("{ not json", encoding="utf-8")
    register_call_api(_call_api(bridge_home, code_root))

    declaration_path = bridge_home / "call_profiles.json"
    document = json.loads(declaration_path.read_text(encoding="utf-8"))
    bootstrapped = document["default_profile"]["tts"]
    assert bootstrapped["target_id"] == "openrouter-gemini-tts"
    assert bootstrapped["voice_id"] == "Achernar"
    # The administrator picks another OpenRouter voice of the same target.
    document["default_profile"]["tts"] = {
        "target_id": "openrouter-gemini-tts",
        "voice_id": "Sulafat",
        "options": {},
    }
    declaration_path.write_text(
        json.dumps(document, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    _write_catalog(
        bridge_home / "voice_catalog.json",
        _catalog_with_every_builtin_disabled(
            _lan_service("lan-kokoro", "zf_001"),
            voices=[_lan_voice("lan-kokoro", "lan_one")],
        ),
    )
    config = _call_config(bridge_home, code_root)

    with pytest.raises(CallError) as excinfo:
        config.context("owner", "agent")
    assert excinfo.value.code == "call_target_unavailable"
    assert excinfo.value.status == 409

    written = json.loads(declaration_path.read_text(encoding="utf-8"))
    assert written["default_profile"]["tts"]["voice_id"] == "Sulafat"

def test_the_published_example_keeps_its_explicit_openrouter_default(tmp_path):
    """A copied example is administrator configuration, not a bootstrap remnant."""

    from orchestrator.frontend_call.contract import CallError
    from orchestrator.frontend_call.routes import register_call_api

    bridge_home = tmp_path / "bridge"
    code_root = tmp_path / "code"
    (bridge_home / "media").mkdir(parents=True)
    code_root.mkdir()
    example = (
        Path(__file__).resolve().parents[1]
        / "examples"
        / "call_profiles.openrouter.example.json"
    )
    declaration_path = bridge_home / "call_profiles.json"
    declaration_path.write_bytes(example.read_bytes())

    _write_catalog(
        bridge_home / "voice_catalog.json",
        _catalog_with_every_builtin_disabled(
            _lan_service("lan-kokoro", "zf_001"),
            voices=[_lan_voice("lan-kokoro", "lan_one")],
        ),
    )
    register_call_api(_call_api(bridge_home, code_root))

    config = _call_config(bridge_home, code_root)
    doc, _targets = config.read()
    # The example names the same slot a bootstrap would write; only the marker
    # proves provenance, so an explicit copy is never re-pointed at the LAN box.
    assert doc["default_profile"]["tts"]["target_id"] == "openrouter-gemini-tts"
    assert doc["default_profile"]["tts"]["voice_id"] == "Achernar"
    assert doc.get("bootstrap") is None
    # The boundary reports that explicit service as unavailable instead of
    # quietly serving the LAN voice that happens to be configured.
    with pytest.raises(CallError) as excinfo:
        config.context("owner", "agent")
    assert excinfo.value.code == "call_target_unavailable"
    assert excinfo.value.status == 409
    assert declaration_path.read_bytes() == example.read_bytes()


@pytest.mark.parametrize(
    "marker", ["false", {"tts": "false"}, {"tts": 1}, [True]]
)
def test_a_malformed_bootstrap_marker_is_never_ours(tmp_path, marker):
    """A non-boolean marker must not raise and must not rewrite the default."""

    import json as _json

    from orchestrator.frontend_call.contract import CallError
    from orchestrator.frontend_call.routes import register_call_api

    example = (
        Path(__file__).resolve().parents[1]
        / "examples"
        / "call_profiles.openrouter.example.json"
    )
    # A marker this code never writes: a string has no .get (AttributeError on
    # the old guard) and "false" is truthy, so it would also branch into the
    # replacement below.
    bridge_home = tmp_path / "bridge"
    code_root = tmp_path / "code"
    (bridge_home / "media").mkdir(parents=True)
    code_root.mkdir()
    document = _json.loads(example.read_text(encoding="utf-8"))
    document["bootstrap"] = marker
    declaration_path = bridge_home / "call_profiles.json"
    declaration_path.write_text(
        _json.dumps(document, ensure_ascii=False), encoding="utf-8"
    )
    _write_catalog(
        bridge_home / "voice_catalog.json",
        _catalog_with_every_builtin_disabled(
            _lan_service("lan-kokoro", "zf_001"),
            voices=[_lan_voice("lan-kokoro", "lan_one")],
        ),
    )
    register_call_api(_call_api(bridge_home, code_root))

    config = _call_config(bridge_home, code_root)
    # Reading must not raise: a marker of the wrong shape means "not ours".
    doc, _targets = config.read()
    assert doc["default_profile"]["tts"]["target_id"] == "openrouter-gemini-tts"
    assert doc["default_profile"]["tts"]["voice_id"] == "Achernar"
    with pytest.raises(CallError) as excinfo:
        config.context("owner", "agent")
    assert excinfo.value.code == "call_target_unavailable"
    assert excinfo.value.status == 409
    assert declaration_path.read_text(encoding="utf-8") == _json.dumps(
        document, ensure_ascii=False
    )


def test_a_bootstrapped_declaration_marks_its_own_tts_slot(tmp_path):
    """The repair is gated on a marker, so a real bootstrap still follows."""

    from orchestrator.frontend_call.routes import register_call_api

    bridge_home = tmp_path / "bridge"
    code_root = tmp_path / "code"
    (bridge_home / "media").mkdir(parents=True)
    code_root.mkdir()
    (bridge_home / "voice_catalog.json").write_text("{ not json", encoding="utf-8")

    register_call_api(_call_api(bridge_home, code_root))

    declaration_path = bridge_home / "call_profiles.json"
    written = json.loads(declaration_path.read_text(encoding="utf-8"))
    assert written["default_profile"]["tts"]["target_id"] == "openrouter-gemini-tts"
    assert written.get("bootstrap") == {"tts": True}

    _write_catalog(
        bridge_home / "voice_catalog.json",
        _catalog_with_every_builtin_disabled(
            _lan_service("lan-kokoro", "zf_001"),
            voices=[_lan_voice("lan-kokoro", "lan_one")],
        ),
    )
    served = _call_config(bridge_home, code_root).profile("owner", "agent")
    assert served["tts"]["target_id"] == "lan-kokoro"


def test_managed_voice_catalog_only_displays_configured_gateway(tmp_path, monkeypatch):
    path = tmp_path / "voice_catalog.json"
    config = _openai_compatible_catalog()
    service = config["services"][0]
    service.update(id="compute-kokoro", fallbacks=[], credential_ref="secrets://deepseek-api_key")
    config["voices"][0]["service"] = service["id"]
    _write_catalog(path, config)
    assert "edge" in VoiceCatalog.load(instance_path=path).service_ids
    monkeypatch.setenv("HASHI_HUB_VOICE_ORIGIN", service["base_url"].removesuffix("/v1"))
    catalog = VoiceCatalog.load(instance_path=path)
    assert catalog.service_ids == ("compute-kokoro",)
    assert catalog.voice_ids() == ("lan_amy",)
    service["base_url"] = "http://192.168.10.23:19446/v1"
    _write_catalog(path, config)
    with pytest.raises(VoiceCatalogError):
        VoiceCatalog.load(instance_path=path)
