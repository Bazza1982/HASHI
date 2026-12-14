"""Policy-mode contract for the Hashi Remote firewall (pure, no Windows calls)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from remote.api import firewall_policy as fp


def test_normalize_policy_accepts_the_three_modes():
    assert fp.normalize_policy("manual") == "manual"
    assert fp.normalize_policy(" trusted_lan ") == "trusted_lan"
    assert fp.normalize_policy("STRICT-PAIRED") == "strict_paired"


def test_an_unknown_policy_falls_back_to_the_recommended_default():
    assert fp.DEFAULT_POLICY == "trusted_lan"
    assert fp.normalize_policy("") == "trusted_lan"
    assert fp.normalize_policy("public") == "trusted_lan"
    assert fp.normalize_policy(None) == "trusted_lan"


def test_policy_round_trips_through_the_instance_file(tmp_path):
    assert fp.is_configured(tmp_path) is False
    assert fp.load_policy(tmp_path) == fp.DEFAULT_POLICY

    assert fp.save_policy(tmp_path, "strict_paired") == "strict_paired"

    assert fp.is_configured(tmp_path) is True
    assert fp.load_policy(tmp_path) == "strict_paired"
    stored = json.loads((Path(tmp_path) / "remote" / fp.POLICY_FILE).read_text(encoding="utf-8"))
    assert stored["policy"] == "strict_paired"
    assert stored["schema_version"] == fp.STATE_SCHEMA_VERSION


def test_a_corrupt_policy_file_falls_back_instead_of_failing(tmp_path):
    path = Path(tmp_path) / "remote" / fp.POLICY_FILE
    path.parent.mkdir(parents=True)
    path.write_text("{not json", encoding="utf-8")
    assert fp.load_policy(tmp_path) == fp.DEFAULT_POLICY


def test_manual_policy_never_touches_the_rules():
    assert fp.rule_scope("manual", port=8766) is None


def test_trusted_lan_scopes_the_local_subnet_on_private_profiles_only():
    scope = fp.rule_scope("trusted_lan", port=8766)
    assert scope == {
        "policy": "trusted_lan",
        "port": 8766,
        "profiles": ["Domain", "Private"],
        "remote_address": "LocalSubnet",
    }


def test_strict_paired_without_a_paired_peer_allows_nothing():
    # An empty address list is not "nothing to do": the worker disables the
    # rules instead of leaving a previously wide scope alive.
    scope = fp.rule_scope("strict_paired", port=8766)
    assert scope is not None and scope["remote_address"] == []
    empty = fp.rule_scope("strict_paired", port=8766, paired_addresses=[])
    assert empty is not None and empty["remote_address"] == []


def test_strict_paired_narrows_to_the_paired_addresses():
    scope = fp.rule_scope(
        "strict_paired",
        port=8766,
        paired_addresses=["192.168.0.9", "192.168.0.9", " 10.0.0.5 "],
    )
    assert scope["remote_address"] == ["10.0.0.5", "192.168.0.9"]
    assert scope["profiles"] == ["Domain", "Private"]


def test_loopback_and_link_local_addresses_never_widen_a_paired_scope():
    scope = fp.rule_scope(
        "strict_paired",
        port=8766,
        paired_addresses=["127.0.0.1", "169.254.3.4", "::1", "192.168.0.7"],
    )
    assert scope["remote_address"] == ["192.168.0.7"]
    unusable = fp.rule_scope("strict_paired", port=8766, paired_addresses=["127.0.0.1"])
    assert unusable is not None and unusable["remote_address"] == []


@pytest.mark.parametrize("port", [0, -1, 65536, "abc", None])
def test_an_invalid_port_is_refused(port):
    with pytest.raises(fp.FirewallPolicyError):
        fp.rule_scope("trusted_lan", port=port)


@pytest.mark.parametrize(
    "profiles",
    [["Public"], ["Domain", "Public"], [], ["Any"], ["All"], ["Domain", "Weird"]],
)
def test_a_scope_that_could_expose_public_is_always_refused(profiles):
    with pytest.raises(fp.FirewallPolicyError):
        fp.assert_no_public({"profiles": profiles})


def test_every_derived_scope_stays_on_private_profiles():
    for policy in ("trusted_lan", "strict_paired"):
        scope = fp.rule_scope(policy, port=8766, paired_addresses=["192.168.0.9"])
        assert scope["profiles"] == ["Domain", "Private"]


def _scope(policy="trusted_lan", port=8766, peers=()):
    return fp.rule_scope(policy, port=port, paired_addresses=peers)


def test_fingerprint_changes_with_port_addresses_and_policy():
    base = fp.fingerprint(policy="trusted_lan", scope=_scope(), local_addresses=["192.168.0.5"])
    assert base == fp.fingerprint(
        policy="trusted_lan", scope=_scope(), local_addresses=["192.168.0.5"]
    )
    # Port change.
    assert base != fp.fingerprint(
        policy="trusted_lan", scope=_scope(port=8767), local_addresses=["192.168.0.5"]
    )
    # Different network (new IP).
    assert base != fp.fingerprint(
        policy="trusted_lan", scope=_scope(), local_addresses=["192.168.1.5"]
    )
    # Policy change.
    assert base != fp.fingerprint(
        policy="strict_paired",
        scope=_scope("strict_paired", peers=["192.168.0.9"]),
        local_addresses=["192.168.0.5"],
    )


def test_a_fresh_instance_applies_on_the_first_tick():
    decision = fp.maintenance_decision(
        policy="trusted_lan", scope=_scope(), fingerprint="f1", state={}, now=1000.0
    )
    assert (decision["action"], decision["reason"]) == ("apply", "scope_changed")


def test_a_network_or_port_change_triggers_a_rewrite():
    state = {"fingerprint": "f1", "result": "ok", "attempt_at": 900.0, "applied_at": 900.0}
    decision = fp.maintenance_decision(
        policy="trusted_lan", scope=_scope(), fingerprint="f2", state=state, now=1000.0
    )
    assert (decision["action"], decision["reason"]) == ("apply", "scope_changed")


def test_an_unchanged_host_is_left_alone():
    state = {"fingerprint": "f1", "result": "ok", "attempt_at": 950.0, "applied_at": 950.0}
    decision = fp.maintenance_decision(
        policy="trusted_lan", scope=_scope(), fingerprint="f1", state=state, now=1000.0
    )
    assert (decision["action"], decision["reason"]) == ("skip", "unchanged")


def test_a_failed_repair_is_retried_after_the_cooldown():
    state = {"fingerprint": "f1", "result": "failed", "attempt_at": 990.0, "applied_at": 0.0}
    cooling = fp.maintenance_decision(
        policy="trusted_lan", scope=_scope(), fingerprint="f1", state=state, now=1000.0
    )
    assert (cooling["action"], cooling["reason"]) == ("skip", "cooldown")
    retry = fp.maintenance_decision(
        policy="trusted_lan", scope=_scope(), fingerprint="f1", state=state, now=1100.0
    )
    assert (retry["action"], retry["reason"]) == ("apply", "retry_after_failure")


def test_a_scope_change_waits_out_the_cooldown():
    state = {"fingerprint": "f1", "result": "ok", "attempt_at": 990.0, "applied_at": 990.0}
    decision = fp.maintenance_decision(
        policy="trusted_lan", scope=_scope(), fingerprint="f2", state=state, now=1000.0
    )
    assert (decision["action"], decision["reason"]) == ("skip", "cooldown")


def test_manual_and_empty_scopes_are_skipped_with_a_reason():
    manual = fp.maintenance_decision(
        policy="manual", scope=None, fingerprint="f", state={}, now=1.0
    )
    assert (manual["action"], manual["reason"]) == ("skip", "policy_manual")
    empty = fp.maintenance_decision(
        policy="strict_paired", scope=None, fingerprint="f", state={}, now=1.0
    )
    assert (empty["action"], empty["reason"]) == ("skip", "no_permitted_scope")


def test_a_long_lived_scope_is_rechecked_periodically():
    # ``applied_at`` of 0 means "never applied", so start from a real stamp.
    state = {"fingerprint": "f1", "result": "ok", "attempt_at": 5.0, "applied_at": 5.0}
    decision = fp.maintenance_decision(
        policy="trusted_lan",
        scope=_scope(),
        fingerprint="f1",
        state=state,
        now=5.0 + fp.DEFAULT_STALE_AFTER_SECONDS + 10.0,
    )
    assert (decision["action"], decision["reason"]) == ("apply", "periodic_recheck")


def test_state_round_trips_and_survives_corruption(tmp_path):
    fp.save_state(tmp_path, {"fingerprint": "abc", "result": "ok"})
    assert fp.load_state(tmp_path)["fingerprint"] == "abc"

    (Path(tmp_path) / "remote" / fp.STATE_FILE).write_text("nonsense", encoding="utf-8")
    assert fp.load_state(tmp_path) == {}
