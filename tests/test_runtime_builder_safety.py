"""Reference capture cannot write inside any source or Python environment."""
import json
from pathlib import Path

import pytest

from orchestrator.runtime_contract import RuntimeContractError, verify_runtime_files
from orchestrator.runtime_installation_builder import snapshot_reference
from tests.test_runtime_installation import ROOT, installation


@pytest.mark.parametrize("location", ["environment", "base", "site"])
def test_reference_snapshot_never_modifies_an_existing_runtime(tmp_path, location):
    manifest, value, _, site = installation(tmp_path)
    targets = {"environment": manifest.parent, "base": Path(value["base_root"]), "site": site}
    output = targets[location] / "unsafe-reference.json"
    with pytest.raises(ValueError, match="outside|Python environment"):
        snapshot_reference(ROOT, base_root=Path(value["base_root"]),
                           functions_site=site, destination=output,
                           expected_dependency_digest=value["runtime"]["dependency_digest"])
    assert not output.exists()


def test_fresh_build_cannot_be_nested_inside_an_existing_python_environment(tmp_path):
    from orchestrator.runtime_installation_builder import build_reference_roles
    manifest, value, _, site = installation(tmp_path)
    reference = tmp_path / "safe-reference.json"
    digest = snapshot_reference(
        ROOT, base_root=Path(value["base_root"]), functions_site=site,
        destination=reference,
        expected_dependency_digest=value["runtime"]["dependency_digest"])
    destination = manifest.parent / "nested-new-runtime"
    with pytest.raises(ValueError, match="Python environment"):
        build_reference_roles(ROOT, reference, expected_digest=digest, destination=destination)
    assert not destination.exists()


def test_base_reference_snapshot_survives_refresh_of_source_backed_cache(tmp_path):
    _, value, _, site = installation(tmp_path)
    base = Path(value["base_root"])
    library = base / "Lib"
    cache = library / "__pycache__"
    cache.mkdir(parents=True)
    source = library / "colorsys.py"
    source.write_text("value = 1\n", encoding="utf-8")
    bytecode = cache / "colorsys.cpython-312.pyc"
    bytecode.write_bytes(b"original cache")
    orphan = cache / "orphan.cpython-312.pyc"
    orphan.write_bytes(b"bytecode without a source")
    reference = tmp_path / "reference.json"

    snapshot_reference(
        ROOT, base_root=base, functions_site=site, destination=reference,
        expected_dependency_digest=value["runtime"]["dependency_digest"],
    )
    files = json.loads(reference.read_bytes())["base_files"]
    assert orphan.relative_to(base).as_posix() in files
    bytecode.write_bytes(b"regenerated cache")
    verify_runtime_files(base, files, manifest_path=reference)

    source.write_text("value = 2\n", encoding="utf-8")
    with pytest.raises(RuntimeContractError, match=r"file hash mismatch: Lib/colorsys\.py"):
        verify_runtime_files(base, files, manifest_path=reference)
