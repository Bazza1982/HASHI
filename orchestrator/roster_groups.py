"""Display-only Agent groups persisted on the HASHI side.

Workbench keeps its own groups by default. When a Workbench operator chooses
"HASHI groups", this store becomes the single authority so every Workbench
that opens the same instance sees the same groups, in the same order.

This is display organisation only. It is never an execution, broadcast or
permission group, and nothing in this module grants authority.
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any, Callable, Iterable

SCHEMA_VERSION = 1
LIMITS = {
    "groups": 128,
    "members": 4096,
    "id": 512,
    "name": 80,
    "bytes": 1024 * 1024,
}


class RosterGroupError(Exception):
    """A refused request with a stable machine code."""

    def __init__(self, code: str, message: str, status: int = 400, **details: Any) -> None:
        super().__init__(message)
        self.code = code
        self.status = status
        self.details = details

    def payload(self) -> dict[str, Any]:
        body: dict[str, Any] = {"ok": False, "error_code": self.code, "error": str(self)}
        body.update(self.details)
        return body


def _bad(code: str, message: str, **details: Any) -> RosterGroupError:
    return RosterGroupError(code, message, 400, **details)


def _identifier(value: Any) -> str:
    if not isinstance(value, str):
        raise _bad("roster_invalid_id", "Group identifiers must be strings.")
    text = value.strip()
    if not text or text != value or len(text) > LIMITS["id"]:
        raise _bad("roster_invalid_id", "Invalid group identifier.")
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in text):
        raise _bad("roster_invalid_id", "Invalid group identifier.")
    if text == "__ungrouped__":
        raise _bad("roster_duplicate_group", "Invalid or duplicate group identifier.")
    return text


def _name(value: Any) -> str:
    if not isinstance(value, str):
        raise _bad("roster_invalid_name", "Group name is required.")
    text = value.strip()
    if not text or len(text) > LIMITS["name"]:
        raise _bad("roster_invalid_name", "Invalid group name.")
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in text):
        raise _bad("roster_invalid_name", "Invalid group name.")
    return text


def _member(value: Any) -> str:
    if not isinstance(value, str):
        raise _bad("roster_invalid_member", "Member names must be strings.")
    text = value.strip()
    if not text or text != value or len(text) > LIMITS["id"]:
        raise _bad("roster_invalid_member", "Invalid member name.")
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in text):
        raise _bad("roster_invalid_member", "Invalid member name.")
    return text


def _list(value: Any, label: str) -> list[Any]:
    if not isinstance(value, list):
        raise _bad("roster_invalid", f"{label} must be an array.")
    return value


def _identity(value: Any) -> str:
    """One member's identity as its writer knows it. Opaque to this store.

    HASHI keeps groups; it has no opinion about how a client distinguishes two
    Agents that shared a name over time. The value is therefore stored, never
    interpreted, and only validated far enough that it can round-trip.
    """
    if not isinstance(value, str):
        raise _bad("roster_invalid_identity", "Member identities must be strings.")
    if not value:
        return ""  # explicit clear: this member goes back to a bare name
    if len(value) > LIMITS["id"]:
        raise _bad("roster_invalid_identity", "Invalid member identity.")
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in value):
        raise _bad("roster_invalid_identity", "Invalid member identity.")
    return value


def _document(
    revision: int, groups: list[dict], ungrouped: list[str],
    identities: dict[str, str] | None = None,
) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "revision": revision,
        "groups": groups,
        "ungrouped_members": ungrouped,
        # Name -> the writer's identity for that member. Absent in documents
        # written before it existed; readers must treat a missing entry as
        # "bare name", which is exactly what those documents meant.
        "member_identities": dict(identities or {}),
    }


def normalise(
    payload: Any,
    *,
    expected_revision: int,
    known_agents: Iterable[str] | None = None,
) -> tuple[list[dict], list[str], dict[str, str] | None]:
    """Validate one full replacement document.

    Returns (groups, ungrouped, identities). ``identities`` is ``None`` when the
    writer did not send the map at all — a document from a client that predates
    it — and callers must then keep whatever identities are already stored.
    """
    if not isinstance(payload, dict):
        raise _bad("roster_invalid", "Expected an object.")
    unknown_keys = set(payload) - {
        "expected_revision", "groups", "ungrouped_members", "member_identities",
    }
    if unknown_keys:
        raise _bad("roster_invalid", "Unexpected document field.")
    if payload.get("expected_revision") != expected_revision:
        raise _bad("roster_invalid", "Expected one revision for this request.")

    raw_groups = _list(payload.get("groups"), "groups")
    raw_ungrouped = _list(payload.get("ungrouped_members"), "ungrouped_members")
    if len(raw_groups) > LIMITS["groups"]:
        raise RosterGroupError("roster_limit", "Too many groups.", 413)

    seen_groups: set[str] = set()
    seen_members: set[str] = set()
    known = {str(name).strip().lower() for name in known_agents} if known_agents is not None else None
    unknown: list[str] = []

    def take(raw: Any) -> str:
        member = _member(raw)
        if member in seen_members:
            raise _bad("roster_duplicate_member", "A member may occur only once.")
        seen_members.add(member)
        if len(seen_members) > LIMITS["members"]:
            raise RosterGroupError("roster_limit", "Too many member references.", 413)
        if known is not None and member.strip().lower() not in known and member not in unknown:
            unknown.append(member)
        return member

    groups: list[dict] = []
    for raw in raw_groups:
        if not isinstance(raw, dict):
            raise _bad("roster_invalid", "Each group must be an object.")
        extra = set(raw) - {"id", "name", "members"}
        if extra:
            raise _bad("roster_invalid", "Unexpected group field.")
        group_id = _identifier(raw.get("id"))
        if group_id in seen_groups:
            raise _bad("roster_duplicate_group", "Invalid or duplicate group identifier.")
        seen_groups.add(group_id)
        groups.append({
            "id": group_id,
            "name": _name(raw.get("name")),
            "members": [take(item) for item in _list(raw.get("members"), "members")],
        })
    ungrouped = [take(item) for item in raw_ungrouped]

    identities: dict[str, str] | None = None
    if "member_identities" in payload:
        raw_identities = payload.get("member_identities")
        if not isinstance(raw_identities, dict):
            raise _bad("roster_invalid", "member_identities must be an object.")
        identities = {}
        for raw_name, raw_identity in raw_identities.items():
            owner = _member(raw_name)
            # An identity without its member would outlive the membership and
            # silently attach to a later Agent of the same name.
            if owner not in seen_members:
                raise _bad(
                    "roster_invalid_member",
                    "A member identity must belong to a member of this document.",
                    unknown_members=[owner],
                )
            # An empty value is kept as "explicitly cleared" so the merge below
            # can tell it apart from a name the writer simply did not mention.
            identities[owner] = _identity(raw_identity)

    if unknown:
        raise _bad(
            "roster_unknown_member",
            "Some members are not Agents of this instance.",
            unknown_members=sorted(unknown),
        )
    try:
        size = len(json.dumps(
            {"groups": groups, "ungrouped_members": ungrouped,
             "member_identities": identities or {}},
            ensure_ascii=False,
        ).encode("utf-8"))
    except (TypeError, ValueError):  # pragma: no cover - validated above
        raise _bad("roster_invalid", "Groups cannot be encoded.")
    if size > LIMITS["bytes"]:
        raise RosterGroupError("roster_limit", "Groups are too large.", 413)
    return groups, ungrouped, identities


class RosterGroupStore:
    """One atomic JSON document per instance, guarded by one process lock."""

    def __init__(
        self,
        *,
        path: Path | str | None = None,
        state_dir: Path | str | None = None,
        known_agents: Callable[[], Iterable[str]] | None = None,
    ) -> None:
        base = Path(state_dir) if state_dir is not None else None
        self.path = Path(path) if path is not None else (
            (base / "roster_groups.json") if base is not None else None
        )
        self._known_agents = known_agents
        # Re-entrant: replace() holds the lock while it re-reads the current
        # document. A plain Lock deadlocks the first write.
        self._lock = threading.RLock()

    def _resolved_path(self) -> Path:
        if self.path is None:
            raise RosterGroupError("roster_storage_unavailable", "No instance state directory.", 503)
        return self.path

    def _agents(self) -> Iterable[str] | None:
        if self._known_agents is None:
            return None
        try:
            return list(self._known_agents())
        except Exception:  # pragma: no cover - resolver failure keeps writes strict
            return None

    def read(self) -> dict[str, Any]:
        path = self._resolved_path()
        with self._lock:
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                return _document(0, [], [])
            except (OSError, ValueError) as exc:
                raise RosterGroupError(
                    "roster_storage_unavailable", "Stored groups cannot be read.", 503,
                ) from exc
            if not isinstance(raw, dict) or raw.get("schema_version") != SCHEMA_VERSION:
                raise RosterGroupError(
                    "roster_storage_unavailable", "Stored groups cannot be read.", 503,
                )
            revision = raw.get("revision")
            if not isinstance(revision, int) or isinstance(revision, bool) or revision < 0:
                raise RosterGroupError(
                    "roster_storage_unavailable", "Stored groups cannot be read.", 503,
                )
            groups = raw.get("groups")
            ungrouped = raw.get("ungrouped_members")
            if not isinstance(groups, list) or not isinstance(ungrouped, list):
                raise RosterGroupError(
                    "roster_storage_unavailable", "Stored groups cannot be read.", 503,
                )
            stored = raw.get("member_identities")
            identities: dict[str, str] = {}
            if isinstance(stored, dict):
                # Documents written before this field existed simply have none;
                # anything unusable is dropped rather than failing the read, so a
                # small defect cannot make the groups unreadable.
                for key, value in stored.items():
                    if isinstance(key, str) and isinstance(value, str) and value:
                        identities[key] = value
            return _document(revision, groups, ungrouped, identities)

    def replace(self, payload: Any) -> dict[str, Any]:
        path = self._resolved_path()
        with self._lock:
            current = self.read()
            expected = payload.get("expected_revision") if isinstance(payload, dict) else None
            if not isinstance(expected, int) or isinstance(expected, bool) or expected < 0:
                raise _bad("roster_invalid_revision", "expected_revision is required.")
            if expected != current["revision"]:
                raise RosterGroupError(
                    "roster_revision_conflict",
                    "Groups changed since this copy was read.",
                    409,
                    revision=current["revision"],
                )
            groups, ungrouped, identities = normalise(
                payload, expected_revision=expected, known_agents=self._agents(),
            )
            # Merge instead of replace: a writer that does not mention identities
            # (an older client) must not erase what a newer one recorded, and a
            # name that is no longer a member cannot keep an identity around.
            previous = current.get("member_identities")
            previous = previous if isinstance(previous, dict) else {}
            members = [member for group in groups for member in group["members"]] + ungrouped
            merged: dict[str, str] = {}
            for member in members:
                chosen = ""
                if identities is not None and member in identities:
                    chosen = identities[member]
                elif isinstance(previous.get(member), str):
                    chosen = previous[member]
                if chosen:
                    merged[member] = chosen
            document = _document(current["revision"] + 1, groups, ungrouped, merged)
            self._write(path, document)
            return document

    @staticmethod
    def _write(path: Path, document: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        data = json.dumps(document, ensure_ascii=False, indent=2) + "\n"
        try:
            with open(temp, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp, path)
        except OSError as exc:
            try:
                temp.unlink()
            except OSError:
                pass
            raise RosterGroupError(
                "roster_storage_unavailable", "Groups cannot be saved.", 503,
            ) from exc
# HASHI-Fingerprint: hfp_3034a9b21f6e4c419df064a4c1430910
