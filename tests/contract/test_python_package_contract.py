from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import shutil
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path, PurePosixPath

import pytest

pytestmark = pytest.mark.contract

ROOT = Path(__file__).resolve().parents[2]


def _relative_members(names: list[str]) -> set[str]:
    members = set()
    for name in names:
        parts = PurePosixPath(name).parts
        if not parts:
            continue
        if parts[0].startswith("hashi_bridge-"):
            parts = parts[1:]
        if parts:
            members.add(PurePosixPath(*parts).as_posix())
    return members


def _pip_available() -> bool:
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            "import importlib.util, sys; "
            "sys.exit(0 if importlib.util.find_spec('pip') is not None else 1)",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    return probe.returncode == 0


def _safe_wheel_path(name: str) -> PurePosixPath:
    relative = PurePosixPath(name)
    if relative.is_absolute() or ".." in relative.parts:
        raise AssertionError(f"wheel member escapes the install target: {name}")
    if relative.parts and ":" in relative.parts[0]:
        raise AssertionError(f"wheel member escapes the install target: {name}")
    return relative


def _verify_wheel_record(archive: zipfile.ZipFile, members: list[str]) -> None:
    """Check every wheel member against the digests the wheel itself declares."""

    [record_name] = [name for name in members if name.endswith(".dist-info/RECORD")]
    rows = list(csv.reader(io.StringIO(archive.read(record_name).decode("utf-8"))))
    recorded = set()
    for row in rows:
        assert len(row) == 3, f"malformed RECORD row: {row!r}"
        name, digest, size = row
        _safe_wheel_path(name)
        recorded.add(name)
        if not digest:
            continue
        algorithm, _, expected = digest.partition("=")
        assert algorithm == "sha256", f"unsupported RECORD digest: {digest!r}"
        payload = archive.read(name)
        actual = base64.urlsafe_b64encode(hashlib.sha256(payload).digest())
        assert actual.rstrip(b"=").decode("ascii") == expected, (
            f"RECORD digest mismatch for {name}"
        )
        if size:
            assert len(payload) == int(size), f"RECORD size mismatch for {name}"
    file_members = {name for name in members if not name.endswith("/")}
    assert file_members == recorded, (
        f"wheel members not covered by RECORD: {file_members ^ recorded}"
    )


def _uv_executable() -> str | None:
    return shutil.which("uv")


