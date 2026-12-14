"""Firewall policy modes for the Hashi Remote listener.

The operator picks one of three modes and Remote keeps the inbound rules for
its own listening port aligned with that choice.

* ``manual``         Remote never edits firewall rules; the operator owns them.
* ``trusted_lan``    Rules cover the local subnet on the Domain and Private
                     profiles. Recommended default when a policy is enabled.
* ``strict_paired``  Same profiles, but the remote address is narrowed to the
                     addresses of paired peers. No paired peer means no rule.

Two invariants keep a network switch from widening access:

* :func:`rule_scope` can only ever produce the Domain and Private profiles, and
  :func:`assert_no_public` refuses a scope that names Public -- or that names no
  profile at all, which Windows reads as every profile.
* A scope is applied only when its :func:`fingerprint` changes, so joining an
  untrusted network never adds a broader rule on its own: at most it re-applies
  the same, already narrow, scope.

The module is deliberately free of Windows calls: it derives *what* the rules
should be, while ``bin/hashi_remote_ctl.ps1`` performs the change under its
existing elevation path.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any, Iterable, Sequence

POLICIES = ("manual", "trusted_lan", "strict_paired")
DEFAULT_POLICY = "trusted_lan"
POLICY_FILE = "firewall_policy.json"
STATE_FILE = "firewall_maintenance.json"
STATE_SCHEMA_VERSION = 1
DEFAULT_MIN_INTERVAL_SECONDS = 60.0
DEFAULT_STALE_AFTER_SECONDS = 6 * 3600.0
ALLOWED_PROFILES = ("Domain", "Private")
#: Profile names that would expose the listener to untrusted networks.
FORBIDDEN_PROFILES = frozenset({"public", "any", "all", ""})


class FirewallPolicyError(RuntimeError):
    """Raised when a policy value or a derived rule scope is not safe."""


def normalize_policy(value: Any) -> str:
    """Return a known policy name; unknown input falls back to the default."""

    raw = str(value or "").strip().lower().replace("-", "_").replace(" ", "_")
    return raw if raw in POLICIES else DEFAULT_POLICY


def _remote_dir(root: Path | str) -> Path:
    return Path(root) / "remote"


def policy_path(root: Path | str) -> Path:
    return _remote_dir(root) / POLICY_FILE


def state_path(root: Path | str) -> Path:
    return _remote_dir(root) / STATE_FILE


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(
        "w",
        encoding="utf-8",
        dir=str(path.parent),
        delete=False,
        prefix=path.name + ".",
        suffix=".tmp",
    )
    name = handle.name
    try:
        json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
        handle.flush()
        os.fsync(handle.fileno())
    except BaseException:
        handle.close()
        try:
            os.unlink(name)
        except OSError:
            pass
        raise
    handle.close()
    os.replace(name, path)


def read_policy(root: Path | str) -> tuple[bool, str, str]:
    """Read the policy file once and return ``(configured, policy, problem)``.

    Validation and the mode decision have to come from the same bytes. A
    second read can observe a concurrent write and fall back to the default,
    which widens rules the operator had deliberately narrowed.
    """

    path = policy_path(root)
    text = ""
    # A writer swaps the file in by renaming over it; a reader that opens at
    # that instant sees the name unresolvable for a moment although the file
    # is there before and after. Retry briefly so a swap is never mistaken
    # for "no policy configured", which would fall back to the default.
    for attempt in range(3):
        try:
            text = path.read_text(encoding="utf-8-sig")
            break
        except FileNotFoundError:
            if attempt == 2:
                return False, DEFAULT_POLICY, ""
            time.sleep(0.02)
        except PermissionError:
            # A sharing violation: the writer is mid-swap and still holds
            # the old file. Same window as above, same answer after retries.
            if attempt == 2:
                return True, DEFAULT_POLICY, "policy_unreadable"
            time.sleep(0.02)
        except OSError:
            return True, DEFAULT_POLICY, "policy_unreadable"
    try:
        raw = json.loads(text)
    except ValueError:
        return True, DEFAULT_POLICY, "policy_unreadable"
    if isinstance(raw, dict):
        declared = raw.get("policy")
        # A file that exists but names no usable mode is not "unset": reading
        # it as the default would widen rules the operator had narrowed.
        if (
            isinstance(declared, str)
            and normalize_policy(declared) == declared.strip().lower()
        ):
            return True, normalize_policy(declared), ""
    return True, DEFAULT_POLICY, "policy_invalid"


def load_policy(root: Path | str) -> str:
    """Read the configured policy. A missing or unreadable file means the default."""

    return read_policy(root)[1]


def policy_problem(root: Path | str) -> str:
    """Say why a configured policy cannot be trusted, or ``""`` when it can.

    An unreadable file must never be read as the default: falling back to
    ``trusted_lan`` would widen rules an operator had deliberately narrowed.
    """

    return read_policy(root)[2]


def is_configured(root: Path | str) -> bool:
    """True once an operator wrote a policy file for this instance.

    Auto-maintenance is gated on this flag: a fresh instance must not start
    editing host firewall rules without somebody asking for it.
    """

    # Go through ``read_policy`` so this answer inherits its brief retry: a
    # writer that swaps the file in by renaming leaves the name unresolvable
    # for an instant, and a bare ``is_file()`` would call that "unset" and let
    # a tick skip maintenance although the policy is right back afterwards.
    return read_policy(root)[0]


def save_policy(root: Path | str, value: Any) -> str:
    policy = normalize_policy(value)
    _write_json(
        policy_path(root),
        {
            "schema_version": STATE_SCHEMA_VERSION,
            "policy": policy,
            "updated_at": round(time.time(), 3),
        },
    )
    return policy


def load_state(root: Path | str) -> dict[str, Any]:
    try:
        raw = json.loads(state_path(root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def save_state(root: Path | str, payload: dict[str, Any]) -> None:
    _write_json(state_path(root), payload)


def _valid_port(port: Any) -> int:
    try:
        value = int(port)
    except (TypeError, ValueError) as exc:
        raise FirewallPolicyError("invalid_port") from exc
    if not 1 <= value <= 65535:
        raise FirewallPolicyError("invalid_port")
    return value


def usable_addresses(values: Iterable[Any] | None) -> list[str]:
    """Return sorted, de-duplicated unicast addresses from ``values``.

    Loopback, link-local and unspecified addresses never carry LAN traffic, so
    they are dropped instead of widening or churning a rule.
    """

    found: set[str] = set()
    for raw in values or ():
        text = str(raw or "").strip()
        if not text:
            continue
        try:
            address = ipaddress.ip_address(text)
        except ValueError:
            continue
        if address.is_loopback or address.is_link_local or address.is_unspecified:
            continue
        found.add(str(address))
    return sorted(found)


def assert_no_public(scope: dict[str, Any]) -> dict[str, Any]:
    """Refuse a scope that could expose the listener beyond Domain/Private."""

    profiles = [str(item).strip() for item in (scope.get("profiles") or ())]
    if not profiles:
        # An empty profile list is Windows' "all profiles", Public included.
        raise FirewallPolicyError("empty_profile_scope")
    for profile in profiles:
        if profile.lower() in FORBIDDEN_PROFILES:
            raise FirewallPolicyError(f"forbidden_profile:{profile}")
    unexpected = [profile for profile in profiles if profile not in ALLOWED_PROFILES]
    if unexpected:
        raise FirewallPolicyError("unexpected_profile:" + ",".join(unexpected))
    return scope


def rule_scope(
    policy: Any,
    *,
    port: Any,
    paired_addresses: Sequence[Any] = (),
) -> dict[str, Any] | None:
    """Desired inbound scope for ``policy``, or ``None`` when nothing is allowed.

    ``None`` means the operator owns the rules (``manual``); every other policy
    produces a scope, and ``strict_paired`` without a peer forbids the port.
    """

    normalized = normalize_policy(policy)
    if normalized == "manual":
        return None
    scope: dict[str, Any] = {
        "policy": normalized,
        "port": _valid_port(port),
        "profiles": list(ALLOWED_PROFILES),
    }
    if normalized == "strict_paired":
        # No paired peer means no permitted remote address. Return a real scope
        # with an empty list so the worker disables the rules instead of leaving
        # a previously broad rule alive.
        scope["remote_address"] = usable_addresses(paired_addresses)
    else:
        scope["remote_address"] = "LocalSubnet"
    return assert_no_public(scope)


def fingerprint(
    *,
    policy: Any,
    scope: dict[str, Any] | None,
    local_addresses: Iterable[Any] | None = None,
) -> str:
    """Stable digest of everything a rule set depends on.

    A port change, an address change (new IP or a different network) or a policy
    change each produce a different value; nothing else does, so an unchanged
    host is never rewritten on a timer.
    """

    payload = {
        "policy": normalize_policy(policy),
        "scope": scope,
        "local": usable_addresses(local_addresses),
    }
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]


def _as_float(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def maintenance_decision(
    *,
    policy: Any,
    scope: dict[str, Any] | None,
    fingerprint: str,
    state: dict[str, Any] | None,
    now: float | None = None,
    min_interval: float = DEFAULT_MIN_INTERVAL_SECONDS,
    stale_after: float = DEFAULT_STALE_AFTER_SECONDS,
    reconcile: bool = False,
) -> dict[str, Any]:
    """Decide whether this tick should rewrite the rules, and why."""

    current = time.time() if now is None else float(now)
    normalized = normalize_policy(policy)
    base = {"policy": normalized, "fingerprint": fingerprint, "at": round(current, 3)}
    if normalized == "manual":
        return {**base, "action": "skip", "reason": "policy_manual"}
    if scope is None:
        return {**base, "action": "skip", "reason": "no_permitted_scope"}
    record = state if isinstance(state, dict) else {}
    previous = str(record.get("fingerprint") or "")
    result = str(record.get("result") or "")
    attempt_at = _as_float(record.get("attempt_at"))
    applied_at = _as_float(record.get("applied_at"))
    cooling = bool(attempt_at) and current - attempt_at < float(min_interval)
    if previous != fingerprint:
        if cooling:
            return {**base, "action": "skip", "reason": "cooldown"}
        return {**base, "action": "apply", "reason": "scope_changed"}
    if result and result != "ok":
        if cooling:
            return {**base, "action": "skip", "reason": "cooldown"}
        return {**base, "action": "apply", "reason": "retry_after_failure"}
    if reconcile:
        if cooling:
            return {**base, "action": "skip", "reason": "cooldown"}
        return {**base, "action": "apply", "reason": "diagnostic_recheck"}
    if applied_at and current - applied_at >= float(stale_after):
        return {**base, "action": "apply", "reason": "periodic_recheck"}
    return {**base, "action": "skip", "reason": "unchanged"}
