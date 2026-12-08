"""Acceptance for scripts/harden_new_machine_deployment.ps1 and the deploy checklist.

These run the real script with -NetshTextFile/-NetworkCategory fixtures: no host
firewall rule and no scheduled task is created or removed here.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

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


OWN_PORT_BLOCK = """Rule Name:                            block 8766
----------------------------------------------------------------------
Enabled:                              Yes
Direction:                            In
Profiles:                             Private
LocalPort:                            8766
Protocol:                             TCP
Action:                               Block
"""

UNRELATED_ANY_PORT_BLOCK = """Rule Name:                            unrelated app
----------------------------------------------------------------------
Enabled:                              Yes
Direction:                            In
Profiles:                             Private
LocalPort:                            Any
Protocol:                             TCP
Action:                               Block
Program:                              C:\\Tools\\unrelated.exe
"""

EMPTY_NETSH = """
"""


def run_script(*args: str) -> subprocess.CompletedProcess:
    command = [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", SCRIPT]
    command.extend(args)
    return subprocess.run(command, capture_output=True, text=True, timeout=180)


def plan_from(netsh_text: str, category: str = "Private", action: str = "firewall", extra: "list[str] | None" = None) -> dict:
    handle, path = tempfile.mkstemp(suffix=".txt")
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(netsh_text)
        args = [
            "-Action", action, "-Json", "-NetshTextFile", path,
            "-NetworkCategory", category, "-LogDir", "logs",
        ]
        args.extend(extra or [])
        result = run_script(*args)
        if result.returncode != 0:
            raise AssertionError("script failed: {0}".format(result.stderr))
        return json.loads(result.stdout)
    finally:
        os.unlink(path)


class FirewallPlanTests(unittest.TestCase):
    def test_program_blocks_are_flipped_not_deleted_and_only_under_code_root(self):
        # Windows re-creates its own python/node Blocks after a reboot, so they are flipped to Allow by
        # Name; only interpreters under -CodeRoot are touched and the rest is reported, never deleted.
        plan = plan_from(PRIVATE_PYTHON_BLOCK, extra=["-CodeRoot", "C:\\Users\\x"])
        self.assertEqual(list(plan["deletes"]), [])
        self.assertEqual(sorted(plan["flips"]), ["python.exe"])
        self.assertEqual([entry["name"] for entry in plan["ignored_blocks"]], ["node.exe"])

    def test_an_unrelated_any_port_block_is_never_selected(self):
        plan = plan_from(UNRELATED_ANY_PORT_BLOCK)
        self.assertEqual(list(plan["deletes"]), [])
        self.assertEqual(list(plan["flips"]), [])
        self.assertEqual(list(plan["ignored_blocks"]), [])

    def test_a_block_that_names_our_own_port_is_deleted(self):
        plan = plan_from(OWN_PORT_BLOCK)
        self.assertEqual(list(plan["deletes"]), ["block 8766"])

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
        handle, path = tempfile.mkstemp(suffix=".json")
        try:
            with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
                json.dump({name: sys.executable + " -B -m demo" for name in TIERS}, stream)
            plan = plan_from("", action="autostart", extra=["-CommandsFile", path])
        finally:
            os.unlink(path)
        self.assertEqual(plan["unconfigured"], [])
        for entry in plan["tasks"]:
            self.assertTrue(entry["wrapper"].startswith('cmd /c "'))
            self.assertIn(">>", entry["wrapper"])
            self.assertIn("2>&1", entry["wrapper"])
            self.assertNotIn("*>>", entry["wrapper"])
            self.assertNotIn("<command>", entry["wrapper"])

    def test_a_tier_without_a_command_is_unconfigured_and_never_registered(self):
        plan = plan_from("", action="autostart")
        self.assertEqual(sorted(plan["unconfigured"]), sorted(TIERS))
        for entry in plan["tasks"]:
            self.assertIsNone(entry["wrapper"])
            self.assertFalse(entry["configured"])


TIERS = ("HASHI", "Workbench v2", "Hashi Compute", "HLI Host", "SOK")


def _write_netsh(text: str) -> str:
    handle, path = tempfile.mkstemp(suffix=".txt")
    with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
        stream.write(text)
    return path


class VerifyEvidenceTests(unittest.TestCase):
    def test_missing_log_and_peer_evidence_exits_two_not_zero(self):
        path = _write_netsh(EMPTY_NETSH)
        try:
            result = run_script(
                "-Action", "verify", "-Json", "-NetshTextFile", path,
                "-NetworkCategory", "Private", "-LogDir", "logs",
                "-BaseUrl", "http://127.0.0.1:9", "-ApiBaseUrl", "http://127.0.0.1:9",
            )
        finally:
            os.unlink(path)
        payload = json.loads(result.stdout)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        checks = {entry["name"]: entry for entry in payload["checks"]}
        self.assertEqual(checks["workbench_log_clean"]["status"], "not_verified")
        self.assertEqual(checks["peer_remote_health"]["status"], "not_verified")
        self.assertEqual(checks["api_agents_list"]["status"], "not_verified")

    def test_a_given_but_missing_log_is_a_failure(self):
        path = _write_netsh(EMPTY_NETSH)
        try:
            result = run_script(
                "-Action", "verify", "-Json", "-NetshTextFile", path,
                "-NetworkCategory", "Private", "-LogDir", "logs",
                "-BaseUrl", "http://127.0.0.1:9", "-ApiBaseUrl", "http://127.0.0.1:9",
                "-LogPath", os.path.join(tempfile.gettempdir(), "definitely-absent-51876.log"),
            )
        finally:
            os.unlink(path)
        checks = {entry["name"]: entry for entry in json.loads(result.stdout)["checks"]}
        self.assertEqual(checks["workbench_log_clean"]["status"], "fail")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)

    def test_http_500_counts_as_failure_not_unverified(self):
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(500)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                return

        server = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = "http://127.0.0.1:{0}".format(server.server_address[1])
        path = _write_netsh(EMPTY_NETSH)
        try:
            result = run_script(
                "-Action", "verify", "-Json", "-NetshTextFile", path,
                "-NetworkCategory", "Private", "-LogDir", "logs",
                "-BaseUrl", base, "-ApiBaseUrl", base, "-WorkbenchUrl", base + "/",
            )
        finally:
            os.unlink(path)
            server.shutdown()
            server.server_close()
        checks = {entry["name"]: entry for entry in json.loads(result.stdout)["checks"]}
        self.assertEqual(checks["health_http_200"]["status"], "fail")
        self.assertEqual(checks["health_http_200"]["detail"], "HTTP 500")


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
                stream.write(OWN_PORT_BLOCK)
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

class ReviewRoundThreeGuards(unittest.TestCase):
    """Regressions for the round-2 review: rule ownership, autostart validation, honest verification."""

    def test_a_nonexistent_program_is_not_configured(self):
        missing = os.path.join("C:" + os.sep, "no-such-dir", "missing.exe")
        handle, path = tempfile.mkstemp(suffix=".json")
        try:
            with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
                json.dump({name: missing + " -B -m demo" for name in TIERS}, stream)
            plan = plan_from("", action="autostart", extra=["-CommandsFile", path])
        finally:
            os.unlink(path)
        self.assertEqual(sorted(plan["unconfigured"]), sorted(TIERS))
        for entry in plan["tasks"]:
            self.assertFalse(entry["configured"], entry["name"])
            self.assertIn("program not found", entry["problem"])

    def test_a_nested_sibling_directory_is_not_under_the_code_root(self):
        program = os.path.join("C:" + os.sep, "Fixture", "HASHI-other", "node.exe")
        root = os.path.join("C:" + os.sep, "Fixture", "HASHI")
        netsh = (
            "Rule Name:                            sibling node block\n"
            "----------------------------------------------------------------------\n"
            "Enabled:                              Yes\n"
            "Direction:                            In\n"
            "Profiles:                             Private\n"
            "Protocol:                             TCP\n"
            "LocalPort:                            Any\n"
            "Program:                              " + program + "\n"
            "Action:                               Block\n"
        )
        plan = plan_from(netsh, extra=["-CodeRoot", root])
        self.assertEqual(list(plan["flips"]), [])
        self.assertEqual([entry["program"] for entry in plan["ignored_blocks"]], [program])

    def test_a_udp_block_on_our_port_is_left_alone(self):
        netsh = (
            "Rule Name:                            unrelated udp 8766\n"
            "----------------------------------------------------------------------\n"
            "Enabled:                              Yes\n"
            "Direction:                            In\n"
            "Profiles:                             Private\n"
            "Protocol:                             UDP\n"
            "LocalPort:                            8766\n"
            "Action:                               Block\n"
        )
        plan = plan_from(netsh)
        self.assertEqual(list(plan["deletes"]), [])
        self.assertEqual([entry["name"] for entry in plan["ignored_blocks"]], ["unrelated udp 8766"])

    def test_a_missing_program_rule_is_planned_for_an_interpreter_under_the_root(self):
        interpreter = sys.executable
        plan = plan_from(
            "",
            extra=["-CodeRoot", os.path.dirname(interpreter), "-InterpreterPaths", interpreter],
        )
        self.assertEqual(len(plan["program_allows"]), 1)
        self.assertEqual(plan["program_allows"][0]["program"], interpreter)

    def test_a_port_block_scoped_to_another_program_is_kept(self):
        netsh = """\
