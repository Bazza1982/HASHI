"""Guardrail: the Portable Windows image stays buildable and free of test payloads.

The builder previously omitted ``hal/`` from its source allowlist while Function
generation hard-requires the ``hal.service`` entrypoint, so the build exited at
the sealing step.  It also shipped nested ``tests`` directories, the Windows
permission test helpers and thousands of third-party test modules.
"""
from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

import pytest

from orchestrator.function_generation import FUNCTION_GENERATION_ENTRYPOINTS

REPO_ROOT = Path(__file__).resolve().parents[2]
BUILD_SCRIPT = REPO_ROOT / "packaging" / "portable_windows" / "build.py"


def _load_builder() -> types.ModuleType:
    module_name = "hashi_portable_windows_build"
    existing = sys.modules.get(module_name)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(module_name, BUILD_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def builder() -> types.ModuleType:
    return _load_builder()


@pytest.fixture(scope="module")
def allowlisted(builder: types.ModuleType) -> set[str]:
    return {
        path.as_posix() for path in builder.enumerate_allowlisted_source(REPO_ROOT)
    }


def test_allowlist_ships_hal_runtime(allowlisted: set[str]) -> None:
    assert "hal/service.py" in allowlisted
    assert "hal/__init__.py" in allowlisted
    assert (REPO_ROOT / "hal" / "service.py").is_file()


def test_image_contract_requires_hal_service(builder: types.ModuleType) -> None:
    assert "app/hashi/hal/service.py" in builder.REQUIRED_IMAGE_PATHS


def test_every_function_entrypoint_is_covered_by_the_allowlist(
    allowlisted: set[str],
) -> None:
    missing = []
    for module_name in FUNCTION_GENERATION_ENTRYPOINTS:
        relative = module_name.replace(".", "/") + ".py"
        if not (REPO_ROOT / relative).is_file():
            missing.append(f"{module_name} (not on disk)")
        elif relative not in allowlisted:
            missing.append(f"{module_name} (not allowlisted)")
    assert not missing, (
        "Function generation entrypoints would break the portable build: "
        f"{missing}"
    )


def test_allowlist_excludes_nested_tests_and_windows_test_helpers(
    allowlisted: set[str],
) -> None:
    assert "skills/vision/tests/test_vision.py" not in allowlisted
    for helper in (
        "scripts/permissions/windows_test_identity.py",
        "scripts/permissions/windows_test_profile.py",
        "scripts/permissions/windows_test_service.py",
    ):
        assert (REPO_ROOT / helper).is_file(), f"{helper} no longer exists"
        assert helper not in allowlisted


def test_allowlist_excludes_the_windows_service_qualification_probe(
    allowlisted: set[str],
) -> None:
    """The probe imports the pruned windows_test_* helpers at module scope."""

    probe = "scripts/permissions/windows_service_probe.py"
    assert (REPO_ROOT / probe).is_file(), f"{probe} must stay in the repository"
    assert probe not in allowlisted


def test_runtime_payloads_are_still_allowlisted(allowlisted: set[str]) -> None:
    for required in (
        "orchestrator/function_generation.py",
        "scripts/check_runtime_contract.py",
        "skills/vision/scripts/vision.py",
        "tui.py",
        "__main__.py",
    ):
        assert required in allowlisted, f"{required} must stay in the image"


def test_test_path_detection_is_precise(builder: types.ModuleType) -> None:
    excluded = (
        "skills/vision/tests/test_vision.py",
        "somepkg/tests/helper.py",
        "scripts/permissions/windows_test_identity.py",
        "scripts/permissions/windows_service_probe.py",
        # The image gate inspects `app/hashi/...` paths; the shared rule must
        # recognise the same test-only entrypoint there too.
        "app/hashi/scripts/permissions/windows_service_probe.py",
    )
    kept = (
        "orchestrator/function_generation.py",
        "hal/service.py",
        "scripts/permissions/windows_script_probe.py",
        "scripts/permissions/windows_lpac_probe.py",
        "tests_helpers/runtime_note.md",
    )
    for relative in excluded:
        assert builder.is_test_source_path(relative) is True, relative
    for relative in kept:
        assert builder.is_test_source_path(relative) is False, relative


def test_runtime_third_party_tests_are_pruned_but_public_modules_survive(
    builder: types.ModuleType,
    tmp_path: Path,
) -> None:
    site_packages = tmp_path / "site-packages"
    for relative in (
        "numpy/tests/test_array.py",
        "numpy/testing/__init__.py",
        "numpy/core/tests/test_core.py",
        "sympy/tests/test_basic.py",
        "sympy/printing/tests/test_latex.py",
        "sympy/testing/__init__.py",
        "otherpkg/tests/test_other.py",
    ):
        target = site_packages / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("", encoding="utf-8")

    removed = builder.prune_runtime_third_party_tests(site_packages)

    assert removed == 4
    assert not (site_packages / "numpy" / "tests").exists()
    assert not (site_packages / "numpy" / "core" / "tests").exists()
    assert not (site_packages / "sympy" / "tests").exists()
    assert not (site_packages / "sympy" / "printing" / "tests").exists()
    assert (site_packages / "numpy" / "testing" / "__init__.py").is_file()
    assert (site_packages / "sympy" / "testing" / "__init__.py").is_file()
    assert (site_packages / "otherpkg" / "tests" / "test_other.py").is_file()


def test_builder_refuses_a_non_312_interpreter(builder: types.ModuleType) -> None:
    builder.require_supported_build_interpreter((3, 12))

    with pytest.raises(RuntimeError) as error:
        builder.require_supported_build_interpreter((3, 14))
    message = str(error.value)
    assert "CPython 3.12" in message
    # The advice must be runnable on a machine whose 3.12 runtime was
    # registered by another distribution, where `py -3.12` exits with 103.
    assert "py -0p" in message
    assert "103" in message
    assert '& "<CPython 3.12 x64 path>"' in message


def test_readme_build_command_runs_in_native_powershell() -> None:
    readme = (
        REPO_ROOT / "packaging" / "portable_windows" / "README.md"
    ).read_text(encoding="utf-8")
    section = readme.split("Build from the HASHI repository root", 1)[1]
    fence, body = section.split("```")[1].split("\n", 1)
    assert fence.strip() == "powershell"
    normalized = body.replace("\r\n", "\n")
    assert "\\\n" not in normalized, "PowerShell has no backslash continuation"
    assert "packaging\\portable_windows\\build.py `\n" in normalized
    assert "py -0p" in section
    assert "103" in section


def test_builder_children_never_inherit_a_host_python_selection(
    builder: types.ModuleType,
) -> None:
    hostile = {
        "PATH": "C:\\Windows",
        "PYTHONHOME": "C:\\host\\python",
        "PYTHONPATH": "C:\\host\\lib",
        "PYTHONSTARTUP": "C:\\host\\startup.py",
        "PYTHONUTF8": "1",
    }
    cleaned = builder.build_child_env(hostile)

    assert "PYTHONHOME" not in cleaned
    assert "PYTHONPATH" not in cleaned
    assert "PYTHONSTARTUP" not in cleaned
    assert cleaned["PATH"] == "C:\\Windows"
    assert cleaned["PYTHONUTF8"] == "1"
    assert hostile["PYTHONHOME"] == "C:\\host\\python", "input must not be mutated"


def test_private_api_key_finalization_contract_is_unchanged(
    builder: types.ModuleType,
) -> None:
    private = {
        "authorized_telegram_id": 0,
        "agent": "WORKBENCH_ONLY_NO_TOKEN",
        "deepseek_api_key": "sk-test-key",
        "workbench_admin_token": "l" * 32,
        "hashi_remote_shared_token": "r" * 48,
    }
    builder.validate_portable_secrets(private)

    with pytest.raises(RuntimeError):
        builder.validate_portable_secrets({**private, "extra_token": "x"})
    with pytest.raises(RuntimeError):
        builder.validate_portable_secrets(
            {**private, "deepseek_api_key": "", "workbench_admin_token": ""}
        )
# HASHI-Fingerprint: hfp_c0666bf578dd48469ed34d5a267b1d45
