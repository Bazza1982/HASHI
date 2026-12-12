"""A legacy template names only the adapter; a custom Provider id must still win.

``team-deepseek`` is a configured Provider whose configuration id says nothing
about its adapter.  A row written before ``provider_id`` existed names
``deepseek-api`` in the adapter field and must resolve to that Provider instead
of falling back to the first catalogue entry, which here is an Ollama Provider.
"""

import pytest

from orchestrator.agent_creation import _prefer_available_provider

ENTRY = {
    "providers": {
        "local-first": {
            "available": True,
            "engine": "ollama-api",
            "default_model": "llama-a",
            "models": ["llama-a"],
        },
        "team-deepseek": {
            "available": True,
            "engine": "deepseek-api",
            "default_model": "ds-chat",
            "models": ["ds-chat", "ds-reason"],
        },
    }
}
PROFILES = {
    "local-first": {"engine": "ollama-api", "base_url": "http://127.0.0.1:11434"},
    "team-deepseek": {"engine": "deepseek-api", "base_url": "https://api.deepseek.com"},
}


def _main(provider, model=None):
    row = {"engine": "her-v3", "her_v2": {"main": {"provider": provider}}}
    if model is not None:
        row["her_v2"]["main"]["model"] = model
    return _prefer_available_provider(row, ENTRY, PROFILES)["her_v2"]["main"]


@pytest.mark.parametrize("declared", ["deepseek-api", "deepseek"])
def test_a_legacy_adapter_resolves_to_the_custom_provider_id(declared):
    main = _main(declared)
    assert main["provider_id"] == "team-deepseek"
    assert main["provider"] != "team-deepseek"
    assert main["model"] == "ds-chat"


def test_a_legacy_adapter_keeps_its_model_when_the_provider_offers_it():
    main = _main("deepseek-api", "ds-reason")
    assert (main["provider_id"], main["model"]) == ("team-deepseek", "ds-reason")


def test_an_unavailable_custom_provider_is_not_chosen():
    entry = {"providers": {name: dict(value) for name, value in ENTRY["providers"].items()}}
    entry["providers"]["team-deepseek"]["available"] = False
    row = {"engine": "her-v3", "her_v2": {"main": {"provider": "deepseek-api"}}}
    main = _prefer_available_provider(row, entry, PROFILES)["her_v2"]["main"]
    assert main["provider_id"] == "local-first"
    assert main["model"] == "llama-a"


def test_an_explicit_provider_id_still_wins_over_the_first_entry():
    row = {"engine": "her-v3", "her_v2": {"main": {"provider": "ollama-api", "provider_id": "team-deepseek"}}}
    main = _prefer_available_provider(row, ENTRY, PROFILES)["her_v2"]["main"]
    assert (main["provider_id"], main["model"]) == ("team-deepseek", "ds-chat")
