"""Optional Supervision M1 backend: roles, three switches, pairing and dispatch.

Supervision is an opt-in, self-contained product module. It owns exactly two
documents per instance:

* ``<bridge_home>/state/supervision.json`` — the role, the three independent
  switches, pairing metadata, the managed-side configuration overlay, the
  policy version and the bounded replay window. It carries no secret.
* ``<bridge_home>/state/supervision_credential.json`` — the one-machine
  one-secret pairing credential, marked ``managed`` and published private. No
  endpoint returns it; status reports only whether it exists and a fingerprint.

Deliberate limits (PIT):

* One pairing secret per managed machine, presented by both sides. Direction is
  enforced by allowlists rather than by key material: the Administrator accepts
  only upstream reports (``heartbeat`` / ``receipt`` / ``event`` / ``unpair``)
  and the Managed instance accepts only ``apply`` / ``unpair``. No read, admin,
  Workbench or HChat route accepts the peer credential, so a peer token cannot
  read anything back.
* The managed configuration overlay is a separate document. A dispatch that
  validates writes through the entries the runtime reads, and is rolled back
  (the rollback result is reported) when any section fails; unmanaging clears
  only Supervision state and supervised credential slots, so the user's own
  configuration and keys survive. That is the "zero coupling" red line.
* Anti-replay is one monotonic ``policy_version`` plus a unique ``command_id``
  per dispatch, with a bounded window of already applied commands.
* Every route lives on the existing Backend API listener. Peer routes add no
  service, port or process; they reuse whatever route already reaches the
  instance (LAN / VPN / configured tunnel).
* Nothing imports this module at global scope. If it fails to import or
  initialise, chat, Telegram, HChat and every other feature keep working: the
  routes are simply absent.

M1 has no scheduler: heartbeats are explicit calls, so an Administrator being
offline never affects a Managed instance's own operation.
"""

from __future__ import annotations

import copy
import hashlib
import ipaddress
import json
import logging
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit

from orchestrator import supervision_guard, supervision_privacy
from orchestrator.config_json import (
    ConfigConflictError,
    ConfigDocument,
    new_config_json,
    read_config_json,
    write_config_json,
)

STATE_NAME = "supervision.json"
CREDENTIAL_NAME = "supervision_credential.json"
TOKEN_HEADER = "X-HASHI-Supervision-Token"

LOCAL_BASE = "/api/v1/supervision"
PEER_PAIR_CONFIRM = LOCAL_BASE + "/peer/pair-confirm"
PEER_REPORT = LOCAL_BASE + "/peer/report"
PEER_APPLY = LOCAL_BASE + "/peer/apply"
PEER_UNPAIR = LOCAL_BASE + "/peer/unpair"

ROLE_STANDALONE = "standalone"
ROLE_ADMINISTRATOR = "administrator"
ROLE_MANAGED = "managed"

# A rollback has three outcomes, not two: this call removed the pairing, a
# concurrent local removal already left Standalone, or the state could not be
# written and the pairing is still on disk. Reporting the last one as
# Standalone would describe an instance that is still Managed.
ROLLBACK_DONE = "removed"
ROLLBACK_ALREADY = "standalone"
ROLLBACK_FAILED = "failed"

_STATE_KEYS = (
    "role",
    "administrator",
    "managed",
    "invites",
    "overlay",
    "policy_version",
    "seen_commands",
    "last_apply",
    "audit",
    "events",
)
ROLES = (ROLE_STANDALONE, ROLE_ADMINISTRATOR, ROLE_MANAGED)

SWITCHES = ("administration", "control", "supervision")

REPORT_KINDS = ("heartbeat", "receipt", "event", "unpair")
# A pairing acknowledgement is not supervision data: it answers with every
# switch off and records nothing, so a default instance can be confirmed as
# an administrator without enabling a supervision surface.
PEER_ACK_KIND = "hello"
EVENT_KINDS = (
    "agent.started",
    "agent.stopped",
    "task.completed",
    "task.failed",
    "instance.online",
    "instance.offline",
    "supervision.attached",
    "clock_skew",
    "state_modified",
)
SECTIONS = ("model", "credentials", "compute_voice", "agent", "control")


#: ``(resolved, names)`` so an empty catalogue is cached too instead of being
#: re-imported on every report.
_MODEL_CATALOGUE: tuple[bool, frozenset[str] | None] = (False, None)


def _trusted_models() -> frozenset[str] | None:
    """The models this host actually runs, or ``None`` when that is unknowable.

    A model name in an outbound report is a claim about what ran here, so it has
    to come from the backend registry instead of merely looking like a model.  An
    unreadable catalogue leaves the shape rule in place rather than silently
    deleting every model name.
    """

    global _MODEL_CATALOGUE
    ready, names = _MODEL_CATALOGUE
    if not ready:
        try:
            from orchestrator.model_catalog import available_gateway_models

            found = frozenset(str(m) for m in available_gateway_models() if str(m or ""))
        except Exception:
            # Not cached: a transient catalogue failure must be retried on the
            # next report instead of pinning this process to the shape rule.
            _MODEL_CATALOGUE = (False, None)
            return None
        names = found or None
        _MODEL_CATALOGUE = (True, names)
    return names

CLOCK_SKEW_SECONDS = 120.0
MAX_EVENTS = 50
# One deferred departure notice per pairing this machine still owes an answer.
MAX_ROLLBACK_NOTICES = 8
MAX_AUDIT = 50
# A claim only leases the entry: if the process dies between the claim and
# the post, the entry becomes claimable again once the lease runs out
# instead of being lost with the queue it was taken out of.
CLAIM_LEASE_SECONDS = 120.0

INVITE_TTL_SECONDS = 900.0
MAX_INVITES = 8
MAX_MANAGED = 32
MAX_SEEN_REPORTS = 50
#: How many accepted peer events may inform the administrator's summary.
MAX_RECEIVED = 200
#: Only activity inside this window is counted; a daily report asks for a day.
RECEIVED_WINDOW_SECONDS = 24 * 60 * 60
MAX_SEEN_COMMANDS = 100
MAX_EVENT_FIELDS = 10
# Bounded fan-out: one hung instance costs its own timeout only.
DISPATCH_WORKERS = 4
APPLY_TIMEOUT_SECONDS = 10.0
REPORT_TIMEOUT_SECONDS = 5.0

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
PROVIDER_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,39}$")
ENDPOINT_RE = re.compile(r"^https?://[^\s/]+$")
# An upstream event may describe what happened, never carry a secret.
_SENSITIVE_FIELD_RE = re.compile(
    r"(token|secret|password|passwd|api[_-]?key|credential|cookie|authorization)", re.I
)


class SupervisionError(Exception):
    """A caller-visible rejection with one stable machine-readable code."""

    def __init__(self, code: str, message: str, *, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status

    def payload(self) -> dict[str, Any]:
        return {"ok": False, "error": self.code, "message": self.message}


# ---- primitives -----------------------------------------------------------


def _epoch_or_none(value):
    """A stored epoch second, or ``None`` when the entry carries no real stamp."""

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _iso(now: float) -> str:
    return datetime.fromtimestamp(float(now), timezone.utc).isoformat()


def _digest(value: str) -> str:
    return hashlib.sha256(str(value).encode("utf-8")).hexdigest()


def _fingerprint(value: Any) -> str:
    text = str(value or "")
    return _digest(text)[:12] if text else ""


def _name(value: Any, field: str) -> str:
    text = str(value or "").strip()
    if not NAME_RE.match(text):
        raise SupervisionError(
            "invalid_field",
            f"{field} must be 1-64 characters of letters, digits, dot, dash or underscore",
        )
    return text


def _loopback_host(host: str) -> bool:
    """True only for loopback, the one destination that never leaves the machine."""

    name = str(host or "").strip().strip("[]").casefold()
    if not name:
        return False
    if name == "localhost":
        return True
    try:
        return bool(ipaddress.ip_address(name).is_loopback)
    except ValueError:
        return False


def _endpoint(
    value: Any,
    *,
    field: str = "endpoint",
    allow_empty: bool = False,
    trusted: tuple[str, ...] | list[str] = (),
    authorise: bool = False,
) -> str:
    """A peer origin that may carry the pairing credential and dispatched keys.

    Nothing sensitive travels in the clear: plaintext HTTP is accepted only on
    loopback, where no packet leaves the machine. A remote origin must be
    ``https`` and, when ``authorise`` is set (pairing, dispatch, reports),
    explicitly listed in this instance's ``trusted_endpoints``. An empty list
    authorises nothing, so a real pairing cannot lean on an implied LAN trust.
    """

    text = str(value or "").strip().rstrip("/")
    if not text:
        if allow_empty:
            return ""
        raise SupervisionError("invalid_field", f"{field} is required")
    if not ENDPOINT_RE.match(text):
        raise SupervisionError(
            "invalid_field", f"{field} must be an http(s) origin such as http://192.168.0.20:8779"
        )
    parts = urlsplit(text)
    if parts.username or parts.password:
        raise SupervisionError("invalid_field", f"{field} must not carry credentials")
    local = _loopback_host(parts.hostname or "")
    if parts.scheme != "https" and not local:
        raise SupervisionError(
            "insecure_endpoint",
            f"{field} must use https: plaintext HTTP would send the pairing "
            "credential and dispatched API keys in the clear",
            status=400,
        )
    if trusted:
        allowed = {str(entry).strip().casefold() for entry in trusted}
        if text.casefold() not in allowed:
            raise SupervisionError(
                "endpoint_not_trusted",
                f"{field} is not one of this instance's trusted endpoints",
                status=403,
            )
    elif authorise and not local:
        raise SupervisionError(
            "endpoint_not_authorized",
            f"{field} is not an authorised channel: list the peer origin in "
            "trusted_endpoints before pairing, dispatching or reporting",
            status=403,
        )
    return text


def _text(value: Any, field: str, limit: int, *, allow_empty: bool = True) -> str:
    if isinstance(value, bool) or not isinstance(value, str):
        raise SupervisionError("invalid_field", f"{field} must be a string")
    text = value.strip()
    if not allow_empty and not text:
        raise SupervisionError("invalid_field", f"{field} must not be empty")
    if len(text) > limit:
        raise SupervisionError("invalid_field", f"{field} exceeds {limit} characters", status=413)
    return text


def _text_list(value: Any, field: str, limit: int, items: int) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(entry, str) for entry in value):
        raise SupervisionError("invalid_field", f"{field} must be a list of strings")
    if len(value) > items:
        raise SupervisionError("invalid_field", f"{field} accepts at most {items} entries", status=413)
    return [_text(entry, f"{field}[]", limit) for entry in value]


def _flag(value: Any, field: str) -> bool:
    if not isinstance(value, bool):
        raise SupervisionError("invalid_field", f"{field} must be a boolean")
    return value


# ---- configuration sections ----------------------------------------------

# Each Agent-scoped section names the Agent it targets: the runtime documents
# (agents.json, the canonical Agent document, voice_state.json) are keyed by
# Agent, and guessing a target would silently edit the wrong one.
SECTION_FIELDS: dict[str, dict[str, Callable[[Any, str], Any]]] = {
    "model": {
        "agent": lambda v, f: _name(v, f),
        "default_model": lambda v, f: _text(v, f, 200),
        "effort": lambda v, f: _text(v, f, 80),
    },
    "compute_voice": {
        "agent": lambda v, f: _name(v, f),
        "voice_provider": lambda v, f: _text(v, f, 80),
        "voice_name": lambda v, f: _text(v, f, 120),
    },
    "agent": {
        "agent": lambda v, f: _name(v, f),
        "prompt": lambda v, f: _text(v, f, 4000),
        "skills": lambda v, f: _text_list(v, f, 80, 64),
    },
}


