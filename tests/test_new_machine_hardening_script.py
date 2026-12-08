"""Acceptance for scripts/harden_new_machine_deployment.ps1 and the deploy checklist.

These run the real script with -NetshTextFile/-NetworkCategory fixtures: no host
firewall rule and no scheduled task is created or removed here.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(REPO, "scripts", "harden_new_machine_deployment.ps1")
DOC = os.path.join(REPO, "docs", "HASHI_NEW_MACHINE_DEPLOYMENT_CHECKLIST.md")
POWERSHELL = os.path.join(
    os.environ.get("SystemRoot", r"C:\Windows"),
    "System32",
    "WindowsPowerShell",
    "v1.0",
    "powershell.exe",
)

PRIVATE_PYTHON_BLOCK = """Rule Name:                            python.exe
----------------------------------------------------------------------
Enabled:                              Yes
Direction:                            In
Profiles:                             Private
Protocol:                             TCP
LocalPort:                            Any
Program:                              C:\\Users\\x\\python.exe
Action:                               Block

Rule Name:                            node.exe
----------------------------------------------------------------------
Enabled:                              Yes
Direction:                            In
Profiles:                             Private
Protocol:                             TCP
LocalPort:                            Any
Program:                              C:\\Program Files\\nodejs\\node.exe
Action:                               Block

Rule Name:                            public-only block
----------------------------------------------------------------------
Enabled:                              Yes
Direction:                            In
Profiles:                             Public
Protocol:                             TCP
LocalPort:                            Any
Program:                              C:\\x\\python.exe
Action:                               Block

