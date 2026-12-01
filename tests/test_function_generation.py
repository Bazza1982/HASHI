from __future__ import annotations

import dataclasses
import json
import os
import re
import subprocess
import sys
import threading
import types
from pathlib import Path

import pytest

import orchestrator.function_generation as function_generation
from orchestrator.runtime_contract import RuntimeFingerprint, enforce_runtime_contract
from orchestrator.function_generation import (
    CandidateProbeReceipt,
    FUNCTION_GENERATION_ENTRYPOINTS,
    FUNCTION_GENERATION_SCHEMA_VERSION,
    FunctionGenerationError,
    SourceManifest,
    build_source_manifest,
    candidate_import_guard,
    probe_function_generation,
    run_candidate_probe,
    verify_source_manifest,
)

ROOT = Path(__file__).resolve().parents[1]


def _git(root: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", "-C", str(root), *args],
        check=True,
        text=True,
        capture_output=True,
    )
    return completed.stdout.strip()


def _commit_all(root: Path) -> str:
    _git(root, "init", "-q")
    _git(root, "add", "--all")
    _git(
        root,
        "-c",
        "user.name=HASHI Test",
        "-c",
        "user.email=hashi-test@example.invalid",
        "commit",
        "-q",
        "-m",
        "test fixture",
    )
    return _git(root, "rev-parse", "HEAD")


def _source_module(name: str, source: Path) -> types.ModuleType:
    module = types.ModuleType(name)
    module.__file__ = str(source)
    return module


def test_manifest_covers_lazy_imports_and_orders_provider_first(tmp_path):
    package = tmp_path / "orchestrator"
    package.mkdir()
    provider = package / "generation_provider.py"
    consumer = package / "generation_consumer.py"
    lazy = package / "generation_lazy.py"
    provider.write_text("VALUE = 42\n", encoding="utf-8")
    consumer.write_text(
        "from orchestrator.generation_provider import VALUE\n"
        "def later():\n"
        "    from orchestrator.generation_lazy import LAZY\n"
        "    return LAZY\n",
        encoding="utf-8",
    )
    lazy.write_text("LAZY = 7\n", encoding="utf-8")
    modules = {
        "orchestrator.generation_consumer": _source_module(
            "orchestrator.generation_consumer", consumer
        )
    }

    manifest = build_source_manifest(
        ("orchestrator.generation_consumer",),
        code_root=tmp_path,
        modules=modules,
    )

    assert set(manifest.module_names) == {
        "orchestrator.generation_provider",
        "orchestrator.generation_consumer",
        "orchestrator.generation_lazy",
    }
    assert manifest.module_names.index("orchestrator.generation_provider") < (
        manifest.module_names.index("orchestrator.generation_consumer")
    )
    assert re.fullmatch(r"sha256:[0-9a-f]{64}", manifest.generation_id)


def test_manifest_rejects_invalid_source_before_worker_staging(tmp_path):
    package = tmp_path / "orchestrator"
    package.mkdir()
    source = package / "generation_broken.py"
    source.write_text("def broken(:\n    pass\n", encoding="utf-8")

    with pytest.raises(FunctionGenerationError, match="does not compile"):
        build_source_manifest(
            ["orchestrator.generation_broken"],
            code_root=tmp_path,
        )


def test_static_asset_is_content_addressed_and_runtime_output_is_excluded(tmp_path):
    package = tmp_path / "orchestrator"
    package.mkdir()
    (package / "generation_demo.py").write_text("VALUE = 1\n", encoding="utf-8")
    asset = package / "prompt_assets" / "system.txt"
    asset.parent.mkdir()
    asset.write_text("first", encoding="utf-8")
    run_output = tmp_path / "flow" / "runs" / "run-1" / "state.json"
    run_output.parent.mkdir(parents=True)
    run_output.write_text('{"mutable": true}', encoding="utf-8")

    first = build_source_manifest(
        ["orchestrator.generation_demo"],
        code_root=tmp_path,
    )
    run_output.write_text('{"mutable": false}', encoding="utf-8")
    unchanged = build_source_manifest(
        ["orchestrator.generation_demo"],
        code_root=tmp_path,
    )
    asset.write_text("second", encoding="utf-8")
    changed = build_source_manifest(
        ["orchestrator.generation_demo"],
        code_root=tmp_path,
    )

    assert first == unchanged
    assert first.generation_id != changed.generation_id
    assert [item.relative_path for item in first.assets] == [
        "orchestrator/prompt_assets/system.txt"
    ]


@pytest.mark.parametrize("changed", ["source", "asset"])
def test_verified_manifest_rejects_any_generation_byte_change(tmp_path, changed):
    package = tmp_path / "orchestrator"
    package.mkdir()
    source = package / "generation_changed.py"
    source.write_text("VALUE = 1\n", encoding="utf-8")
    asset = package / "data.json"
    asset.write_text("{}", encoding="utf-8")
    manifest = build_source_manifest(
        ["orchestrator.generation_changed"],
        code_root=tmp_path,
    )
    if changed == "source":
        source.write_text("VALUE = 2\n", encoding="utf-8")
    else:
        asset.write_text('{"changed": true}', encoding="utf-8")

    with pytest.raises(FunctionGenerationError, match="source or asset changed"):
        verify_source_manifest(manifest, code_root=tmp_path)
    with pytest.raises(FunctionGenerationError, match="source or asset changed"):
        function_generation.verify_qualified_manifest_bytes(manifest, code_root=tmp_path)