Rule Name:                            unrelated app block
----------------------------------------------------------------------
Enabled:                              Yes
Direction:                            In
Profiles:                             Private
Protocol:                             TCP
LocalPort:                            8766
Program:                              C:\\Tools\\unrelated.exe
Action:                               Block
"""
        plan = plan_from(netsh)
        self.assertEqual(list(plan["deletes"]), [])
        self.assertEqual([entry["name"] for entry in plan["ignored_blocks"]], ["unrelated app block"])

    def test_a_public_only_allow_does_not_cover_the_private_listener(self):
        interpreter = sys.executable
        netsh = """\
Rule Name:                            public only allow
----------------------------------------------------------------------
Enabled:                              Yes
Direction:                            In
Profiles:                             Public
Protocol:                             TCP
LocalPort:                            Any
Program:                              {program}
Action:                               Allow
""".format(program=interpreter)
        plan = plan_from(netsh, extra=["-CodeRoot", os.path.dirname(interpreter), "-InterpreterPaths", interpreter])
        self.assertEqual(len(plan["program_allows"]), 1)
        self.assertEqual(plan["program_allows"][0]["program"], interpreter)

    def test_an_existing_private_allow_still_covers_the_listener(self):
        interpreter = sys.executable
        netsh = """\
Rule Name:                            private allow
----------------------------------------------------------------------
Enabled:                              Yes
Direction:                            In
Profiles:                             Private, Domain
Protocol:                             TCP
LocalPort:                            Any
Program:                              {program}
Action:                               Allow
""".format(program=interpreter)
        plan = plan_from(netsh, extra=["-CodeRoot", os.path.dirname(interpreter), "-InterpreterPaths", interpreter])
        self.assertEqual(list(plan["program_allows"]), [])


    def test_the_precheck_and_the_task_use_the_same_entry_and_work_dir(self):
        root = tempfile.mkdtemp(prefix="hashi-root-")
        script = os.path.join(root, "fixture-start.cmd")
        with open(script, "w", encoding="utf-8", newline="\n") as stream:
            stream.write("@echo off\n")
        handle, path = tempfile.mkstemp(suffix=".json")
        try:
            with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
                json.dump({"HASHI": "./fixture-start.cmd"}, stream)
            plan = plan_from("", action="autostart", extra=["-CommandsFile", path, "-CodeRoot", root])
        finally:
            os.unlink(path)
        entry = {item["name"]: item for item in plan["tasks"]}["HASHI"]
        self.assertTrue(entry["configured"])
        self.assertIn(script, entry["wrapper_command"])
        self.assertEqual(os.path.normcase(entry["working_directory"]), os.path.normcase(root))


class _JsonHandler(BaseHTTPRequestHandler):
    agents_body = b"{}"

    def do_GET(self):
        if self.path == "/health":
            body = b'{"status":"ok","instance":{"instance_id":"self-instance"}}'
        elif self.path == "/api/agents":
            body = self.agents_body
        elif self.path == "/api/hashi/connections":
            body = b'{"mode":"standalone"}'
        else:
            body = b"ok"
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


class VerifyHonestyTests(unittest.TestCase):
    def _verify(self, extra, netsh_text=None, loopback_peer=False):
        path = _write_netsh(netsh_text or EMPTY_NETSH)
        server = HTTPServer(("127.0.0.1", 0), _JsonHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = "http://127.0.0.1:{0}".format(server.server_address[1])
        peer = ("-PeerBaseUrl", base, "-PeerApiToken", "t") if loopback_peer else tuple()
        try:
            result = run_script(
                "-Action", "verify", "-Json", "-NetshTextFile", path,
                "-NetworkCategory", "Private", "-LogDir", "logs",
                "-BaseUrl", base, "-ApiBaseUrl", base, "-WorkbenchApiUrl", base,
                "-WorkbenchUrl", base + "/", *peer, *extra,
            )
        finally:
            os.unlink(path)
            server.shutdown()
            server.server_close()
        self.assertIn(result.returncode, (0, 1, 2), result.stderr)
        payload = json.loads(result.stdout)
        return payload, {entry["name"]: entry for entry in payload["checks"]}

    def test_an_empty_agent_object_is_not_one_agent(self):
        payload, checks = self._verify(["-ApiToken", "t"])
        self.assertEqual(checks["api_agents_list"]["status"], "fail")
        self.assertEqual(checks["api_agents_list"]["detail"], "agent list is empty")

    def test_a_loopback_peer_is_not_accepted_as_the_reverse_direction(self):
        payload, checks = self._verify([], loopback_peer=True)
        self.assertEqual(checks["peer_remote_health"]["status"], "not_verified")
        self.assertIn("this machine", checks["peer_remote_health"]["detail"])

    def test_a_peer_receipt_is_what_proves_the_reverse_direction(self):
        _, without = self._verify([], loopback_peer=True)
        self.assertEqual(without["peer_reverse_receipt"]["status"], "not_verified")
        handle, path = tempfile.mkstemp(suffix=".json")
        try:
            with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
                json.dump({"peer_instance": "self-instance", "reached_instance": "self-instance", "authenticated": True}, stream)
            _, with_receipt = self._verify(["-PeerReceiptFile", path], loopback_peer=True)
        finally:
            os.unlink(path)
        self.assertEqual(with_receipt["peer_reverse_receipt"]["status"], "pass")
        self.assertIn("authenticated", with_receipt["peer_reverse_receipt"]["detail"])

    def test_a_residual_program_block_fails_the_firewall_check(self):
        root = os.path.join("C:" + os.sep, "Users", "x")
        payload, checks = self._verify(["-CodeRoot", root], netsh_text=PRIVATE_PYTHON_BLOCK)
        self.assertEqual(checks["firewall_no_conflicting_block"]["status"], "fail")
        self.assertIn("python.exe", checks["firewall_no_conflicting_block"]["detail"])

def _netsh_rule(name, **fields):
    values = {
        "Enabled": "Yes",
        "Direction": "In",
        "Profiles": "Private",
        "Protocol": "TCP",
        "Action": "Block",
    }
    values.update({k: v for k, v in fields.items() if v is not None})
    lines = ["Rule Name:                            " + name, "-" * 70]
    for key in ["Enabled", "Direction", "Profiles", "Protocol", "LocalPort",
                "LocalIP", "LocalAddress", "RemoteIP", "RemoteAddress", "Program", "Action"]:
        if values.get(key):
            lines.append("%-37s%s" % (key + ":", values[key]))
    return "\n".join(lines) + "\n"


class RoundFiveRuleOwnershipTests(unittest.TestCase):
    """Round 5: a Block is only ours to delete when ownership is proven."""

    def test_a_remote_scoped_block_on_our_port_is_kept_and_reported(self):
        text = _netsh_rule("operator peer block", LocalPort="8766", RemoteIP="10.9.8.7")
        plan = plan_from(text)
        self.assertEqual(list(plan["deletes"]), [])
        self.assertEqual([entry["name"] for entry in plan["unclear_blocks"]], ["operator peer block"])

    def test_local_address_scopes_are_kept_on_both_change_paths(self):
        for address_field in ("LocalIP", "LocalAddress"):
            with self.subTest(address_field=address_field):
                scope = {address_field: "192.0.2.10", "RemoteIP": "Any"}
                port_rule = _netsh_rule("operator port policy", LocalPort="8766", **scope)
                program_rule = _netsh_rule(
                    "operator program policy", Program=r"C:\Users\x\python.exe", **scope
                )
                plan = plan_from(port_rule + "\n" + program_rule, extra=["-CodeRoot", r"C:\Users\x"])
                self.assertEqual((plan["deletes"], plan["flips"]), ([], []))
                self.assertCountEqual(
                    [entry["name"] for entry in plan["unclear_blocks"]],
                    ["operator port policy", "operator program policy"],
                )

    def test_name_based_changes_keep_an_address_scoped_rule_sharing_the_name(self):
        for candidate in ({"LocalPort": "8766"}, {"Program": r"C:\Users\x\python.exe"}):
            with self.subTest(candidate=candidate):
                unscoped = _netsh_rule("shared fixture name", **candidate)
                scoped = _netsh_rule("shared fixture name", LocalIP="192.0.2.20", LocalPort="443")
                plan = plan_from(unscoped + "\n" + scoped, extra=["-CodeRoot", r"C:\Users\x"])
                self.assertEqual(plan["deletes"], [])
                self.assertEqual(plan["flips"], [])
                self.assertEqual([entry["name"] for entry in plan["unclear_blocks"]], ["shared fixture name"])

    def test_a_universal_program_block_is_not_silently_ignored(self):
        text = _netsh_rule("devtools blanket block", LocalPort="8766", Program="Any")
        plan = plan_from(text)
        self.assertEqual(list(plan["deletes"]), ["devtools blanket block"])
        self.assertEqual(list(plan["unclear_blocks"]), [])

    def test_an_allow_on_another_port_does_not_cover_our_listener(self):
        root = tempfile.mkdtemp(prefix="hashi-root-")
        program = os.path.join(root, "python.exe")
        with open(program, "wb") as stream:
            stream.write(b"MZ")
        text = "Rule Name:                            half open\n"
        text += "-" * 70 + "\n"
        for key in ["Enabled", "Direction", "Profiles", "Protocol", "LocalPort", "Program", "Action"]:
            value = {
                "Enabled": "Yes", "Direction": "In", "Profiles": "Private",
                "Protocol": "TCP", "LocalPort": "12345", "Program": program, "Action": "Allow",
            }[key]
            text += "%-37s%s\n" % (key + ":", value)
        plan = plan_from(text, extra=["-CodeRoot", root, "-InterpreterPaths", program])
        self.assertEqual([entry["program"] for entry in plan["program_allows"]], [program])

    def test_the_task_log_path_is_absolute_and_shared(self):
        root = tempfile.mkdtemp(prefix="hashi-root-")
        script = os.path.join(root, "fixture-start.cmd")
        with open(script, "w", encoding="utf-8", newline="\n") as stream:
            stream.write("@echo off\n")
        handle, path = tempfile.mkstemp(suffix=".json")
        try:
            with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
                json.dump({"HASHI": "./fixture-start.cmd"}, stream)
            plan = plan_from("", action="autostart", extra=["-CommandsFile", path, "-CodeRoot", root])
        finally:
            os.unlink(path)
        entry = {item["name"]: item for item in plan["tasks"]}["HASHI"]
        self.assertTrue(entry["configured"])
        self.assertIn(os.path.join(root, "logs", "hashi.out.log"), entry["wrapper"])


class RoundFiveReceiptTests(VerifyHonestyTests):
    """Round 5: the reverse-direction receipt must carry peer identity and authentication."""

    def _receipt(self, payload):
        handle, path = tempfile.mkstemp(suffix=".json")
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(payload, stream)
        return path

    def test_a_receipt_from_another_peer_is_refused(self):
        path = self._receipt({"peer_instance": "peer-x", "reached_instance": "self-instance", "authenticated": True})
        try:
            _payload, checks = self._verify(["-PeerReceiptFile", path], loopback_peer=True)
        finally:
            os.unlink(path)
        self.assertEqual(checks["peer_reverse_receipt"]["status"], "fail")
        self.assertIn("peer-x", checks["peer_reverse_receipt"]["detail"])

    def test_a_receipt_without_authentication_is_refused(self):
        path = self._receipt({"peer_instance": "self-instance", "reached_instance": "self-instance"})
        try:
            _payload, checks = self._verify(["-PeerReceiptFile", path], loopback_peer=True)
        finally:
            os.unlink(path)
        self.assertEqual(checks["peer_reverse_receipt"]["status"], "fail")
        self.assertIn("authenticated", checks["peer_reverse_receipt"]["detail"])

    def test_a_remote_scoped_program_block_is_not_flipped(self):
        # The delete path keeps a Block that names one remote address; the flip path must not call the
        # same rule satisfied either, or one peer's scope is reported as the whole requirement.
        text = _netsh_rule("operator python block", Program="C:\\Users\\x\\python.exe", RemoteIP="10.9.8.7")
        plan = plan_from(text, extra=["-CodeRoot", "C:\\Users\\x"])
        self.assertEqual(list(plan["flips"]), [])
        self.assertEqual([entry["name"] for entry in plan["unclear_blocks"]], ["operator python block"])

    def test_a_receipt_without_a_peer_identity_is_refused(self):
        path = self._receipt({"reached_instance": "self-instance", "authenticated": True})
        try:
            _payload, checks = self._verify(["-PeerReceiptFile", path], loopback_peer=True)
        finally:
            os.unlink(path)
        self.assertEqual(checks["peer_reverse_receipt"]["status"], "fail")
        self.assertIn("names no peer", checks["peer_reverse_receipt"]["detail"])

    def test_a_receipt_with_a_string_authentication_is_not_a_boolean(self):
        path = self._receipt({"peer_instance": "self-instance", "reached_instance": "self-instance", "authenticated": "true"})
        try:
            _payload, checks = self._verify(["-PeerReceiptFile", path], loopback_peer=True)
        finally:
            os.unlink(path)
        self.assertEqual(checks["peer_reverse_receipt"]["status"], "fail")
        self.assertIn("authenticated", checks["peer_reverse_receipt"]["detail"])
