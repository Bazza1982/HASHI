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
* The managed configuration overlay is a separate document. Dispatch never
  writes the instance's own model/Agent configuration, so unmanaging — or a bad
  dispatch — cannot damage user data. That is the "zero coupling" red line.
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

import hashlib
import json
import os
import re
import secrets
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from orchestrator.config_json import read_config_json, write_config_json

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
ROLES = (ROLE_STANDALONE, ROLE_ADMINISTRATOR, ROLE_MANAGED)

SWITCHES = ("administration", "control", "supervision")

REPORT_KINDS = ("heartbeat", "receipt", "event", "unpair")
EVENT_KINDS = (
    "agent.started",
    "agent.stopped",
    "task.completed",
    "task.failed",
    "instance.online",
    "instance.offline",
    "supervision.attached",
)
SECTIONS = ("model", "credentials", "compute_voice", "agent")

INVITE_TTL_SECONDS = 900.0
MAX_INVITES = 8
MAX_MANAGED = 32
MAX_SEEN_REPORTS = 50
MAX_SEEN_COMMANDS = 100
MAX_EVENT_FIELDS = 10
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


def _endpoint(value: Any, *, field: str = "endpoint", allow_empty: bool = False) -> str:
    text = str(value or "").strip().rstrip("/")
    if not text:
        if allow_empty:
            return ""
        raise SupervisionError("invalid_field", f"{field} is required")
    if not ENDPOINT_RE.match(text):
        raise SupervisionError(
            "invalid_field", f"{field} must be an http(s) origin such as http://192.168.0.20:8779"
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

SECTION_FIELDS: dict[str, dict[str, Callable[[Any, str], Any]]] = {
    "model": {
        "default_model": lambda v, f: _text(v, f, 200),
        "effort": lambda v, f: _text(v, f, 80),
        "allowed_backends": lambda v, f: _text_list(v, f, 80, 32),
    },
    "compute_voice": {
        "preferred_gpu": lambda v, f: _text(v, f, 80),
        "voice_provider": lambda v, f: _text(v, f, 80),
        "voice_name": lambda v, f: _text(v, f, 120),
    },
    "agent": {
        "model": lambda v, f: _text(v, f, 200),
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
        "policy_version": 0,
        "seen_commands": [],
        "last_apply": None,
        "updated_at": "",
    }


def _normalise_state(instance: str, raw: Mapping[str, Any]) -> dict[str, Any]:
    doc = _default_state(instance)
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
    doc["updated_at"] = str(raw.get("updated_at") or "")
    return doc


def _default_credentials() -> dict[str, Any]:
    return {"version": 1, "managed": True, "self": {}, "peers": {}}


# ---- storage --------------------------------------------------------------


class SupervisionStore:
    """Two documents on disk; both published atomically, the credential private."""

    def __init__(self, directory: str | Path):
        self.directory = Path(directory)
        self.state_path = self.directory / STATE_NAME
        self.credential_path = self.directory / CREDENTIAL_NAME

    def load(self, instance: str) -> dict[str, Any]:
        if not self.state_path.exists():
            return _default_state(instance)
        return _normalise_state(instance, dict(read_config_json(self.state_path)))

    def save(self, doc: Mapping[str, Any]) -> None:
        payload = dict(doc)
        payload["updated_at"] = _iso(time.time())
        self.directory.mkdir(parents=True, exist_ok=True)
        # A plain dict is a full replacement: publication is atomic and an error
        # before os.replace leaves the previous revision intact.
        write_config_json(self.state_path, payload)

    def load_credentials(self) -> dict[str, Any]:
        if not self.credential_path.exists():
            return _default_credentials()
        raw = dict(read_config_json(self.credential_path))
        doc = _default_credentials()
        for key in ("self",):
            value = raw.get(key)
            if isinstance(value, Mapping):
                doc[key] = dict(value)
        peers = raw.get("peers")
        if isinstance(peers, Mapping):
            doc["peers"] = {
                str(name): dict(entry) for name, entry in peers.items() if isinstance(entry, Mapping)
            }
        doc["managed"] = True
        return doc

    def save_credentials(self, doc: Mapping[str, Any]) -> None:
        payload = dict(doc)
        payload["version"] = 1
        payload["managed"] = True
        self.directory.mkdir(parents=True, exist_ok=True)
        write_config_json(self.credential_path, payload)
        try:  # the credential file is private even on a shared profile
            os.chmod(self.credential_path, 0o600)
        except OSError:  # pragma: no cover - Windows ACLs are set by the publisher
            pass

    def credential_token(self, instance: str) -> str:
        return str((self.load_credentials().get("peers", {}).get(instance) or {}).get("token") or "")

    def self_token(self) -> str:
        return str((self.load_credentials().get("self") or {}).get("token") or "")


def store_for(global_config: Any) -> SupervisionStore:
    home = getattr(global_config, "bridge_home", None)
    if home is None:
        config_path = getattr(global_config, "config_path", None)
        home = Path(config_path).parent if config_path is not None else Path.cwd()
    return SupervisionStore(Path(home) / "state")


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


class HttpTransport:
    """One bounded JSON POST. A peer's own error response is returned, not raised."""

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
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return int(response.status), _decode(response.read(1_000_000).decode("utf-8", "replace"))
        except urllib.error.HTTPError as exc:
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
    ):
        self.store = store
        self.instance = instance
        self.transport = transport or HttpTransport()
        self._clock = clock

    # -- helpers ---------------------------------------------------------
    def _load(self) -> dict[str, Any]:
        return self.store.load(self.instance)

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
        doc = self._load()
        for name in SWITCHES:  # each switch moves independently
            if name in payload:
                doc["switches"][name] = _flag(payload[name], f"switches.{name}")
        self.store.save(doc)
        return {"ok": True, "switches": dict(doc["switches"])}

    # -- administrator side: invitations ----------------------------------
    def create_invite(self) -> dict[str, Any]:
        doc = self._load()
        self._require_switch(doc, "administration")
        if doc["role"] == ROLE_MANAGED:
            raise SupervisionError(
                "role_conflict", "a Managed instance cannot invite another instance", status=409
            )
        now = self._clock()
        live = {
            key: invite
            for key, invite in doc["invites"].items()
            if not invite.get("used_at") and float(invite.get("expires_at_epoch") or 0) > now
        }
        if len(live) >= MAX_INVITES:
            raise SupervisionError(
                "too_many_invites", f"at most {MAX_INVITES} live invitations are allowed", status=409
            )
        code = secrets.token_hex(16)
        invite_id = "inv_" + secrets.token_hex(8)
        expires = now + INVITE_TTL_SECONDS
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
        self.store.save(doc)
        # The code is returned exactly once; only its digest is stored.
        return {
            "ok": True,
            "invite_id": invite_id,
            "code": code,
            "expires_at": _iso(expires),
            "ttl_seconds": int(INVITE_TTL_SECONDS),
        }

    # -- managed side: pair outbound --------------------------------------
    def pair(self, endpoint: Any, code: Any, local_endpoint: Any = "") -> dict[str, Any]:
        doc = self._load()
        if doc["role"] != ROLE_STANDALONE:
            raise SupervisionError(
                "already_paired",
                f"this instance is {doc['role']}; unmanage it before pairing again",
                status=409,
            )
        origin = _endpoint(endpoint, field="endpoint")
        invitation = str(code or "").strip()
        if not invitation:
            raise SupervisionError("invalid_field", "code is required")
        reachable = _endpoint(local_endpoint, field="local_endpoint", allow_empty=True)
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
        now = self._clock()
        administrator = {
            "instance": str(payload.get("administrator") or ""),
            "endpoint": origin,
            "paired_at": _iso(now),
            "policy_version": int(payload.get("policy_version") or 0),
        }
        credentials = self.store.load_credentials()
        credentials["self"] = {
            "instance": self.instance,
            "token": token,
            "managed": True,
            "paired_at": _iso(now),
        }
        self.store.save_credentials(credentials)
        doc["role"] = ROLE_MANAGED
        doc["administrator"] = administrator
        doc["overlay"] = {}
        doc["policy_version"] = administrator["policy_version"]
        doc["seen_commands"] = []
        self.store.save(doc)
        return {"ok": True, "role": ROLE_MANAGED, "administrator": dict(administrator)}

    # -- administrator side: accept a managed instance --------------------
    def peer_pair_confirm(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        doc = self._load()
        self._require_switch(doc, "administration")
        if doc["role"] == ROLE_MANAGED:
            raise SupervisionError("role_conflict", "this instance is Managed", status=409)
        code = str(payload.get("code") or "").strip()
        if not code:
            raise SupervisionError("invite_invalid", "an invitation code is required", status=403)
        instance = _name(payload.get("instance"), "instance")
        endpoint = _endpoint(payload.get("endpoint"), allow_empty=True)
        now = self._clock()
        digest = _digest(code)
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
                "too_many_instances", f"at most {MAX_MANAGED} managed instances are allowed", status=409
            )
        token = secrets.token_hex(24)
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
        credentials = self.store.load_credentials()
        credentials.setdefault("peers", {})[instance] = {"token": token, "managed": True}
        self.store.save(doc)
        self.store.save_credentials(credentials)
        return {
            "ok": True,
            "administrator": self.instance,
            "token": token,
            "policy_version": int(doc["policy_version"]),
            "switches": dict(doc["switches"]),
        }

    # -- administrator side: upstream reports ------------------------------
    def peer_report(self, token: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        doc = self._load()
        if doc["role"] != ROLE_ADMINISTRATOR:
            raise SupervisionError("not_administrator", "this instance is not an Administrator", status=409)
        instance = _name(payload.get("instance"), "instance")
        self._authenticate_peer(self.store.load_credentials(), token, instance)
        row = doc["managed"].get(instance)
        if row is None:
            raise SupervisionError(
                "unknown_instance", f"{instance} is not managed by this instance", status=403
            )
        kind = str(payload.get("kind") or "")
        if kind not in REPORT_KINDS:
            raise SupervisionError(
                "unsupported_report", f"report kind must be one of {list(REPORT_KINDS)}"
            )
        if kind != "unpair":
            # The switch gates supervision *data*. A machine leaving the
            # pairing is a registry change and must never be refused, or the
            # administrator keeps a stale entry for a machine that has
            # already returned to Standalone.
            self._require_switch(doc, "supervision")
        report_id = str(payload.get("report_id") or "").strip()
        if not report_id or len(report_id) > 64:
            raise SupervisionError("invalid_field", "report_id must be 1-64 characters")
        seen = [str(entry) for entry in (row.get("seen_reports") or [])]
        if report_id in seen:
            return {"ok": True, "duplicate": True}
        now = self._clock()
        if kind == "unpair":
            doc["managed"].pop(instance, None)
            credentials = self.store.load_credentials()
            (credentials.get("peers") or {}).pop(instance, None)
            self.store.save(doc)
            self.store.save_credentials(credentials)
            return {"ok": True, "duplicate": False, "unpaired": instance}
        clean = _filter_report(kind, payload.get("payload"))
        row["seen_reports"] = (seen + [report_id])[-MAX_SEEN_REPORTS:]
        row["last_report_at"] = _iso(now)
        row["health"] = "online"
        if kind == "receipt":
            row["last_receipt"] = {
                "policy_version": int(payload.get("payload", {}).get("policy_version") or 0)
                if isinstance(payload.get("payload"), Mapping)
                else 0,
                "ok": bool(clean.get("ok")),
                "applied": list(clean.get("applied") or []),
                "report_id": report_id,
                "at": _iso(now),
            }
        self.store.save(doc)
        return {"ok": True, "duplicate": False, "received": clean}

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
        previous = json.loads(json.dumps(doc))
        overlay = {section: dict(fields) for section, fields in doc["overlay"].items()}
        applied: list[str] = []
        for section in SECTIONS:
            if section not in changes:
                continue
            merged = dict(overlay.get(section) or {})
            merged.update(changes[section])
            if section == "credentials":
                merged = {
                    name: {**entry, "managed": True} for name, entry in merged.items()
                }
            overlay[section] = merged
            applied.append(section)
        now = self._clock()
        doc["overlay"] = overlay
        doc["policy_version"] = version
        doc["seen_commands"] = (list(doc["seen_commands"]) + [command_id])[-MAX_SEEN_COMMANDS:]
        doc["last_apply"] = {
            "command_id": command_id,
            "policy_version": version,
            "applied": applied,
            "at": _iso(now),
            "administrator": str(payload.get("administrator") or ""),
        }
        try:
            self.store.save(doc)
        except Exception as exc:  # a broken publish must not leave a half-applied overlay
            self._restore(previous)
            raise SupervisionError(
                "apply_failed",
                f"configuration could not be published: {type(exc).__name__}",
                status=500,
            ) from exc
        return {
            "ok": True,
            "command_id": command_id,
            "policy_version": version,
            "applied": applied,
        }

    def _restore(self, previous: Mapping[str, Any]) -> None:
        try:
            self.store.save(previous)
        except Exception:  # pragma: no cover - the atomic publish already kept it
            pass

    def peer_unpair(self, token: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        doc = self._load()
        if doc["role"] != ROLE_MANAGED:
            raise SupervisionError("not_managed", "this instance is not Managed", status=409)
        self._authenticate_self(self.store.load_credentials(), token)
        self._detach(doc)
        return {"ok": True, "role": ROLE_STANDALONE, "unpaired": True}

    # -- administrator side: dispatch --------------------------------------
    def dispatch(
        self, changes: Any, instances: Any = None
    ) -> dict[str, Any]:
        doc = self._load()
        if doc["role"] != ROLE_ADMINISTRATOR:
            raise SupervisionError("not_administrator", "this instance is not an Administrator", status=409)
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
            raise SupervisionError("no_managed_instances", "no managed instance to dispatch to", status=409)
        version = int(doc["policy_version"]) + 1
        command_id = "cmd_" + secrets.token_hex(8)
        credentials = self.store.load_credentials()
        receipts: list[dict[str, Any]] = []
        accepted = 0
        for name in targets:
            row = doc["managed"][name]
            endpoint = str(row.get("endpoint") or "")
            token = str((credentials.get("peers", {}).get(name) or {}).get("token") or "")
            if not endpoint:
                receipts.append(
                    {"instance": name, "ok": False, "error": "no_endpoint",
                     "message": "the managed instance advertised no reachable endpoint"}
                )
                continue
            if not token:
                receipts.append(
                    {"instance": name, "ok": False, "error": "credential_missing",
                     "message": "no pairing credential is stored for this instance"}
                )
                continue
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
                receipts.append(
                    {"instance": name, "ok": False, "error": exc.code, "message": exc.message}
                )
                continue
            if status == 200 and payload.get("ok"):
                accepted += 1
                receipts.append(
                    {
                        "instance": name,
                        "ok": True,
                        "policy_version": version,
                        "applied": list(payload.get("applied") or []),
                    }
                )
            else:
                receipts.append(
                    {
                        "instance": name,
                        "ok": False,
                        "error": str(payload.get("error") or "apply_rejected"),
                        "message": str(payload.get("message") or ""),
                        "status": status,
                    }
                )
        if accepted:
            doc["policy_version"] = version
            for name in targets:
                row = doc["managed"].get(name)
                if row is not None:
                    row["policy_version"] = version
        now = self._clock()
        for receipt in receipts:
            row = doc["managed"].get(receipt["instance"])
            if row is not None:
                row["last_receipt"] = {**receipt, "command_id": command_id, "at": _iso(now)}
        self.store.save(doc)
        return {
            "ok": True,
            "command_id": command_id,
            "policy_version": int(doc["policy_version"]),
            "applied_to": accepted,
            "receipts": receipts,
        }

    # -- removal -----------------------------------------------------------
    def kick(self, instance: Any) -> dict[str, Any]:
        doc = self._load()
        name = _name(instance, "instance")
        row = doc["managed"].get(name)
        if row is None:
            raise SupervisionError("unknown_instance", f"{name} is not managed here", status=404)
        credentials = self.store.load_credentials()
        token = str((credentials.get("peers", {}).get(name) or {}).get("token") or "")
        doc["managed"].pop(name, None)
        (credentials.get("peers") or {}).pop(name, None)
        self.store.save(doc)
        self.store.save_credentials(credentials)
        notified = self._notify_unpair(str(row.get("endpoint") or ""), token)
        return {"ok": True, "instance": name, "notified": notified, "user_data_touched": False}

    def unmanage(self) -> dict[str, Any]:
        """Return to Standalone. Only Supervision documents are touched."""

        doc = self._load()
        role = doc["role"]
        credentials = self.store.load_credentials()
        administrator = doc["administrator"] or {}
        self_token = str((credentials.get("self") or {}).get("token") or "")
        peers = dict(credentials.get("peers") or {})
        endpoints = {
            name: str(row.get("endpoint") or "") for name, row in doc["managed"].items()
        }
        notified = 0
        if role == ROLE_MANAGED and administrator.get("endpoint") and self_token:
            notified += self._notify_report(
                str(administrator["endpoint"]),
                self_token,
                {"instance": self.instance, "kind": "unpair", "report_id": "unp_" + secrets.token_hex(8)},
            )
        if role == ROLE_ADMINISTRATOR:
            for name, row in list(doc["managed"].items()):
                token = str((peers.get(name) or {}).get("token") or "")
                notified += self._notify_unpair(str(row.get("endpoint") or ""), token)
        self._detach(doc)
        return {
            "ok": True,
            "role": ROLE_STANDALONE,
            "previous_role": role,
            "notified": notified,
            "user_data_touched": False,
        }

    def _detach(self, doc: dict[str, Any]) -> None:
        """Clear pairing state; the user's own data is never in these documents."""

        doc["role"] = ROLE_STANDALONE
        doc["administrator"] = None
        doc["managed"] = {}
        doc["invites"] = {}
        doc["overlay"] = {}
        doc["policy_version"] = 0
        doc["seen_commands"] = []
        doc["last_apply"] = None
        self.store.save(doc)
        credentials = self.store.load_credentials()
        credentials["self"] = {}
        credentials["peers"] = {}
        self.store.save_credentials(credentials)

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
        self, endpoint: str, token: str, payload: Mapping[str, Any], *, url_path: str = PEER_REPORT
    ) -> bool:
        try:
            status, reply = self.transport.post_json(
                endpoint + url_path, payload, token=token, timeout=REPORT_TIMEOUT_SECONDS
            )
        except SupervisionError:
            return False
        return status == 200 and bool(reply.get("ok"))

    # -- managed side: reports (explicit; M1 has no scheduler) -------------
    def report(self, kind: str, payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
        doc = self._load()
        if doc["role"] != ROLE_MANAGED:
            raise SupervisionError("not_managed", "this instance is not Managed", status=409)
        administrator = doc["administrator"] or {}
        endpoint = str(administrator.get("endpoint") or "")
        token = self.store.self_token()
        if not endpoint or not token:
            raise SupervisionError("not_paired", "no administrator endpoint is stored", status=409)
        if kind not in REPORT_KINDS:
            raise SupervisionError("unsupported_report", f"report kind must be one of {list(REPORT_KINDS)}")
        report_id = "rep_" + secrets.token_hex(8)
        body = {
            "instance": self.instance,
            "kind": kind,
            "report_id": report_id,
            "payload": dict(payload or {}),
        }
        status, reply = self.transport.post_json(
            endpoint + PEER_REPORT, body, token=token, timeout=REPORT_TIMEOUT_SECONDS
        )
        if status != 200 or not reply.get("ok"):
            # Relay the administrator's own refusal instead of flattening
            # it: a switched-off supervision surface and an unknown
            # instance are different answers for the caller.
            raise SupervisionError(
                str(reply.get("error") or "report_rejected"),
                str(reply.get("message") or "the administrator rejected the report"),
                status=status if 400 <= status < 600 else 502,
            )
        return {"ok": True, "report_id": report_id, "kind": kind}


def _filter_report(kind: str, payload: Any) -> dict[str, Any]:
    """The narrow upstream allowlist: scalar heartbeat/receipt fields, named events."""

    if not isinstance(payload, Mapping):
        payload = {}
    if kind == "heartbeat":
        version = payload.get("policy_version")
        return {
            "policy_version": version if type(version) is int else 0,
            "role": str(payload.get("role") or ""),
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

    def __init__(self, service: SupervisionService, owner_for: Callable[[Any], str]):
        self.service = service
        self._owner_for = owner_for

    def _owner(self, request) -> str:
        owner = self._owner_for(request)
        if not owner:
            raise SupervisionError("not_authenticated", "not authenticated", status=401)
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
            self._owner(request)
            body = await self._body(request)
            result = await asyncio_to_thread(self.service.set_switches, body)
            return web.json_response(result)
        except SupervisionError as exc:
            return self.error_response(exc)

    async def handle_invite(self, request):
        from aiohttp import web

        try:
            self._owner(request)
            result = await asyncio_to_thread(self.service.create_invite)
            return web.json_response(result)
        except SupervisionError as exc:
            return self.error_response(exc)

    async def handle_pair(self, request):
        from aiohttp import web

        try:
            self._owner(request)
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
            self._owner(request)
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
            self._owner(request)
            result = await asyncio_to_thread(
                self.service.kick, request.match_info.get("instance", "")
            )
            return web.json_response(result)
        except SupervisionError as exc:
            return self.error_response(exc)

    async def handle_report(self, request):
        from aiohttp import web

        try:
            self._owner(request)
            body = await self._body(request)
            result = await asyncio_to_thread(
                self.service.report, str(body.get("kind") or ""), body.get("payload")
            )
            return web.json_response(result)
        except SupervisionError as exc:
            return self.error_response(exc)

    async def handle_unmanage(self, request):
        from aiohttp import web

        try:
            self._owner(request)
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


async def asyncio_to_thread(function, *args):
    """Await a blocking store/network call without holding the event loop."""

    import asyncio

    return await asyncio.to_thread(function, *args)


def register_routes(server) -> SupervisionApi:
    """Attach the Supervision routes to the existing Backend API listener."""

    service = SupervisionService(
        store_for(server.global_config), instance_name(server.global_config)
    )
    owner_for = getattr(server, "_strict_authenticated_owner", None) or server._v1_owner_id
    api = SupervisionApi(service, owner_for)
    router = server.app.router
    router.add_get(LOCAL_BASE, api.handle_status)
    router.add_post(LOCAL_BASE + "/switches", api.handle_switches)
    router.add_post(LOCAL_BASE + "/invite", api.handle_invite)
    router.add_post(LOCAL_BASE + "/pair", api.handle_pair)
    router.add_post(LOCAL_BASE + "/dispatch", api.handle_dispatch)
    router.add_post(LOCAL_BASE + "/report", api.handle_report)
    router.add_delete(LOCAL_BASE + "/management", api.handle_unmanage)
    router.add_post(LOCAL_BASE + "/managed/{instance}/removal", api.handle_kick)
    router.add_post(PEER_PAIR_CONFIRM, api.handle_peer_pair_confirm)
    router.add_post(PEER_REPORT, api.handle_peer_report)
    router.add_post(PEER_APPLY, api.handle_peer_apply)
    router.add_post(PEER_UNPAIR, api.handle_peer_unpair)
    return api