def test_serialized_manifest_requires_current_schema(tmp_path):
    package = tmp_path / "orchestrator"
    package.mkdir()
    (package / "generation_demo.py").write_text("VALUE = 1\n", encoding="utf-8")
    manifest = build_source_manifest(
        ["orchestrator.generation_demo"],
        code_root=tmp_path,
    )

    assert SourceManifest.from_mapping(manifest.to_dict()) == manifest
    invalid = manifest.to_dict()
    invalid["schema_version"] = FUNCTION_GENERATION_SCHEMA_VERSION + 1
    with pytest.raises(FunctionGenerationError, match="schema"):
        SourceManifest.from_mapping(invalid)


def test_manifest_commit_gate_blocks_required_source_not_optional_files(tmp_path):
    package = tmp_path / "orchestrator"
    package.mkdir()
    source = package / "generation_demo.py"
    source.write_text("VALUE = 1\n", encoding="utf-8")
    asset = package / "generation.json"
    asset.write_text("{}\n", encoding="utf-8")
    unrelated = tmp_path / "notes.md"
    unrelated.write_text("first\n", encoding="utf-8")
    expected_commit = _commit_all(tmp_path)
    manifest = build_source_manifest(
        ["orchestrator.generation_demo"],
        code_root=tmp_path,
    )

    assert function_generation.verify_manifest_source_commit(
        manifest,
        code_root=tmp_path,
    ) == expected_commit

    unrelated.write_text("uncommitted but unrelated\n", encoding="utf-8")
    assert function_generation.verify_manifest_source_commit(
        manifest,
        code_root=tmp_path,
    ) == expected_commit

    source.write_text("VALUE = 2\n", encoding="utf-8")
    with pytest.raises(FunctionGenerationError, match="not committed"):
        function_generation.verify_manifest_source_commit(
            manifest,
            code_root=tmp_path,
        )

    source.write_text("VALUE = 1\n", encoding="utf-8")
    added_asset = package / "untracked.json"
    added_asset.write_text("{}\n", encoding="utf-8")
    asset.write_text('{"local": true}\n', encoding="utf-8")
    expanded = build_source_manifest(
        ["orchestrator.generation_demo"],
        code_root=tmp_path,
    )
    assert added_asset.relative_to(tmp_path).as_posix() not in {
        item.relative_path for item in expanded.assets
    }
    assert asset.relative_to(tmp_path).as_posix() not in {
        item.relative_path for item in expanded.assets
    }
    assert function_generation.verify_manifest_source_commit(
        expanded,
        code_root=tmp_path,
    ) == expected_commit


def test_manifest_commit_gate_uses_head_without_enumerating_unrelated_local_trees(tmp_path, monkeypatch):
    package = tmp_path / "orchestrator"
    package.mkdir()
    source = package / "generation_demo.py"
    source.write_text("VALUE = 1\n", encoding="utf-8")
    expected = _commit_all(tmp_path)
    manifest = build_source_manifest(["orchestrator.generation_demo"], code_root=tmp_path)
    (tmp_path / "unrelated-local-fixture").mkdir()
    (tmp_path / "unrelated-local-fixture" / "notes.txt").write_text("local material", encoding="utf-8")
    original = function_generation._git_output

    def bounded_git(root, *args):
        if "--others" in args:
            raise FunctionGenerationError("unrelated local tree enumeration timed out")
        return original(root, *args)

    monkeypatch.setattr(function_generation, "_git_output", bounded_git)
    assert function_generation.verify_manifest_source_commit(manifest, code_root=tmp_path) == expected
    new_source = package / "unpublished.py"
    new_source.write_text("VALUE = 2\n", encoding="utf-8")
    expanded = build_source_manifest(["orchestrator.unpublished"], code_root=tmp_path)
    with pytest.raises(FunctionGenerationError, match="not committed"):
        function_generation.verify_manifest_source_commit(expanded, code_root=tmp_path)


def test_manifest_skips_optional_assets_inside_ignored_nested_repository(tmp_path):
    package = tmp_path / "orchestrator"
    package.mkdir()
    source = package / "generation_demo.py"
    source.write_text("VALUE = 1\n", encoding="utf-8")
    (tmp_path / ".gitignore").write_text(
        "/exp/*/\n!/exp/examples/\n",
        encoding="utf-8",
    )
    instance_asset = tmp_path / "exp" / "aptenra" / "aptenra_debug" / "EXP.md"
    instance_asset.parent.mkdir(parents=True)
    instance_asset.write_text("local experiment material\n", encoding="utf-8")
    _git(instance_asset.parent, "init", "-q")
    expected_commit = _commit_all(tmp_path)

    manifest = build_source_manifest(
        ["orchestrator.generation_demo"],
        code_root=tmp_path,
    )

    assert instance_asset.relative_to(tmp_path).as_posix() not in {
        asset.relative_path for asset in manifest.assets
    }
    assert function_generation.verify_manifest_source_commit(
        manifest,
        code_root=tmp_path,
    ) == expected_commit


