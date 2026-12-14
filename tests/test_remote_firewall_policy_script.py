"""Static contract of the PowerShell side of the Remote firewall policy.

The elevated rule writer cannot run on CI, so these tests pin the invariants the
script must keep: three policy modes, ``manual`` short-circuiting before any rule
is read, no rule that could name the Public profile, and ``strict_paired``
narrowing to the addresses it was handed.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "bin" / "hashi_remote_ctl.ps1"


def _body() -> str:
    return SCRIPT.read_text(encoding="utf-8", errors="replace")


def test_the_ctl_exposes_the_three_policy_modes():
    body = _body()
    assert '[ValidateSet("manual", "trusted_lan", "strict_paired")]' in body
    assert '"firewall-policy"' in body
    assert "Set-RemoteDeclaredFirewallPolicy" in body
    assert "Get-RemoteDeclaredFirewallPolicy" in body


def test_manual_policy_short_circuits_before_any_rule_is_read():
    body = _body()
    manual = body.index('if ($PolicyName -eq "manual")')
    read = body.index("Get-NetFirewallRule -PolicyStore ActiveStore -Name $Names.Tcp")
    assert manual < read, "manual must return before the rules are inspected"
    assert 'skipped = "policy_manual"' in body


def test_no_rule_can_ever_name_the_public_profile():
    body = _body()
    assert not re.search(r'-Profile\s+@\("?Public', body)
    guard = body[body.index("function Assert-RemoteScopedProfiles"):]
    # Skip the declaration itself so the slice is the guard body up to the next function.
    guard = guard[: guard.index("function ", len("function Assert-RemoteScopedProfiles"))]
    assert '@("Public", "Any", "All")' in guard
    assert "Assert-RemoteScopedProfiles -Profiles" in body


def test_the_remote_rules_stay_on_domain_and_private():
    body = _body()
    assert len(re.findall(r'-Profile @\("Domain", "Private"\)', body)) >= 3
    assert 'Set-NetFirewallRule -PolicyStore ActiveStore -Name $Names.Tcp -Profile @("Domain", "Private")' in body


def test_strict_paired_uses_the_addresses_it_was_given():
    body = _body()
    assert "$TcpRemote = @($PairedAddress" in body
    assert 'skipped = "no_paired_peer"' in body
    assert 'tcp_rule_disabled_no_paired_peer' in body


def test_the_address_filter_uses_the_resolved_scope_not_a_literal_subnet():
    body = _body()
    assert "-RemoteAddress $TcpRemote -ErrorAction Stop" in body
    assert "-RemoteAddress $TcpRemote -Profile" in body
    # The mDNS discovery rule keeps its own local-subnet scope on purpose.
    assert "-LocalPort 5353 -RemoteAddress LocalSubnet" in body


def test_the_elevated_child_receives_the_policy_and_paired_addresses():
    body = _body()
    assert '"-Policy", $Policy,' in body
    # Several peers travel as one comma list in a single parameter occurrence:
    # PowerShell refuses a repeated [string[]] parameter, and -File binds the
    # value per argument instead of splitting it.
    assert '$PairedArguments = @("-PairedAddress", $JoinedAddresses)' in body
    assert '-join ","' in body
    assert "$TcpRemote = @($PairedAddress" in body
    assert "-Policy $Policy `" in body or "-Policy $Policy" in body