def _validate_credentials(fields: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """Field-level credential updates, always stored under a managed marker.

    A caller cannot claim ``managed: false``: only ``api_key`` is accepted and
    the marker is added here, so a managed credential can never masquerade as a
    user-owned one.
    """

    out: dict[str, dict[str, Any]] = {}
    for provider, entry in fields.items():
        name = str(provider or "").strip()
        if not PROVIDER_RE.match(name):
            raise SupervisionError(
                "invalid_field",
                "credentials keys must be provider names of 1-40 lowercase characters",
            )
        if not isinstance(entry, Mapping):
            raise SupervisionError("invalid_field", f"credentials.{name} must be an object")
        unknown = set(entry) - {"api_key", "managed"}
        if unknown:
            raise SupervisionError(
                "unknown_field", f"credentials.{name} does not accept {sorted(unknown)}"
            )
        # The marker is idempotent on the wire (the sender already set it)
        # but a caller may never claim a managed credential as user-owned.
        if "managed" in entry and entry["managed"] is not True:
            raise SupervisionError(
                "invalid_field", f"credentials.{name}.managed must be true"
            )
        out[name] = {
            "api_key": _text(entry.get("api_key"), f"credentials.{name}.api_key", 512, allow_empty=False),
            "managed": True,
        }
    return out


def validate_changes(changes: Any) -> dict[str, dict[str, Any]]:
    """Schema gate for one dispatch. Raises before anything is written."""

    if not isinstance(changes, Mapping) or not changes:
        raise SupervisionError("invalid_changes", "changes must be a non-empty object")
    unknown = set(map(str, changes)) - set(SECTIONS)
    if unknown:
        raise SupervisionError(
            "unknown_section", f"changes must use sections {list(SECTIONS)}; got {sorted(unknown)}"
        )
    normalised: dict[str, dict[str, Any]] = {}
    for section in SECTIONS:
        if section not in changes:
            continue
        fields = changes[section]
        if not isinstance(fields, Mapping) or not fields:
            raise SupervisionError("invalid_changes", f"changes.{section} must be a non-empty object")
        if section == "credentials":
            normalised[section] = _validate_credentials(fields)
            continue
        if section == "control":
            from orchestrator.supervision_control import ControlError, validate_control

            try:
                normalised[section] = validate_control(fields)
            except ControlError as exc:
                raise SupervisionError("invalid_control", str(exc)) from exc
            continue
        schema = SECTION_FIELDS[section]
        unknown_fields = set(map(str, fields)) - set(schema)
        if unknown_fields:
            raise SupervisionError(
                "unknown_field",
                f"changes.{section} does not accept {sorted(unknown_fields)}; "
                f"accepted fields are {sorted(schema)}",
            )
        normalised[section] = {
            name: schema[name](value, f"changes.{section}.{name}") for name, value in fields.items()
        }
    return normalised


def public_overlay(overlay: Mapping[str, Any]) -> dict[str, Any]:
    """The overlay as a caller may see it: managed credentials are redacted."""

    view: dict[str, Any] = {}
    for section, fields in (overlay or {}).items():
        if not isinstance(fields, Mapping):
            continue
        if section == "credentials":
            view[section] = {
                str(name): {"managed": True, "fingerprint": _fingerprint(entry.get("api_key"))}
                for name, entry in fields.items()
                if isinstance(entry, Mapping)
            }
        else:
            view[str(section)] = dict(fields)
    return view


def _default_state(instance: str) -> dict[str, Any]:
    return {
        "version": 1,
        "role": ROLE_STANDALONE,
        "instance": instance,
        "switches": {name: False for name in SWITCHES},
        "administrator": None,
        "managed": {},
        "invites": {},
        "overlay": {},
        "audit": [],
        "events": [],
        "trusted_endpoints": [],
        "policy_version": 0,
        "seen_commands": [],
        "last_apply": None,
        "updated_at": "",
        # M3: the level decides what may leave this machine, and the queue holds
        # the filtered reports an offline administrator never received.
        "level": supervision_privacy.DEFAULT_LEVEL,
        "snippets": False,
        "queue": [],
        "received": [],
    }


def _normalise_state(instance: str, raw: Mapping[str, Any]) -> dict[str, Any]:
    doc = _default_state(instance)
    # The persisted name is this machine's identity on the wire. The local CLI
    # loads the document with a placeholder, so copying that placeholder back
    # would rename a managed instance and sign its reports as somebody else.
    persisted = str(raw.get("instance") or "").strip()
    if persisted:
        doc["instance"] = persisted
    role = raw.get("role")
    if role in ROLES:
        doc["role"] = str(role)
    switches = raw.get("switches")
    if isinstance(switches, Mapping):
        for name in SWITCHES:
            value = switches.get(name)
            doc["switches"][name] = value if isinstance(value, bool) else False
    manager = raw.get("administrator")
    doc["administrator"] = dict(manager) if isinstance(manager, Mapping) else None
    for key in ("managed", "invites", "overlay"):
        value = raw.get(key)
        if isinstance(value, Mapping):
            doc[key] = {
                str(name): dict(entry) for name, entry in value.items() if isinstance(entry, Mapping)
            }
    version = raw.get("policy_version")
    doc["policy_version"] = version if type(version) is int and version >= 0 else 0
    seen = raw.get("seen_commands")
    if isinstance(seen, list):
        doc["seen_commands"] = [str(entry) for entry in seen][-MAX_SEEN_COMMANDS:]
    last = raw.get("last_apply")
    doc["last_apply"] = dict(last) if isinstance(last, Mapping) else None
    audit = raw.get("audit")
    if isinstance(audit, list):
        doc["audit"] = [
            dict(entry) for entry in audit if isinstance(entry, Mapping)
        ][-MAX_AUDIT:]
    events = raw.get("events")
    if isinstance(events, list):
        doc["events"] = [
            dict(entry) for entry in events if isinstance(entry, Mapping)
        ][-MAX_EVENTS:]
    doc["level"] = supervision_privacy.normalise_level(raw.get("level"))
    doc["snippets"] = raw.get("snippets") is True
    doc["queue"] = supervision_privacy.normalise_queue(raw.get("queue"))
    received = raw.get("received")
    if isinstance(received, list):
        doc["received"] = [
            {
                "at": float(entry.get("at") or 0.0),
                # When the report happened; ``None`` means "the arrival time is
                # the only stamp we have" (older documents, local events).
                "occurred_at": _epoch_or_none(entry.get("occurred_at")),
                "kind": str(entry.get("kind") or "")[:32],
                "label": str(entry.get("label") or "")[:40],
                "instance": str(entry.get("instance") or "")[:64],
            }
            for entry in received
            if isinstance(entry, Mapping)
        ][-MAX_RECEIVED:]
    trusted = raw.get("trusted_endpoints")
    if isinstance(trusted, list):
        doc["trusted_endpoints"] = [
            str(entry).strip().rstrip("/")
            for entry in trusted
            if isinstance(entry, str) and str(entry).strip()
        ][:64]
    doc["updated_at"] = str(raw.get("updated_at") or "")
    return doc


def _default_credentials() -> dict[str, Any]:
    return {
        "version": 1,
        "managed": True,
        "self": {},
        "peers": {},
        # Departure notices this machine still owes, one per administrator: a
        # single slot lost the older notice when two administrators went offline.
        "rollback_notices": [],
        # Handovers the queue cap could not keep; counted, never silent.
        "rollback_notices_dropped": 0,
    }


def _clear_credentials(document: ConfigDocument) -> None:
    """Forget both sides of every pairing; supervised slots live elsewhere."""

    document["self"] = {}
    document["peers"] = {}


# ---- storage --------------------------------------------------------------


class SupervisionStore:
    """Two documents on disk; both published atomically, the credential private.

    Every publication is a compare-and-swap on the revision the caller read, and
    ``transaction`` re-reads and re-applies the change when another writer won
    the race. A full replacement of a document that was read earlier therefore
    cannot silently discard a concurrent change.
    """

    ATTEMPTS = 5

    def __init__(self, directory: str | Path):
        self.directory = Path(directory)
        self.state_path = self.directory / STATE_NAME
        self.credential_path = self.directory / CREDENTIAL_NAME

    def load(self, instance: str) -> ConfigDocument:
        if not self.state_path.exists():
            return new_config_json(self.state_path, _default_state(instance))
        source = read_config_json(self.state_path)
        return ConfigDocument(
            _normalise_state(instance, dict(source)),
            source=self.state_path.resolve(),
            revision=source.revision,
        )

    def save(self, doc: Mapping[str, Any]) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        if isinstance(doc, ConfigDocument):
            doc["updated_at"] = _iso(time.time())
            # Our own atomic publication needs the write access back for one
            # rename; every other writer stays locked out the whole time, and
            # two threads publishing here take turns.
            with supervision_guard.write_access(self.directory):
                write_config_json(self.state_path, doc)
            self.protect()
            return
        try:
            revision = read_config_json(self.state_path).revision
        except FileNotFoundError:
            revision = None
        payload = ConfigDocument(dict(doc), source=self.state_path.resolve(), revision=revision)
        payload["updated_at"] = _iso(time.time())
        with supervision_guard.write_access(self.directory):
            write_config_json(self.state_path, payload)
        self.protect()

    def transaction(self, instance: str, mutate: Callable[[ConfigDocument], Any]) -> Any:
        """Read, check and publish one change; a lost race re-reads and retries."""

        for _attempt in range(self.ATTEMPTS):
            document = self.load(instance)
            try:
                result = mutate(document)
                self.save(document)
            except ConfigConflictError:
                continue
            return result
        raise SupervisionError(
            "state_conflict",
            "the Supervision document kept changing; retry the operation",
            status=409,
        )

    def load_credentials(self) -> ConfigDocument:
        if not self.credential_path.exists():
            return new_config_json(self.credential_path, _default_credentials())
        raw = read_config_json(self.credential_path)
        doc = _default_credentials()
        value = raw.get("self")
        if isinstance(value, Mapping):
            doc["self"] = dict(value)
        peers = raw.get("peers")
        if isinstance(peers, Mapping):
            doc["peers"] = {
                str(name): dict(entry) for name, entry in peers.items() if isinstance(entry, Mapping)
            }
        candidates: list[Mapping[str, Any]] = []
        legacy = raw.get("rollback_notice")
        if isinstance(legacy, Mapping):
            candidates.append(legacy)
        stored = raw.get("rollback_notices")
        if isinstance(stored, list):
            candidates.extend(entry for entry in stored if isinstance(entry, Mapping))
        notices: list[dict[str, str]] = []
        for entry in candidates:
            endpoint, token = entry.get("endpoint"), entry.get("token")
            if not (isinstance(endpoint, str) and endpoint):
                continue
            if not (isinstance(token, str) and token):
                continue
            item = {"endpoint": endpoint, "token": token}
            if item not in notices:
                notices.append(item)
        doc["rollback_notices"] = notices[-MAX_ROLLBACK_NOTICES:]
        dropped = raw.get("rollback_notices_dropped")
        if isinstance(dropped, int) and dropped > 0:
            # Handovers the cap had to give up on: carried, so the operator is
            # never told a partial handover was complete.
            doc["rollback_notices_dropped"] = int(dropped)
        doc["managed"] = True
        return ConfigDocument(doc, source=self.credential_path.resolve(), revision=raw.revision)

    def protect(self) -> None:
        """Re-apply the boundary and the write holds after a publication.

        The boundary is what authorises a local release, so it must not decay
        after an update: a rewrite can restore inherited permissions, and it
        also drops the share-mode hold the previous document had.
        """

        supervision_guard.restrict(self.directory)
        supervision_guard.hold_write_denied(self.directory)

    def save_credentials(self, doc: Mapping[str, Any]) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        payload = dict(doc)
        payload["version"] = 1
        payload["managed"] = True
        if isinstance(doc, ConfigDocument):
            with supervision_guard.write_access(self.directory):
                write_config_json(self.credential_path, doc)
        else:
            try:
                revision = read_config_json(self.credential_path).revision
            except FileNotFoundError:
                revision = None
            write_config_json(
                self.credential_path,
                ConfigDocument(payload, source=self.credential_path.resolve(), revision=revision),
            )
        try:  # the credential file is private even on a shared profile
            os.chmod(self.credential_path, 0o600)
        except OSError:  # pragma: no cover - Windows ACLs are set by the publisher
            pass
        self.protect()

    def update_credentials(self, mutate: Callable[[ConfigDocument], Any]) -> Any:
        """Compare-and-swap on the credential document, outside any state transaction.

        The credential is a second document. Writing it from inside a state
        transaction lets a retried (conflicted) attempt leave a credential for
        a row that was never published, so every writer publishes it here, once
        the state is committed.
        """

        for _attempt in range(self.ATTEMPTS):
            document = self.load_credentials()
            result = mutate(document)
            try:
                self.save_credentials(document)
            except ConfigConflictError:
                continue
            return result
        raise SupervisionError(
            "state_conflict",
            "the Supervision credential document kept changing; retry the operation",
            status=409,
        )

    def credential_token(self, instance: str) -> str:
        return str((self.load_credentials().get("peers", {}).get(instance) or {}).get("token") or "")

    def self_token(self) -> str:
        return str((self.load_credentials().get("self") or {}).get("token") or "")


def _release_authority(facts: Mapping[str, Any] | None) -> str:
    """How a release request was judged, for the audit entry.

    The facts are what the operating system reported for the calling process.
    """

    resolved = facts if isinstance(facts, Mapping) else {}
    account = str(resolved.get("user_sid") or "")
    if not account:
        return ""
    return f"release request from {account} in session {resolved.get('session_id')}"


def store_for(global_config: Any) -> SupervisionStore:
    home = getattr(global_config, "bridge_home", None)
    if home is None:
        config_path = getattr(global_config, "config_path", None)
        home = Path(config_path).parent if config_path is not None else Path.cwd()
    return SupervisionStore(Path(home) / "state")


def _unpaired_state(document: ConfigDocument) -> dict[str, Any]:
    """Undo a managed pairing whose credential could not be stored."""

    document["role"] = ROLE_STANDALONE
    document["administrator"] = None
    document["overlay"] = {}
    document["policy_version"] = 0
    document["seen_commands"] = []
    document["last_apply"] = None
    return {"ok": True, "role": ROLE_STANDALONE}


def _state_snapshot(document: Mapping[str, Any]) -> dict[str, Any]:
    """The supervision state a detach clears, kept so a failed step can be undone."""

    return {key: copy.deepcopy(document.get(key)) for key in _STATE_KEYS}


def instance_name(global_config: Any) -> str:
    raw = str(getattr(global_config, "instance_id", None) or "HASHI").strip()
    return raw or "HASHI"


# ---- transport ------------------------------------------------------------


def _decode(raw: str) -> dict[str, Any]:
    try:
        parsed = json.loads(raw or "{}")
    except ValueError:
        return {"ok": False, "error": "invalid_response", "message": raw[:200]}
    return parsed if isinstance(parsed, dict) else {"ok": False, "error": "invalid_response"}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is an unauthorised destination, never a hop.

    ``urlopen`` follows a 3xx by default and replays the whole request,
    pairing credential header included, at the new location. That location
    never passed the trusted-endpoint check, so no redirect request is ever
    built: the 3xx surfaces as an HTTPError and nothing is sent twice.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class HttpTransport:
    """One bounded JSON POST. A peer's own error response is returned, not raised."""

    # One opener, built once: the redirect refusal lives here and nowhere else.
    _OPENER = urllib.request.build_opener(_NoRedirect)

    def post_json(
        self,
        url: str,
        payload: Mapping[str, Any],
        token: str = "",
        *,
        timeout: float,
    ) -> tuple[int, dict[str, Any]]:
        request = urllib.request.Request(
            url,
            data=json.dumps(dict(payload)).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        if token:
            request.add_header(TOKEN_HEADER, token)
        try:
            with self._OPENER.open(request, timeout=timeout) as response:
                return int(response.status), _decode(response.read(1_000_000).decode("utf-8", "replace"))
        except urllib.error.HTTPError as exc:
            if 300 <= int(exc.code) < 400:
                raise SupervisionError(
                    "peer_redirect_refused",
                    f"the peer answered {int(exc.code)} towards another origin; a "
                    "redirect never carries the pairing credential",
                    status=502,
                ) from exc
            return int(exc.code), _decode(exc.read(500_000).decode("utf-8", "replace"))
        except Exception as exc:  # offline, DNS, refused, timeout
            raise SupervisionError(
                "peer_unreachable", f"{type(exc).__name__}: {exc}", status=502
            ) from exc


# ---- service --------------------------------------------------------------


class SupervisionService:
    """Role, switch, pairing, dispatch and unmanage logic (no HTTP concerns)."""

    def __init__(
        self,
        store: SupervisionStore,
        instance: str,
        *,
        transport: HttpTransport | None = None,
        clock: Callable[[], float] = time.time,
        application: Any = None,
        secrets_path: str | Path | None = None,
    ):
        self.store = store
        self.instance = instance
        self.transport = transport or HttpTransport()
        self._clock = clock
        self.application = application
        # Applying and cleaning up must read the same file: a profile may put
        # secrets.json outside the bridge home, and cleanup used to guess the
        # default path, leaving the supervised slots behind.
        configured = secrets_path or getattr(application, "secrets_path", None)
        self.secrets_path = (
            Path(configured) if configured else store.directory.parent / "secrets.json"
        )
        # Confirmation, removal and the credential publication are one pairing
        # lifecycle: a removal landing between the row commit and the credential
        # write would otherwise leave a credential for a row that is gone.
        self._pairing_lock = threading.Lock()

    # -- helpers ---------------------------------------------------------
    def _load(self) -> dict[str, Any]:
        return self.store.load(self.instance)

    def _trusted(self, doc: Mapping[str, Any]) -> tuple[str, ...]:
        return tuple(str(entry) for entry in (doc.get("trusted_endpoints") or ()))

    def _apply_overlay(self, changes: Mapping[str, Any]) -> Callable[[], None]:
        """Write the sections through the runtime entries, or refuse the receipt."""

        from orchestrator.supervision_apply import OverlayError

        if self.application is None:
            raise SupervisionError(
                "application_unavailable",
                "this instance cannot write its runtime configuration; nothing was applied",
                status=409,
            )
        try:
            return self.application.apply(changes)
        except OverlayError as exc:
            raise SupervisionError(exc.code, exc.message, status=exc.status) from exc

    @staticmethod
    def _require_switch(doc: Mapping[str, Any], name: str) -> None:
        if not doc["switches"].get(name):
            raise SupervisionError(
                "switch_off", f"the {name} switch is off; enable it before using this operation", status=409
            )

    @staticmethod
    def _authenticate_peer(credentials: Mapping[str, Any], token: str, instance: str = "") -> str:
        if not token:
            raise SupervisionError("credential_missing", "the pairing credential is required", status=401)
        peers = credentials.get("peers") or {}
        candidates = [instance] if instance else list(peers)
        for name in candidates:
            recorded = str((peers.get(name) or {}).get("token") or "")
            if recorded and secrets.compare_digest(recorded, token):
                return str(name)
        raise SupervisionError(
            "credential_rejected", "the pairing credential is not recognised", status=401
        )

    def _authenticate_self(self, credentials: Mapping[str, Any], token: str) -> None:
        recorded = str((credentials.get("self") or {}).get("token") or "")
        if not recorded:
            raise SupervisionError("not_paired", "this instance holds no pairing credential", status=409)
        if not token or not secrets.compare_digest(recorded, str(token)):
            raise SupervisionError(
                "credential_rejected", "the pairing credential is not recognised", status=401
            )

    def _managed_view(self, name: str, row: Mapping[str, Any]) -> dict[str, Any]:
        receipt = row.get("last_receipt")
        return {
            "instance": name,
            "endpoint": str(row.get("endpoint") or ""),
            "paired_at": str(row.get("paired_at") or ""),
            "health": str(row.get("health") or "unknown"),
            "last_report_at": str(row.get("last_report_at") or ""),
            "policy_version": int(row.get("policy_version") or 0),
            "last_receipt": dict(receipt) if isinstance(receipt, Mapping) else None,
            "boundary_owner_only": row.get("boundary_owner_only"),
        }

    # -- read -------------------------------------------------------------
    def status(self) -> dict[str, Any]:
        doc = self._load()
        credentials = self.store.load_credentials()
        now = self._clock()
        invites = [
            {
                "invite_id": str(invite.get("invite_id") or key),
                "created_at": str(invite.get("created_at") or ""),
                "expires_at": str(invite.get("expires_at") or ""),
                "used": bool(invite.get("used_at")),
                "expired": float(invite.get("expires_at_epoch") or 0) <= now,
                "instance": str(invite.get("instance") or ""),
            }
            for key, invite in sorted(doc["invites"].items())
        ]
        return {
            "ok": True,
            "instance": self.instance,
            "role": doc["role"],
            "switches": dict(doc["switches"]),
            "policy_version": doc["policy_version"],
            "administrator": dict(doc["administrator"]) if doc["administrator"] else None,
            "managed": [self._managed_view(name, row) for name, row in sorted(doc["managed"].items())],
            "invites": invites,
            "overlay": public_overlay(doc["overlay"]),
            "last_apply": dict(doc["last_apply"]) if doc["last_apply"] else None,
            "credential": {
                "managed": True,
                "present": bool(self.store.self_token() or credentials.get("peers")),
                "fingerprint": _fingerprint(self.store.self_token()),
            },
            "boundary": supervision_guard.permissions(self.store.directory),
            "release": supervision_guard.release_authority(self.store.directory),
            # M3: the level and the queue are part of the status an operator reads.
            "level": supervision_privacy.normalise_level(doc.get("level")),
            "snippets": bool(doc.get("snippets")),
            "queued": len(supervision_privacy.normalise_queue(doc.get("queue"))),
            "queue_max": supervision_privacy.QUEUE_MAX_ITEMS,
            "pending_notice": bool(self._pending_notices(credentials)),
            "pending_notice_dropped": self._dropped_notices(credentials),
        }

    # -- switches ---------------------------------------------------------
    def set_switches(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, Mapping) or not payload:
            raise SupervisionError("invalid_switches", f"provide at least one of {list(SWITCHES)}")
        unknown = set(map(str, payload)) - set(SWITCHES)
        if unknown:
            raise SupervisionError(
                "unknown_switch", f"switches are {list(SWITCHES)}; got {sorted(unknown)}"
            )
        verified = {
            name: _flag(payload[name], f"switches.{name}") for name in SWITCHES if name in payload
        }

        def mutate(doc: ConfigDocument) -> dict[str, Any]:
            for name, value in verified.items():  # each switch moves independently
                doc["switches"][name] = value
            # M3: switching Supervision off clears whatever was captured for it;
            # a report waiting for an administrator is not kept without consent.
            dropped = 0
            if not doc["switches"].get("supervision"):
                doc["queue"], dropped = supervision_privacy.clear_beyond(doc["queue"], None)
            return {
                "ok": True,
                "switches": dict(doc["switches"]),
                "queued_dropped": dropped,
            }

        return self.store.transaction(self.instance, mutate)

    # -- administrator side: invitations ----------------------------------
    def create_invite(self) -> dict[str, Any]:
        now = self._clock()
        code = secrets.token_hex(16)
        invite_id = "inv_" + secrets.token_hex(8)
        expires = now + INVITE_TTL_SECONDS

        def mutate(doc: ConfigDocument) -> dict[str, Any]:
            self._require_switch(doc, "administration")
            if doc["role"] == ROLE_MANAGED:
                raise SupervisionError(
                    "role_conflict", "a Managed instance cannot invite another instance", status=409
                )
            live = {
                key: invite
                for key, invite in doc["invites"].items()
                if not invite.get("used_at") and float(invite.get("expires_at_epoch") or 0) > now
            }
            if len(live) >= MAX_INVITES:
                raise SupervisionError(
                    "too_many_invites",
                    f"at most {MAX_INVITES} live invitations are allowed",
                    status=409,
                )
            live[invite_id] = {
                "invite_id": invite_id,
                "code_sha256": _digest(code),
                "created_at": _iso(now),
                "expires_at": _iso(expires),
                "expires_at_epoch": expires,
                "used_at": "",
                "instance": "",
            }
            doc["invites"] = live
            if doc["role"] == ROLE_STANDALONE:
                doc["role"] = ROLE_ADMINISTRATOR
            # The code is returned exactly once; only its digest is stored.
            return {
                "ok": True,
                "invite_id": invite_id,
                "code": code,
                "expires_at": _iso(expires),
                "ttl_seconds": int(INVITE_TTL_SECONDS),
            }

        return self.store.transaction(self.instance, mutate)

    # -- managed side: pair outbound --------------------------------------
    def pair(self, endpoint: Any, code: Any, local_endpoint: Any = "") -> dict[str, Any]:
        doc = self._load()
        if doc["role"] != ROLE_STANDALONE:
            raise SupervisionError(
                "already_paired",
                f"this instance is {doc['role']}; unmanage it before pairing again",
                status=409,
            )
        # The invitation is a credential: never post it to an untrusted origin.
        origin = _endpoint(
            endpoint, field="endpoint", trusted=self._trusted(doc), authorise=True
        )
        invitation = str(code or "").strip()
        if not invitation:
            raise SupervisionError("invalid_field", "code is required")
        reachable = _endpoint(local_endpoint, field="local_endpoint", allow_empty=True)
        owed = [item for item in self._pending_notices() if item["endpoint"] == origin]
        if owed:
            # Pairing again with the administrator these notices name: a delayed
            # notice would retire the fresh pairing on their side, so they have to
            # be settled before the new one is offered. Only that administrator's
            # records are touched; another one's notice stays owed.
            if not self._finish_rollback_notice(endpoint=origin):
                raise SupervisionError(
                    "pairing_rollback_incomplete",
                    "the previous pairing could not be removed from its administrator; "
                    "retry when that administrator is reachable",
                    status=502,
                )
        # Pairing elsewhere: the notice stays bound to the old administrator and
        # is delivered by the explicit flush, instead of being dropped because
        # another pairing happened first (and instead of contacting an
        # administrator the operator just left).
        status, payload = self.transport.post_json(
            origin + PEER_PAIR_CONFIRM,
            {"code": invitation, "instance": self.instance, "endpoint": reachable},
            timeout=APPLY_TIMEOUT_SECONDS,
        )
        if status != 200 or not payload.get("ok"):
            raise SupervisionError(
                str(payload.get("error") or "pairing_rejected"),
                str(payload.get("message") or "the administrator rejected the invitation"),
                status=status if 400 <= status < 600 else 409,
            )
        token = str(payload.get("token") or "")
        if not token:
            raise SupervisionError(
                "pairing_rejected", "the administrator returned no credential", status=502
            )
        administrator_name = str(payload.get("administrator") or "").strip()
        if not administrator_name:
            # The token alone proves possession; the name is what every later
            # report and receipt is attributed to, so a nameless administrator
            # is not a verifiable peer.
            raise SupervisionError(
                "peer_identity_mismatch",
                "the administrator did not name itself; the pairing is not attributable",
                status=502,
            )
        now = self._clock()
        administrator = {
            "instance": administrator_name,
            "endpoint": origin,
            "paired_at": _iso(now),
            "policy_version": int(payload.get("policy_version") or 0),
        }

        def mutate(document: ConfigDocument) -> dict[str, Any]:
            if document["role"] != ROLE_STANDALONE:
                raise SupervisionError(
                    "already_paired", "this instance is already paired", status=409
                )
            document["role"] = ROLE_MANAGED
            document["administrator"] = administrator
            document["overlay"] = {}
            document["policy_version"] = administrator["policy_version"]
            document["seen_commands"] = []
            return {"ok": True, "role": ROLE_MANAGED, "administrator": dict(administrator)}

        # The state commit and the credential are one lifecycle step: unmanage()
        # takes the same lock, so it can never finish between them (which left a
        # Standalone instance holding a live pairing credential).
        with self._pairing_lock:
            result = self.store.transaction(self.instance, mutate)
            try:
                self.store.update_credentials(
                    lambda document: document.__setitem__(
                        "self",
                        {
                            "instance": self.instance,
                            "token": token,
                            "managed": True,
                            "paired_at": _iso(now),
                        },
                    )
                )
            except BaseException as exc:
                # Half a pairing is worse than none: put the state back.
                try:
                    self.store.transaction(self.instance, _unpaired_state)
                except SupervisionError:
                    pass
                raise SupervisionError(
                    "supervision_pairing_incomplete",
                    "the pairing credential could not be stored; this instance stayed Standalone",
                    status=500,
                ) from exc
        # The credential proves what the administrator issued, not that the pairing
        # still exists once the answer is finally delivered: a removal can land
        # between its commit and this response. Ask the registry, and treat a
        # refusal as "this pairing is void" instead of becoming a Managed instance
        # the administrator does not know about.
        try:
            self._acknowledge_pairing(origin, token, administrator_name)
        except SupervisionError:
            with self._pairing_lock:
                outcome = self._rollback_pairing(origin, administrator_name, token)
                actual = self._load() if outcome != ROLLBACK_DONE else None
            if outcome == ROLLBACK_DONE:
                self._finish_rollback_notice()
                raise
            if outcome == ROLLBACK_ALREADY:
                return {"ok": True, "role": ROLE_STANDALONE, "administrator": None}
            # The pairing is still on disk: never answer Standalone for an instance
            # that is still Managed and still holds its credential.
            role = str((actual or {}).get("role") or "unknown")
            raise SupervisionError(
                "pairing_rollback_incomplete",
                f"the administrator refused this pairing but it could not be removed "
                f"here (role={role}); repeat `unmanage` on this instance to finish the removal",
                status=500,
            )
        return result

    # -- administrator side: accept a managed instance --------------------
    def peer_pair_confirm(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        code = str(payload.get("code") or "").strip()
        if not code:
            raise SupervisionError("invite_invalid", "an invitation code is required", status=403)
        instance = _name(payload.get("instance"), "instance")
        probe = self._load()
        endpoint = _endpoint(
            payload.get("endpoint"),
            allow_empty=True,
            trusted=self._trusted(probe),
            authorise=True,
        )
        now = self._clock()
        digest = _digest(code)
        token = secrets.token_hex(24)

        def mutate(doc: ConfigDocument) -> dict[str, Any]:
            self._require_switch(doc, "administration")
            if doc["role"] == ROLE_MANAGED:
                raise SupervisionError("role_conflict", "this instance is Managed", status=409)
            matched = next(
                (
                    key
                    for key, invite in doc["invites"].items()
                    if str(invite.get("code_sha256") or "") == digest
                    and not invite.get("used_at")
                    and float(invite.get("expires_at_epoch") or 0) > now
                ),
                "",
            )
            if not matched:
                raise SupervisionError(
                    "invite_invalid",
                    "the invitation is unknown, already used or expired",
                    status=403,
                )
            if instance in doc["managed"]:
                raise SupervisionError(
                    "instance_exists", f"{instance} is already managed by this instance", status=409
                )
            if len(doc["managed"]) >= MAX_MANAGED:
                raise SupervisionError(
                    "too_many_instances",
                    f"at most {MAX_MANAGED} managed instances are allowed",
                    status=409,
                )
            doc["invites"][matched]["used_at"] = _iso(now)
            doc["invites"][matched]["instance"] = instance
            doc["managed"][instance] = {
                "instance": instance,
                "endpoint": endpoint,
                "paired_at": _iso(now),
                "health": "unknown",
                "last_report_at": "",
                "policy_version": int(doc["policy_version"]),
                "last_receipt": None,
                "seen_reports": [],
            }
            if doc["role"] == ROLE_STANDALONE:
                doc["role"] = ROLE_ADMINISTRATOR
            return {
                "ok": True,
                "administrator": self.instance,
                "token": token,
                "policy_version": int(doc["policy_version"]),
                "switches": dict(doc["switches"]),
                "invite": matched,
            }

        # Publish the credential only once the managed row exists, so a
        # conflicted or retried transaction never leaves a credential for a
        # pairing that never happened.
        with self._pairing_lock:
            result = self.store.transaction(self.instance, mutate)
            try:
                self.store.update_credentials(
                    lambda document: document.setdefault("peers", {}).__setitem__(
                        instance, {"token": token, "managed": True}
                    )
                )
            except BaseException as exc:
                self._release_pairing(instance, str(result.get("invite") or ""))
                raise SupervisionError(
                    "supervision_pairing_incomplete",
                    f"the credential for {instance} could not be stored; the pairing "
                    "was released",
                    status=500,
                ) from exc
        result.pop("invite", None)
        return result

    def _release_pairing(self, instance: str, invite: str) -> None:
        """Undo a pairing whose credential could not be stored."""

        def mutate(document: ConfigDocument) -> None:
            document["managed"].pop(instance, None)
            record = document["invites"].get(invite) if invite else None
            if isinstance(record, dict):
                record["used_at"] = ""
                record["instance"] = ""

        try:
            self.store.transaction(self.instance, mutate)
        except SupervisionError:
            pass  # the release is best effort; the caller reports the failure

    # -- administrator side: upstream reports ------------------------------
    def peer_report(self, token: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        instance = _name(payload.get("instance"), "instance")
        # the envelope stamp, before the payload allowlist narrows it
        sent_at_epoch = payload.get("sent_at_epoch")
        kind = str(payload.get("kind") or "")
        if kind != PEER_ACK_KIND and kind not in REPORT_KINDS:
            raise SupervisionError(
                "unsupported_report",
                f"report kind must be one of {list(REPORT_KINDS) + [PEER_ACK_KIND]}",
            )
        report_id = str(payload.get("report_id") or "").strip()
        if not report_id or len(report_id) > 64:
            raise SupervisionError("invalid_field", "report_id must be 1-64 characters")
        now = self._clock()

        def mutate(doc: ConfigDocument) -> dict[str, Any]:
            if doc["role"] != ROLE_ADMINISTRATOR:
                raise SupervisionError(
                    "not_administrator", "this instance is not an Administrator", status=409
                )
            self._authenticate_peer(self.store.load_credentials(), token, instance)
            row = doc["managed"].get(instance)
            if row is None:
                raise SupervisionError(
                    "unknown_instance", f"{instance} is not managed by this instance", status=403
                )
            if kind == PEER_ACK_KIND:
                # A pairing acknowledgement is a registry question, not supervision
                # data: it answers with every switch off (the default) and records
                # nothing about the instance.
                return {"ok": True, "duplicate": False, "acknowledged": instance}
            if kind != "unpair":
                # The switch gates supervision *data*. A machine leaving the
                # pairing is a registry change and must never be refused, or the
                # administrator keeps a stale entry for a machine that has
                # already returned to Standalone.
                self._require_switch(doc, "supervision")
            seen = [str(entry) for entry in (row.get("seen_reports") or [])]
            if report_id in seen:
                return {"ok": True, "duplicate": True}
            if kind == "unpair":
                doc["managed"].pop(instance, None)
                return {"ok": True, "duplicate": False, "unpaired": instance}
            clean = _filter_report(kind, payload.get("payload"))
            # An accepted report is supervision activity: record it so a daily
            # or weekly summary has real input, not just local boundary events.
            label = str(clean.get("event") or clean.get("kind") or kind)[:40]
            # When the report *happened* versus when it landed: a replayed
            # offline report belongs to the day it occurred, not to today.
            # A replayed report carries a float epoch from the offline queue;
            # accept any integral value instead of falling back to arrival.
            occurred_at = _epoch_or_none(payload.get("occurred_at_epoch"))
            occurred = int(now) if occurred_at is None else int(occurred_at)
            doc["received"] = (
                list(doc.get("received") or [])
                + [
                    {
                        "at": now,
                        "occurred_at": int(occurred),
                        "kind": str(kind)[:32],
                        "label": label,
                        "instance": instance,
                    }
                ]
            )[-MAX_RECEIVED:]
            row["seen_reports"] = (seen + [report_id])[-MAX_SEEN_REPORTS:]
            row["last_report_at"] = _iso(now)
            row["health"] = "online"
            if kind == "heartbeat":
                # The boundary belongs to the machine, not to the report: an
                # administrator can see a peer whose documents stopped being
                # owner-only.
                row["boundary_owner_only"] = bool(clean.get("owner_only"))
                digest = str(clean.get("state_digest") or "")
                if digest:
                    previous = str(row.get("state_digest") or "")
                    reported = int(clean.get("policy_version") or 0)
                    # Compare against what the peer last *reported*, not against
                    # what this administrator dispatched: an edit that moves the
                    # document without moving the version is the signal.
                    same_version = reported == int(
                        row.get("reported_policy_version") or 0
                    )
                    if previous and previous != digest and same_version:
                        # The peer's effective policy changed without a dispatch
                        # this administrator issued: a same-principal edit the ACL
                        # cannot prevent is at least visible.
                        doc["events"] = (
                            list(doc.get("events") or [])
                            + [
                                {
                                    "at": _iso(now),
                                    "kind": "state_modified",
                                    "instance": instance,
                                }
                            ]
                        )[-MAX_EVENTS:]
                    row["state_digest"] = digest
                    row["reported_policy_version"] = reported
            sent_at = sent_at_epoch
            if isinstance(sent_at, (int, float)) and not isinstance(sent_at, bool):
                skew = round(now - float(sent_at), 1)
                if abs(skew) > CLOCK_SKEW_SECONDS:
                    row["clock_skew_seconds"] = skew
                    doc["events"] = (
                        list(doc.get("events") or [])
                        + [
                            {
                                "at": _iso(now),
                                "kind": "clock_skew",
                                "instance": instance,
                                "skew_seconds": skew,
                            }
                        ]
                    )[-MAX_EVENTS:]
            if kind == "receipt":
                row["last_receipt"] = {
                    "policy_version": int(
                        payload.get("payload", {}).get("policy_version") or 0
                    )
                    if isinstance(payload.get("payload"), Mapping)
                    else 0,
                    "ok": bool(clean.get("ok")),
                    "applied": list(clean.get("applied") or []),
                    "report_id": report_id,
                    "at": _iso(now),
                }
            return {"ok": True, "duplicate": False, "received": clean}

        with self._pairing_lock:
            result = self.store.transaction(self.instance, mutate)
            if kind == "unpair":
                try:
                    self.store.update_credentials(
                        lambda document: (document.get("peers") or {}).pop(instance, None)
                    )
                except SupervisionError:
                    pass
        return {**result, "instance": self.instance}

    # -- managed side: inbound apply / unpair -----------------------------
    def peer_apply(self, token: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        doc = self._load()
        if doc["role"] != ROLE_MANAGED:
            raise SupervisionError("not_managed", "this instance is not Managed", status=409)
        self._authenticate_self(self.store.load_credentials(), token)
        self._require_switch(doc, "control")
        command_id = str(payload.get("command_id") or "").strip()
        if not command_id or len(command_id) > 64:
            raise SupervisionError("invalid_field", "command_id must be 1-64 characters")
        version = payload.get("policy_version")
        if type(version) is not int or version < 0:
            raise SupervisionError("invalid_field", "policy_version must be a non-negative integer")
        if version <= int(doc["policy_version"]):
            raise SupervisionError(
                "stale_policy",
                f"policy version {version} is not newer than {doc['policy_version']}",
                status=409,
            )
        if command_id in doc["seen_commands"]:
            raise SupervisionError(
                "duplicate_command", f"{command_id} was already applied", status=409
            )
        changes = validate_changes(payload.get("changes"))
        # Write the runtime configuration first: the receipt must never say
        # "applied" before the model, credentials, voice or Agent entry carries it.
        undo = self._apply_overlay(changes)
        now = self._clock()
        try:

            def mutate(document: ConfigDocument) -> dict[str, Any]:
                if document["role"] != ROLE_MANAGED:
                    raise SupervisionError("not_managed", "this instance is not Managed", status=409)
                self._require_switch(document, "control")
                if version <= int(document["policy_version"]):
                    raise SupervisionError(
                        "stale_policy",
                        f"policy version {version} is not newer than {document['policy_version']}",
                        status=409,
                    )
                if command_id in document["seen_commands"]:
                    raise SupervisionError(
                        "duplicate_command", f"{command_id} was already applied", status=409
                    )
                overlay = {
                    section: dict(fields) for section, fields in document["overlay"].items()
                }
                applied: list[str] = []
                for section in SECTIONS:
                    if section not in changes:
                        continue
                    if section == "control":
                        # A control policy is replaced whole: merging would keep a
                        # capability the administrator just removed from the list.
                        overlay["control"] = dict(changes[section])
                        applied.append(section)
                        continue
                    merged = dict(overlay.get(section) or {})
                    merged.update(changes[section])
                    if section == "credentials":
                        merged = {name: {**entry, "managed": True} for name, entry in merged.items()}
                    overlay[section] = merged
                    applied.append(section)
                document["overlay"] = overlay
                document["policy_version"] = version
                document["seen_commands"] = (list(document["seen_commands"]) + [command_id])[
                    -MAX_SEEN_COMMANDS:
                ]
                document["last_apply"] = {
                    "command_id": command_id,
                    "policy_version": version,
                    "applied": applied,
                    "at": _iso(now),
                    "administrator": str(payload.get("administrator") or ""),
                }
                return {
                    "ok": True,
                    "command_id": command_id,
                    "policy_version": version,
                    "applied": applied,
                }

            recorded = self.store.transaction(self.instance, mutate)
            return {**recorded, "instance": self.instance}
        except BaseException as exc:
            try:
                undo()
            except Exception as rollback:
                raise SupervisionError(
                    "rollback_incomplete",
                    f"the configuration could not be rolled back: {rollback}",
                    status=500,
                ) from exc
            if isinstance(exc, SupervisionError) and exc.code != "state_conflict":
                raise
            raise SupervisionError(
                "apply_failed",
                "the configuration could not be recorded; the partial write was rolled back",
                status=500,
            ) from exc

    def peer_unpair(self, token: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        doc = self._load()
        if doc["role"] != ROLE_MANAGED:
            raise SupervisionError("not_managed", "this instance is not Managed", status=409)
        self._authenticate_self(self.store.load_credentials(), token)
        with self._pairing_lock:
            snapshot = _state_snapshot(self._load())
            if not self._purge_supervised_slots():
                # The peer asked to leave; answering "unpaired" while a supervised
                # key survives would keep the administrator's credential in use.
                # The pairing stays whole, so a retried notice finishes this same
                # removal instead of leaving nothing to complete it with.
                raise SupervisionError(
                    "supervision_unmanage_incomplete",
                    "this instance still holds the pairing: its credential or a "
                    "supervised key could not be released; repeat the operation to "
                    "finish the cleanup",
                    status=500,
                )
            # Detach before the credential is dropped: a conflicting commit then
            # leaves the pairing whole, so a retry can still name the administrator
            # and finish this same removal.
            self.store.transaction(self.instance, self._detach)
            if not self._clear_pairing_credential():
                # Put the role back so the retry sees the removal it must finish.
                self._restore_state(snapshot)
                raise SupervisionError(
                    "supervision_unmanage_incomplete",
                    "this instance detached but its pairing credential could not be "
                    "released; repeat the operation to finish the cleanup",
                    status=500,
                )
        return {
            "ok": True,
            "role": ROLE_STANDALONE,
            "unpaired": True,
            "instance": self.instance,
        }

    # -- administrator side: dispatch --------------------------------------
    def dispatch(self, changes: Any, instances: Any = None) -> dict[str, Any]:
        doc = self._load()
        if doc["role"] != ROLE_ADMINISTRATOR:
            raise SupervisionError(
                "not_administrator", "this instance is not an Administrator", status=409
            )
        self._require_switch(doc, "control")
        normalised = validate_changes(changes)
        if instances in (None, [], ()):
            targets = sorted(doc["managed"])
        else:
            if not isinstance(instances, list):
                raise SupervisionError("invalid_field", "instances must be a list of names")
            targets = [_name(entry, "instances[]") for entry in instances]
        unknown = [name for name in targets if name not in doc["managed"]]
        if unknown:
            raise SupervisionError(
                "unknown_instance", f"not managed by this instance: {sorted(unknown)}", status=404
            )
        if not targets:
            raise SupervisionError(
                "no_managed_instances", "no managed instance to dispatch to", status=409
            )
        command_id = "cmd_" + secrets.token_hex(8)

        def reserve(document: ConfigDocument) -> int:
            # The version is assigned inside the document transaction, so two
            # concurrent dispatches can never hand out the same one.
            version = int(document["policy_version"]) + 1
            document["policy_version"] = version
            return version

        version = self.store.transaction(self.instance, reserve)
        credentials = self.store.load_credentials()
        trusted = self._trusted(doc)

        def send(name: str) -> dict[str, Any]:
            row = doc["managed"][name]
            advertised = str(row.get("endpoint") or "")
            token = str((credentials.get("peers", {}).get(name) or {}).get("token") or "")
            if not advertised:
                return {
                    "instance": name,
                    "ok": False,
                    "error": "no_endpoint",
                    "message": "the managed instance advertised no reachable endpoint",
                }
            if not token:
                return {
                    "instance": name,
                    "ok": False,
                    "error": "credential_missing",
                    "message": "no pairing credential is stored for this instance",
                }
            try:
                endpoint = _endpoint(advertised, trusted=trusted, authorise=True)
            except SupervisionError as exc:
                # The dispatched overlay can carry API keys: never post it to an
                # origin this instance no longer trusts.
                return {"instance": name, "ok": False, "error": exc.code, "message": exc.message}
            try:
                status, payload = self.transport.post_json(
                    endpoint + PEER_APPLY,
                    {
                        "command_id": command_id,
                        "policy_version": version,
                        "administrator": self.instance,
                        "changes": normalised,
                    },
                    token=token,
                    timeout=APPLY_TIMEOUT_SECONDS,
                )
            except SupervisionError as exc:
                # One unreachable instance never blocks the others.
                return {"instance": name, "ok": False, "error": exc.code, "message": exc.message}
            if status == 200 and payload.get("ok"):
                answered = str(payload.get("instance") or "")
                if answered != name:
                    # Holding a copy of the credential is not identity: the
                    # responder must be the instance that was paired.
                    return {
                        "instance": name,
                        "ok": False,
                        "error": "peer_identity_mismatch",
                        "message": (
                            "the endpoint answered as "
                            f"{answered or 'an unnamed instance'}, not {name}"
                        ),
                    }
                return {
                    "instance": name,
                    "ok": True,
                    "policy_version": version,
                    "applied": list(payload.get("applied") or []),
                }
            return {
                "instance": name,
                "ok": False,
                "error": str(payload.get("error") or "apply_rejected"),
                "message": str(payload.get("message") or ""),
                "status": status,
            }

        # Bounded concurrency: a hung instance costs its own timeout, not the
        # whole batch, and receipts stay in target order.
        with ThreadPoolExecutor(max_workers=min(DISPATCH_WORKERS, len(targets))) as pool:
            receipts = list(pool.map(send, targets))
        accepted = sum(1 for receipt in receipts if receipt.get("ok"))
        now = self._clock()

        def record(document: ConfigDocument) -> dict[str, Any]:
            effective = version
            if accepted == 0 and int(document["policy_version"]) == version:
                # Nobody accepted this version, so it never exists for anyone:
                # a refused dispatch must not consume a policy version.
                document["policy_version"] = version - 1
                effective = version - 1
            for receipt in receipts:
                row = document["managed"].get(receipt["instance"])
                if row is None:
                    continue
                row["last_receipt"] = {**receipt, "command_id": command_id, "at": _iso(now)}
                if receipt.get("ok"):
                    row["policy_version"] = version
            return {
                "ok": True,
                "command_id": command_id,
                "policy_version": effective,
                "applied_to": accepted,
                "receipts": receipts,
            }

        return self.store.transaction(self.instance, record)

    # -- removal -----------------------------------------------------------
    def kick(self, instance: Any) -> dict[str, Any]:
        name = _name(instance, "instance")
        removed: dict[str, str] = {}

        def mutate(doc: ConfigDocument) -> dict[str, Any]:
            row = doc["managed"].get(name)
            if row is None:
                raise SupervisionError(
                    "unknown_instance", f"{name} is not managed here", status=404
                )
            doc["managed"].pop(name, None)
            removed["endpoint"] = str(row.get("endpoint") or "")
            return {"ok": True, "instance": name, "notified": False, "user_data_touched": False}

        with self._pairing_lock:
            result = self.store.transaction(self.instance, mutate)
            # The notice needs the credential this removal is about to delete, so
            # it is read inside the same lifecycle: a pairing that was still
            # publishing its credential when the removal started has finished.
            credentials = self.store.load_credentials()
            removed["token"] = str(
                (credentials.get("peers", {}).get(name) or {}).get("token") or ""
            )
            try:
                self.store.update_credentials(
                    lambda document: (document.get("peers") or {}).pop(name, None)
                )
                released = True
            except SupervisionError:
                released = False  # the row is gone, so a leftover token is unusable
        result["credential_released"] = released
        result["notified"] = self._notify_unpair(
            removed.get("endpoint", ""), removed.get("token", "")
        )
        return result

    def unmanage(self, *, notify: bool = True) -> dict[str, Any]:
        """Return to Standalone. Only Supervision documents are touched.

        ``notify=False`` keeps the departure notice as a pending obligation for
        the caller to deliver later, so an offline administrator cannot hold the
        receipt of the removal that recorded it.
        """

        notified = 0
        # Role, endpoints and credentials are read inside the lifecycle that
        # writes them, so a pairing still publishing its credential when this
        # removal starts has finished before the notice is composed. The local
        # removal then runs to completion before anything is reported: telling the
        # administrator it is over while a supervised key or the pairing
        # credential survives leaves the two ends disagreeing, with nothing left
        # to retry the same removal with.
        with self._pairing_lock:
            doc = self._load()
            role = doc["role"]
            snapshot = _state_snapshot(doc)
            credentials = self.store.load_credentials()
            departure: dict[str, str] = {}
            if role == ROLE_MANAGED:
                departure = {
                    "endpoint": str((doc["administrator"] or {}).get("endpoint") or ""),
                    "token": str((credentials.get("self") or {}).get("token") or ""),
                }
            peers = dict(credentials.get("peers") or {})
            endpoints = {
                name: str(row.get("endpoint") or "")
                for name, row in doc["managed"].items()
            }
            if not self._purge_supervised_slots():
                raise SupervisionError(
                    "supervision_unmanage_incomplete",
                    "this instance still holds its pairing: its credential or a "
                    "supervised key could not be released; repeat the operation to "
                    "finish the cleanup",
                    status=500,
                )
            if departure.get("endpoint") and departure.get("token"):
                try:
                    # Bind the notice to this removal before the credential is
                    # released: an administrator that is offline right now must
                    # still learn about it on the next contact.
                    self._remember_rollback_notice(departure["endpoint"], departure["token"])
                except (OSError, ValueError, SupervisionError) as exc:
                    raise SupervisionError(
                        "supervision_unmanage_incomplete",
                        "this instance could not record the departure notice "
                        f"({type(exc).__name__}); repeat the operation to finish it",
                        status=500,
                    ) from exc
            # Commit the role before dropping the credential: a conflicting commit
            # then leaves the pairing whole, so the retry can still name the
            # administrator and compose the notice (clearing first lost it, and the
            # administrator kept listing an instance that had already left).
            self.store.transaction(self.instance, self._detach)
            if not self._clear_pairing_credential():
                # Put the state back so the retry sees the same removal to finish.
                self._restore_state(snapshot)
                raise SupervisionError(
                    "supervision_unmanage_incomplete",
                    "this instance detached but its pairing credential could not be "
                    "released; repeat the operation to finish the cleanup",
                    status=500,
                )
        if self._pending_notices():
            # Every notice stays bound to its own removal until that
            # administrator acknowledges it: an offline administrator loses
            # nothing, because the next contact (or an explicit flush) finishes
            # the handover -- and one departure never overwrites another.
            if notify:
                self._finish_rollback_notice()
            if not self._pending_notices():
                notified += 1
        if role == ROLE_ADMINISTRATOR:
            for name, endpoint in endpoints.items():
                token = str((peers.get(name) or {}).get("token") or "")
                notified += self._notify_unpair(endpoint, token)
        return {
            "ok": True,
            "role": ROLE_STANDALONE,
            "previous_role": role,
            "notified": notified,
            "user_data_touched": False,
        }

    def flush_pending_notice(self) -> dict[str, Any]:
        """Deliver a departure notice an offline administrator never received.

        A local release keeps the notice bound to that removal, so reconnecting
        finishes the handover instead of leaving the administrator listing an
        instance that already left.
        """

        pending = len(self._pending_notices())
        delivered = self._finish_rollback_notice(require_standalone=False)
        # One administrator being unreachable must not make a delivery look like
        # a failure: ``delivered`` counts what this flush actually delivered (0
        # when nothing was owed), ``remaining`` how many records are still owed,
        # and ``dropped`` how many handovers the cap already had to give up on,
        # so a partial handover is never reported as a silent success.
        remaining = len(self._pending_notices())
        return {
            "ok": True,
            "pending": pending,
            "delivered": int(delivered),
            "remaining": remaining,
            "dropped": self._dropped_notices(),
        }

    def adopt_boundary(self) -> dict[str, Any]:
        """Protect the documents this process inherited, before any publication.

        A restart loads a document that is already managed.  The write hold used
        to be taken only after the next publish, so a machine locked before the
        restart sat unprotected until something published again.
        """

        document = self._load()
        role = str(document.get("role") or ROLE_STANDALONE)
        if role != ROLE_MANAGED:
            return {"role": role, "protected": False}
        self.store.protect()
        return {
            "role": role,
            "protected": supervision_guard.write_denied(self.store.directory),
        }

    def escape_hatch(
        self,
        *,
        reason: str = "",
        actor: str = "local-owner",
        identity: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Leave a managed lock from this machine, with an audit trail.

        The local owner is the last authority over the machine: this path exists
        so a lock can always be released, and it leaves the record the
        administrator would otherwise have to be asked for.

        ``identity`` is the caller's device-owner authority -- the owner's own
        account, in the console session. ``None`` reads it from the operating
        system; an Agent's own process runs as the service subject and is
        therefore refused.
        """

        before = self._load()
        role = str(before.get("role") or ROLE_STANDALONE)
        if role != ROLE_MANAGED:
            # Nothing is locked, so there is nothing for a device owner to release.
            return {"ok": True, "role": role, "changed": False, "audit": None}
        authorised, detail = supervision_guard.owner_authorised(
            self.store.directory, identity=identity
        )
        if not authorised:
            raise SupervisionError(
                supervision_guard.WINDOW_REASON,
                "releasing this lock is a device-owner action: "
                f"{detail}. Restore the documents' permissions, or run it from the "
                "device owner's own console session, and retry",
                status=403,
            )
        return self._release_locked_machine(reason=reason, actor=actor, authority=detail)

    def serve_release_requests(
        self,
        *,
        stop: threading.Event | None = None,
        caller: Callable[[int], Mapping[str, Any]] | None = None,
    ) -> bool:
        """Answer device-owner release requests on the holder's local pipe.

        The owner's own command cannot write documents this process keeps open,
        so it asks over a local pipe and this process performs the write.  The
        caller is identified by the operating system for the process at the other
        end of that pipe -- not by anything the request says about itself, which
        any process able to start a pipe client could author.  Platforms that
        never need the holder to write serve nothing at all.
        """

        return supervision_guard.serve_release_requests(
            self.store.directory, self._answer_release, caller=caller, stop=stop
        )

    def _answer_release(
        self, reason: str, facts: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Release on behalf of the owner already authenticated by the pipe."""

        try:
            result = self._release_locked_machine(
                reason=reason,
                actor="local-owner",
                authority=_release_authority(facts),
                notify=False,
            )
        except SupervisionError as exc:
            return {"ok": False, "error": exc.code, "message": str(exc)}
        if result.get("notice_pending"):
            try:
                threading.Thread(target=self._deliver_notice_quietly, daemon=True).start()
            except RuntimeError:
                # The local release is complete. The durable notice can be flushed later.
                pass
        return result

    def _deliver_notice_quietly(self) -> None:
        """Deliver a recorded departure notice without a caller waiting on it."""

        try:
            self._finish_rollback_notice()
        except (OSError, ValueError, SupervisionError):
            pass

    def _release_locked_machine(
        self, *, reason: str, actor: str, authority: str = "", notify: bool = True
    ) -> dict[str, Any]:
        """The release itself: the audit entry, then the M1 detach."""

        text = str(reason or "").strip()[:200]
        before = self._load()
        role = str(before.get("role") or ROLE_STANDALONE)
        if role != ROLE_MANAGED:
            return {"ok": True, "role": role, "changed": False, "audit": None}
        entry = {
            "at": _iso(self._clock()),
            "actor": str(actor or "local-owner")[:80],
            "action": "escape_hatch",
            "reason": text,
            "role_before": role,
            "administrator": str((before.get("administrator") or {}).get("instance") or ""),
        }
        if authority:
            entry["authority"] = str(authority)[:200]

        def record(doc: ConfigDocument) -> dict[str, Any]:
            doc["audit"] = (list(doc.get("audit") or []) + [entry])[-MAX_AUDIT:]
            return dict(entry)

        self.store.transaction(self.instance, record)
        result = self.unmanage(notify=notify)
        return {
            "ok": True,
            "role": result.get("role"),
            "changed": True,
            "audit": entry,
            "notified": result.get("notified", 0),
            "notice_pending": bool(self._pending_notices()),
        }

    def _detach(self, doc: ConfigDocument) -> dict[str, Any]:
        """Clear pairing state; the user's own data is never in these documents."""

        doc["role"] = ROLE_STANDALONE
        doc["administrator"] = None
        doc["managed"] = {}
        doc["invites"] = {}
        doc["overlay"] = {}
        doc["policy_version"] = 0
        doc["seen_commands"] = []
        doc["last_apply"] = None
        # Nothing produced under the old pairing may outlive it: the queue, the
        # level it was filtered at and a snippet authorisation all belong to
        # that administrator.
        doc["queue"] = []
        doc["level"] = supervision_privacy.DEFAULT_LEVEL
        doc["snippets"] = False
        doc["received"] = []
        return {"ok": True, "role": ROLE_STANDALONE}

    def _purge_supervised_slots(self) -> bool:
        """Drop every supervised secret slot; the pairing credential is untouched."""

        from orchestrator.supervision_apply import purge_managed_credentials

        try:
            purge_managed_credentials(
                self.store.directory.parent,
                self.secrets_path,
                instance_id=self.instance,
            )
        except (OSError, ValueError):
            return False
        return True

    def _clear_pairing_credential(self, *, forget_rollback_notice: bool = False) -> bool:
        """Drop the pairing credential.

        Last of the cleanup steps, so any failure before it leaves the pairing
        whole: the credential is the only thing that still names the
        administrator, and a retry composes the notice from it.
        """

        def clear(document: ConfigDocument) -> None:
            _clear_credentials(document)
            if forget_rollback_notice:
                # Explicit local removal also discards the deferred notices.
                document["rollback_notices"] = []

        try:
            self.store.update_credentials(clear)
        except SupervisionError:
            return False
        return True

    def _restore_state(self, snapshot: Mapping[str, Any]) -> None:
        """Put a detached state back so the retry finishes the same removal."""

        def mutate(document: ConfigDocument) -> None:
            for key, value in snapshot.items():
                document[key] = copy.deepcopy(value)

        try:
            self.store.transaction(self.instance, mutate)
        except SupervisionError:
            # Only the notice depends on this; never mask the release failure with
            # a secondary one, and leave a retry to finish the credential cleanup.
            pass

    def _acknowledge_pairing(self, endpoint: str, token: str, administrator: str) -> None:
        """Ask the administrator to confirm it still holds this pairing.

        The credential says what the administrator issued; it cannot say whether a
        removal landed before the answer arrived. Only the registry can, so a
        pairing is not reported as complete without the acknowledgement.
        """

        status, payload = self.transport.post_json(
            endpoint + PEER_REPORT,
            {
                "instance": self.instance,
                "kind": PEER_ACK_KIND,
                "report_id": "ack_" + secrets.token_hex(8),
            },
            token=token,
            timeout=APPLY_TIMEOUT_SECONDS,
        )
        if status == 200 and payload.get("ok"):
            answered = str(payload.get("instance") or "")
            if answered and answered != administrator:
                raise SupervisionError(
                    "peer_identity_mismatch",
                    f"the administrator answered as {answered or 'an unnamed instance'}",
                    status=502,
                )
            return
        raise SupervisionError(
            "pairing_revoked",
            "the administrator no longer holds this pairing; the confirmation was discarded",
            status=409 if 400 <= status < 500 else 502,
        )

    def _rollback_pairing(self, endpoint: str, administrator: str, token: str) -> str:
        """Undo a pairing the administrator did not acknowledge (lock held).

        ``ROLLBACK_DONE`` means this call removed the pairing it had just written,
        ``ROLLBACK_ALREADY`` that a concurrent local removal had already left
        Standalone, and ``ROLLBACK_FAILED`` that the state could not be written --
        in which case the pairing and its credential are still on disk and the
        caller must not answer as if they were gone.
        """

        try:
            document = self._load()
            credentials = self.store.load_credentials()
            role = str(document["role"])
            ours = (
                role == ROLE_MANAGED
                and str((document["administrator"] or {}).get("instance") or "") == administrator
                and str((credentials.get("self") or {}).get("token") or "") == token
            )
        except SupervisionError:
            return ROLLBACK_FAILED
        if role == ROLE_STANDALONE and not credentials.get("self"):
            return ROLLBACK_ALREADY
        if not ours:
            return ROLLBACK_FAILED
        try:
            # Save the old credential in the private document before changing
            # the role. It is used only to retire this pairing on the peer.
            self._remember_rollback_notice(endpoint, token)
            self.store.transaction(self.instance, _unpaired_state)
            self.store.update_credentials(_clear_credentials)
        except (OSError, ValueError, SupervisionError):
            return ROLLBACK_FAILED
        return ROLLBACK_DONE

    def _pending_notices(
        self, credentials: Mapping[str, Any] | None = None
    ) -> list[dict[str, str]]:
        """Every departure notice this machine still owes, oldest first."""

        document = (
            credentials if credentials is not None else self.store.load_credentials()
        )
        entries = document.get("rollback_notices") or []
        return [
            {"endpoint": str(item["endpoint"]), "token": str(item["token"])}
            for item in entries
            if isinstance(item, Mapping) and item.get("endpoint") and item.get("token")
        ]

    def _state_digest(self) -> str:
        """A digest of the effective policy, so a same-principal edit shows up."""

        document = self._load()
        material = json.dumps(
            {
                "policy_version": int(document.get("policy_version") or 0),
                "overlay": public_overlay(document.get("overlay") or {}),
            },
            sort_keys=True,
            ensure_ascii=False,
        )
        return hashlib.sha256(material.encode("utf-8")).hexdigest()

    def _remember_rollback_notice(self, endpoint: str, token: str) -> None:
        """Bind a departure notice to the credential document.

        It is the only record that still names the peer once the pairing is
        released, so it survives until the administrator acknowledges it.
        """

        def remember(document: ConfigDocument) -> None:
            entry = {"endpoint": endpoint, "token": token}
            notices = [dict(item) for item in (document.get("rollback_notices") or [])]
            # One obligation per administrator: releasing twice towards the same
            # endpoint is the same handover, so a repeat replaces its own record
            # instead of consuming a second slot.
            notices = [item for item in notices if item.get("endpoint") != endpoint]
            notices.append(entry)
            if len(notices) > MAX_ROLLBACK_NOTICES:
                # Never drop an owed notice silently. The oldest stay owed (they
                # have been waiting longest) and the overflow is counted, so the
                # operator is told the handover is incomplete instead of the
                # notice just disappearing.
                overflow = len(notices) - MAX_ROLLBACK_NOTICES
                document["rollback_notices_dropped"] = (
                    int(document.get("rollback_notices_dropped") or 0) + overflow
                )
                notices = notices[:MAX_ROLLBACK_NOTICES]
            document["rollback_notices"] = notices

        self.store.update_credentials(remember)

    def _dropped_notices(
        self, credentials: Mapping[str, Any] | None = None
    ) -> int:
        """How many handovers the cap already had to give up on."""

        document = (
            credentials if credentials is not None else self.store.load_credentials()
        )
        try:
            return int(document.get("rollback_notices_dropped") or 0)
        except (TypeError, ValueError):  # pragma: no cover - defensive
            return 0

    def _finish_rollback_notice(
        self, *, require_standalone: bool = True, endpoint: str | None = None
    ) -> int:
        """Deliver the departure notices this machine still owes administrators.

        ``require_standalone`` keeps the pairing path honest: retiring a pairing
        is only safe once this machine has left it. The explicit flush drops that
        requirement, because a notice may name an administrator this machine has
        already left -- it must still be told.

        Each notice is delivered and forgotten on its own record, so one
        administrator being unreachable never discards another one's notice.
        Returns how many notices this call actually delivered, so an empty queue
        reports zero instead of a success nobody earned.
        """

        with self._pairing_lock:
            notices = [
                item
                for item in self._pending_notices()
                if endpoint is None or item["endpoint"] == endpoint
            ]
            if not notices:
                return 0
            doc = self._load()
            if require_standalone:
                if doc["role"] != ROLE_STANDALONE:
                    return 0
            live = str((doc.get("administrator") or {}).get("endpoint") or "")
        delivered: list[dict[str, str]] = []
        for notice in notices:
            if not require_standalone and live and live == notice["endpoint"]:
                # That administrator is live again on this machine; the notice
                # belongs to a pairing neither side holds any more. Only this
                # record is skipped -- the others stay owed.
                continue
            if self._notify_report(
                notice["endpoint"],
                notice["token"],
                {
                    "instance": self.instance,
                    "kind": "unpair",
                    "report_id": "unp_" + secrets.token_hex(8),
                },
                accept_absent_pairing=True,
            ):
                delivered.append(notice)
        if not delivered:
            return 0
        count = len(delivered)

        def forget(document: ConfigDocument) -> None:
            remaining = [
                dict(item)
                for item in (document.get("rollback_notices") or [])
                if dict(item) not in delivered
            ]
            document["rollback_notices"] = remaining
            self_token = str((document.get("self") or {}).get("token") or "")
            if self_token and any(item["token"] == self_token for item in delivered):
                if not remaining:
                    # An interrupted local clear may still have the same live slot.
                    document["self"] = {}

        try:
            with self._pairing_lock:
                self.store.update_credentials(forget)
        except (OSError, ValueError, SupervisionError):
            return 0
        return count

    def _notify_unpair(self, endpoint: str, token: str) -> bool:
        if not endpoint or not token:
            return False
        return self._notify_report(
            endpoint,
            token,
            {
                "command_id": "unpair_" + secrets.token_hex(8),
                "policy_version": 0,
                "administrator": self.instance,
            },
            url_path=PEER_UNPAIR,
        )

    def _notify_report(
        self,
        endpoint: str,
        token: str,
        payload: Mapping[str, Any],
        *,
        url_path: str = PEER_REPORT,
        accept_absent_pairing: bool = False,
    ) -> bool:
        try:
            # Best effort, but never to a channel this instance no longer
            # authorises: the token would travel with the notice.
            target = _endpoint(endpoint, authorise=True, trusted=self._trusted(self._load()))
        except SupervisionError:
            return False
        try:
            status, reply = self.transport.post_json(
                target + url_path, payload, token=token, timeout=REPORT_TIMEOUT_SECONDS
            )
        except SupervisionError:
            return False
        if accept_absent_pairing and (status, reply.get("error")) in (
            (401, "credential_rejected"),
            (403, "unknown_instance"),
            (409, "not_administrator"),
        ):
            return True  # the administrator no longer recognises this pairing
        return status == 200 and bool(reply.get("ok"))

    # -- managed side: reports (explicit; M1 has no scheduler) -------------
    def report(self, kind: str, payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
        doc = self._load()
        if doc["role"] != ROLE_MANAGED:
            raise SupervisionError("not_managed", "this instance is not Managed", status=409)
        administrator = doc["administrator"] or {}
        endpoint = str(administrator.get("endpoint") or "")
        # The stamp belongs to the pairing this report was produced for, not
        # to whatever pairing is current when the queue write lands.
        origin_stamp = str(administrator.get("paired_at") or "")
        token = self.store.self_token()
        if not endpoint or not token:
            raise SupervisionError("not_paired", "no administrator endpoint is stored", status=409)
        endpoint = _endpoint(
            endpoint,
            field="administrator.endpoint",
            trusted=self._trusted(doc),
            authorise=True,
        )
        if kind not in REPORT_KINDS:
            raise SupervisionError("unsupported_report", f"report kind must be one of {list(REPORT_KINDS)}")
        report_id = "rep_" + secrets.token_hex(8)
        payload_value = dict(payload or {})
        if kind == "heartbeat":
            # The boundary belongs to this machine, so every heartbeat tells the
            # administrator whether its documents are still owner-only.
            payload_value.setdefault(
                "owner_only",
                bool(supervision_guard.permissions(self.store.directory)["owner_only"]),
            )
            # A same-principal edit leaves the ACL intact; this digest is how the
            # administrator still sees the effective policy change.
            payload_value.setdefault("state_digest", self._state_digest())
        level = supervision_privacy.normalise_level(doc.get("level"))
        # M3: filter before the payload is serialised.  The administrator keeps
        # its own allowlist, but this side owns the machine's data and decides
        # what may leave it at all.
        payload_value = supervision_privacy.filter_payload(
            kind,
            payload_value,
            level,
            allow_snippet=bool(doc.get("snippets")),
            trusted_models=(_trusted_models() or frozenset()),
        )
        body = {
            "instance": self.instance,
            "kind": kind,
            "report_id": report_id,
            # The administrator answers a report with its own clock; without a
            # stamp here a skewed managed clock is invisible to it.
            "sent_at_epoch": self._clock(),
            "payload": payload_value,
        }
        try:
            status, reply = self.transport.post_json(
                endpoint + PEER_REPORT, body, token=token, timeout=REPORT_TIMEOUT_SECONDS
            )
        except SupervisionError as exc:
            # The administrator is offline: hold the filtered report in the
            # bounded queue instead of losing it or failing the caller's turn.
            if exc.code != "peer_unreachable":
                raise
            depth = self._queue_report(
                kind,
                report_id,
                payload_value,
                level,
                allow_snippet=bool(doc.get("snippets")),
                # The pairing this report was generated under: a queue entry
                # must never outlive the administrator that asked for it.
                pairing=str((doc.get("administrator") or {}).get("endpoint") or ""),
                origin_stamp=origin_stamp,
            )
            return {
                "ok": True,
                "queued": True,
                "kind": kind,
                "report_id": report_id,
                "level": level,
                "queued_count": depth,
            }
        if status != 200 or not reply.get("ok"):
            # Relay the administrator's own refusal instead of flattening
            # it: a switched-off supervision surface and an unknown
            # instance are different answers for the caller.
            raise SupervisionError(
                str(reply.get("error") or "report_rejected"),
                str(reply.get("message") or "the administrator rejected the report"),
                status=status if 400 <= status < 600 else 502,
            )
        expected = str(administrator.get("instance") or "")
        answered = str(reply.get("instance") or "")
        if expected and answered != expected:
            raise SupervisionError(
                "peer_identity_mismatch",
                f"the administrator answered as {answered or 'an unnamed instance'}",
                status=502,
            )
        return {"ok": True, "queued": False, "report_id": report_id, "kind": kind, "level": level}


    # -- M3: level, bounded offline queue and the summary an Agent reports from
    def level(self) -> dict[str, Any]:
        """What this machine is allowed to send, and what is waiting to go."""

        doc = self._load()
        queue = supervision_privacy.normalise_queue(doc.get("queue"))
        return {
            "level": supervision_privacy.normalise_level(doc.get("level")),
            "levels": list(supervision_privacy.LEVELS),
            "snippets": bool(doc.get("snippets")),
            "queued": len(queue),
            "queue_max": supervision_privacy.QUEUE_MAX_ITEMS,
            "queue_ttl_seconds": supervision_privacy.QUEUE_TTL_SECONDS,
        }

    def set_level(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Move to another level; a downgrade drops what the old level captured."""

        if not isinstance(payload, Mapping) or not payload:
            raise SupervisionError(
                "invalid_level", f"provide level, one of {list(supervision_privacy.LEVELS)}"
            )
        level = supervision_privacy.parse_level(payload.get("level"))
        if level is None:
            raise SupervisionError(
                "invalid_level", f"level must be one of {list(supervision_privacy.LEVELS)}"
            )
        snippets = payload.get("snippets")
        if snippets is not None:
            snippets = _flag(snippets, "snippets")

        def mutate(doc: ConfigDocument) -> dict[str, Any]:
            doc["level"] = level
            if snippets is not None:
                doc["snippets"] = bool(snippets)
            # A downgrade must never leave richer data waiting to be sent.
            doc["queue"], dropped = supervision_privacy.prune(
                doc["queue"], level, self._clock()
            )
            return {
                "ok": True,
                "level": level,
                "snippets": bool(doc.get("snippets")),
                "queued_dropped": dropped,
            }

        return self.store.transaction(self.instance, mutate)

    def _queue_report(
        self,
        kind: str,
        report_id: str,
        payload: Mapping[str, Any],
        level: str,
        allow_snippet: bool = False,
        pairing: str = "",
        origin_stamp: str = "",
    ) -> int:
        """Hold one already-filtered report; the queue only ever sees that form.

        ``pairing`` is the administrator endpoint the report was produced for.
        A late failure callback that reaches this method after the instance was
        re-paired must not push the old pairing's data into the new queue.
        """

        entry = supervision_privacy.queue_entry(
            report_id,
            kind,
            payload,
            level,
            self._clock(),
            allow_snippet=allow_snippet,
            trusted_models=(_trusted_models() or frozenset()),
        )

        def mutate(doc: ConfigDocument) -> dict[str, Any]:
            # The authorisation is re-read here, not inherited from the report
            # that produced this entry: a pairing can end, a switch can be
            # turned off and a level can drop between the two.
            if doc["role"] != ROLE_MANAGED or not doc["administrator"]:
                return 0
            if not doc["switches"].get("supervision"):
                return 0
            if pairing and str((doc["administrator"] or {}).get("endpoint") or "") != pairing:
                # Generated under a pairing that has since been replaced: the
                # report belongs to the old administrator, not this queue.
                return 0
            if supervision_privacy.more_detailed_than(
                level, supervision_privacy.normalise_level(doc.get("level"))
            ):
                # A downgrade landed first; a richer report must not wait.
                return 0
            administrator = doc["administrator"] or {}
            entry["pairing"] = str(administrator.get("endpoint") or "")
            entry["pairing_stamp"] = origin_stamp or str(
                administrator.get("paired_at") or ""
            )
            doc["queue"] = supervision_privacy.enqueue(doc["queue"], entry)
            return {"depth": len(doc["queue"])}

        result = self.store.transaction(self.instance, mutate)
        return int(result.get("depth") or 0) if isinstance(result, dict) else int(result)

    def _may_still_send(
        self,
        item: Mapping[str, Any],
        endpoint: str,
        level: str,
        *,
        current: ConfigDocument | None = None,
    ) -> bool:
        """True when the authorisation that produced ``item`` is still in force.

        ``current`` lets a caller that already holds a document inside a
        transaction judge the *same* revision it is about to publish, so the
        decision and the queue change happen at one commit.
        """

        current = self._load() if current is None else current
        administrator = current["administrator"] or {}
        if current["role"] != ROLE_MANAGED or not administrator:
            return False
        if str(administrator.get("endpoint") or "") != endpoint:
            # Re-paired with a different administrator: the queue belongs to
            # the old pairing.
            return False
        stamp = str(item.get("pairing_stamp") or "")
        if stamp != str(administrator.get("paired_at") or ""):
            # Same address, new pairing: the entry belongs to the old one.
            return False
        if not current["switches"].get("supervision"):
            return False
        if supervision_privacy.more_detailed_than(
            str(item.get("level") or level),
            supervision_privacy.normalise_level(current.get("level")),
        ):
            return False
        # A snippet needs the administrator's authorisation at send time too:
        # turning it off while a report waits must not leak the text later.
        payload = item.get("payload") if isinstance(item.get("payload"), Mapping) else {}
        if any(name in payload for name in supervision_privacy.SNIPPET_KEYS):
            if not current.get("snippets"):
                return False
        return True

    def _entry_can_never_send(self, item: Mapping[str, Any], endpoint: str) -> bool:
        """True when the authorisation behind ``item`` can never come back.

        A different pairing, an unpaired instance or a withdrawn snippet
        permission are permanent: keeping such an entry would leave it at the
        head of the queue and block every compliant report behind it forever.
        The feature switch being off is only temporary and keeps the entry.
        """

        current = self._load()
        administrator = current["administrator"] or {}
        if current["role"] != ROLE_MANAGED or not administrator:
            return True
        if str(administrator.get("endpoint") or "") != endpoint:
            return True
        stamp = str(item.get("pairing_stamp") or "")
        if stamp != str(administrator.get("paired_at") or ""):
            # Same address, new pairing generation: the entry was produced
            # under a pairing that is gone, so it can never become valid
            # again and must not sit at the head of the new queue.
            return True
        payload = item.get("payload") if isinstance(item.get("payload"), Mapping) else {}
        if any(name in payload for name in supervision_privacy.SNIPPET_KEYS):
            if not current.get("snippets"):
                return True
        return False

    def _claim_for_send(
        self, item: Mapping[str, Any], endpoint: str, level: str
    ) -> dict[str, Any]:
        """Re-check the authorisation and take the entry out of the queue together.

        The post happens after this commit, so a revocation that lands while the
        report is in flight cannot be interleaved with the decision to send it,
        and a second flush cannot post the same entry again.
        """

        report_id = str(item.get("report_id") or "")

        def mutate(current: ConfigDocument) -> dict[str, Any]:
            now = self._clock()
            current_queue = list(current.get("queue") or [])
            position = -1
            for index, entry in enumerate(current_queue):
                if str(entry.get("report_id") or "") == report_id:
                    position = index
                    break
            if position < 0:
                # Another commit already cleared this report: claiming it again
                # would post the same report twice.
                return {"claimed": False, "dead": False, "missing": True}
            leased = float(current_queue[position].get("claimed_at") or 0.0)
            if leased and now - leased < CLAIM_LEASE_SECONDS:
                # Another flush is posting it right now.
                return {"claimed": False, "dead": False, "missing": True}
            if not self._may_still_send(item, endpoint, level, current=current):
                dead = self._entry_can_never_send(item, endpoint)
                if dead:
                    # Nothing can authorise this entry again; leaving it in the
                    # queue would block every compliant report behind it.
                    current["queue"] = [
                        entry
                        for entry in current_queue
                        if str(entry.get("report_id") or "") != report_id
                    ]
                return {"claimed": False, "dead": dead}
            current_queue[position] = dict(current_queue[position])
            current_queue[position]["claimed_at"] = now
            current["queue"] = current_queue
            return {"claimed": True, "dead": False, "position": position}

        return self.store.transaction(self.instance, mutate)

    def _requeue_for_send(
        self, item: Mapping[str, Any], endpoint: str, level: str, position: int = -1
    ) -> None:
        """Put a claimed entry back when the post did not leave the machine.

        The same constraints the claim applied are re-read in the commit that
        re-adds the entry: a revocation that landed during the post must not be
        undone by putting the report back, and a report cleared from the queue
        by that revocation must stay cleared.
        """

        report_id = str(item.get("report_id") or "")

        def mutate(current: ConfigDocument) -> dict[str, Any]:
            queue = list(current.get("queue") or [])
            for index, entry in enumerate(queue):
                if str(entry.get("report_id") or "") == report_id:
                    if not self._may_still_send(item, endpoint, level, current=current):
                        # The authorisation ended while the post was out: the report
                        # must not go back into a queue it no longer belongs to.
                        current["queue"] = [
                            kept
                            for kept in queue
                            if str(kept.get("report_id") or "") != report_id
                        ]
                        return {"requeued": False}
                    # The entry never left the queue while in flight; only the
                    # lease has to go.
                    queue[index] = dict(entry)
                    queue[index].pop("claimed_at", None)
                    current["queue"] = queue
                    return {"requeued": True}
            if not self._may_still_send(item, endpoint, level, current=current):
                return {"requeued": False}
            if 0 <= position <= len(queue):
                queue.insert(position, dict(item))
            else:
                queue.append(dict(item))
            current["queue"] = queue
            return {"requeued": True}

        self.store.transaction(self.instance, mutate)

    def flush_queue(self) -> dict[str, Any]:
        """Send what the queue holds, oldest first, and stop at the first refusal."""

        doc = self._load()
        if doc["role"] != ROLE_MANAGED:
            raise SupervisionError("not_managed", "this instance is not Managed", status=409)
        administrator = doc["administrator"] or {}
        endpoint = str(administrator.get("endpoint") or "")
        token = self.store.self_token()
        if not endpoint or not token:
            raise SupervisionError("not_paired", "no administrator endpoint is stored", status=409)
        endpoint = _endpoint(
            endpoint,
            field="administrator.endpoint",
            trusted=self._trusted(doc),
            authorise=True,
        )
        level = supervision_privacy.normalise_level(doc.get("level"))
        sendable, _ = supervision_privacy.drainable(
            doc.get("queue") or [], level, self._clock()
        )
        delivered: list[str] = []
        refused: list[str] = []
        blocked = ""
        discarded: list[str] = []
        for item in sendable:
            # The claim is the send decision: it leases the entry in the same
            # commit that re-checks the authorisation, so two flushes cannot
            # post it twice, and a crash before the post lets the lease expire
            # instead of dropping the report with the queue.
            claim = self._claim_for_send(item, endpoint, level)
            if not claim["claimed"]:
                if claim["dead"]:
                    discarded.append(str(item.get("report_id") or ""))
                    continue
                # Switched off or downgraded while this batch was in flight:
                # stop here, nothing else leaves.
                blocked = "revoked"
                break
            body = {
                "instance": self.instance,
                "kind": item["kind"],
                "report_id": item["report_id"],
                # When this report is actually posted, not when it was queued:
                # an entry held offline for a day is not a clock skew.
                "sent_at_epoch": self._clock(),
                "occurred_at_epoch": item.get("occurred_at_epoch")
                or item["sent_at_epoch"],
                "payload": item["payload"],
            }
            try:
                status, reply = self.transport.post_json(
                    endpoint + PEER_REPORT, body, token=token, timeout=REPORT_TIMEOUT_SECONDS
                )
            except SupervisionError as exc:
                # Stops here; everything not delivered stays queued in order.
                self._requeue_for_send(item, endpoint, level, (-1 if claim.get("position") is None else int(claim.get("position"))))
                blocked = exc.code
                break
            if status == 200 and reply.get("ok"):
                delivered.append(str(item["report_id"]))
                continue
            if 400 <= status < 500:
                # Permanently refused: keeping it would block the queue forever.
                refused.append(str(item["report_id"]))
                continue
            self._requeue_for_send(item, endpoint, level, (-1 if claim.get("position") is None else int(claim.get("position"))))
            blocked = str(reply.get("error") or "report_rejected")
            break

        handled = set(delivered) | set(refused) | set(discarded)

        def mutate(current: ConfigDocument) -> dict[str, Any]:
            # Persist the pruned queue so an expired entry stops being counted
            # as remaining on the next call.
            remaining, pruned = supervision_privacy.prune(
                current.get("queue") or [], current.get("level"), self._clock()
            )
            keep = [item for item in remaining if str(item.get("report_id")) not in handled]
            if current["role"] != ROLE_MANAGED or not current["administrator"]:
                # The pairing ended: nothing that was produced under it stays.
                keep = []
            current["queue"] = keep
            return {
                "ok": True,
                "sent": len(delivered),
                "refused": len(refused),
                "remaining": len(keep),
                # Counted once, from the queue that was actually committed.
                "dropped": pruned,
                "blocked": blocked,
            }

        return self.store.transaction(self.instance, mutate)

    def summary(self, window: int | None = None) -> dict[str, Any]:
        """Metadata an existing Agent can turn into a report; never content.

        ``window`` is the aggregation window in seconds (default 24h); a weekly
        report passes 7 days.  Received reports are counted by *occurrence*
        time, so a late replay lands on the day it happened.
        """

        doc = self._load()
        now = self._clock()
        try:
            window_seconds = int(window) if window is not None else RECEIVED_WINDOW_SECONDS
        except (TypeError, ValueError):
            window_seconds = RECEIVED_WINDOW_SECONDS
        window_seconds = max(1, window_seconds)
        level = supervision_privacy.normalise_level(doc.get("level"))
        events = [entry for entry in (doc.get("events") or []) if isinstance(entry, Mapping)]
        counts: dict[str, int] = {}
        for entry in events:
            key = str(entry.get("kind") or "event")[:32]
            counts[key] = counts.get(key, 0) + 1
        received: list[Mapping] = []
        occurred_epochs: list[float] = []
        for entry in doc.get("received") or []:
            if not isinstance(entry, Mapping):
                continue
            stamp = entry.get("occurred_at")
            if not isinstance(stamp, (int, float)) or isinstance(stamp, bool):
                stamp = entry.get("at")
            if not isinstance(stamp, (int, float)) or isinstance(stamp, bool):
                continue
            # Occurrence time wins; arrival time is only the fallback.  Future
            # stamps are tolerated within the window (clock differences) but a
            # long-past one falls outside and is not counted.
            if 0 <= now - float(stamp) <= window_seconds or -60 <= now - float(stamp) < 0:
                received.append(entry)
                occurred_epochs.append(float(stamp))
        received_counts: dict[str, int] = {}
        for entry in received:
            key = str(entry.get("label") or "event")[:32]
            counts[key] = counts.get(key, 0) + 1
            scope = str(entry.get("kind") or "report")[:32]
            received_counts[scope] = received_counts.get(scope, 0) + 1
        queue = supervision_privacy.normalise_queue(doc.get("queue"))
        oldest = min(
            (float(item.get("sent_at_epoch") or 0.0) for item in queue), default=0.0
        )
        managed = doc.get("managed") or {}
        return {
            "instance": self.instance,
            "role": str(doc.get("role") or ""),
            "level": level,
            "generated_at": _iso(now),
            "event_counts": counts,
            "event_count": len(events),
            "queued": {
                "count": len(queue),
                "oldest_age_seconds": round(now - oldest, 1) if oldest else 0.0,
                "max": supervision_privacy.QUEUE_MAX_ITEMS,
                "ttl_seconds": supervision_privacy.QUEUE_TTL_SECONDS,
            },
            "managed_instances": len(managed) if isinstance(managed, Mapping) else 0,
            "received": received_counts,
            "received_window_seconds": window_seconds,
            "received_coverage": {
                "counted": len(received),
                "window_seconds": window_seconds,
                "oldest_epoch": int(min(occurred_epochs)) if occurred_epochs else None,
            },
            # Counts, never payloads: safe to hand to an Agent that writes a
            # family or enterprise report from it.
            "redacted": True,
        }

def _filter_report(kind: str, payload: Any) -> dict[str, Any]:
    """The narrow upstream allowlist: scalar heartbeat/receipt fields, named events."""

    if not isinstance(payload, Mapping):
        payload = {}
    if kind == "heartbeat":
        version = payload.get("policy_version")
        return {
            "policy_version": version if type(version) is int else 0,
            "role": str(payload.get("role") or ""),
            "owner_only": bool(payload.get("owner_only")),
            "state_digest": str(payload.get("state_digest") or "")[:64],
        }
    if kind == "receipt":
        applied = payload.get("applied")
        return {
            "policy_version": payload.get("policy_version")
            if type(payload.get("policy_version")) is int
            else 0,
            "ok": bool(payload.get("ok")),
            "applied": [str(entry) for entry in applied][: len(SECTIONS)]
            if isinstance(applied, list)
            else [],
        }
    if kind == "event":
        name = str(payload.get("event") or "")
        if name not in EVENT_KINDS:
            raise SupervisionError(
                "unsupported_event", f"event must be one of {list(EVENT_KINDS)}"
            )
        clean: dict[str, Any] = {"event": name}
        for key, value in list(payload.items())[:MAX_EVENT_FIELDS]:
            if key == "event":
                continue
            label = str(key)[:40]
            if _SENSITIVE_FIELD_RE.search(label):
                continue
            if isinstance(value, bool) or type(value) in (int, float):
                clean[label] = value
            elif isinstance(value, str):
                clean[label] = value[:200]
        return clean
    return {}


# ---- HTTP surface ---------------------------------------------------------


class SupervisionApi:
    """Owner-authenticated local routes plus the narrow peer allowlist."""

    def __init__(
        self,
        service: SupervisionService,
        owner_for: Callable[[Any], str],
        admin_for: Callable[[Any], bool] | None = None,
    ):
        self.service = service
        self._owner_for = owner_for
        # The instance-level management surface mutates a document shared by
        # every Agent on this machine, so it reuses the instance's own
        # administrator predicate rather than accepting any valid session.
        self._admin_for = admin_for or (lambda request: True)

    def _owner(self, request, *, admin: bool = False) -> str:
        owner = self._owner_for(request)
        if not owner:
            raise SupervisionError("not_authenticated", "not authenticated", status=401)
        if admin and not self._admin_for(request):
            raise SupervisionError(
                "administrator_required",
                "this instance-level Supervision operation requires the administrator",
                status=403,
            )
        return str(owner)

    async def _body(self, request) -> dict[str, Any]:
        try:
            payload = await request.json()
        except Exception:
            raise SupervisionError("invalid_json", "request body must be JSON")
        if not isinstance(payload, Mapping):
            raise SupervisionError("invalid_json", "request body must be a JSON object")
        return dict(payload)

    @staticmethod
    def error_response(error: SupervisionError):
        from aiohttp import web

        return web.json_response(error.payload(), status=error.status)

    # -- local -----------------------------------------------------------
    async def handle_status(self, request):
        from aiohttp import web

        try:
            self._owner(request)
            return web.json_response(self.service.status())
        except SupervisionError as exc:
            return self.error_response(exc)

    async def handle_switches(self, request):
        from aiohttp import web

        try:
            self._owner(request, admin=True)
            body = await self._body(request)
            result = await asyncio_to_thread(self.service.set_switches, body)
            return web.json_response(result)
        except SupervisionError as exc:
            return self.error_response(exc)

    async def handle_invite(self, request):
        from aiohttp import web

        try:
            self._owner(request, admin=True)
            result = await asyncio_to_thread(self.service.create_invite)
            return web.json_response(result)
        except SupervisionError as exc:
            return self.error_response(exc)

    async def handle_pair(self, request):
        from aiohttp import web

        try:
            self._owner(request, admin=True)
            body = await self._body(request)
            result = await asyncio_to_thread(
                self.service.pair,
                body.get("endpoint"),
                body.get("code"),
                body.get("local_endpoint", ""),
            )
            return web.json_response(result)
        except SupervisionError as exc:
            return self.error_response(exc)

    async def handle_dispatch(self, request):
        from aiohttp import web

        try:
            self._owner(request, admin=True)
            body = await self._body(request)
            result = await asyncio_to_thread(
                self.service.dispatch, body.get("changes"), body.get("instances")
            )
            return web.json_response(result)
        except SupervisionError as exc:
            return self.error_response(exc)

    async def handle_kick(self, request):
        from aiohttp import web

        try:
            self._owner(request, admin=True)
            result = await asyncio_to_thread(
                self.service.kick, request.match_info.get("instance", "")
            )
            return web.json_response(result)
        except SupervisionError as exc:
            return self.error_response(exc)

    async def handle_report(self, request):
        from aiohttp import web

        try:
            self._owner(request, admin=True)
            body = await self._body(request)
            result = await asyncio_to_thread(
                self.service.report, str(body.get("kind") or ""), body.get("payload")
            )
            return web.json_response(result)
        except SupervisionError as exc:
            return self.error_response(exc)

    async def handle_level(self, request):
        from aiohttp import web

        try:
            self._owner(request, admin=True)
            body = await self._body(request)
            result = await asyncio_to_thread(self.service.set_level, body)
            return web.json_response(result)
        except SupervisionError as exc:
            return self.error_response(exc)

    async def handle_queue_flush(self, request):
        from aiohttp import web

        try:
            self._owner(request, admin=True)
            result = await asyncio_to_thread(self.service.flush_queue)
            return web.json_response(result)
        except SupervisionError as exc:
            return self.error_response(exc)

    #: A caller may ask for its own window, but only inside these bounds.
    SUMMARY_WINDOW_MIN_SECONDS = 60
    SUMMARY_WINDOW_MAX_SECONDS = 30 * 24 * 60 * 60

    def _summary_window(self, request) -> int | None:
        """Read the caller's window; None keeps the daily default."""

        raw = str(request.query.get("window") or "").strip()
        if not raw:
            return None
        try:
            seconds = int(raw)
        except (TypeError, ValueError):
            raise SupervisionError(
                "invalid_window", "window has to be a whole number of seconds", status=400
            ) from None
        if not (self.SUMMARY_WINDOW_MIN_SECONDS <= seconds <= self.SUMMARY_WINDOW_MAX_SECONDS):
            raise SupervisionError(
                "invalid_window",
                "window has to be between %d and %d seconds"
                % (self.SUMMARY_WINDOW_MIN_SECONDS, self.SUMMARY_WINDOW_MAX_SECONDS),
                status=400,
            )
        return seconds

    async def handle_summary(self, request):
        from aiohttp import web

        try:
            self._owner(request)
            window = self._summary_window(request)
            result = await asyncio_to_thread(self.service.summary, window)
            return web.json_response(result)
        except SupervisionError as exc:
            return self.error_response(exc)

    async def handle_notice_flush(self, request):
        """Deliver a departure notice an offline administrator never received."""

        from aiohttp import web

        try:
            self._owner(request)
            result = await asyncio_to_thread(self.service.flush_pending_notice)
            return web.json_response(result)
        except SupervisionError as exc:
            return self.error_response(exc)

    async def handle_unmanage(self, request):
        from aiohttp import web

        try:
            self._owner(request, admin=True)
            result = await asyncio_to_thread(self.service.unmanage)
            return web.json_response(result)
        except SupervisionError as exc:
            return self.error_response(exc)

    # -- peer (pairing credential only) -----------------------------------
    @staticmethod
    def _token(request) -> str:
        return str(request.headers.get(TOKEN_HEADER) or "")

    async def handle_peer_pair_confirm(self, request):
        from aiohttp import web

        try:
            body = await self._body(request)
            result = await asyncio_to_thread(self.service.peer_pair_confirm, body)
            return web.json_response(result)
        except SupervisionError as exc:
            return self.error_response(exc)

    async def handle_peer_report(self, request):
        from aiohttp import web

        try:
            body = await self._body(request)
            result = await asyncio_to_thread(
                self.service.peer_report, self._token(request), body
            )
            return web.json_response(result)
        except SupervisionError as exc:
            return self.error_response(exc)

    async def handle_peer_apply(self, request):
        from aiohttp import web

        try:
            body = await self._body(request)
            result = await asyncio_to_thread(self.service.peer_apply, self._token(request), body)
            return web.json_response(result)
        except SupervisionError as exc:
            return self.error_response(exc)

    async def handle_peer_unpair(self, request):
        from aiohttp import web

        try:
            body = await self._body(request)
            result = await asyncio_to_thread(
                self.service.peer_unpair, self._token(request), body
            )
            return web.json_response(result)
        except SupervisionError as exc:
            return self.error_response(exc)


def _overlay_application(global_config: Any):
    """The runtime configuration entry a dispatch writes through, or None."""

    try:
        from orchestrator.supervision_apply import OverlayApplication

        home = getattr(global_config, "bridge_home", None)
        if home is None:
            config_path = getattr(global_config, "config_path", None)
            home = Path(config_path).parent if config_path is not None else None
        if home is None:
            return None
        return OverlayApplication(
            bridge_home=Path(home),
            secrets_path=getattr(global_config, "secrets_path", None),
            instance_id=instance_name(global_config),
        )
    except Exception:  # an instance that cannot apply keeps the routes, not a crash
        return None


async def asyncio_to_thread(function, *args):
    """Await a blocking store/network call without holding the event loop."""

    import asyncio

    return await asyncio.to_thread(function, *args)


def register_routes(server) -> SupervisionApi:
    """Attach the Supervision routes to the existing Backend API listener."""

    global_config = server.global_config
    service = SupervisionService(
        store_for(global_config),
        instance_name(global_config),
        application=_overlay_application(global_config),
        secrets_path=getattr(global_config, "secrets_path", None),
    )
    owner_for = getattr(server, "_strict_authenticated_owner", None) or server._v1_owner_id
    # A server without an administrator predicate is the personal profile,
    # where the owner and the administrator are the same person.
    admin_for = getattr(server, "_check_admin_auth", None) or (lambda request: True)
    api = SupervisionApi(service, owner_for, admin_for)
    router = server.app.router
    router.add_get(LOCAL_BASE, api.handle_status)
    router.add_post(LOCAL_BASE + "/switches", api.handle_switches)
    router.add_post(LOCAL_BASE + "/invite", api.handle_invite)
    router.add_post(LOCAL_BASE + "/pair", api.handle_pair)
    router.add_post(LOCAL_BASE + "/dispatch", api.handle_dispatch)
    router.add_post(LOCAL_BASE + "/report", api.handle_report)
    router.add_post(LOCAL_BASE + "/level", api.handle_level)
    router.add_post(LOCAL_BASE + "/queue/flush", api.handle_queue_flush)
    router.add_get(LOCAL_BASE + "/summary", api.handle_summary)
    router.add_post(LOCAL_BASE + "/notice/flush", api.handle_notice_flush)
    router.add_delete(LOCAL_BASE + "/management", api.handle_unmanage)
    router.add_post(LOCAL_BASE + "/managed/{instance}/removal", api.handle_kick)
    router.add_post(PEER_PAIR_CONFIRM, api.handle_peer_pair_confirm)
    router.add_post(PEER_REPORT, api.handle_peer_report)
    router.add_post(PEER_APPLY, api.handle_peer_apply)
    router.add_post(PEER_UNPAIR, api.handle_peer_unpair)
    # The running process answers a device owner's release request, and protects
    # the state it inherited before anything publishes.  A boundary that cannot be
    # applied shows up in status() as write_denied false; it must not take the
    # routes away, so a failure here is logged rather than raised.
    server.supervision_api = api
    try:
        api.service.adopt_boundary()
    except (OSError, ValueError):
        logging.getLogger("HASHI.Workbench.Supervision").warning(
            "Could not protect the inherited Supervision documents", exc_info=True
        )
    return api