def test_bridge_memory_import_is_pure_and_runtime_emits_one_bge_summary():
    script = """
import importlib
import logging
from orchestrator.function_generation import candidate_import_guard

logging.basicConfig(level=logging.INFO)
with candidate_import_guard():
    memory = importlib.import_module("orchestrator.bridge_memory")

for _ in range(4):
    memory._report_encoder_unavailable(ModuleNotFoundError(name="numpy"), "test-workspace")
"""
    completed = subprocess.run(
        [sys.executable, "-B", "-c", script],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stderr.count("Semantic vector memory encoder unavailable;") == 1
    assert completed.stderr.count("Semantic vector memory fallback alerts suppressed") == 1
    assert "suppressed=3 alert_shapes=1" in completed.stderr


def test_candidate_import_guard_blocks_probe_side_effects_but_not_live_thread(tmp_path):
    probe_output = tmp_path / "probe.txt"
    live_output = tmp_path / "live.txt"
    begin = threading.Event()
    complete = threading.Event()

    def live_writer():
        begin.wait(timeout=5)
        live_output.write_text("old Worker stayed live", encoding="utf-8")
        complete.set()

    thread = threading.Thread(target=live_writer)
    thread.start()
    try:
        with candidate_import_guard():
            begin.set()
            assert complete.wait(timeout=5)
            with pytest.raises(FunctionGenerationError, match="import-pure"):
                probe_output.write_text("forbidden", encoding="utf-8")
            with pytest.raises(FunctionGenerationError, match="process"):
                subprocess.run([sys.executable, "--version"], check=False)
    finally:
        thread.join(timeout=5)

    assert not probe_output.exists()
    assert live_output.read_text(encoding="utf-8") == "old Worker stayed live"


def test_function_generation_has_explicit_cold_core_entrypoints():
    assert {
        "orchestrator.flexible_agent_runtime",
        "orchestrator.admin_local_testing",
        "tools.registry",
        "transports.whatsapp",
        "remote.main",
    } <= set(FUNCTION_GENERATION_ENTRYPOINTS)
    assert "adapters.registry" not in FUNCTION_GENERATION_ENTRYPOINTS
    assert "orchestrator.telegram_delivery_failover" not in (
        FUNCTION_GENERATION_ENTRYPOINTS
    )


def test_agent_worker_generation_does_not_require_broad_lifecycle_assets(tmp_path):
    package = tmp_path / "orchestrator"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "runtime_app.py").write_text("VALUE = 1\n", encoding="utf-8")

    manifest = build_source_manifest(
        ["orchestrator.runtime_app"],
        code_root=tmp_path,
    )

    assert manifest.module_names == ("orchestrator.runtime_app",)
    assert manifest.assets == ()


def test_whole_function_generation_requires_lifecycle_assets(tmp_path):
    package = tmp_path / "orchestrator"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "runtime_app.py").write_text("VALUE = 1\n", encoding="utf-8")
    remote = tmp_path / "remote"
    remote.mkdir()
    (remote / "__init__.py").write_text("", encoding="utf-8")
    (remote / "main.py").write_text("VALUE = 1\n", encoding="utf-8")

    with pytest.raises(
        FunctionGenerationError,
        match="Required Function lifecycle asset is missing: bin/bridge-u.bat",
    ):
        build_source_manifest(
            ["orchestrator.runtime_app", "remote.main"],
            code_root=tmp_path,
        )


def test_default_hot_probe_uses_release_roots_with_existing_agent_config(monkeypatch, tmp_path):
    workspace = tmp_path / "workspaces" / "rika"
    workspace.mkdir(parents=True)
    config = tmp_path / "agents.json"
    config.write_text(
        json.dumps({"agents": [{"workspace_dir": "workspaces/rika"}]}),
        encoding="utf-8",
    )
    observers = workspace / "post_turn_observers.json"
    previous = json.dumps({"observers": [
        "orchestrator.anatta.post_turn_observer:build_post_turn_observer",
        {"factory": "orchestrator.removed_observer:build", "enabled": True},
    ]})
    observers.write_text(previous, encoding="utf-8")

    def reject_live_module_discovery(*_args, **_kwargs):
        raise AssertionError("Core live modules must not seed a Function generation")

    monkeypatch.setattr(
        "orchestrator.function_generation.discover_loaded_function_modules",
        reject_live_module_discovery,
    )
    seen = {}

    def probe_runner(
        *,
        code_root,
        module_names,
        expected_runtime,
        expected_manifest=None,
        expected_dependencies=None,
    ):
        seen["module_names"] = tuple(module_names)
        manifest = build_source_manifest(module_names, code_root=code_root)
        return CandidateProbeReceipt(
            generation_id=manifest.generation_id,
            module_names=manifest.module_names,
            runtime=expected_runtime,
            probe_pid=os.getpid(),
            source_commit=function_generation.verify_manifest_source_commit(
                manifest,
                code_root=code_root,
            ),
        )

    kernel = types.SimpleNamespace(
        paths=types.SimpleNamespace(code_root=ROOT, config_path=config, bridge_home=tmp_path),
        runtime_fingerprint=enforce_runtime_contract(ROOT),
    )
    verified = probe_function_generation(kernel, probe_runner=probe_runner)

    assert set(FUNCTION_GENERATION_ENTRYPOINTS) <= set(seen["module_names"])
    assert "orchestrator.memory_plus_mode" in verified.manifest.module_names
    retired_mode_modules = {
        "orchestrator.wrapper_mode",
        "orchestrator.runtime_wrapper",
        "orchestrator.audit_mode",
        "orchestrator.runtime_audit",
        "orchestrator.dual_brain_mode",
    }
    assert not (retired_mode_modules & set(verified.manifest.module_names))
    assert "orchestrator.anatta.post_turn_observer" not in verified.manifest.module_names
    assert observers.read_text(encoding="utf-8") == previous
    assert "orchestrator.workbench_api" in verified.manifest.module_names


