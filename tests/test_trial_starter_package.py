"""Contract tests for the lightweight trial starter (P3 bootstrap).

Static on purpose: the risky parts are the payload pins, the immutable-URL rule,
the "official qualified runtime, never a bare venv" rule and the promise that
nothing outside ``%LOCALAPPDATA%\\HashiTrial`` is touched. All of that is
assertable without a customer machine.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

PACKAGE = Path(__file__).resolve().parents[1] / "packaging" / "trial_starter"
BOOTSTRAP = PACKAGE / "bootstrap.ps1"
SAMPLE = PACKAGE / "trial.env.sample"
AGENTS = PACKAGE / "agents.trial.json"
README = PACKAGE / "README.md"
ENTRY = PACKAGE / "一键启动.cmd"
WINDOWS_ONLY = pytest.mark.skipif(os.name != "nt", reason="PowerShell starter")

BASE_ENV = {
    "TRIAL_CUSTOMER": "Acme",
    "TRIAL_EXPIRES_AT": "2099-01-01",
    "TRIAL_DEEPSEEK_KEY": "sk-trial-not-a-real-key",
    "HASHI_IMAGE_URL": "https://api.github.com/repos/Bazza1982/HASHI/releases/assets/101",
    "HASHI_IMAGE_SHA256": "a" * 64,
    "NODE_ZIP_URL": "https://nodejs.org/dist/v22.11.0/node-v22.11.0-win-x64.zip",
    "NODE_ZIP_SHA256": "b" * 64,
    "WORKBENCH_BUNDLE_URL": "https://api.github.com/repos/Bazza1982/hashi-workbench-v2/releases/assets/202",
    "WORKBENCH_BUNDLE_SHA256": "c" * 64,
    "HASHI_BACKEND_PORT": "18800",
    "HASHI_REMOTE_PORT": "18767",
    "HASHI_WEB_PORT": "18802",
}


def _script() -> str:
    return BOOTSTRAP.read_text(encoding="utf-8")


def _stage(tmp_path: Path, **overrides) -> Path:
    target = tmp_path / "trial_starter"
    target.mkdir()
    for name in ("bootstrap.ps1", "agents.trial.json", "一键启动.cmd"):
        shutil.copy2(PACKAGE / name, target / name)
    values = dict(BASE_ENV)
    values.update(overrides)
    (target / "trial.env").write_text(
        "\n".join(f"{key}={value}" for key, value in values.items()) + "\n",
        encoding="utf-8",
    )
    return target / "bootstrap.ps1"


def _run(script: Path, *extra: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script),
            *extra,
        ],
        capture_output=True,
        text=True,
        timeout=180,
    )


def test_package_stays_light() -> None:
    total = sum(path.stat().st_size for path in PACKAGE.iterdir() if path.is_file())
    assert total < 40_000, f"starter package grew to {total} bytes"
    # Still a two-screen script. The Remote wiring (start + token pairing) and
    # the Windows argument quoting it needs moved the bound; nothing here is a
    # configuration wizard or an updater.
    assert len(_script().splitlines()) <= 280, "bootstrap must stay a two-screen script"


def test_script_is_ascii_so_a_chinese_console_cannot_garble_it() -> None:
    _script().encode("ascii")


def test_writes_only_under_local_appdata() -> None:
    script = _script()
    assert "LOCALAPPDATA" in script
    for forbidden in (
        "HKLM",
        "HKCU",
        "setx",
        "schtasks",
        "netsh",
        "ProgramData",
        "New-Service",
    ):
        assert forbidden.lower() not in script.lower()
    assert "Uninstall = delete" in README.read_text(
        encoding="utf-8"
    ) or "delete that one" in README.read_text(encoding="utf-8")


def test_never_asks_for_elevation() -> None:
    script = _script().lower()
    assert "runas" not in script
    assert "start-process powershell" not in script
    assert "administrator" not in script


def test_uses_the_official_qualified_runtime_instead_of_a_bare_venv() -> None:
    script = _script()
    # The core admits runtime/hashi-runtime-release.json with two qualified roles,
    # so the starter must run the canonical qualifier over the shipped image.
    assert "qualify_portable_runtime.py" in script
    assert "qualify-installed" in script
    assert "expand-bundle" in script
    assert "verify-installed" in script
    assert "runtime\\role-capsule.json" in script
    assert "hashi-runtime-release.json" in script
    for forbidden in ("pip install", "uv venv", "-m venv", "virtualenv", "uv pip"):
        assert forbidden not in script.lower()


def test_core_payload_is_expanded_against_the_capsule_table() -> None:
    script = _script()
    assert "payloads.'runtime/core'" in script
    assert "not in the capsule" in script
    assert "unsafe core payload member" in script
    assert "member hash mismatch" in script


def test_backend_remote_and_web_use_separate_ports() -> None:
    script = _script()
    for key in ("HASHI_BACKEND_PORT", "HASHI_REMOTE_PORT", "HASHI_WEB_PORT"):
        assert key in script, f"{key} missing from the starter"
    assert "must differ" in script
    assert "/api/health" in script
    # Every health probe must target its own port.
    assert '"http://127.0.0.1:$BackendPort/api/health"' in script
    assert '"http://127.0.0.1:$RemotePort/health"' in script


def test_web_ui_reaches_the_instance_through_remote_with_a_paired_token() -> None:
    script = _script()
    # Workbench has no direct Core-API mode: it signs every request through
    # Remote's proxy, so the connection must point at the Remote port.
    assert "'-m', 'remote'" in script
    assert '"http://127.0.0.1:$RemotePort"' in script
    assert "'--workbench-port', \"$BackendPort\"" in script
    # One shared token, read by Remote from the instance and handed to Workbench.
    assert "hashi_remote_shared_token" in script
    assert "HASHI_REMOTE_SHARED_TOKEN" in script


def test_remote_runs_from_the_functions_runtime_in_the_instance_root() -> None:
    script = _script()
    # Remote imports uvicorn; the stdlib-only Core interpreter does not carry it.
    # Launch the way the product does: Functions runtime, cwd = instance root,
    # code root on PYTHONPATH (cwd must equal --hashi-root or Remote refuses).
    assert "runtime\\functions\\python.exe" in script
    assert "the shipped Functions runtime is missing" in script
    assert "$env:PYTHONPATH = $appRoot" in script
    assert "'--hashi-root', $Data" in script
    assert "'remote' $Data" in script
    # The Core interpreter must never be the one that starts Remote.
    assert "Start-Hidden $core @('-B', '-m', 'remote'" not in script


def test_start_hidden_quotes_arguments_so_paths_with_spaces_survive() -> None:
    script = _script()
    # Start-Process joins an array with spaces and quotes nothing, so a user
    # folder like "C:\\Users\\Ann Lee" arrives as two broken arguments.
    assert "function ConvertTo-QuotedArgument" in script
    assert "ConvertTo-QuotedArgument ([string]$_)" in script
    assert "ArgumentList = $line" in script
    assert "ArgumentList = $Arguments" not in script


@WINDOWS_ONLY
def test_start_hidden_reaches_the_child_with_a_path_that_has_a_space(tmp_path: Path) -> None:
    script = _script()
    quote = re.search(r"function ConvertTo-QuotedArgument \{.*?\n\}", script, re.S)
    start = re.search(r"function Start-Hidden \{.*?\n\}", script, re.S)
    assert quote and start, "launch helpers missing"
    spaced = tmp_path / "My Trial Data"
    spaced.mkdir()
    logs = tmp_path / "logs"
    logs.mkdir()
    probe = tmp_path / "probe.ps1"
    probe.write_text(
        quote.group(0)
        + "\n"
        + start.group(0)
        + "\nfunction Say { param([string]$Text, [string]$Color = 'Gray') }\n"
        + "$Logs = '" + str(logs) + "'\n"
        + "$p = Start-Hidden '" + sys.executable + "' @('-c', "
        + "'import sys;print(sys.argv[1])', '" + str(spaced) + "') 'probe'\n"
        + "$p.WaitForExit()\n"
        + "Write-Output (Get-Content -LiteralPath (Join-Path $Logs 'probe.out.log') -Raw)\n",
        encoding="utf-8",
    )
    done = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(probe)],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert str(spaced) in done.stdout, f"child saw {done.stdout!r} / {done.stderr!r}"


def test_agent_filter_comes_from_the_shipped_template() -> None:
    script = _script()
    # The filter must name an agent the template actually ships; a hardcoded
    # name that disagrees with the template starts the core with nothing to run.
    assert "$names = @($agents.agents" in script
    assert "'--agents', ($names -join ',')" in script
    assert "ships no agent name" in script


def test_web_ui_must_prove_it_drives_this_instance() -> None:
    script = _script()
    assert "/api/hashi/connections" in script
    assert "active_connection" in script
    assert "/api/config" in script
    assert "authenticated_instance_id" in script
    assert "/overview" in script
    assert "HASHI-TRIAL" in script
    assert "HASHI_WORKBENCH_CONNECTIONS_JSON" in script


def test_a_new_pin_rebuilds_the_install_folder() -> None:
    script = _script()
    # A per-pin stamp: reusing an old program just because its folder exists is
    # how a re-published payload ends up verified but never used.
    assert ".pin" in script
    assert "Get-Content -LiteralPath $stamp -Raw" in script
    assert "Remove-Item -LiteralPath $Target -Recurse -Force" in script


def test_the_download_token_only_ever_reaches_the_allowed_asset_host() -> None:
    script = _script()
    gate = script.index("function Test-AssetHost")
    assert "api.github.com" in script[gate:gate + 400]
    assert "repos/bazza1982/(hashi|hashi-workbench-v2)/releases/assets/" in script
    # The Authorization header is only set inside the allowlisted branch.
    allowed = script.index("if (Test-AssetHost $uri)")
    header = script.index('headers[\'Authorization\']')
    refused = script.index("outside the allowed repositories")
    assert allowed < header < refused
    assert "'https'" in script and "'api.github.com'" in script


def test_payloads_are_pinned_and_immutable() -> None:
    script = _script()
    assert "Get-FileHash" in script
    assert "sha256 mismatch" in script
    for marker in ("refs/heads/", "/archive/main", "/latest/"):
        assert marker in script
    assert "immutable" in script


def test_private_release_assets_use_the_api_convention() -> None:
    script = _script()
    assert "releases/assets" in script
    assert "application/octet-stream" in script
    assert "HASHI_TRIAL_GITHUB_TOKEN" in script
    assert "Authorization" in script


def test_sample_env_carries_no_secret_and_no_moving_url() -> None:
    sample = SAMPLE.read_text(encoding="utf-8")
    for key in BASE_ENV:
        assert key in sample, f"{key} missing from the sample"
    assert "refs/heads/" not in sample
    assert "/archive/main" not in sample
    assert "sk-" not in sample
    assert "Bearer" not in sample


def test_agent_template_is_single_agent_and_secret_free() -> None:
    import json

    config = json.loads(AGENTS.read_text(encoding="utf-8"))
    agents = config["agents"]
    assert len(agents) == 1
    backends = agents[0]["allowed_backends"]
    assert len(backends) == 1
    assert backends[0]["her_v2"]["main"]["provider"] == "deepseek-api"
    assert config["global"]["her_providers"]["runtime_policy"] == "require-packaged"
    assert config["global"]["instance_id"] == "HASHI-TRIAL"
    assert "sk-" not in AGENTS.read_text(encoding="utf-8")


def test_entry_point_is_one_double_click_without_admin() -> None:
    entry = ENTRY.read_text(encoding="utf-8", errors="replace")
    assert "powershell" in entry.lower()
    assert "ExecutionPolicy Bypass" in entry
    assert "bootstrap.ps1" in entry


@WINDOWS_ONLY
def test_dry_run_prints_plan_without_touching_anything(tmp_path: Path) -> None:
    result = _run(_stage(tmp_path), "-DryRun")
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert "[10/10]" in output
    assert "Nothing was downloaded or written" in output


@WINDOWS_ONLY
def test_placeholder_values_are_rejected_before_any_work(tmp_path: Path) -> None:
    script = _stage(tmp_path, TRIAL_DEEPSEEK_KEY="REPLACE_WITH_TRIAL_SUBKEY")
    result = _run(script, "-DryRun")
    assert result.returncode == 3
    assert "placeholder" in (result.stdout + result.stderr).lower()


@WINDOWS_ONLY
def test_moving_branch_url_is_refused(tmp_path: Path) -> None:
    script = _stage(
        tmp_path,
        HASHI_IMAGE_URL="https://codeload.github.com/Bazza1982/HASHI/zip/refs/heads/main",
    )
    result = _run(script, "-DryRun")
    output = result.stdout + result.stderr
    assert result.returncode == 4, output
    assert "immutable" in output.lower()


@WINDOWS_ONLY
def test_shared_port_is_refused(tmp_path: Path) -> None:
    script = _stage(tmp_path, HASHI_WEB_PORT="18800")
    result = _run(script, "-DryRun")
    output = result.stdout + result.stderr
    assert result.returncode == 3, output
    assert "must differ" in output.lower()


@WINDOWS_ONLY
def test_expired_trial_is_refused(tmp_path: Path) -> None:
    script = _stage(tmp_path, TRIAL_EXPIRES_AT="2020-01-01")
    result = _run(script, "-DryRun")
    assert result.returncode == 3
    assert "expired" in (result.stdout + result.stderr).lower()


def test_readme_documents_how_the_payloads_are_published() -> None:
    readme = README.read_text(encoding="utf-8")
    assert "release asset" in readme
    assert "gh release create" in readme
    assert "no admin rights" in readme


# HASHI-Fingerprint: hfp_2f085c56a44b4aac914deff39bb4499b
