"""Contract tests for the lightweight trial starter package (P3 bootstrap).

These checks are static on purpose: the starter ships tiny text files and the
risky parts are the pins, the secrets and the "no system changes" promise, all
of which can be asserted without a customer machine.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / "packaging" / "trial_starter"

LAUNCHER = PKG / "一键启动.cmd"
BOOTSTRAP = PKG / "bootstrap.ps1"
ENV_SAMPLE = PKG / "trial.env.sample"
AGENTS = PKG / "agents.trial.json"
README = PKG / "README.md"

REQUIRED_ENV_KEYS = (
    "TRIAL_CUSTOMER",
    "TRIAL_EXPIRES_AT",
    "TRIAL_DEEPSEEK_KEY",
    "UV_ZIP_URL",
    "UV_ZIP_SHA256",
    "NODE_ZIP_URL",
    "NODE_ZIP_SHA256",
    "HASHI_SOURCE_URL",
    "HASHI_SOURCE_SHA256",
    "WORKBENCH_BUNDLE_URL",
    "WORKBENCH_BUNDLE_SHA256",
)

SECRET_PATTERNS = (
    r"sk-[A-Za-z0-9]{16,}",
    r"ghp_[A-Za-z0-9]{16,}",
    r"github_pat_[A-Za-z0-9_]{16,}",
    r"gho_[A-Za-z0-9]{16,}",
    r"AKIA[0-9A-Z]{12,}",
)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_package_files_exist():
    for path in (LAUNCHER, BOOTSTRAP, ENV_SAMPLE, AGENTS, README):
        assert path.is_file(), f"missing {path.name}"


def test_package_stays_under_one_megabyte():
    payload = [LAUNCHER, BOOTSTRAP, ENV_SAMPLE, AGENTS]
    total = sum(p.stat().st_size for p in payload)
    assert total < 1024 * 1024, f"starter payload grew to {total} bytes"


def test_starter_stays_script_sized():
    lines = len(_read(BOOTSTRAP).splitlines())
    assert lines <= 200, f"bootstrap.ps1 grew to {lines} lines; keep it script-sized"


def test_launcher_runs_bootstrap_without_elevation():
    text = _read(LAUNCHER)
    assert "-File" in text and "bootstrap.ps1" in text
    assert "-ExecutionPolicy Bypass" in text
    lowered = text.lower()
    for banned in ("runas", "elevat", "administrator", "schtasks"):
        assert banned not in lowered, f"launcher must not request {banned}"


def test_no_secret_material_in_package():
    for path in (LAUNCHER, BOOTSTRAP, ENV_SAMPLE, AGENTS, README):
        text = _read(path)
        for pattern in SECRET_PATTERNS:
            assert not re.search(pattern, text), f"{path.name} carries secret-like text"


def test_env_sample_declares_every_required_key_without_values():
    sample = _read(ENV_SAMPLE)
    declared = {
        line.split("=", 1)[0].strip()
        for line in sample.splitlines()
        if "=" in line and not line.lstrip().startswith("#")
    }
    for key in REQUIRED_ENV_KEYS:
        assert key in declared, f"trial.env.sample is missing {key}"
    for key in REQUIRED_ENV_KEYS:
        match = re.search(rf"^{key}=(.*)$", sample, re.MULTILINE)
        if match and key.endswith("_SHA256"):
            assert not re.fullmatch(r"[0-9a-fA-F]{64}", match.group(1).strip()), (
                f"{key} must stay a placeholder in the sample"
            )


def test_bootstrap_reads_every_required_key():
    script = _read(BOOTSTRAP)
    for key in REQUIRED_ENV_KEYS:
        assert key in script, f"bootstrap.ps1 never reads {key}"


def test_bootstrap_verifies_pins_before_use():
    script = _read(BOOTSTRAP)
    assert "Get-FileHash" in script and "SHA-256" in script
    assert "mismatch" in script


def test_bootstrap_stays_inside_local_appdata():
    script = _read(BOOTSTRAP)
    assert "LOCALAPPDATA" in script
    for banned in ("HKLM", "HKCU", "reg add", "setx", "netsh"):
        assert banned not in script, f"starter must not touch {banned}"


def test_bootstrap_never_publishes_workflow_or_push_commands():
    script = _read(BOOTSTRAP)
    for banned in ("git push", ".github/workflows", "gh workflow"):
        assert banned not in script


def test_dry_run_mode_exists():
    script = _read(BOOTSTRAP)
    assert "[switch]$DryRun" in script
    assert "dry run complete" in script


def test_agents_template_is_single_agent_trial_shape():
    import json

    data = json.loads(_read(AGENTS))
    assert data["global"]["instance_id"].startswith("HASHI-TRIAL")
    assert data["global"]["workbench_port"] == 18800
    agents = data["agents"]
    assert len(agents) == 1
    assert agents[0]["is_active"] is True
    providers = data["global"]["her_providers"]["providers"]
    assert set(providers) == {"deepseek"}
    assert providers["deepseek"]["secret"] == "deepseek_api_key"


def test_dry_run_plan_executes_without_network():
    powershell = shutil.which("powershell") or shutil.which("pwsh")
    if powershell is None:
        import pytest

        pytest.skip("PowerShell is not available on this host")

    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        for name in ("bootstrap.ps1", "agents.trial.json"):
            shutil.copy2(PKG / name, work / name)
        sample = _read(ENV_SAMPLE)
        filled = (
            sample.replace("REPLACE_ME_CUSTOMER_NAME", "smoke-customer")
            .replace("REPLACE_ME_2026-12-31T00:00:00Z", "2099-01-01T00:00:00Z")
            .replace("REPLACE_ME_SCOPED_TRIAL_KEY", "trial-key-placeholder-value")
            .replace("REPLACE_WITH_64_HEX", "a" * 64)
        )
        (work / "trial.env").write_text(filled, encoding="utf-8")
        result = subprocess.run(
            [powershell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(work / "bootstrap.ps1"), "-DryRun"],
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert "dry run complete" in result.stdout.lower()
        assert list(work.glob("**/*.zip")) == [], "dry run must not download anything"


def test_dry_run_rejects_placeholder_trial_key():
    powershell = shutil.which("powershell") or shutil.which("pwsh")
    if powershell is None:
        import pytest

        pytest.skip("PowerShell is not available on this host")

    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        shutil.copy2(BOOTSTRAP, work / "bootstrap.ps1")
        sample = _read(ENV_SAMPLE).replace("REPLACE_WITH_64_HEX", "a" * 64)
        (work / "trial.env").write_text(sample, encoding="utf-8")
        result = subprocess.run(
            [powershell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(work / "bootstrap.ps1"), "-DryRun"],
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert result.returncode == 3
        assert "placeholder" in (result.stdout + result.stderr).lower()
# HASHI-Fingerprint: hfp_2f085c56a44b4aac914deff39bb4499b