def test_new_generation_reuses_probe_receipt_without_core_side_rehash(
    tmp_path,
    monkeypatch,
):
    """An unchanged probe closure must cost Core exactly one parse and no rehash.

    The fixture answers the production entry point that builds the initial
    manifest (``build_source_manifest_with_dependencies``), so the probe receipt
    matches what Core actually built. A Core-side re-parse of the same closure
    would show up in ``legacy_manifest`` and push the build count past one.
    """

    code_root = tmp_path / "code"
    (code_root / "orchestrator").mkdir(parents=True)
    (code_root / "orchestrator" / "demo.py").write_text("VALUE = 1\n", encoding="utf-8")
    manifest_builder = function_generation.build_source_manifest_with_dependencies
    manifest, dependencies = manifest_builder(("orchestrator.demo",), code_root=code_root)
    assert manifest.module_names == ("orchestrator.demo",)
    runtime = enforce_runtime_contract(ROOT)
    counts = {"manifest": 0, "legacy_manifest": 0, "commit": 0, "bytes": 0, "verify": 0}
    stages = []
    handoff: dict[str, object] = {}

    def build(*_args, **_kwargs):
        counts["manifest"] += 1
        return manifest, dependencies

    def legacy_build(*_args, **_kwargs):
        counts["legacy_manifest"] += 1
        return manifest

    def commit(*_args, **_kwargs):
        counts["commit"] += 1
        return "f" * 40

    def bytes_check(*_args, **_kwargs):
        counts["bytes"] += 1

    def repeated_verify(self, _expected_runtime):
        counts["verify"] += 1

    monkeypatch.setattr(
        function_generation, "build_source_manifest_with_dependencies", build
    )
    monkeypatch.setattr(function_generation, "build_source_manifest", legacy_build)
    monkeypatch.setattr(function_generation, "verify_manifest_source_commit", commit)
    monkeypatch.setattr(
        function_generation,
        "verify_qualified_manifest_bytes",
        bytes_check,
    )
    monkeypatch.setattr(
        function_generation.VerifiedFunctionGeneration,
        "verify_qualified_source",
        repeated_verify,
    )

    receipt = CandidateProbeReceipt(
        generation_id=manifest.generation_id,
        module_names=manifest.module_names,
        runtime=runtime,
        probe_pid=123,
        source_commit="f" * 40,
    )
    kernel = types.SimpleNamespace(
        paths=types.SimpleNamespace(code_root=code_root),
        runtime_fingerprint=runtime,
    )

    def probe_runner(**kwargs):
        handoff.update(kwargs)
        return receipt

    generation = probe_function_generation(
        kernel,
        probe_runner=probe_runner,
        timing_callback=lambda name, _elapsed_ms: stages.append(name),
    )

    assert generation.manifest is manifest
    assert counts == {
        "manifest": 1,
        "legacy_manifest": 0,
        "commit": 2,
        "bytes": 0,
        "verify": 0,
    }
    # The probe is handed the manifest and the graph that ordered it, so it can
    # re-verify bytes instead of parsing the closure again.
    assert handoff["expected_manifest"] is manifest
    assert handoff["expected_dependencies"] == dependencies
    assert set(handoff["module_names"]) == set(manifest.module_names)
    assert "final_manifest" not in stages
    assert "final_manifest_bytes" not in stages
    assert "generation_verify" not in stages


def test_cache_seal_rebinds_equivalent_bytes_to_the_current_source_commit(
    monkeypatch,
):
    runtime = enforce_runtime_contract(ROOT)
    manifest = SourceManifest(
        generation_id="sha256:" + "a" * 64,
        entries=(),
    )
    generation = function_generation.VerifiedFunctionGeneration(
        code_root=ROOT,
        manifest=manifest,
        receipt=CandidateProbeReceipt(
            generation_id=manifest.generation_id,
            module_names=manifest.module_names,
            runtime=runtime,
            probe_pid=123,
            source_commit="a" * 40,
        ),
    )
    byte_checks = []

    monkeypatch.setattr(function_generation, "load_runtime_policy", lambda _root: object())
    monkeypatch.setattr(
        function_generation,
        "cached_current_runtime_fingerprint",
        lambda *_args, **_kwargs: runtime,
    )
    monkeypatch.setattr(
        function_generation,
        "compare_function_candidate_runtime",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        function_generation,
        "verify_manifest_source_commit",
        lambda *_args, **_kwargs: "b" * 40,
    )
    monkeypatch.setattr(
        function_generation,
        "verify_qualified_manifest_bytes",
        lambda *args, **kwargs: byte_checks.append((args, kwargs)),
    )

    refreshed = generation.refresh_qualification_seal(runtime)

    assert refreshed is not generation
    assert refreshed.manifest is generation.manifest
    assert refreshed.receipt.source_commit == "b" * 40
    assert refreshed.receipt.generation_id == generation.receipt.generation_id
    assert len(byte_checks) == 1