def _install_wheel_with_uv(wheel: Path, target: Path) -> None:
    """Install the wheel with uv, the installer the smoke job provisions.

    The smoke job runs the contract tests inside a ``uv venv`` interpreter,
    which ships no ``pip`` module, while ``astral-sh/setup-uv`` puts ``uv`` on
    ``PATH`` (see the "Install built wheel" step of ``nagare-smoke.yml``).
    Driving that same installer keeps the assertion about *real*
    installability -- including install-time constraints such as
    ``Requires-Python`` and wheel tags -- instead of reimplementing an
    installer inside the test.
    """

    uv = _uv_executable()
    assert uv is not None, (
        "installing the built wheel needs either pip or uv, and neither is available"
    )
    install = subprocess.run(
        [
            uv,
            "pip",
            "install",
            "--python",
            sys.executable,
            "--no-deps",
            "--target",
            str(target),
            str(wheel),
        ],
        cwd=wheel.parent,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert install.returncode == 0, install.stdout + install.stderr


def _install_wheel(wheel: Path, target: Path) -> str:
    """Install the wheel with pip when the interpreter has it, else with uv."""

    if _pip_available():
        install = subprocess.run(
            [
                sys.executable,
                "-m",
                "pip",
                "install",
                "--no-deps",
                "--target",
                str(target),
                str(wheel),
            ],
            cwd=wheel.parent,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        assert install.returncode == 0, install.stdout + install.stderr
        return "pip"
    _install_wheel_with_uv(wheel, target)
    return "uv"


def _assert_installed_layout(install_dir: Path, required: set[str]) -> None:
    for member in sorted(required):
        installed = install_dir.joinpath(*PurePosixPath(member).parts)
        assert installed.is_file(), f"missing from the installed wheel: {member}"
    dist_infos = sorted(install_dir.glob("*.dist-info"))
    assert len(dist_infos) == 1, f"unexpected dist-info directories: {dist_infos}"
    assert (dist_infos[0] / "METADATA").is_file()
    assert (dist_infos[0] / "WHEEL").is_file()


def test_python_build_artifacts_match_the_nagare_flow_publication_boundary(
    tmp_path,
):
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "build",
            "--no-isolation",
            "--outdir",
            str(tmp_path),
        ],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "SetuptoolsDeprecationWarning" not in result.stdout + result.stderr

    [sdist] = tmp_path.glob("*.tar.gz")
    [wheel] = tmp_path.glob("*.whl")
    with tarfile.open(sdist, mode="r:gz") as archive:
        sdist_members = _relative_members(archive.getnames())
    with zipfile.ZipFile(wheel) as archive:
        wheel_members = set(archive.namelist())
        _verify_wheel_record(archive, sorted(wheel_members))
        [entry_points_name] = [
            name for name in wheel_members if name.endswith(".dist-info/entry_points.txt")
        ]
        entry_points = archive.read(entry_points_name).decode("utf-8")

    required = {
        "nagare/__init__.py",
        "nagare/cli.py",
        "nagare/engine/runner.py",
        "flow/adapters/hashi.py",
        "flow/engine/flow_runner.py",
    }
    assert required <= sdist_members
    assert required <= wheel_members
    assert "[console_scripts]" in entry_points
    assert "nagare = nagare.cli:main" in entry_points

    forbidden_roots = {
        "docs",
        "exp",
        "packaging",
        "scripts",
        "skills",
        "superloops",
        "tests",
        "tools",
        "workbench",
        "workspaces",
    }
    sdist_leaks = {
        name
        for name in sdist_members
        if PurePosixPath(name).parts
        and PurePosixPath(name).parts[0] in forbidden_roots
    }
    wheel_leaks = {
        name
        for name in wheel_members
        if PurePosixPath(name).parts
        and PurePosixPath(name).parts[0] in forbidden_roots
    }
    assert sdist_leaks == set()
    assert wheel_leaks == set()

    install_dir = tmp_path / "installed"
    installer = _install_wheel(wheel, install_dir)
    assert installer in {"pip", "uv"}, installer
    _assert_installed_layout(install_dir, required)

    workflow = tmp_path / "installed-smoke.yaml"
    workflow.write_text(
        """
workflow:
  id: installed-smoke
  name: Installed smoke
  version: 1.0.0
agents:
  orchestrator:
    id: flow-runner
  workers:
    - id: worker
      role: Deterministic smoke worker
      backend: callable
steps:
  - id: write
    name: Write
    agent: worker
    prompt: Write a smoke artifact.
    output:
      artifacts:
        - key: result
          path: result.txt
          type: text
""".strip()
        + "\n",
        encoding="utf-8",
    )
    runs_root = tmp_path / "installed-runs"
    output = tmp_path / "installed-result.json"
    bootstrap = """
import pathlib
import runpy
import sys

install_dir = pathlib.Path(sys.argv.pop(1)).resolve()
sys.path.insert(0, str(install_dir))

import nagare
import flow.engine.flow_runner as flow_runner

assert pathlib.Path(nagare.__file__).resolve().is_relative_to(install_dir)
assert pathlib.Path(flow_runner.__file__).resolve().is_relative_to(install_dir)
runpy.run_module("nagare.cli", run_name="__main__")
"""
    smoke = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            bootstrap,
            str(install_dir),
            "run",
            str(workflow),
            "--yes",
            "--silent",
            "--smoke-handler",
            "--runs-root",
            str(runs_root),
            "--repo-root",
            str(tmp_path),
            "--output",
            str(output),
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert smoke.returncode == 0, smoke.stdout + smoke.stderr
    smoke_result = json.loads(output.read_text(encoding="utf-8"))
    assert smoke_result["success"] is True
    assert (runs_root / smoke_result["run_id"] / "state.json").is_file()


def _write_synthetic_wheel(
    path: Path,
    members: dict[str, bytes],
    *,
    requires_python: str | None = None,
) -> None:
    """Build a tiny wheel whose RECORD is authoritative for its members."""

    dist_info = "demo-0.1.0.dist-info"
    files = dict(members)
    files[f"{dist_info}/WHEEL"] = (
        b"Wheel-Version: 1.0\nGenerator: contract-test\nRoot-Is-Purelib: true\n"
        b"Tag: py3-none-any\n"
    )
    metadata = b"Metadata-Version: 2.1\nName: demo\nVersion: 0.1.0\n"
    if requires_python is not None:
        metadata += f"Requires-Python: {requires_python}\n".encode("utf-8")
    files[f"{dist_info}/METADATA"] = metadata
    record_lines = []
    for name, payload in files.items():
        digest = base64.urlsafe_b64encode(hashlib.sha256(payload).digest())
        record_lines.append(
            f"{name},sha256={digest.rstrip(b'=').decode('ascii')},{len(payload)}"
        )
    record_lines.append(f"{dist_info}/RECORD,,")
    files[f"{dist_info}/RECORD"] = ("\n".join(record_lines) + "\n").encode("utf-8")
    with zipfile.ZipFile(path, "w") as archive:
        for name, payload in files.items():
            archive.writestr(name, payload)


def test_uv_installer_places_a_synthetic_wheel(tmp_path):
    if _uv_executable() is None:  # pragma: no cover - environment specific
        pytest.skip("uv is not installed in this environment")

    wheel = tmp_path / "demo-0.1.0-py3-none-any.whl"
    _write_synthetic_wheel(
        wheel,
        {
            "demo/__init__.py": b"VALUE = 1\n",
            "demo/nested/mod.py": b"VALUE = 2\n",
        },
    )

    install_dir = tmp_path / "installed"
    _install_wheel_with_uv(wheel, install_dir)

    assert (install_dir / "demo" / "__init__.py").read_bytes() == b"VALUE = 1\n"
    assert (install_dir / "demo" / "nested" / "mod.py").read_bytes() == b"VALUE = 2\n"
    [dist_info] = sorted(install_dir.glob("*.dist-info"))
    assert (dist_info / "METADATA").is_file()
    assert (dist_info / "RECORD").is_file()


def test_uv_installer_rejects_a_wheel_for_another_python(tmp_path):
    if _uv_executable() is None:  # pragma: no cover - environment specific
        pytest.skip("uv is not installed in this environment")

    wheel = tmp_path / "demo-0.1.0-py3-none-any.whl"
    _write_synthetic_wheel(
        wheel,
        {"demo/__init__.py": b"VALUE = 1\n"},
        requires_python=">=3.99",
    )

    with pytest.raises(AssertionError, match="does not satisfy"):
        _install_wheel_with_uv(wheel, tmp_path / "installed")
# HASHI-Fingerprint: hfp_a703f9a07e044e5ba7b2e362d362866f
