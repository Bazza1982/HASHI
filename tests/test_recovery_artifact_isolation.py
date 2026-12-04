"""One unusable recovery artifact or torn cursor must not block every Agent."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from orchestrator import runtime_handoff
from orchestrator.kernel_process import instance_runtime_dir


def _fingerprint(python: str):
    """Every field compare_runtime_fingerprints() compares, nothing more."""

    fields = {
        "role": "functions",
        "installation_digest": "sha256:installation",
        "implementation": "cpython",
        "python": python,
        "python_minor": "3.12",
        "cache_tag": "cpython-312",
        "platform_abi": "windows",
        "platform": "win32",
        "machine": "AMD64",
        "pointer_bits": 64,
        "executable": "python.exe",
        "environment_prefix": "env",
        "runtime_policy_digest": "sha256:policy",
        "dependency_digest": "sha256:deps",
        "core_source_digest": "sha256:core",
        "core_api": 1,
        "function_api": 1,
        "worker_model": "isolated",
        "worker_protocol": 2,
        "generation_schema": 1,
    }
    return SimpleNamespace(**fields)


def _app(home):
    return SimpleNamespace(
        paths=SimpleNamespace(bridge_home=home),
        runtime_fingerprint=_fingerprint("3.12.13"),
        _shared_committed=True,
        shared_generation_id="shared-test",
        runtimes=[],
        function_workers=SimpleNamespace(_telegram_ingress={}),
    )


def test_a_torn_telegram_cursor_never_blocks_recovery(tmp_path):
    app = _app(tmp_path)
    runtime_handoff.persist(app)
    root = instance_runtime_dir(tmp_path)
    (root / "telegram-offsets.json").write_text('{"alpha": 42', encoding="utf-8")
    # A cursor that parses but is not an object is just as unusable.
    (root / "telegram-bot-offsets.json").write_text("[1, 2]", encoding="utf-8")

    recovered = runtime_handoff.load(app)

    assert recovered["agents"] == []
    assert recovered["telegram_offsets"] == {}
    assert recovered["telegram_bot_offsets"] == {}


def test_a_valid_cursor_still_wins_after_a_torn_one(tmp_path):
    app = _app(tmp_path)
    runtime_handoff.persist(app)
    root = instance_runtime_dir(tmp_path)
    (root / "telegram-offsets.json").write_text('{"alpha": 42', encoding="utf-8")
    assert runtime_handoff.load(app)["telegram_offsets"] == {}

    runtime_handoff.checkpoint_offset(tmp_path, "alpha", 7)

    assert runtime_handoff.load(app)["telegram_offsets"] == {"alpha": 7}


def _generation(value):
    marker = value["marker"]
    return SimpleNamespace(
        manifest=SimpleNamespace(generation_id="sha256:" + marker * 64),
        receipt=SimpleNamespace(runtime=_fingerprint(value["python"])),
    )


def _handoff(home, agents):
    generations = {}
    ids = {}
    for name, marker, python in agents:
        generation_id = "sha256:" + marker * 64
        ids[name] = generation_id
        generations[generation_id] = {
            "generation": {"marker": marker, "python": python},
            "root": str(
                home / "state" / "function_generations" / (marker * 64)
            ),
        }
    return {
        "agents": [name for name, _marker, _python in agents],
        "agent_generations": ids,
        "generations": generations,
    }


def test_only_the_agent_with_an_unusable_artifact_falls_back(
    tmp_path, monkeypatch
):
    import orchestrator.function_worker_supervisor as supervisor

    home = tmp_path / "instance"
    handoff = _handoff(
        home,
        [
            ("good", "a", "3.12.13"),
            ("gone", "b", "3.12.13"),
            ("stale", "c", "3.12.4"),
        ],
    )
    (home / "state" / "function_generations" / ("a" * 64)).mkdir(parents=True)
    (home / "state" / "function_generations" / ("c" * 64)).mkdir(parents=True)
    checked = []

    def verify(root, generation):
        if not root.is_dir():
            raise FileNotFoundError(root)
        checked.append(generation.manifest.generation_id[-4:])

    monkeypatch.setattr(supervisor, "generation_from_dict", _generation)
    monkeypatch.setattr(supervisor, "verify_generation_artifact", verify)

    restored = runtime_handoff.agent_artifacts(_app(home), handoff)

    # The healthy Agent keeps its pinned artifact; the deleted and the stale
    # ones fall back to the current shared generation instead of failing.
    assert set(restored) == {"good"}
    assert restored["good"][1] == (
        home / "state" / "function_generations" / ("a" * 64)
    ).resolve()
    assert checked == ["aaaa"]


def test_an_artifact_outside_the_instance_still_fails_closed(tmp_path, monkeypatch):
    import orchestrator.function_worker_supervisor as supervisor

    home = tmp_path / "instance"
    handoff = _handoff(home, [("good", "a", "3.12.13")])
    handoff["generations"]["sha256:" + "a" * 64]["root"] = str(
        tmp_path / "other-instance"
    )
    monkeypatch.setattr(supervisor, "generation_from_dict", _generation)
    monkeypatch.setattr(supervisor, "verify_generation_artifact", lambda *_: None)

    with pytest.raises(ValueError, match="outside"):
        runtime_handoff.agent_artifacts(_app(home), handoff)


def test_a_missing_generation_mapping_only_drops_that_agent(tmp_path, monkeypatch):
    import orchestrator.function_worker_supervisor as supervisor

    home = tmp_path / "instance"
    handoff = _handoff(
        home,
        [("good", "a", "3.12.13"), ("unmapped", "b", "3.12.13")],
    )
    for marker in ("a", "b"):
        (home / "state" / "function_generations" / (marker * 64)).mkdir(
            parents=True
        )
    del handoff["agent_generations"]["unmapped"]
    monkeypatch.setattr(supervisor, "generation_from_dict", _generation)
    monkeypatch.setattr(supervisor, "verify_generation_artifact", lambda *_: None)

    restored = runtime_handoff.agent_artifacts(_app(home), handoff)

    # The healthy Agent keeps its pinned artifact; the unmapped one falls back
    # to the current generation instead of aborting shared recovery.
    assert set(restored) == {"good"}
    assert restored["good"][0].manifest.generation_id == "sha256:" + "a" * 64
    assert restored["good"][1] == (
        home / "state" / "function_generations" / ("a" * 64)
    ).resolve()