def test_cache_seal_never_rebinds_changed_function_bytes(monkeypatch):
    runtime = enforce_runtime_contract(ROOT)
    manifest = SourceManifest(
        generation_id="sha256:" + "a" * 64,
        entries=(),
    )
    generation = function_generation.VerifiedFunctionGeneration(
        code_root=ROOT,
        manifest=manifest,
        receipt=CandidateProbeReceipt(
            generation_id=manifest.generation_id,
            module_names=manifest.module_names,
            runtime=runtime,
            probe_pid=123,
            source_commit="a" * 40,
        ),
    )

    monkeypatch.setattr(function_generation, "load_runtime_policy", lambda _root: object())
    monkeypatch.setattr(
        function_generation,
        "cached_current_runtime_fingerprint",
        lambda *_args, **_kwargs: runtime,
    )
    monkeypatch.setattr(
        function_generation,
        "compare_function_candidate_runtime",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        function_generation,
        "verify_manifest_source_commit",
        lambda *_args, **_kwargs: "b" * 40,
    )

    def reject_changed_bytes(*_args, **_kwargs):
        raise FunctionGenerationError("qualified Function source or asset changed")

    monkeypatch.setattr(
        function_generation,
        "verify_qualified_manifest_bytes",
        reject_changed_bytes,
    )

    with pytest.raises(FunctionGenerationError, match="source or asset changed"):
        generation.refresh_qualification_seal(runtime)


def test_in_process_generation_commit_api_is_retired():
    import orchestrator.function_generation as generation

    assert not hasattr(generation, "PreparedFunctionGeneration")
    assert not hasattr(generation, "prepare_function_generation")


def test_isolated_probe_allows_unrelated_dependency_environment_drift():
    incompatible = dataclasses.replace(
        enforce_runtime_contract(ROOT),
        dependency_digest="sha256:" + "0" * 64,
    )

    # An empty module list still validates and stages the full Function contract.
    # Use the product's bounded preparation deadline for this compatibility check.
    receipt = run_candidate_probe(
        code_root=ROOT,
        module_names=(),
        expected_runtime=incompatible,
    )

    assert receipt.runtime.dependency_digest != incompatible.dependency_digest


def test_candidate_runtime_rejects_locked_dependency_drift(monkeypatch):
    runtime = enforce_runtime_contract(ROOT)

    def reject_locked_dependencies(*_args, **_kwargs):
        raise RuntimeError("locked dependency mismatch")

    monkeypatch.setattr(
        function_generation,
        "validate_standard_dependencies",
        reject_locked_dependencies,
    )

    with pytest.raises(RuntimeError, match="locked dependency mismatch"):
        function_generation.compare_function_candidate_runtime(
            runtime,
            runtime,
            code_root=ROOT,
        )


def test_candidate_runtime_still_rejects_hard_runtime_drift():
    runtime = enforce_runtime_contract(ROOT)
    incompatible = dataclasses.replace(runtime, function_api=runtime.function_api + 1)

    with pytest.raises(Exception, match="function_api"):
        function_generation.compare_function_candidate_runtime(
            runtime,
            incompatible,
            code_root=ROOT,
        )


def test_generation_assets_do_not_include_local_runtime_state():
    manifest = build_source_manifest(
        ["orchestrator.flexible_agent_runtime"],
        code_root=ROOT,
    )

    assert manifest.assets
    assert all(not item.relative_path.startswith("flow/runs/") for item in manifest.assets)
    assert all("state/function_generations" not in item.relative_path for item in manifest.assets)
    assert os.path.isabs(str(ROOT))


def test_function_generation_packages_the_whole_hal_package():
    # Regression: hal/ was absent from FUNCTION_MODULE_PREFIXES, so the
    # generation artifact shipped no hal code and every /api/v1/hal/* route
    # vanished with an ImportError at Worker start.
    assert "hal.service" in FUNCTION_GENERATION_ENTRYPOINTS

    manifest = build_source_manifest(["hal.service"], code_root=ROOT)

    assert {
        "hal",
        "hal.service",
        "hal.language",
        "hal.runtime",
        "hal.store",
        "hal.dispatch",
        "hal.event_source",
    } <= set(manifest.module_names)
    assert {
        "hal/__init__.py",
        "hal/service.py",
        "hal/language.py",
        "hal/runtime.py",
        "hal/store.py",
        "hal/dispatch.py",
        "hal/event_source.py",
    } <= {entry.relative_path for entry in manifest.entries}
# HASHI-Fingerprint: hfp_83e0dd4acaae478eb886d8456518344f


def _runtime_for_tests():
    from orchestrator.runtime_contract import (
        current_runtime_fingerprint,
        load_runtime_policy,
    )

    return current_runtime_fingerprint(load_runtime_policy(ROOT), code_root=ROOT)