Rule Name:                            allowed workbench
----------------------------------------------------------------------
Enabled:                              Yes
Direction:                            In
Profiles:                             Private
Protocol:                             TCP
LocalPort:                            18800
Action:                               Allow
"""

ALLOW_ONLY = """Rule Name:                            allowed workbench
----------------------------------------------------------------------
Enabled:                              Yes
Direction:                            In
Profiles:                             Private
Protocol:                             TCP
LocalPort:                            18800
Action:                               Allow
"""


def run_script(*args: str) -> subprocess.CompletedProcess:
    command = [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", SCRIPT]
    command.extend(args)
    return subprocess.run(command, capture_output=True, text=True, timeout=180)


def plan_from(netsh_text: str, category: str = "Private", action: str = "firewall") -> dict:
    handle, path = tempfile.mkstemp(suffix=".txt")
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(netsh_text)
        result = run_script(
            "-Action", action, "-Json", "-NetshTextFile", path,
            "-NetworkCategory", category, "-LogDir", "logs",
        )
        if result.returncode != 0:
            raise AssertionError("script failed: {0}".format(result.stderr))
        return json.loads(result.stdout)
    finally:
        os.unlink(path)


class FirewallPlanTests(unittest.TestCase):
    def test_only_private_python_and_node_block_rules_are_deleted(self):
        plan = plan_from(PRIVATE_PYTHON_BLOCK)
        self.assertEqual(sorted(plan["deletes"]), ["node.exe", "python.exe"])

    def test_a_public_only_block_rule_is_left_alone(self):
        plan = plan_from(PRIVATE_PYTHON_BLOCK)
        self.assertNotIn("public-only block", plan["deletes"])

    def test_an_existing_allow_rule_is_never_deleted(self):
        plan = plan_from(PRIVATE_PYTHON_BLOCK)
        self.assertNotIn("allowed workbench", plan["deletes"])

    def test_the_allow_list_covers_both_ports_and_icmp_for_private_and_domain(self):
        plan = plan_from(PRIVATE_PYTHON_BLOCK)
        self.assertEqual(len(plan["adds"]), 3)
        ports = {entry["LocalPort"] for entry in plan["adds"]}
        self.assertEqual(ports, {"8766", "18800", "Any"})
        protocols = " ".join(entry["Protocol"] for entry in plan["adds"])
        self.assertIn("ICMPv4", protocols)
        for entry in plan["adds"]:
            self.assertEqual(entry["Profiles"], "Private,Domain")

    def test_deletes_come_before_adds(self):
        plan = plan_from(PRIVATE_PYTHON_BLOCK)
        self.assertEqual(plan["order"], ["deletes", "adds"])

    def test_a_non_private_profile_is_reported_as_not_ok(self):
        plan = plan_from(PRIVATE_PYTHON_BLOCK, category="Public")
        self.assertFalse(plan["network_category_ok"])

    def test_apply_refuses_while_the_profile_is_not_private(self):
        handle, path = tempfile.mkstemp(suffix=".txt")
        try:
            with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
                stream.write(PRIVATE_PYTHON_BLOCK)
            result = run_script(
                "-Action", "firewall", "-Apply", "-Json", "-NetshTextFile", path,
                "-NetworkCategory", "Public", "-LogDir", "logs",
            )
        finally:
            os.unlink(path)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("refusing to apply", result.stderr)


class AutostartPlanTests(unittest.TestCase):
    def plan(self) -> dict:
        result = run_script("-Action", "autostart", "-Json", "-LogDir", "logs")
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_hashi_runs_highest_and_every_other_component_limited(self):
        tasks = {entry["name"]: entry for entry in self.plan()["tasks"]}
        self.assertEqual(len(tasks), 5)
        self.assertEqual(tasks["HASHI"]["run_level"], "Highest")
        for name in ("Workbench v2", "Hashi Compute", "HLI Host", "SOK"):
            self.assertEqual(tasks[name]["run_level"], "Limited")

    def test_settings_allow_battery_start_unlimited_run_and_ignore_new(self):
        for entry in self.plan()["tasks"]:
            self.assertEqual(entry["trigger"], "AtLogOn")
            self.assertEqual(entry["execution_time_limit"], 0)
            self.assertEqual(entry["multiple_instances"], "IgnoreNew")
            self.assertFalse(entry["disallow_start_if_batteries"])
            self.assertFalse(entry["stop_if_going_on_batteries"])

    def test_every_wrapper_redirects_and_never_uses_star_redirect(self):
        for entry in self.plan()["tasks"]:
            self.assertTrue(entry["wrapper"].startswith('cmd /c "'))
            self.assertIn(">>", entry["wrapper"])
            self.assertIn("2>&1", entry["wrapper"])
            self.assertNotIn("*>>", entry["wrapper"])


class VerifyExitCodeTests(unittest.TestCase):
    def test_nothing_failed_but_nothing_could_be_verified_is_exit_two(self):
        handle, path = tempfile.mkstemp(suffix=".txt")
        try:
            with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
                stream.write(ALLOW_ONLY)
            result = run_script(
                "-Action", "verify", "-Json", "-NetshTextFile", path,
                "-NetworkCategory", "Private", "-LogDir", "logs",
                "-BaseUrl", "http://127.0.0.1:9", "-ApiBaseUrl", "http://127.0.0.1:9",
            )
        finally:
            os.unlink(path)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        checks = {entry["name"]: entry["status"] for entry in json.loads(result.stdout)["checks"]}
        self.assertEqual(checks["health_http_200"], "not_verified")
        self.assertEqual(checks["firewall_no_conflicting_block"], "pass")

    def test_a_remaining_block_rule_is_judged_wrong(self):
        handle, path = tempfile.mkstemp(suffix=".txt")
        try:
            with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
                stream.write(PRIVATE_PYTHON_BLOCK)
            result = run_script(
                "-Action", "verify", "-Json", "-NetshTextFile", path,
                "-NetworkCategory", "Private", "-LogDir", "logs",
                "-BaseUrl", "http://127.0.0.1:9", "-ApiBaseUrl", "http://127.0.0.1:9",
            )
        finally:
            os.unlink(path)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        checks = {entry["name"]: entry["status"] for entry in json.loads(result.stdout)["checks"]}
        self.assertEqual(checks["firewall_no_conflicting_block"], "fail")


class ScriptAndDocContractTests(unittest.TestCase):
    def test_script_keeps_continue_preference(self):
        with open(SCRIPT, encoding="utf-8") as stream:
            text = stream.read()
        self.assertIn("$ErrorActionPreference = 'Continue'", text)
        self.assertNotIn("$ErrorActionPreference = 'Stop'", text)

    def test_script_deletes_rules_before_it_adds_them(self):
        with open(SCRIPT, encoding="utf-8") as stream:
            text = stream.read()
        self.assertLess(
            text.index("Remove-NetFirewallRule"), text.index("New-NetFirewallRule")
        )

    def test_checklist_names_every_pitfall_and_demands_real_output(self):
        with open(DOC, encoding="utf-8") as stream:
            text = stream.read()
        for needle in (
            "TCP 8766",
            "TCP 18800",
            "ICMPv4",
            "Private",
            "python.exe",
            "node.exe",
            "ExecutionTimeLimit",
            "IgnoreNew",
            "2>&1",
            "ErrorActionPreference",
            "TokenVault",
            "BOM",
            "api_host",
            "ARM64",
            "CUDA",
            "NPU",
            "SOK",
            "remote_authenticated",
            "gateway_authenticated",
            "workbench_online",
            "remote_connection_fail",
            "HTTP 200",
        ):
            self.assertIn(needle, text, "checklist is missing {0!r}".format(needle))
        self.assertIn("不能指望", text)
        self.assertIn("退出码 2 不等于通过", text)


if __name__ == "__main__":
    unittest.main()