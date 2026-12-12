"""The granted HERV3 row must name the catalogue Provider id the runtime looks up.

Two failures this covers:

* the creation catalogue keys Providers by configuration name (``ollama``).  The
  adapter engine (``ollama-api``) is a different field; saving it as the
  ``provider_id`` made the runtime report the Provider as no longer configured.
* a template model the catalogue no longer offers would be written to
  ``agents.json`` and rejected on first use, so the Provider default must win.
"""

import pytest

from orchestrator.agent_creation import _prefer_available_provider

ENTRY = {
    "providers": {
        "ollama": {
            "available": True,
            "engine": "ollama-api",
            "default_model": "llama-a",
            "models": ["llama-a", "llama-b"],
        },
        "compute-b": {
            "available": True,
            "engine": "ollama-api",
            "default_model": "llama-b",
            "models": ["llama-b"],
        },
    }
}
PROFILES = {
    "ollama": {"engine": "ollama-api", "base_url": "http://127.0.0.1:11434"},
    "compute-b": {"engine": "ollama-api", "base_url": "http://127.0.0.2:11434"},
}


def _main(provider, model=None):
    row = {"engine": "her-v3", "her_v2": {"main": {"provider": provider}}}
    if model is not None:
        row["her_v2"]["main"]["model"] = model
    return _prefer_available_provider(row, ENTRY, PROFILES)["her_v2"]["main"]


@pytest.mark.parametrize("provider", ["ollama", "compute-b"])
def test_the_original_catalogue_provider_key_is_preserved(provider):
    main = _main(provider, ENTRY["providers"][provider]["default_model"])

    assert main["provider_id"] == provider
    assert main["provider"] == "ollama"


def test_a_retired_template_model_falls_back_to_the_provider_default():
    main = _main("ollama", "retired-llama")

    assert main["provider_id"] == "ollama"
    assert main["model"] == "llama-a"


def test_a_legacy_adapter_only_row_resolves_to_a_catalogue_key():
    main = _main("compute-b", "llama-b")

    assert main["provider_id"] == "compute-b"
    assert main["provider"] == "ollama"
    assert main["model"] == "llama-b"