def test_expanded_probe_closure_skips_the_third_ast_pass_and_verifies_bytes(
    tmp_path,
    monkeypatch,
):
    """A wider probe closure must not cost Core a third full manifest build."""

    code_root = tmp_path / "code"
    (code_root / "orchestrator").mkdir(parents=True)
    (code_root / "orchestrator" / "demo.py").write_text("VALUE = 1\n", encoding="utf-8")
    (code_root / "orchestrator" / "extra.py").write_text("EXTRA = 1\n", encoding="utf-8")
    initial = build_source_manifest(("orchestrator.demo",), code_root=code_root)
    expanded = build_source_manifest(
        ("orchestrator.demo", "orchestrator.extra"), code_root=code_root
    )
    assert set(expanded.module_names) != set(initial.module_names)

    builds = []

    def counting(*_args, **_kwargs):
        builds.append(1)
        return initial, {}

    monkeypatch.setattr(
        function_generation, "build_source_manifest_with_dependencies", counting
    )
    monkeypatch.setattr(
        function_generation, "verify_manifest_source_commit", lambda *_a, **_k: "f" * 40
    )
    runtime = _runtime_for_tests()
    stages = []
    generation = probe_function_generation(
        types.SimpleNamespace(
            paths=types.SimpleNamespace(code_root=code_root),
            runtime_fingerprint=runtime,
        ),
        probe_runner=lambda **_kwargs: CandidateProbeReceipt(
            generation_id=expanded.generation_id,
            module_names=expanded.module_names,
            runtime=runtime,
            probe_pid=1,
            source_commit="f" * 40,
            manifest=expanded,
        ),
        timing_callback=lambda name, _elapsed: stages.append(name),
    )

    assert builds == [1]
    assert "final_manifest" not in stages
    assert "final_manifest_bytes" in stages
    assert generation.manifest == expanded
    assert generation.manifest.generation_id == expanded.generation_id


def test_expanded_probe_closure_still_rejects_drifted_source_bytes(tmp_path):
    code_root = tmp_path / "code"
    (code_root / "orchestrator").mkdir(parents=True)
    module = code_root / "orchestrator" / "demo.py"
    module.write_text("VALUE = 1\n", encoding="utf-8")
    manifest = build_source_manifest(("orchestrator.demo",), code_root=code_root)
    module.write_text("VALUE = 2\n", encoding="utf-8")

    with pytest.raises(FunctionGenerationError, match="changed after verification"):
        function_generation.adopt_expanded_probe_closure(
            manifest, code_root=code_root
        )


def _stub_runtime_fingerprint() -> RuntimeFingerprint:
    """Build a fingerprint without validating the installed dependency set."""

    return RuntimeFingerprint(
        implementation="cpython",
        python="3.12.0",
        python_minor="3.12",
        cache_tag="cpython-312",
        platform_abi="cp312",
        platform="test",
        machine="AMD64",
        pointer_bits=64,
        executable="python.exe",
        environment_prefix="environment",
        runtime_policy_digest="sha256:" + "1" * 64,
        dependency_digest="sha256:" + "2" * 64,
        core_source_digest="sha256:" + "3" * 64,
        core_api=1,
        function_api=1,
        worker_model="test-worker",
        worker_protocol=1,
        generation_schema=FUNCTION_GENERATION_SCHEMA_VERSION,
    )


def _count_full_manifest_builds(monkeypatch):
    """Record every closure parse, as ``(seeds, parsed module count)``.

    The closure is parsed through ``_collect_source_closure``; counting it
    (rather than the public wrapper) proves no module is parsed twice, whether
    the parse happened in Core or inside the isolated probe.
    """

    builds: list[tuple[tuple[str, ...], int]] = []
    real_collect = function_generation._collect_source_closure

    def counting(module_names, **kwargs):
        seeds = tuple(module_names)
        entries, dependencies, visited = real_collect(seeds, **kwargs)
        builds.append((seeds, len(entries)))
        return entries, dependencies, visited

    monkeypatch.setattr(function_generation, "_collect_source_closure", counting)
    return builds


def _stub_probe_process(monkeypatch, *, loaded_modules):
    """Keep the real manifest decision path and stub only process plumbing."""

    discover = (
        loaded_modules
        if callable(loaded_modules)
        else (lambda _modules=tuple(loaded_modules): tuple(_modules))
    )
    monkeypatch.setattr(function_generation, "load_runtime_policy", lambda _root: object())
    monkeypatch.setattr(
        function_generation,
        "current_runtime_fingerprint",
        lambda *_args, **_kwargs: _stub_runtime_fingerprint(),
    )
    monkeypatch.setattr(
        function_generation, "compare_function_candidate_runtime", lambda *_a, **_k: None
    )
    monkeypatch.setattr(function_generation, "validate_function_contract", lambda: None)
    monkeypatch.setattr(
        function_generation,
        "importlib",
        types.SimpleNamespace(import_module=lambda _name: types.SimpleNamespace()),
    )
    monkeypatch.setattr(
        function_generation, "discover_loaded_function_modules", lambda **_kwargs: discover()
    )
    monkeypatch.setattr(
        function_generation, "verify_manifest_source_commit", lambda *_a, **_k: "a" * 40
    )


def _write_demo_tree(code_root: Path, names: tuple[str, ...] = ("demo",)) -> None:
    (code_root / "orchestrator").mkdir(parents=True)
    (code_root / "orchestrator" / "demo.py").write_text("VALUE = 1\n", encoding="utf-8")
    for name in names:
        if name == "demo":
            continue
        (code_root / "orchestrator" / f"{name}.py").write_text(
            f"from orchestrator.demo import VALUE\nEXTRA = {name!r}\n", encoding="utf-8"
        )


def test_isolated_probe_rehashes_the_parent_manifest_instead_of_reparsing(
    tmp_path,
    monkeypatch,
):
    """The probe must not rebuild a closure the parent already parsed."""

    code_root = tmp_path / "code"
    _write_demo_tree(code_root)
    manifest = build_source_manifest(("orchestrator.demo",), code_root=code_root)
    builds = _count_full_manifest_builds(monkeypatch)
    _stub_probe_process(monkeypatch, loaded_modules=manifest.module_names)

    result = function_generation.probe_candidate_payload(
        {
            "code_root": str(code_root),
            "module_names": list(manifest.module_names),
            "expected_runtime": _stub_runtime_fingerprint().to_dict(),
            "expected_manifest": manifest.to_dict(),
        }
    )

    assert result["ok"], result
    assert result["manifest_reused"] is True
    assert builds == [], "the probe rebuilt a manifest the parent had already parsed"
    assert "manifest_bytes" in result["stage_timings_ms"]
    assert "manifest" not in result["stage_timings_ms"]
    assert result["generation_id"] == manifest.generation_id
    assert result["module_names"] == list(manifest.module_names)


def test_qualification_counts_one_full_manifest_on_the_parent_side(
    tmp_path,
    monkeypatch,
):
    """End-to-end: one full parse, the probe side only re-hashes bytes."""

    code_root = tmp_path / "code"
    _write_demo_tree(code_root, names=("demo", "dep"))
    runtime = _stub_runtime_fingerprint()
    # Keep the production entry but drive it with a two-module candidate.
    monkeypatch.setattr(
        function_generation,
        "FUNCTION_GENERATION_ENTRYPOINTS",
        ("orchestrator.demo", "orchestrator.dep"),
    )
    monkeypatch.setattr(function_generation, "FUNCTION_MANAGER_SPECS", ())
    monkeypatch.setattr(function_generation, "BUNDLED_OBSERVERS", {})
    builds = _count_full_manifest_builds(monkeypatch)
    discovered = {"modules": ()}
    _stub_probe_process(monkeypatch, loaded_modules=lambda: tuple(discovered["modules"]))
    stages = []

    def probe_runner(
        *,
        code_root,
        module_names,
        expected_runtime,
        expected_manifest=None,
        expected_dependencies=None,
    ):
        discovered["modules"] = tuple(expected_manifest.module_names)
        result = function_generation.probe_candidate_payload(
            {
                "code_root": str(code_root),
                "module_names": list(module_names),
                "expected_runtime": expected_runtime.to_dict(),
                "expected_manifest": (
                    expected_manifest.to_dict() if expected_manifest is not None else None
                ),
                "expected_dependencies": (
                    {name: list(values) for name, values in expected_dependencies.items()}
                    if expected_dependencies is not None
                    else None
                ),
            }
        )
        assert result["ok"], result
        assert result["manifest_reused"] is True
        return CandidateProbeReceipt(
            generation_id=result["generation_id"],
            module_names=tuple(result["module_names"]),
            runtime=expected_runtime,
            probe_pid=os.getpid(),
            source_commit=result["source_commit"],
            manifest=SourceManifest.from_mapping(result["manifest"]),
            stage_timings_ms=tuple(result["stage_timings_ms"].items()),
        )

    generation = probe_function_generation(
        types.SimpleNamespace(
            paths=types.SimpleNamespace(code_root=code_root),
            runtime_fingerprint=runtime,
        ),
        probe_runner=probe_runner,
        timing_callback=lambda name, _elapsed: stages.append(name),
    )

    assert len(builds) == 1, builds
    assert builds[0][1] == 2, builds
    assert "initial_manifest" in stages
    assert "isolated_probe.manifest_bytes" in stages
    assert "isolated_probe.manifest" not in stages
    assert "final_manifest" not in stages
    assert set(generation.manifest.module_names) == {
        "orchestrator.demo",
        "orchestrator.dep",
    }


def test_qualification_parses_the_closure_once_and_only_the_delta_again(
    tmp_path,
    monkeypatch,
):
    """End-to-end: a dynamic import costs a delta parse, never a second pass."""

    code_root = tmp_path / "code"
    _write_demo_tree(code_root, names=("demo", "dep", "dynamic"))
    runtime = _stub_runtime_fingerprint()
    monkeypatch.setattr(
        function_generation,
        "FUNCTION_GENERATION_ENTRYPOINTS",
        ("orchestrator.demo", "orchestrator.dep"),
    )
    monkeypatch.setattr(function_generation, "FUNCTION_MANAGER_SPECS", ())
    monkeypatch.setattr(function_generation, "BUNDLED_OBSERVERS", {})
    builds = _count_full_manifest_builds(monkeypatch)
    discovered = {"modules": ()}
    _stub_probe_process(monkeypatch, loaded_modules=lambda: tuple(discovered["modules"]))
    stages = []

    def probe_runner(
        *,
        code_root,
        module_names,
        expected_runtime,
        expected_manifest=None,
        expected_dependencies=None,
    ):
        discovered["modules"] = tuple(expected_manifest.module_names) + (
            "orchestrator.dynamic",
        )
        result = function_generation.probe_candidate_payload(
            {
                "code_root": str(code_root),
                "module_names": list(module_names),
                "expected_runtime": expected_runtime.to_dict(),
                "expected_manifest": (
                    expected_manifest.to_dict() if expected_manifest is not None else None
                ),
                "expected_dependencies": (
                    {name: list(values) for name, values in expected_dependencies.items()}
                    if expected_dependencies is not None
                    else None
                ),
            }
        )
        assert result["ok"], result
        assert result["manifest_reused"] is True
        assert result["manifest_delta_modules"] == 1
        return CandidateProbeReceipt(
            generation_id=result["generation_id"],
            module_names=tuple(result["module_names"]),
            runtime=expected_runtime,
            probe_pid=os.getpid(),
            source_commit=result["source_commit"],
            manifest=SourceManifest.from_mapping(result["manifest"]),
            stage_timings_ms=tuple(result["stage_timings_ms"].items()),
        )

    generation = probe_function_generation(
        types.SimpleNamespace(
            paths=types.SimpleNamespace(code_root=code_root),
            runtime_fingerprint=runtime,
        ),
        probe_runner=probe_runner,
        timing_callback=lambda name, _elapsed: stages.append(name),
    )

    # Core parsed the two-module closure; the probe parsed the one module a
    # dynamic import added. No module was parsed twice and no closure third time.
    assert [count for _seeds, count in builds] == [2, 1], builds
    assert "initial_manifest" in stages
    assert "isolated_probe.manifest_delta" in stages
    assert "isolated_probe.manifest" not in stages
    assert "final_manifest" not in stages
    assert set(generation.manifest.module_names) == {
        "orchestrator.demo",
        "orchestrator.dep",
        "orchestrator.dynamic",
    }
    assert generation.manifest == build_source_manifest(
        ("orchestrator.demo", "orchestrator.dep", "orchestrator.dynamic"),
        code_root=code_root,
    )


def test_probe_without_the_dependency_graph_still_qualifies(tmp_path, monkeypatch):
    """An older Core hands no graph: the probe falls back to a full parse."""

    code_root = tmp_path / "code"
    _write_demo_tree(code_root, names=("demo", "extra"))
    manifest = build_source_manifest(("orchestrator.demo",), code_root=code_root)
    _stub_probe_process(
        monkeypatch,
        loaded_modules=tuple(manifest.module_names) + ("orchestrator.extra",),
    )

    result = function_generation.probe_candidate_payload(
        {
            "code_root": str(code_root),
            "module_names": list(manifest.module_names),
            "expected_runtime": _stub_runtime_fingerprint().to_dict(),
            "expected_manifest": manifest.to_dict(),
        }
    )

    assert result["ok"], result
    assert result["manifest_reused"] is False
    assert result["manifest_delta_modules"] == 0
    assert "manifest" in result["stage_timings_ms"]
    union = build_source_manifest(
        ("orchestrator.demo", "orchestrator.extra"), code_root=code_root
    )
    assert SourceManifest.from_mapping(result["manifest"]) == union


def test_expanded_probe_closure_parses_only_the_added_modules(tmp_path, monkeypatch):
    """A wider runtime closure costs a delta parse, never a second full parse."""

    code_root = tmp_path / "code"
    _write_demo_tree(code_root, names=("demo", "extra"))
    manifest, dependencies = function_generation.build_source_manifest_with_dependencies(
        ("orchestrator.demo",), code_root=code_root
    )
    assert "orchestrator.extra" not in manifest.module_names
    builds = _count_full_manifest_builds(monkeypatch)
    _stub_probe_process(
        monkeypatch,
        loaded_modules=tuple(manifest.module_names) + ("orchestrator.extra",),
    )

    result = function_generation.probe_candidate_payload(
        {
            "code_root": str(code_root),
            "module_names": list(manifest.module_names),
            "expected_runtime": _stub_runtime_fingerprint().to_dict(),
            "expected_manifest": manifest.to_dict(),
            "expected_dependencies": {
                name: list(values) for name, values in dependencies.items()
            },
        }
    )

    assert result["ok"], result
    assert result["manifest_reused"] is True
    assert result["manifest_delta_modules"] == 1
    assert "manifest" not in result["stage_timings_ms"]
    assert "manifest_delta" in result["stage_timings_ms"]
    # Only the added module was parsed; the closure Core already parsed was not
    # parsed again.
    assert [count for _seeds, count in builds] == [1], builds

    # The delta result is exactly what a full parse of the union produces, so
    # the generation digest cannot drift from the artifact a rebuild would make.
    union = build_source_manifest(
        ("orchestrator.demo", "orchestrator.extra"), code_root=code_root
    )
    assert SourceManifest.from_mapping(result["manifest"]) == union
