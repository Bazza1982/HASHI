"""Durable provider-neutral state for HERv3 fixed-backend sessions.

The HASHI SessionStore owns the external conversation binding.  This store owns
HER's logical thread after that binding enters the backend: accepted messages,
materialised PCM/resource state, ordering, and terminal turn results.  No
provider-native thread, reasoning field, or SDK object is persisted here.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from orchestrator.storage_profile import removable_storage_profile
from orchestrator.her_v2.recovery_projection import bounded_goal


_PROVIDER_CONTEXT_STORAGE = "segmented-json-items-v1"

#: Page size for recomputing the derived statistics projection from canonical
#: facts.  The first-touch backfill of an upgraded database reads one page at a
#: time so a Session with a long Provider history never materialises at once.
_STATS_REBUILD_PAGE_SIZE = 500


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _object(value: str | bytes | None) -> dict[str, Any]:
    if not value:
        return {}
    parsed = json.loads(value)
    return dict(parsed) if isinstance(parsed, Mapping) else {}


def _array(value: str | bytes | None) -> list[Any]:
    if not value:
        return []
    parsed = json.loads(value)
    return list(parsed) if isinstance(parsed, list) else []


def _digest(value: Any) -> str:
    return "sha256:" + hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


def _provider_context_digest(
    metadata: Mapping[str, Any],
    *,
    message_digests: Sequence[str],
    reasoning_digests: Sequence[str],
    deferred_followup_digests: Sequence[str] = (),
) -> str:
    """Digest an arbitrarily long continuation without one aggregate JSON blob."""

    digest = hashlib.sha256()
    digest.update(b"herv3-provider-context-segmented-v1\0")
    digest.update(_json(dict(metadata)).encode("utf-8"))
    for kind, values in (
        (b"message\0", message_digests),
        (b"reasoning\0", reasoning_digests),
        (b"deferred_followup\0", deferred_followup_digests),
    ):
        # The deferred-follow-up kind only contributes when present, so older
        # checkpoints (which never recorded it) keep their original digest.
        if not values and kind == b"deferred_followup\0":
            continue
        digest.update(kind)
        for value in values:
            digest.update(str(value).encode("ascii"))
            digest.update(b"\0")
    return "sha256:" + digest.hexdigest()


def _binding_workzone_identity(
    value: object,
    *,
    hashi_conversation_id: object,
    context_generation: object,
) -> str:
    """Return a relocation-stable identity for HASHI-managed Session workspaces.

    A Session workspace lives below the instance data root, so its absolute
    path legitimately changes when a portable instance is copied from a USB
    drive to a local disk.  The conversation id and context generation are
    already authoritative parts of the HER binding; use those logical values
    for this one managed path shape while retaining exact matching for every
    ordinary user/workzone path.
    """

    raw = str(value or "")
    conversation_id = str(hashi_conversation_id or "")
    try:
        generation = max(1, int(context_generation))
    except (TypeError, ValueError):
        return raw
    parts = [part for part in raw.replace("\\", "/").rstrip("/").split("/") if part]
    expected_tail = [
        "state",
        "session_workspaces",
        conversation_id,
        f"generation_{generation}",
    ]
    if len(parts) >= len(expected_tail) and [
        part.casefold() for part in parts[-len(expected_tail) :]
    ] == [part.casefold() for part in expected_tail]:
        return f"hashi-session-workspace:{conversation_id}:generation:{generation}"
    return raw


def _resource_key(resource: Mapping[str, Any]) -> str:
    for field in ("attachment_id", "asset_id", "local_ref", "sha256"):
        value = str(resource.get(field) or "").strip()
        if value:
            return f"{field}:{value}"
    return "digest:" + _digest(dict(resource)).removeprefix("sha256:")


def _resource_map(
    resources: list[Mapping[str, Any]],
) -> dict[str, dict[str, Any]]:
    normalized: dict[str, dict[str, Any]] = {}
    for raw in resources:
        if not isinstance(raw, Mapping):
            raise HerSessionStoreError(
                "invalid_resource_delta", "Every resource must be an object."
            )
        resource = dict(raw)
        key = _resource_key(resource)
        existing = normalized.get(key)
        if existing is not None and existing != resource:
            raise HerSessionStoreError(
                "invalid_resource_delta",
                "A resource identity occurs more than once with conflicting content.",
            )
        normalized[key] = resource
    return normalized


def _turn_resource_keys(values: Sequence[str]) -> list[str]:
    if any(not isinstance(value, str) or not value.strip() for value in values):
        raise HerSessionStoreError(
            "invalid_turn_resources",
            "Every HER Turn resource key must be a non-empty string.",
        )
    normalized = [value.strip() for value in values]
    if len(normalized) != len(set(normalized)):
        raise HerSessionStoreError(
            "invalid_turn_resources",
            "A HER Turn resource key occurs more than once.",
        )
    return sorted(normalized)


class HerSessionStoreError(RuntimeError):
    """Typed durable-session conflict raised before model or tool work."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = str(code)


# Keep the lookup below SQLite's traditional 999 bind parameter limit.
_BODY_LOOKUP_BATCH = 400
_REQUEST_PARTS = "_request_parts_v1"
_EXCHANGE = "\n\nExchange sequence="
_MIN_REQUEST_CHARS = 1024
_MIN_HISTORY_CHARS = 256


def _body_digest(body: str) -> str:
    return "sha256:" + hashlib.sha256(body.encode("utf-8")).hexdigest()


def _intern_bodies(
    connection: sqlite3.Connection,
    session_id: str,
    item_kind: str,
    bodies: Sequence[str],
    digests: Sequence[str],
) -> list[int]:
    """Resolve exact matches in the caller's write transaction, preserving repeats."""
    unique: dict[str, str] = {}
    for digest, body in zip(digests, bodies, strict=True):
        if unique.setdefault(digest, body) != body:
            raise HerSessionStoreError(
                "body_conflict", "Session body digest collision."
            )

    ids: dict[str, int] = {}
    keys = list(unique)
    for offset in range(0, len(keys), _BODY_LOOKUP_BATCH):
        batch = keys[offset : offset + _BODY_LOOKUP_BATCH]
        placeholders = ",".join("?" for _ in batch)
        rows = connection.execute(
            "SELECT body_id, payload_digest, body FROM her_session_bodies "
            "WHERE session_id = ? AND item_kind = ? "
            f"AND payload_digest IN ({placeholders})",
            (session_id, item_kind, *batch),
        )
        for row in rows:
            digest = row["payload_digest"]
            if row["body"] != unique[digest]:
                raise HerSessionStoreError(
                    "body_conflict", "Session body failed verification."
                )
            ids[digest] = row["body_id"]
        for digest in batch:
            if digest not in ids:
                cursor = connection.execute(
                    "INSERT INTO her_session_bodies(session_id, item_kind, payload_digest, body) "
                    "VALUES (?, ?, ?, ?)",
                    (session_id, item_kind, digest, unique[digest]),
                )
                ids[digest] = int(cursor.lastrowid)
    return [ids[digest] for digest in digests]


def _stored_event_json(
    connection: sqlite3.Connection, session_id: str, kind: str, payload: dict[str, Any]
) -> str:
    """Segment only the rendered history in a coordinator-owned event envelope."""
    facts = payload.get("facts")
    if kind != "runtime_request_received" or not isinstance(facts, dict):
        return _json(payload)
    request = facts.get("request")
    if not isinstance(request, str) or len(request) < _MIN_REQUEST_CHARS:
        return _json(payload)

    # Bound overhead for separator-heavy input. A boundary is only a storage
    # hint, even when it occurs inside quoted user text. Never parse or trim it.
    start = request.find(_EXCHANGE, 1)
    if start < 0:
        return _json(payload)
    parts = [request[:start]]
    while (end := request.find(_EXCHANGE, start + _MIN_HISTORY_CHARS)) != -1:
        parts.append(request[start:end])
        start = end
    parts.append(request[start:])
    ids = _intern_bodies(
        connection, session_id, "request", parts, [_body_digest(part) for part in parts]
    )
    remaining = dict(facts)
    del remaining["request"]
    return _json({**payload, "facts": remaining, _REQUEST_PARTS: ids})


def _logical_event_json(connection: sqlite3.Connection, row: sqlite3.Row) -> str:
    """Load immutable facts, including the original request, for exact replay."""
    encoded = row["payload_json"]
    if row["kind"] != "runtime_request_received":
        return encoded
    payload = _object(encoded)
    if _REQUEST_PARTS not in payload:
        return encoded
    ids = payload.pop(_REQUEST_PARTS)
    facts = payload.get("facts")
    if (
        not isinstance(ids, list)
        or len(ids) < 2
        or any(not isinstance(i, int) or isinstance(i, bool) or i <= 0 for i in ids)
        or not isinstance(facts, dict)
        or "request" in facts
    ):
        raise HerSessionStoreError(
            "event_digest_conflict", "Invalid request references."
        )
    parts: dict[int, str] = {}
    for part in connection.execute(
        "SELECT body_id, payload_digest, body FROM her_session_bodies "
        "WHERE session_id = ? AND item_kind = 'request' "
        "AND body_id IN (SELECT value FROM json_each(?))",
        (row["session_id"], _json(ids)),
    ):
        if (
            not isinstance(part["body"], str)
            or _body_digest(part["body"]) != part["payload_digest"]
        ):
            raise HerSessionStoreError("event_digest_conflict", "Invalid request body.")
        parts[part["body_id"]] = part["body"]
    if any(i not in parts for i in ids):
        raise HerSessionStoreError("event_digest_conflict", "Missing request body.")
    facts["request"] = "".join(parts[i] for i in ids)
    identity = {
        k: row[k]
        for k in (
            "session_id",
            "canonical_sequence",
            "event_id",
            "kind",
            "state_version",
        )
    }
    if _digest({**identity, "payload": payload}) != row["payload_digest"]:
        raise HerSessionStoreError(
            "event_digest_conflict", "Reassembled request failed verification."
        )
    return _json(payload)


def _existing_event_sequence(
    connection: sqlite3.Connection,
    session_id: str,
    kind: str,
    event_id: str,
    payload: Mapping[str, Any],
) -> int | None:
    existing = connection.execute(
        "SELECT session_id, canonical_sequence, event_id, kind, state_version, "
        "payload_json, payload_digest FROM her_session_events WHERE event_id = ?",
        (str(event_id),),
    ).fetchone()
    if existing is None:
        return None
    if (
        existing["session_id"] != str(session_id)
        or existing["kind"] != str(kind)
        or _logical_event_json(connection, existing) != _json(dict(payload))
    ):
        raise HerSessionStoreError(
            "event_id_conflict",
            "Canonical event ID was reused with different immutable facts.",
        )
    return int(existing["canonical_sequence"])


class HerSessionStore:
    """SQLite-backed materialised session state plus an append-only event log."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._initialize()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path, timeout=30.0)
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA busy_timeout = 30000")
            if removable_storage_profile():
                connection.execute("PRAGMA synchronous = NORMAL")
            with connection:
                yield connection
        finally:
            # sqlite3's transaction context does not close the OS handle.
            # Release it before Windows removes a validation workspace.
            connection.close()

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                yield connection
            except Exception:
                connection.rollback()
                raise
            else:
                connection.commit()

    def _initialize(self) -> None:
        with self._lock, self._connect() as connection:
            if removable_storage_profile():
                connection.execute("PRAGMA journal_mode = WAL")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS her_sessions (
                    session_id TEXT PRIMARY KEY,
                    schema_version INTEGER NOT NULL DEFAULT 1,
                    instance_id TEXT NOT NULL DEFAULT '',
                    agent_id TEXT NOT NULL,
                    owner_id TEXT NOT NULL DEFAULT '',
                    hashi_conversation_id TEXT NOT NULL,
                    context_generation INTEGER NOT NULL,
                    workzone_identity TEXT NOT NULL,
                    epoch INTEGER NOT NULL,
                    state_version INTEGER NOT NULL,
                    canonical_sequence INTEGER NOT NULL,
                    pcm_revision INTEGER NOT NULL,
                    resource_revision INTEGER NOT NULL,
                    pcm_digest TEXT NOT NULL DEFAULT '',
                    resource_digest TEXT NOT NULL DEFAULT '',
                    pcm_json TEXT NOT NULL,
                    resources_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    last_turn_id TEXT,
                    last_routing_revision INTEGER NOT NULL DEFAULT 0,
                    provider_context_generation INTEGER NOT NULL DEFAULT 0,
                    last_route_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS her_turns (
                    session_id TEXT NOT NULL,
                    turn_id TEXT NOT NULL,
                    request_id TEXT NOT NULL,
                    message_id TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL,
                    sequence INTEGER NOT NULL,
                    pcm_revision INTEGER NOT NULL DEFAULT 0,
                    resource_revision INTEGER NOT NULL DEFAULT 0,
                    authority_digest TEXT NOT NULL DEFAULT '',
                    user_message TEXT NOT NULL,
                    resource_refs_json TEXT NOT NULL DEFAULT '[]',
                    assistant_text TEXT,
                    error_text TEXT,
                    status TEXT NOT NULL,
                    accepted_at TEXT NOT NULL,
                    conversation_at TEXT NOT NULL DEFAULT '',
                    completed_at TEXT,
                    routing_revision INTEGER NOT NULL DEFAULT 0,
                    capability_revision INTEGER NOT NULL DEFAULT 0,
                    pricing_revision TEXT NOT NULL DEFAULT '',
                    route_snapshot_json TEXT NOT NULL DEFAULT '{}',
                    execution_owner_id TEXT NOT NULL DEFAULT '',
                    execution_owner_pid INTEGER NOT NULL DEFAULT 0,
                    execution_owner_started_at TEXT NOT NULL DEFAULT '',
                    execution_lease_updated_at TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY(session_id, turn_id),
                    UNIQUE(session_id, message_id),
                    UNIQUE(session_id, idempotency_key),
                    FOREIGN KEY(session_id) REFERENCES her_sessions(session_id)
                        ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_her_turns_recent
                    ON her_turns(session_id, sequence DESC);

                CREATE TABLE IF NOT EXISTS her_session_events (
                    session_id TEXT NOT NULL,
                    canonical_sequence INTEGER NOT NULL,
                    event_id TEXT NOT NULL UNIQUE,
                    kind TEXT NOT NULL,
                    state_version INTEGER NOT NULL DEFAULT 0,
                    payload_json TEXT NOT NULL,
                    payload_digest TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    PRIMARY KEY(session_id, canonical_sequence),
                    FOREIGN KEY(session_id) REFERENCES her_sessions(session_id)
                        ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS her_active_turn_recovery (
                    session_id TEXT NOT NULL,
                    turn_id TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'active',
                    current_stage TEXT NOT NULL DEFAULT 'initial',
                    routing_revision INTEGER NOT NULL DEFAULT 0,
                    capability_revision INTEGER NOT NULL DEFAULT 0,
                    pricing_revision TEXT NOT NULL DEFAULT '',
                    route_snapshot_json TEXT NOT NULL DEFAULT '{}',
                    strategy_json TEXT NOT NULL DEFAULT '{}',
                    plan_json TEXT NOT NULL DEFAULT '{}',
                    tool_receipts_json TEXT NOT NULL DEFAULT '[]',
                    side_effects_json TEXT NOT NULL DEFAULT '[]',
                    provider_context_json TEXT NOT NULL DEFAULT '{}',
                    provider_context_digest TEXT NOT NULL DEFAULT '',
                    provider_context_producer_claim_json TEXT NOT NULL DEFAULT '{}',
                    provider_context_producer_claim_digest TEXT NOT NULL DEFAULT '',
                    remaining_work_json TEXT NOT NULL DEFAULT '{}',
                    safe_to_resume INTEGER NOT NULL DEFAULT 1,
                    recovery_disposition TEXT NOT NULL DEFAULT '',
                    recovery_source_turn_id TEXT NOT NULL DEFAULT '',
                    last_event_sequence INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(session_id, turn_id),
                    FOREIGN KEY(session_id, turn_id)
                        REFERENCES her_turns(session_id, turn_id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS her_session_bodies (
                    body_id INTEGER PRIMARY KEY,
                    session_id TEXT NOT NULL REFERENCES her_sessions(session_id)
                        ON DELETE CASCADE,
                    item_kind TEXT NOT NULL,
                    payload_digest TEXT NOT NULL,
                    body TEXT NOT NULL,
                    UNIQUE(session_id, item_kind, payload_digest)
                );

                CREATE TABLE IF NOT EXISTS her_provider_context_items (
                    session_id TEXT NOT NULL,
                    turn_id TEXT NOT NULL,
                    item_kind TEXT NOT NULL,
                    ordinal INTEGER NOT NULL,
                    payload_json TEXT NOT NULL,
                    payload_digest TEXT NOT NULL,
                    body_id INTEGER REFERENCES her_session_bodies(body_id),
                    PRIMARY KEY(session_id, turn_id, item_kind, ordinal),
                    CHECK(item_kind IN ('message', 'reasoning', 'deferred_followup')),
                    FOREIGN KEY(session_id, turn_id)
                        REFERENCES her_turns(session_id, turn_id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS her_settled_checkpoints (
                    session_id TEXT PRIMARY KEY,
                    checkpoint_version INTEGER NOT NULL DEFAULT 1,
                    settled_through_turn_id TEXT NOT NULL,
                    settled_through_turn_sequence INTEGER NOT NULL,
                    routing_revision INTEGER NOT NULL DEFAULT 0,
                    provider_context_generation INTEGER NOT NULL DEFAULT 0,
                    payload_json TEXT NOT NULL,
                    payload_digest TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY(session_id) REFERENCES her_sessions(session_id)
                        ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS her_provider_requests (
                    provider_request_id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    turn_id TEXT NOT NULL DEFAULT '',
                    parent_request_id TEXT NOT NULL DEFAULT '',
                    phase TEXT NOT NULL DEFAULT '',
                    provider TEXT NOT NULL DEFAULT '',
                    model TEXT NOT NULL DEFAULT '',
                    input_tokens INTEGER NOT NULL DEFAULT 0,
                    output_tokens INTEGER NOT NULL DEFAULT 0,
                    thinking_tokens INTEGER NOT NULL DEFAULT 0,
                    prompt_cache_hit_tokens INTEGER,
                    prompt_cache_miss_tokens INTEGER,
                    token_source TEXT NOT NULL DEFAULT 'estimated',
                    -- Deprecated compatibility mirrors.  New writes keep
                    -- valuation authority in her_provider_request_valuations.
                    cost_usd REAL,
                    cost_source TEXT NOT NULL DEFAULT 'unknown',
                    provider_call_latency_ms REAL,
                    attempt INTEGER NOT NULL DEFAULT 1,
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    recovery_kind TEXT NOT NULL DEFAULT 'none',
                    compact INTEGER NOT NULL DEFAULT 0,
                    routing_revision INTEGER NOT NULL DEFAULT 0,
                    capability_revision INTEGER NOT NULL DEFAULT 0,
                    pricing_revision TEXT NOT NULL DEFAULT 'unknown',
                    status TEXT NOT NULL DEFAULT 'completed',
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(session_id) REFERENCES her_sessions(session_id)
                        ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS her_provider_request_valuations (
                    provider_request_id TEXT NOT NULL,
                    pricing_revision TEXT NOT NULL,
                    cost_usd REAL,
                    cost_source TEXT NOT NULL DEFAULT 'unknown',
                    created_at TEXT NOT NULL,
                    PRIMARY KEY(provider_request_id, pricing_revision),
                    FOREIGN KEY(provider_request_id)
                        REFERENCES her_provider_requests(provider_request_id)
                        ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_her_provider_requests_session
                    ON her_provider_requests(session_id, created_at);
                CREATE INDEX IF NOT EXISTS idx_her_provider_requests_turn
                    ON her_provider_requests(session_id, turn_id, created_at);
                CREATE INDEX IF NOT EXISTS idx_her_provider_request_valuations_revision
                    ON her_provider_request_valuations(pricing_revision, created_at);

                -- Derived statistics projection.  Every row below is
                -- recomputable from the canonical tables above and is folded
                -- inside the transaction that writes those facts.  It is read
                -- by status surfaces only; Compact policy never consults it.
                CREATE TABLE IF NOT EXISTS her_session_stats (
                    session_id TEXT PRIMARY KEY,
                    projection_version INTEGER NOT NULL DEFAULT 1,
                    provider_requests INTEGER NOT NULL DEFAULT 0,
                    input_tokens INTEGER NOT NULL DEFAULT 0,
                    output_tokens INTEGER NOT NULL DEFAULT 0,
                    thinking_tokens INTEGER NOT NULL DEFAULT 0,
                    prompt_cache_hit_tokens INTEGER NOT NULL DEFAULT 0,
                    prompt_cache_miss_tokens INTEGER NOT NULL DEFAULT 0,
                    cache_observed_requests INTEGER NOT NULL DEFAULT 0,
                    cache_unknown_requests INTEGER NOT NULL DEFAULT 0,
                    cost_usd REAL,
                    cost_known_requests INTEGER NOT NULL DEFAULT 0,
                    cost_unknown_requests INTEGER NOT NULL DEFAULT 0,
                    compact_requests INTEGER NOT NULL DEFAULT 0,
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    pricing_revisions_json TEXT NOT NULL DEFAULT '[]',
                    active_provider TEXT NOT NULL DEFAULT '',
                    active_model TEXT NOT NULL DEFAULT '',
                    active_pricing_revision TEXT NOT NULL DEFAULT '',
                    context_tokens INTEGER NOT NULL DEFAULT 0,
                    context_token_source TEXT NOT NULL DEFAULT 'unknown',
                    context_turn_id TEXT NOT NULL DEFAULT '',
                    context_provider TEXT NOT NULL DEFAULT '',
                    context_model TEXT NOT NULL DEFAULT '',
                    context_observed_at TEXT NOT NULL DEFAULT '',
                    context_boundary_seq INTEGER NOT NULL DEFAULT 0,
                    backfilled_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY(session_id) REFERENCES her_sessions(session_id)
                        ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS her_session_provider_stats (
                    session_id TEXT NOT NULL,
                    provider TEXT NOT NULL DEFAULT '',
                    model TEXT NOT NULL DEFAULT '',
                    provider_requests INTEGER NOT NULL DEFAULT 0,
                    input_tokens INTEGER NOT NULL DEFAULT 0,
                    output_tokens INTEGER NOT NULL DEFAULT 0,
                    thinking_tokens INTEGER NOT NULL DEFAULT 0,
                    prompt_cache_hit_tokens INTEGER NOT NULL DEFAULT 0,
                    prompt_cache_miss_tokens INTEGER NOT NULL DEFAULT 0,
                    cache_observed_requests INTEGER NOT NULL DEFAULT 0,
                    cache_unknown_requests INTEGER NOT NULL DEFAULT 0,
                    cost_usd REAL,
                    cost_known_requests INTEGER NOT NULL DEFAULT 0,
                    cost_unknown_requests INTEGER NOT NULL DEFAULT 0,
                    compact_requests INTEGER NOT NULL DEFAULT 0,
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    pricing_revisions_json TEXT NOT NULL DEFAULT '[]',
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(session_id, provider, model),
                    FOREIGN KEY(session_id) REFERENCES her_sessions(session_id)
                        ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS her_context_observations (
                    session_id TEXT NOT NULL,
                    provider_request_id TEXT NOT NULL,
                    turn_id TEXT NOT NULL DEFAULT '',
                    invocation_id TEXT NOT NULL DEFAULT '',
                    format TEXT NOT NULL DEFAULT '',
                    provider TEXT NOT NULL DEFAULT '',
                    model TEXT NOT NULL DEFAULT '',
                    stage TEXT NOT NULL DEFAULT '',
                    boundary TEXT NOT NULL DEFAULT '',
                    message_count INTEGER NOT NULL DEFAULT 0,
                    system_tokens INTEGER NOT NULL DEFAULT 0,
                    messages_tokens INTEGER NOT NULL DEFAULT 0,
                    source TEXT NOT NULL DEFAULT 'estimate',
                    boundary_seq INTEGER NOT NULL DEFAULT 0,
                    observed_at TEXT NOT NULL,
                    PRIMARY KEY(session_id, provider_request_id),
                    FOREIGN KEY(session_id) REFERENCES her_sessions(session_id)
                        ON DELETE CASCADE
                );
                """
            )
            migrations = {
                "her_sessions": {
                    "schema_version": "INTEGER NOT NULL DEFAULT 1",
                    "instance_id": "TEXT NOT NULL DEFAULT ''",
                    "owner_id": "TEXT NOT NULL DEFAULT ''",
                    "pcm_digest": "TEXT NOT NULL DEFAULT ''",
                    "resource_digest": "TEXT NOT NULL DEFAULT ''",
                    "last_routing_revision": "INTEGER NOT NULL DEFAULT 0",
                    "provider_context_generation": "INTEGER NOT NULL DEFAULT 0",
                    "last_route_json": "TEXT NOT NULL DEFAULT '{}'",
                },
                "her_turns": {
                    "pcm_revision": "INTEGER NOT NULL DEFAULT 0",
                    "resource_revision": "INTEGER NOT NULL DEFAULT 0",
                    "authority_digest": "TEXT NOT NULL DEFAULT ''",
                    "conversation_at": "TEXT NOT NULL DEFAULT ''",
                    "resource_refs_json": "TEXT NOT NULL DEFAULT '[]'",
                    "routing_revision": "INTEGER NOT NULL DEFAULT 0",
                    "capability_revision": "INTEGER NOT NULL DEFAULT 0",
                    "pricing_revision": "TEXT NOT NULL DEFAULT ''",
                    "route_snapshot_json": "TEXT NOT NULL DEFAULT '{}'",
                    "execution_owner_id": "TEXT NOT NULL DEFAULT ''",
                    "execution_owner_pid": "INTEGER NOT NULL DEFAULT 0",
                    "execution_owner_started_at": "TEXT NOT NULL DEFAULT ''",
                    "execution_lease_updated_at": "TEXT NOT NULL DEFAULT ''",
                },
                "her_session_events": {
                    "state_version": "INTEGER NOT NULL DEFAULT 0",
                    "payload_digest": "TEXT NOT NULL DEFAULT ''",
                },
                # Derived statistics projection columns added after the first
                # release.  A database upgraded here has canonical Provider
                # facts but no folded rows yet; backfilled_at records when the
                # bounded first-time backfill produced them.
                "her_session_stats": {
                    "context_boundary_seq": "INTEGER NOT NULL DEFAULT 0",
                    "context_provider_request_id": "TEXT NOT NULL DEFAULT ''",
                    "backfilled_at": "TEXT NOT NULL DEFAULT ''",
                },
                "her_context_observations": {
                    "boundary_seq": "INTEGER NOT NULL DEFAULT 0",
                },
                "her_active_turn_recovery": {
                    "recovery_source_turn_id": "TEXT NOT NULL DEFAULT ''",
                    "provider_context_json": "TEXT NOT NULL DEFAULT '{}'",
                    "provider_context_digest": "TEXT NOT NULL DEFAULT ''",
                    "provider_context_producer_claim_json": (
                        "TEXT NOT NULL DEFAULT '{}'"
                    ),
                    "provider_context_producer_claim_digest": (
                        "TEXT NOT NULL DEFAULT ''"
                    ),
                },
            }
            for table, declarations in migrations.items():
                existing_columns = {
                    str(row["name"])
                    for row in connection.execute(
                        f"PRAGMA table_info({table})"
                    ).fetchall()
                }
                for column, declaration in declarations.items():
                    if column not in existing_columns:
                        connection.execute(
                            f"ALTER TABLE {table} ADD COLUMN {column} {declaration}"
                        )

            # The context-composition observation used to hold one estimate per
            # Turn, overwritten by every new boundary.  That shape cannot say
            # which request a measured prompt belonged to, so a later boundary
            # could be spliced onto an older measurement.  It now describes the
            # exact prompt one Provider request sent, keyed by that request.
            # Every row here is recomputable, so the old shape is replaced
            # atomically and the folded rows are dropped: the next touch
            # rebuilds them from the canonical record instead of migrating a
            # value the old shape could not have attributed correctly.
            observation_columns = {
                str(row["name"])
                for row in connection.execute(
                    "PRAGMA table_info(her_context_observations)"
                ).fetchall()
            }
            if "provider_request_id" not in observation_columns:
                connection.execute("DROP TABLE IF EXISTS her_context_observations")
                connection.execute(
                    """
                    CREATE TABLE her_context_observations (
                        session_id TEXT NOT NULL,
                        provider_request_id TEXT NOT NULL,
                        turn_id TEXT NOT NULL DEFAULT '',
                        invocation_id TEXT NOT NULL DEFAULT '',
                        format TEXT NOT NULL DEFAULT '',
                        provider TEXT NOT NULL DEFAULT '',
                        model TEXT NOT NULL DEFAULT '',
                        stage TEXT NOT NULL DEFAULT '',
                        boundary TEXT NOT NULL DEFAULT '',
                        message_count INTEGER NOT NULL DEFAULT 0,
                        system_tokens INTEGER NOT NULL DEFAULT 0,
                        messages_tokens INTEGER NOT NULL DEFAULT 0,
                        source TEXT NOT NULL DEFAULT 'estimate',
                        boundary_seq INTEGER NOT NULL DEFAULT 0,
                        observed_at TEXT NOT NULL,
                        PRIMARY KEY(session_id, provider_request_id),
                        FOREIGN KEY(session_id) REFERENCES her_sessions(session_id)
                            ON DELETE CASCADE
                    )
                    """
                )
                connection.execute("DELETE FROM her_session_stats")
                connection.execute("DELETE FROM her_session_provider_stats")

            # Lift databases created before deferred tool follow-ups were
            # durably segmented.  her_provider_context_items has no inbound
            # foreign keys, so a rename/copy/drop rebuild is safe and atomic.
            item_schema = (
                "SELECT sql FROM sqlite_master "
                "WHERE type = 'table' AND name = 'her_provider_context_items'"
            )
            item_table_sql = connection.execute(item_schema).fetchone()["sql"]
            if "body_id" not in item_table_sql or "deferred_followup" not in item_table_sql:
                # Recheck under the writer lock. A concurrent worker may already
                # have upgraded the table and started writing shared positions.
                if not connection.in_transaction:
                    connection.execute("BEGIN IMMEDIATE")
                item_table_sql = connection.execute(item_schema).fetchone()["sql"]
                if "deferred_followup" not in item_table_sql:
                    connection.execute(
                        "ALTER TABLE her_provider_context_items "
                        "RENAME TO _her_provider_context_items_legacy"
                    )
                    connection.execute(
                        """
                        CREATE TABLE her_provider_context_items (
                            session_id TEXT NOT NULL,
                            turn_id TEXT NOT NULL,
                            item_kind TEXT NOT NULL,
                            ordinal INTEGER NOT NULL,
                            payload_json TEXT NOT NULL,
                            payload_digest TEXT NOT NULL,
                            body_id INTEGER REFERENCES her_session_bodies(body_id),
                            PRIMARY KEY(session_id, turn_id, item_kind, ordinal),
                            CHECK(item_kind IN ('message', 'reasoning', 'deferred_followup')),
                            FOREIGN KEY(session_id, turn_id)
                                REFERENCES her_turns(session_id, turn_id)
                                ON DELETE CASCADE
                        )
                        """
                    )
                    connection.execute(
                        """
                        INSERT INTO her_provider_context_items(
                            session_id, turn_id, item_kind, ordinal,
                            payload_json, payload_digest
                        )
                        SELECT session_id, turn_id, item_kind, ordinal,
                               payload_json, payload_digest
                        FROM _her_provider_context_items_legacy
                        """
                    )
                    connection.execute(
                        "DROP TABLE _her_provider_context_items_legacy"
                    )
                elif "body_id" not in item_table_sql:
                    # Existing rows retain their inline payload, with no backfill.
                    connection.execute(
                        "ALTER TABLE her_provider_context_items ADD COLUMN "
                        "body_id INTEGER REFERENCES her_session_bodies(body_id)"
                    )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS her_context_body_refs "
                "ON her_provider_context_items(body_id) WHERE body_id IS NOT NULL"
            )
            # Replacing a divergent checkpoint must also discard its unshared
            # private bodies. Request fragments live with the append-only log.
            connection.execute(
                """
                CREATE TRIGGER IF NOT EXISTS her_context_release_body
                AFTER DELETE ON her_provider_context_items WHEN OLD.body_id IS NOT NULL
                BEGIN
                    DELETE FROM her_session_bodies
                    WHERE body_id = OLD.body_id AND session_id = OLD.session_id
                      AND item_kind = OLD.item_kind
                      AND NOT EXISTS (
                          SELECT 1 FROM her_provider_context_items WHERE body_id = OLD.body_id
                      );
                END
                """
            )

            # One-time compatibility lift for databases created while costs
            # still lived beside immutable request facts.  All subsequent
            # reads and writes use the valuation table as their authority.
            provider_columns = {
                str(row["name"])
                for row in connection.execute(
                    "PRAGMA table_info(her_provider_requests)"
                ).fetchall()
            }
            if {"cost_usd", "cost_source", "pricing_revision"} <= provider_columns:
                connection.execute(
                    """
                    INSERT OR IGNORE INTO her_provider_request_valuations(
                        provider_request_id, pricing_revision, cost_usd,
                        cost_source, created_at
                    )
                    SELECT provider_request_id,
                           COALESCE(NULLIF(pricing_revision, ''), 'legacy'),
                           cost_usd, COALESCE(NULLIF(cost_source, ''), 'unknown'),
                           created_at
                    FROM her_provider_requests
                    """
                )

    @staticmethod
    def _session_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        result = dict(row)
        result["pcm"] = _object(result.pop("pcm_json", "{}"))
        result["resources"] = _object(result.pop("resources_json", "{}"))
        result["last_route"] = _object(result.pop("last_route_json", "{}"))
        return result

    @staticmethod
    def _turn_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        result = dict(row)
        result["route_snapshot"] = _object(
            result.pop("route_snapshot_json", "{}")
        )
        result["resource_attachments"] = _array(
            result.pop("resource_refs_json", "[]")
        )
        return result

    @staticmethod
    def _assert_execution_owner(
        turn: Mapping[str, Any],
        execution_owner_id: str,
    ) -> None:
        recorded = str(turn.get("execution_owner_id") or "")
        supplied = str(execution_owner_id or "")
        if recorded and supplied != recorded:
            raise HerSessionStoreError(
                "execution_owner_conflict",
                "HER Turn belongs to a different Function Worker execution.",
            )

    @staticmethod
    def _process_is_alive(pid: int) -> bool:
        """Return conservative process liveness for a same-host Worker owner."""

        if int(pid or 0) <= 0:
            return True
        if os.name == "nt":
            # ``os.kill(pid, 0)`` is not a harmless probe on native Windows.
            # Query the process handle without acquiring terminate rights.
            import ctypes

            process_query_limited_information = 0x1000
            still_active = 259
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            open_process = kernel32.OpenProcess
            open_process.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
            open_process.restype = ctypes.c_void_p
            get_exit_code = kernel32.GetExitCodeProcess
            get_exit_code.argtypes = [
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_ulong),
            ]
            get_exit_code.restype = ctypes.c_int
            close_handle = kernel32.CloseHandle
            close_handle.argtypes = [ctypes.c_void_p]
            close_handle.restype = ctypes.c_int
            handle = open_process(
                process_query_limited_information,
                False,
                int(pid),
            )
            if not handle:
                # Access denied proves that a process owns the PID; every
                # other failure is conservatively treated as terminated.
                return ctypes.get_last_error() == 5
            try:
                exit_code = ctypes.c_ulong()
                if not get_exit_code(
                    handle,
                    ctypes.byref(exit_code),
                ):
                    return True
                return int(exit_code.value) == still_active
            finally:
                close_handle(handle)
        try:
            os.kill(int(pid), 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return True
        return True

    def session(self, session_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM her_sessions WHERE session_id = ?",
                (str(session_id),),
            ).fetchone()
        return self._session_dict(row)

    def turn_by_idempotency(
        self, session_id: str, idempotency_key: str
    ) -> dict[str, Any] | None:
        with self._lock, self._connect() as connection:
            row = connection.execute(
                """
                SELECT * FROM her_turns
                WHERE session_id = ? AND idempotency_key = ?
                """,
                (str(session_id), str(idempotency_key)),
            ).fetchone()
        return self._turn_dict(row)

    def recent_completed_turns(self, session_id: str) -> list[dict[str, Any]]:
        query = """
            SELECT * FROM her_turns
            WHERE session_id = ? AND status = 'completed'
            ORDER BY sequence DESC
        """
        with self._lock, self._connect() as connection:
            rows = connection.execute(query, (str(session_id),)).fetchall()
        result: list[dict[str, Any]] = []
        for row in reversed(rows):
            turn = self._turn_dict(row)
            if turn is not None:
                result.append(turn)
        return result

    @staticmethod
    def _assert_binding(
        row: sqlite3.Row,
        *,
        instance_id: str,
        agent_id: str,
        owner_id: str,
        hashi_conversation_id: str,
        context_generation: int,
        workzone_identity: str,
    ) -> None:
        expected_workzone = _binding_workzone_identity(
            workzone_identity,
            hashi_conversation_id=hashi_conversation_id,
            context_generation=context_generation,
        )
        observed_workzone = _binding_workzone_identity(
            row["workzone_identity"],
            hashi_conversation_id=row["hashi_conversation_id"],
            context_generation=row["context_generation"],
        )
        expected = (
            str(instance_id).casefold(),
            str(agent_id).casefold(),
            str(owner_id),
            str(hashi_conversation_id),
            int(context_generation),
            expected_workzone,
        )
        observed = (
            str(row["instance_id"]).casefold(),
            str(row["agent_id"]).casefold(),
            str(row["owner_id"]),
            str(row["hashi_conversation_id"]),
            int(row["context_generation"]),
            observed_workzone,
        )
        if observed != expected:
            raise HerSessionStoreError(
                "session_binding_conflict",
                "HER session binding does not match the authoritative HASHI conversation.",
            )

    def ensure_accounting_session(
        self,
        *,
        session_id: str,
        instance_id: str,
        agent_id: str,
        owner_id: str,
        hashi_conversation_id: str,
        context_generation: int,
        workzone_identity: str,
    ) -> dict[str, Any]:
        """Durably bind maintenance usage before the first HER Turn exists.

        Context compaction may legitimately run before Fixed transport is
        materialised.  The accounting shell supplies the foreign-key anchor
        required by ``her_provider_requests`` without pretending that a Turn
        or PCM snapshot has already been accepted.  ``open_session`` promotes
        this same row atomically and preserves any maintenance usage.
        """

        now = _utc_now()
        empty_pcm: dict[str, Any] = {}
        empty_resource_map: dict[str, Any] = {}
        empty_resources = {
            "attachments": [],
            "digest": _digest(empty_resource_map),
        }
        with self._transaction() as connection:
            existing = connection.execute(
                "SELECT * FROM her_sessions WHERE session_id = ?",
                (str(session_id),),
            ).fetchone()
            if existing is not None:
                self._assert_binding(
                    existing,
                    instance_id=instance_id,
                    agent_id=agent_id,
                    owner_id=owner_id,
                    hashi_conversation_id=hashi_conversation_id,
                    context_generation=context_generation,
                    workzone_identity=workzone_identity,
                )
                if str(existing["status"]) not in {"accounting", "open"}:
                    raise HerSessionStoreError(
                        "closed_session",
                        "Maintenance usage cannot be attached to a closed HER Session.",
                    )
                return self._session_dict(existing) or {}

            connection.execute(
                """
                INSERT INTO her_sessions(
                    session_id, schema_version, instance_id, agent_id, owner_id,
                    hashi_conversation_id,
                    context_generation, workzone_identity, epoch,
                    state_version, canonical_sequence, pcm_revision,
                    resource_revision, pcm_digest, resource_digest,
                    pcm_json, resources_json, status,
                    last_turn_id, created_at, updated_at
                ) VALUES (?, 1, ?, ?, ?, ?, ?, ?, 1, 0, 0, 0, 0, ?, ?, ?, ?,
                          'accounting', NULL, ?, ?)
                """,
                (
                    str(session_id),
                    str(instance_id).casefold(),
                    str(agent_id).casefold(),
                    str(owner_id),
                    str(hashi_conversation_id),
                    max(1, int(context_generation)),
                    str(workzone_identity),
                    _digest(empty_pcm),
                    empty_resources["digest"],
                    _json(empty_pcm),
                    _json(empty_resources),
                    now,
                    now,
                ),
            )
            self._next_event(
                connection,
                session_id=str(session_id),
                event_id=f"{session_id}:accounting-bound",
                kind="accounting_session_bound",
                payload={"status": "accounting"},
            )
            row = connection.execute(
                "SELECT * FROM her_sessions WHERE session_id = ?",
                (str(session_id),),
            ).fetchone()
            return self._session_dict(row) or {}

    @staticmethod
    def _next_event(
        connection: sqlite3.Connection,
        *,
        session_id: str,
        kind: str,
        event_id: str,
        payload: Mapping[str, Any],
    ) -> int:
        existing = _existing_event_sequence(connection, session_id, kind, event_id, payload)
        if existing is not None:
            return existing
        row = connection.execute(
            "SELECT canonical_sequence, state_version FROM her_sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        sequence = int(row["canonical_sequence"] if row is not None else 0) + 1
        state_version = int(row["state_version"] if row is not None else 0)
        event_payload = dict(payload)
        event_digest = _digest(
            {
                "session_id": session_id,
                "canonical_sequence": sequence,
                "event_id": event_id,
                "kind": kind,
                "state_version": state_version,
                "payload": event_payload,
            }
        )
        connection.execute(
            """
            INSERT INTO her_session_events(
                session_id, canonical_sequence, event_id, kind,
                state_version, payload_json, payload_digest, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                session_id,
                sequence,
                event_id,
                kind,
                state_version,
                _stored_event_json(connection, session_id, kind, event_payload),
                event_digest,
                _utc_now(),
            ),
        )
        connection.execute(
            "UPDATE her_sessions SET canonical_sequence = ? WHERE session_id = ?",
            (sequence, session_id),
        )
        return sequence

    def open_session(
        self,
        *,
        session_id: str,
        instance_id: str,
        agent_id: str,
        owner_id: str,
        hashi_conversation_id: str,
        context_generation: int,
        workzone_identity: str,
        epoch: int,
        pcm_revision: int,
        pcm: Mapping[str, Any],
        resource_revision: int,
        resources: Mapping[str, Any],
        turn_id: str,
        request_id: str,
        message_id: str,
        idempotency_key: str,
        user_message: str,
        conversation_at: str = "",
        turn_resource_keys: Sequence[str] = (),
        execution_owner_id: str = "",
        execution_owner_pid: int = 0,
        execution_owner_started_at: str = "",
    ) -> dict[str, Any]:
        now = _utc_now()
        pcm_state = dict(pcm)
        pcm_digest = _digest(pcm_state)
        resource_state = dict(resources)
        initial_attachments = list(resource_state.get("attachments") or [])
        initial_resource_map = _resource_map(initial_attachments)
        current_turn_resource_keys = _turn_resource_keys(turn_resource_keys)
        missing_turn_resources = set(current_turn_resource_keys) - set(
            initial_resource_map
        )
        if missing_turn_resources:
            raise HerSessionStoreError(
                "invalid_turn_resources",
                "HER Turn references an attachment outside its materialised resource state.",
            )
        turn_resources = [
            initial_resource_map[key] for key in current_turn_resource_keys
        ]
        resource_digest = str(resource_state.get("digest") or "")
        if resource_digest != _digest(initial_resource_map):
            raise HerSessionStoreError(
                "resource_digest_conflict",
                "HER resource snapshot digest does not match its attachment state.",
            )
        authority_digest = _digest(
            {"pcm_digest": pcm_digest, "resource_digest": resource_digest}
        )
        with self._transaction() as connection:
            existing = connection.execute(
                "SELECT * FROM her_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if existing is not None:
                self._assert_binding(
                    existing,
                    instance_id=instance_id,
                    agent_id=agent_id,
                    owner_id=owner_id,
                    hashi_conversation_id=hashi_conversation_id,
                    context_generation=context_generation,
                    workzone_identity=workzone_identity,
                )
                duplicate = connection.execute(
                    """
                    SELECT * FROM her_turns
                    WHERE session_id = ? AND idempotency_key = ?
                    """,
                    (session_id, idempotency_key),
                ).fetchone()
                if duplicate is not None:
                    if (
                        str(duplicate["message_id"]) != message_id
                        or str(duplicate["user_message"]) != user_message
                        or sorted(
                            _resource_map(
                                _array(duplicate["resource_refs_json"])
                            )
                        )
                        != current_turn_resource_keys
                    ):
                        raise HerSessionStoreError(
                            "duplicate_message_conflict",
                            "Idempotency key was already accepted with different content.",
                        )
                    return {
                        "session": self._session_dict(existing),
                        "turn": self._turn_dict(duplicate),
                        "duplicate": True,
                    }
                if str(existing["status"]) != "accounting":
                    raise HerSessionStoreError(
                        "state_version_conflict",
                        "HER session already exists; append or resume it instead of reopening.",
                    )
                turn_count = int(
                    connection.execute(
                        "SELECT COUNT(*) FROM her_turns WHERE session_id = ?",
                        (session_id,),
                    ).fetchone()[0]
                )
                if turn_count:
                    raise HerSessionStoreError(
                        "state_version_conflict",
                        "HER accounting Session already contains a Turn and cannot be promoted.",
                    )
                connection.execute(
                    """
                    UPDATE her_sessions
                    SET epoch = ?, state_version = 1, pcm_revision = ?,
                        resource_revision = ?, pcm_digest = ?, resource_digest = ?,
                        pcm_json = ?, resources_json = ?, status = 'open',
                        last_turn_id = ?, updated_at = ?
                    WHERE session_id = ? AND status = 'accounting'
                    """,
                    (
                        int(epoch),
                        int(pcm_revision),
                        int(resource_revision),
                        pcm_digest,
                        resource_digest,
                        _json(pcm_state),
                        _json(resource_state),
                        turn_id,
                        now,
                        session_id,
                    ),
                )
            else:
                connection.execute(
                    """
                    INSERT INTO her_sessions(
                        session_id, schema_version, instance_id, agent_id, owner_id,
                        hashi_conversation_id,
                        context_generation, workzone_identity, epoch,
                        state_version, canonical_sequence, pcm_revision,
                        resource_revision, pcm_digest, resource_digest,
                        pcm_json, resources_json, status,
                        last_turn_id, created_at, updated_at
                    ) VALUES (?, 1, ?, ?, ?, ?, ?, ?, ?, 1, 0, ?, ?, ?, ?, ?, ?, 'open', ?, ?, ?)
                    """,
                    (
                        session_id,
                        str(instance_id).casefold(),
                        str(agent_id).casefold(),
                        str(owner_id),
                        hashi_conversation_id,
                        int(context_generation),
                        workzone_identity,
                        int(epoch),
                        int(pcm_revision),
                        int(resource_revision),
                        pcm_digest,
                        resource_digest,
                        _json(pcm_state),
                        _json(resource_state),
                        turn_id,
                        now,
                        now,
                    ),
                )
            connection.execute(
                """
                INSERT INTO her_turns(
                    session_id, turn_id, request_id, message_id,
                    idempotency_key, sequence, pcm_revision, resource_revision,
                    authority_digest, user_message, resource_refs_json,
                    execution_owner_id,
                    execution_owner_pid, execution_owner_started_at,
                    execution_lease_updated_at, status, accepted_at, conversation_at
                ) VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)
                """,
                (
                    session_id,
                    turn_id,
                    request_id,
                    message_id,
                    idempotency_key,
                    int(pcm_revision),
                    int(resource_revision),
                    authority_digest,
                    user_message,
                    _json(turn_resources),
                    str(execution_owner_id),
                    max(0, int(execution_owner_pid or 0)),
                    str(execution_owner_started_at),
                    now,
                    now,
                    str(conversation_at or ""),
                ),
            )
            connection.execute(
                """
                INSERT INTO her_active_turn_recovery(
                    session_id, turn_id, status, current_stage,
                    remaining_work_json, safe_to_resume, created_at, updated_at
                ) VALUES (?, ?, 'active', 'initial', ?, 1, ?, ?)
                """,
                (
                    session_id,
                    turn_id,
                    _json({"goal": user_message, "status": "accepted"}),
                    now,
                    now,
                ),
            )
            self._next_event(
                connection,
                session_id=session_id,
                event_id=f"{session_id}:opened",
                kind="session_opened",
                payload={
                    "epoch": int(epoch),
                    "state_version": 1,
                    "pcm_revision": int(pcm_revision),
                    "resource_revision": int(resource_revision),
                    "pcm_digest": pcm_digest,
                    "resource_digest": resource_digest,
                },
            )
            sequence = self._next_event(
                connection,
                session_id=session_id,
                event_id=f"{turn_id}:accepted",
                kind="turn_accepted",
                payload={"turn_id": turn_id, "message_id": message_id},
            )
            session_row = connection.execute(
                "SELECT * FROM her_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            turn_row = connection.execute(
                "SELECT * FROM her_turns WHERE session_id = ? AND turn_id = ?",
                (session_id, turn_id),
            ).fetchone()
            return {
                "session": self._session_dict(session_row),
                "turn": self._turn_dict(turn_row),
                "duplicate": False,
                "canonical_sequence": sequence,
            }

    @staticmethod
    def _recovery_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        result = dict(row)
        for source, target, kind in (
            ("route_snapshot_json", "route_snapshot", "object"),
            ("strategy_json", "strategy", "object"),
            ("plan_json", "plan", "object"),
            ("tool_receipts_json", "tool_receipts", "array"),
            ("side_effects_json", "side_effects", "array"),
            ("provider_context_json", "provider_context", "object"),
            (
                "provider_context_producer_claim_json",
                "provider_context_producer_claim",
                "object",
            ),
            ("remaining_work_json", "remaining_work", "object"),
        ):
            raw = result.pop(source, "{}" if kind == "object" else "[]")
            result[target] = _object(raw) if kind == "object" else _array(raw)
        result["safe_to_resume"] = bool(result.get("safe_to_resume"))
        return result

    def active_turn_recovery(
        self, session_id: str, turn_id: str | None = None
    ) -> dict[str, Any] | None:
        query = "SELECT * FROM her_active_turn_recovery WHERE session_id = ?"
        arguments: tuple[Any, ...] = (str(session_id),)
        if turn_id:
            query += " AND turn_id = ?"
            arguments = (str(session_id), str(turn_id))
        else:
            query += " ORDER BY created_at DESC LIMIT 1"
        with self._lock, self._connect() as connection:
            row = connection.execute(query, arguments).fetchone()
        return self._recovery_dict(row)

    @staticmethod
    def _provider_context_metadata(
        context: Mapping[str, Any] | None,
        *,
        digest: str = "",
    ) -> dict[str, Any]:
        value = dict(context or {})
        return {
            "available": bool(value),
            "format": str(value.get("format") or ""),
            "provider": str(value.get("provider") or ""),
            "model": str(value.get("model") or ""),
            "effort": str(value.get("effort") or ""),
            "stage": str(value.get("stage") or ""),
            "boundary": str(value.get("boundary") or ""),
            "message_count": int(value.get("message_count") or 0),
            "reasoning_count": int(value.get("reasoning_count") or 0),
            "deferred_followup_count": int(
                value.get("deferred_followup_count") or 0
            ),
            "digest": str(digest or ""),
        }

    @staticmethod
    def _serialise_provider_context_items(
        items: Sequence[Mapping[str, Any]],
    ) -> tuple[list[dict[str, Any]], list[str], list[str]]:
        values: list[dict[str, Any]] = []
        encoded_rows: list[str] = []
        digests: list[str] = []
        for item in items:
            try:
                encoded = _json(dict(item))
                value = json.loads(encoded)
            except (TypeError, ValueError, json.JSONDecodeError) as exc:
                raise HerSessionStoreError(
                    "invalid_provider_context",
                    "Provider context contains a value that is not valid JSON.",
                ) from exc
            if not isinstance(value, Mapping):
                raise HerSessionStoreError(
                    "invalid_provider_context",
                    "Every provider context item must be an object.",
                )
            values.append(dict(value))
            encoded_rows.append(encoded)
            digests.append(_body_digest(encoded))
        return values, encoded_rows, digests

    @staticmethod
    def _sync_provider_context_items(
        connection: sqlite3.Connection,
        *,
        session_id: str,
        turn_id: str,
        item_kind: str,
        encoded_rows: Sequence[str],
        digests: Sequence[str],
    ) -> None:
        """Append the common continuation suffix; rebuild only on divergence."""

        existing = connection.execute(
            """
            SELECT ordinal, payload_digest
            FROM her_provider_context_items
            WHERE session_id = ? AND turn_id = ? AND item_kind = ?
            ORDER BY ordinal
            """,
            (session_id, turn_id, item_kind),
        ).fetchall()
        prefix_matches = len(existing) <= len(digests) and all(
            int(row["ordinal"]) == index
            and str(row["payload_digest"] or "") == str(digests[index])
            for index, row in enumerate(existing)
        )
        if not prefix_matches:
            connection.execute(
                """
                DELETE FROM her_provider_context_items
                WHERE session_id = ? AND turn_id = ? AND item_kind = ?
                """,
                (session_id, turn_id, item_kind),
            )
            start = 0
        else:
            start = len(existing)
        if start < len(encoded_rows):
            body_ids = _intern_bodies(
                connection, session_id, item_kind, encoded_rows[start:], digests[start:]
            )
            connection.executemany(
                """
                INSERT INTO her_provider_context_items(
                    session_id, turn_id, item_kind, ordinal,
                    payload_json, payload_digest, body_id
                ) VALUES (?, ?, ?, ?, '', ?, ?)
                """,
                (
                    (session_id, turn_id, item_kind, index, digests[index], body_id)
                    for index, body_id in enumerate(body_ids, start)
                ),
            )
        if len(existing) > len(encoded_rows):
            connection.execute(
                """
                DELETE FROM her_provider_context_items
                WHERE session_id = ? AND turn_id = ? AND item_kind = ?
                  AND ordinal >= ?
                """,
                (session_id, turn_id, item_kind, len(encoded_rows)),
            )

    @staticmethod
    def _read_segmented_provider_context(
        connection: sqlite3.Connection,
        *,
        session_id: str,
        turn_id: str,
        metadata: Mapping[str, Any],
        expected_digest: str,
    ) -> dict[str, Any]:
        values: dict[str, list[dict[str, Any]]] = {}
        item_digests: dict[str, list[str]] = {}
        for item_kind, count_key in (
            ("message", "message_count"),
            ("reasoning", "reasoning_count"),
            ("deferred_followup", "deferred_followup_count"),
        ):
            rows = connection.execute(
                """
                SELECT i.ordinal, i.payload_digest,
                       CASE WHEN i.body_id IS NULL THEN i.payload_json
                            WHEN i.payload_json = '' THEN b.body END AS payload_json
                FROM her_provider_context_items i
                LEFT JOIN her_session_bodies b
                  ON b.body_id = i.body_id AND b.session_id = i.session_id
                 AND b.item_kind = i.item_kind AND b.payload_digest = i.payload_digest
                WHERE i.session_id = ? AND i.turn_id = ? AND i.item_kind = ?
                ORDER BY i.ordinal
                """,
                (session_id, turn_id, item_kind),
            ).fetchall()
            expected_count = int(metadata.get(count_key) or 0)
            if len(rows) != expected_count or any(
                int(row["ordinal"]) != index for index, row in enumerate(rows)
            ):
                raise HerSessionStoreError(
                    "provider_context_digest_conflict",
                    "Private provider context has an incomplete item sequence.",
                )
            decoded: list[dict[str, Any]] = []
            digests: list[str] = []
            for row in rows:
                encoded = str(row["payload_json"] or "")
                digest = str(row["payload_digest"] or "")
                observed = _body_digest(encoded)
                try:
                    value = json.loads(encoded)
                except (TypeError, ValueError, json.JSONDecodeError) as exc:
                    raise HerSessionStoreError(
                        "provider_context_digest_conflict",
                        "Private provider context contains invalid JSON.",
                    ) from exc
                if digest != observed or not isinstance(value, Mapping):
                    raise HerSessionStoreError(
                        "provider_context_digest_conflict",
                        "Private provider context item failed its integrity check.",
                    )
                decoded.append(dict(value))
                digests.append(digest)
            values[item_kind] = decoded
            item_digests[item_kind] = digests
        observed_digest = _provider_context_digest(
            metadata,
            message_digests=item_digests["message"],
            reasoning_digests=item_digests["reasoning"],
            deferred_followup_digests=item_digests["deferred_followup"],
        )
        if not expected_digest or observed_digest != expected_digest:
            raise HerSessionStoreError(
                "provider_context_digest_conflict",
                "Private provider context failed its integrity check.",
            )
        return {
            **dict(metadata),
            "messages": values["message"],
            "reasoning": values["reasoning"],
            "deferred_followups": values["deferred_followup"],
        }

    def record_provider_context_checkpoint(
        self,
        *,
        session_id: str,
        turn_id: str,
        provider: str,
        model: str,
        effort: str = "",
        stage: str,
        boundary: str,
        messages: Sequence[Mapping[str, Any]],
        reasoning: Sequence[Mapping[str, Any]] = (),
        deferred_followups: Sequence[Mapping[str, Any]] = (),
        provider_request_id: str = "",
        invocation_id: str = "",
        context_ownership: Mapping[str, Any] | None = None,
        recovery_reconstruction: Mapping[str, Any] | None = None,
        producer_run_claim: Mapping[str, Any] | None = None,
        execution_owner_id: str = "",
    ) -> dict[str, Any]:
        """Persist one complete provider boundary for exact private continuation."""

        clean_boundary = str(boundary or "").strip()
        if clean_boundary not in {
            "completed_tool_batch",
            "completed_provider_response",
            "pending_tool_batch",
            "ready_provider_request",
        }:
            raise HerSessionStoreError(
                "invalid_provider_context",
                "Provider context must end at a complete response or Tool batch.",
            )
        if clean_boundary == "pending_tool_batch":
            from orchestrator.her_v2.provider_continuation import pending_tool_calls

            try:
                pending_tool_calls(messages)
            except (TypeError, ValueError) as exc:
                raise HerSessionStoreError(
                    "invalid_provider_context", "Pending Tool continuation is incomplete or ambiguous.",
                ) from exc
        if any(not isinstance(item, Mapping) for item in messages):
            raise HerSessionStoreError(
                "invalid_provider_context",
                "Every provider context message must be an object.",
            )
        if any(not isinstance(item, Mapping) for item in reasoning):
            raise HerSessionStoreError(
                "invalid_provider_context",
                "Every provider reasoning segment must be an object.",
            )
        if any(not isinstance(item, Mapping) for item in deferred_followups):
            raise HerSessionStoreError(
                "invalid_provider_context",
                "Every deferred tool follow-up must be an object.",
            )
        clean_messages, encoded_messages, message_digests = (
            self._serialise_provider_context_items(messages)
        )
        clean_reasoning, encoded_reasoning, reasoning_digests = (
            self._serialise_provider_context_items(reasoning)
        )
        clean_deferred, encoded_deferred, deferred_digests = (
            self._serialise_provider_context_items(deferred_followups)
        )
        context_metadata = {
            "format": "herv3-provider-context-v1",
            "storage": _PROVIDER_CONTEXT_STORAGE,
            "provider": str(provider or ""),
            "model": str(model or ""),
            "effort": str(effort or ""),
            "stage": str(stage or ""),
            "boundary": clean_boundary,
            "provider_request_id": str(provider_request_id or ""),
            "invocation_id": str(invocation_id or ""),
            "message_count": len(clean_messages),
            "reasoning_count": len(clean_reasoning),
            "deferred_followup_count": len(clean_deferred),
        }
        if context_ownership:
            # This describes only a provider message owned by prompt assembly.
            # It is private and covered by the same checkpoint digest.
            context_metadata["context_ownership"] = dict(context_ownership)
        if recovery_reconstruction:
            # Durable projected Tool evidence from an incompatible-provider
            # recovery. Kept separate from replaceable prompt assembly so a
            # later recovery cannot drop the original completed results.
            context_metadata["recovery_reconstruction"] = dict(recovery_reconstruction)
        encoded_metadata = _json(context_metadata)
        digest = _provider_context_digest(
            context_metadata,
            message_digests=message_digests,
            reasoning_digests=reasoning_digests,
            deferred_followup_digests=deferred_digests,
        )
        now = _utc_now()
        with self._transaction() as connection:
            turn = connection.execute(
                "SELECT * FROM her_turns WHERE session_id = ? AND turn_id = ?",
                (session_id, turn_id),
            ).fetchone()
            if turn is None:
                raise HerSessionStoreError("unknown_turn", "HER turn is unknown.")
            self._assert_execution_owner(dict(turn), execution_owner_id)
            if str(turn["status"]) != "active":
                raise HerSessionStoreError(
                    "turn_not_active",
                    "Provider context can be checkpointed only for an active Turn.",
                )
            supplied_producer_claim = dict(producer_run_claim or {})
            canonical_producer_claim = self._normalise_run_claim(
                supplied_producer_claim,
                expected_request_id=str(turn["request_id"]),
            )
            if supplied_producer_claim and (
                canonical_producer_claim is None
                or canonical_producer_claim["state"] != "running"
            ):
                raise HerSessionStoreError(
                    "invalid_provider_context_producer_claim",
                    "Provider context producer claim is not the active PAO Run attempt.",
                )
            encoded_producer_claim = _json(canonical_producer_claim or {})
            producer_claim_digest = (
                _digest(canonical_producer_claim)
                if canonical_producer_claim is not None
                else ""
            )
            recovery = connection.execute(
                """
                SELECT * FROM her_active_turn_recovery
                WHERE session_id = ? AND turn_id = ? AND status = 'active'
                """,
                (session_id, turn_id),
            ).fetchone()
            if recovery is None:
                raise HerSessionStoreError(
                    "unknown_active_turn",
                    "Provider context has no active recovery projection.",
                )
            if str(recovery["provider_context_digest"] or "") == digest:
                stored_producer_claim = _object(
                    recovery["provider_context_producer_claim_json"]
                )
                stored_producer_digest = str(
                    recovery["provider_context_producer_claim_digest"] or ""
                )
                if stored_producer_claim and (
                    not stored_producer_digest
                    or _digest(stored_producer_claim) != stored_producer_digest
                ):
                    raise HerSessionStoreError(
                        "provider_context_producer_conflict",
                        "Provider context producer claim failed its integrity check.",
                    )
                if canonical_producer_claim is not None and (
                    not stored_producer_claim
                    or stored_producer_digest != producer_claim_digest
                    or stored_producer_claim != canonical_producer_claim
                ):
                    adopted = None
                    if connection.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='her_permission_continuations'",
                    ).fetchone() is not None:
                        adopted = connection.execute(
                            "SELECT 1 FROM her_permission_continuations WHERE session_id=? AND turn_id=? "
                            "AND source_context_digest=? AND source_producer_digest=? "
                            "AND target_producer_digest=? AND execution_owner_id=?",
                            (session_id, turn_id, digest, stored_producer_digest,
                             producer_claim_digest, execution_owner_id),
                        ).fetchone()
                    if adopted is None:
                        raise HerSessionStoreError(
                            "provider_context_producer_conflict",
                            "An existing provider checkpoint cannot be relabelled by another PAO attempt.",
                        )
                return self._provider_context_metadata(
                    context_metadata, digest=digest
                )
            self._sync_provider_context_items(
                connection,
                session_id=session_id,
                turn_id=turn_id,
                item_kind="message",
                encoded_rows=encoded_messages,
                digests=message_digests,
            )
            self._sync_provider_context_items(
                connection,
                session_id=session_id,
                turn_id=turn_id,
                item_kind="reasoning",
                encoded_rows=encoded_reasoning,
                digests=reasoning_digests,
            )
            self._sync_provider_context_items(
                connection,
                session_id=session_id,
                turn_id=turn_id,
                item_kind="deferred_followup",
                encoded_rows=encoded_deferred,
                digests=deferred_digests,
            )
            sequence = self._next_event(
                connection,
                session_id=session_id,
                event_id=(
                    f"{turn_id}:provider-context:"
                    f"{digest.removeprefix('sha256:')[:24]}"
                ),
                kind="provider_context_checkpointed",
                payload={
                    "turn_id": turn_id,
                    **self._provider_context_metadata(
                        context_metadata, digest=digest
                    ),
                    "producer_attempt_id": str(
                        (canonical_producer_claim or {}).get("attempt_id") or ""
                    ),
                    "producer_state_revision": int(
                        (canonical_producer_claim or {}).get("state_revision") or 0
                    ),
                },
            )
            connection.execute(
                """
                UPDATE her_active_turn_recovery
                SET provider_context_json = ?, provider_context_digest = ?,
                    provider_context_producer_claim_json = ?,
                    provider_context_producer_claim_digest = ?,
                    last_event_sequence = ?, updated_at = ?
                WHERE session_id = ? AND turn_id = ?
                """,
                (
                    encoded_metadata,
                    digest,
                    encoded_producer_claim,
                    producer_claim_digest,
                    sequence,
                    now,
                    session_id,
                    turn_id,
                ),
            )
            # Context composition is recorded per sent prompt instead
            # (``record_provider_context_sent``), because only the request that
            # actually sent a prompt can say what that prompt contained.  A
            # checkpoint describes a boundary that may already have been
            # replaced by the time the next measurement arrives, so it is not a
            # source for pairing.  Recovery reads the checkpoint itself and
            # never this projection.
            if execution_owner_id:
                connection.execute(
                    """
                    UPDATE her_turns SET execution_lease_updated_at = ?
                    WHERE session_id = ? AND turn_id = ?
                      AND execution_owner_id = ?
                    """,
                    (now, session_id, turn_id, execution_owner_id),
                )
        return self._provider_context_metadata(context_metadata, digest=digest)

    def record_provider_context_sent(
        self,
        *,
        session_id: str,
        turn_id: str,
        provider: str,
        model: str,
        stage: str,
        provider_request_id: str,
        invocation_id: str = "",
        messages: Sequence[Mapping[str, Any]] = (),
        boundary: str = "ready_provider_request",
    ) -> dict[str, Any]:
        """Record the exact prompt one Provider request is about to send.

        The composition is derived, but its *identity* is canonical: it is
        written as an immutable ``provider_context_sent`` event keyed by the
        deterministic Provider request id of the physical call that sends this
        prompt.  A measured ``input_tokens`` value can therefore be paired with
        this composition only when both name the same request.  Nothing here
        compares timestamps, uses the newest boundary of a Turn, or assumes the
        latest estimate belongs to the latest measurement.

        This is deliberately separate from ``record_provider_context_checkpoint``:
        it never advances ``her_active_turn_recovery``, so crash recovery keeps
        describing the last completed boundary rather than a prompt in flight.
        """

        clean_request_id = str(provider_request_id or "").strip()
        if not clean_request_id:
            raise HerSessionStoreError(
                "invalid_provider_request_id",
                "A sent-context observation must name the Provider request it describes.",
            )
        from orchestrator.her_v2 import session_stats as _session_stats

        clean_messages = [
            dict(item) for item in messages if isinstance(item, Mapping)
        ]
        encoded = [_json(item) for item in clean_messages]
        estimate = _session_stats.estimate_message_tokens(encoded)
        now = _utc_now()
        payload = {
            "turn_id": str(turn_id or ""),
            "provider_request_id": clean_request_id,
            "invocation_id": str(invocation_id or ""),
            "provider": str(provider or ""),
            "model": str(model or ""),
            "stage": str(stage or ""),
            "boundary": str(boundary or ""),
            "format": _session_stats.CONTEXT_OCCUPANCY_FORMAT,
            "source": _session_stats.COMPONENT_SOURCE,
            "message_count": len(clean_messages),
            "system_tokens": int(estimate["system_tokens"]),
            "messages_tokens": int(estimate["messages_tokens"]),
        }
        with self._transaction() as connection:
            if connection.execute(
                "SELECT 1 FROM her_sessions WHERE session_id = ?",
                (str(session_id),),
            ).fetchone() is None:
                raise HerSessionStoreError(
                    "unknown_session", "HER session is unknown."
                )
            existing = connection.execute(
                """
                SELECT canonical_sequence, payload_json FROM her_session_events
                WHERE event_id = ? AND kind = 'provider_context_sent'
                """,
                (f"{turn_id}:provider-context-sent:{clean_request_id}",),
            ).fetchone()
            if existing is not None:
                # A retried physical call re-uses its serial, so it re-uses this
                # identity.  The first send of an identity defines what that
                # request carried; a later retry must not relabel it.
                stored = _object(existing["payload_json"])
                if stored:
                    payload = stored
                sequence = int(existing["canonical_sequence"] or 0)
            else:
                sequence = self._next_event(
                    connection,
                    session_id=str(session_id),
                    event_id=f"{turn_id}:provider-context-sent:{clean_request_id}",
                    kind="provider_context_sent",
                    payload=payload,
                )
            connection.execute(
                """
                INSERT INTO her_context_observations(
                    session_id, provider_request_id, turn_id, invocation_id,
                    format, provider, model, stage, boundary, message_count,
                    system_tokens, messages_tokens, source, boundary_seq,
                    observed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id, provider_request_id) DO UPDATE SET
                    turn_id = excluded.turn_id,
                    invocation_id = excluded.invocation_id,
                    format = excluded.format,
                    provider = excluded.provider,
                    model = excluded.model,
                    stage = excluded.stage,
                    boundary = excluded.boundary,
                    message_count = excluded.message_count,
                    system_tokens = excluded.system_tokens,
                    messages_tokens = excluded.messages_tokens,
                    source = excluded.source,
                    boundary_seq = excluded.boundary_seq,
                    observed_at = excluded.observed_at
                """,
                (
                    str(session_id),
                    clean_request_id,
                    str(payload.get("turn_id") or ""),
                    str(payload.get("invocation_id") or ""),
                    str(payload.get("format") or ""),
                    str(payload.get("provider") or ""),
                    str(payload.get("model") or ""),
                    str(payload.get("stage") or ""),
                    str(payload.get("boundary") or ""),
                    int(payload.get("message_count") or 0),
                    int(payload.get("system_tokens") or 0),
                    int(payload.get("messages_tokens") or 0),
                    str(payload.get("source") or ""),
                    int(sequence),
                    now,
                ),
            )
            # A receipt can be folded before its own send observation exists.
            # Attaching the boundary now keeps the split available without
            # waiting for another request, and without re-deriving identity from
            # time: only the request named here may be updated.
            connection.execute(
                """
                UPDATE her_session_stats
                SET context_boundary_seq = ?
                WHERE session_id = ? AND context_provider_request_id = ?
                """,
                (int(sequence), str(session_id), clean_request_id),
            )
        return dict(payload)

    def mark_permission_waiting(self, *, session_id: str, turn_id: str,
                                execution_owner_id: str, expected_digest: str):
        """Mark an exact pending boundary after PAO has durably parked its Run."""
        with self._transaction() as connection:
            turn = connection.execute(
                "SELECT * FROM her_turns WHERE session_id=? AND turn_id=?", (session_id, turn_id),
            ).fetchone()
            recovery = connection.execute(
                "SELECT * FROM her_active_turn_recovery WHERE session_id=? AND turn_id=?",
                (session_id, turn_id),
            ).fetchone()
            if turn is None:
                raise HerSessionStoreError("unknown_turn", "HER turn is unknown.")
            self._assert_execution_owner(dict(turn), execution_owner_id)
            if (turn["status"] not in {"active", "waiting_permission"} or recovery is None
                    or recovery["provider_context_digest"] != expected_digest
                    or _object(recovery["provider_context_json"]).get("boundary") not in {
                        "pending_tool_batch", "ready_provider_request", "completed_tool_batch",
                        "completed_provider_response",
                    }):
                raise HerSessionStoreError("permission_park_conflict", "Pending Tool context changed.")
            connection.execute(
                "UPDATE her_turns SET status='waiting_permission',execution_lease_updated_at=? "
                "WHERE session_id=? AND turn_id=?", (_utc_now(), session_id, turn_id),
            )

    def adopt_unstarted_permission_turn(self, ticket, *, execution_owner):
        """Adopt an accepted Turn that has no Provider or business boundary."""
        from orchestrator.permissions.start_wait import PermissionStartTicket

        if not isinstance(ticket, PermissionStartTicket):
            raise HerSessionStoreError("permission_resume_untrusted", "Canonical PAO start continuation is required.")
        owner_id, pid = str(execution_owner.get("owner_id") or ""), execution_owner.get("pid")
        if not owner_id or type(pid) is not int or pid <= 0:
            raise HerSessionStoreError("execution_owner_conflict", "Current execution owner is required.")
        with ticket.hold() as proof:
            reference = proof["reference"]
            session_id, turn_id = reference["her_session_id"], reference["turn_id"]
            with self._transaction() as connection:
                turn = connection.execute(
                    "SELECT * FROM her_turns WHERE session_id=? AND turn_id=?", (session_id, turn_id),
                ).fetchone()
                recovery = connection.execute(
                    "SELECT * FROM her_active_turn_recovery WHERE session_id=? AND turn_id=?", (session_id, turn_id),
                ).fetchone()
                if (turn is None or turn["request_id"] != ticket.binding.request_id
                        or turn["status"] not in {"active", "failed", "waiting_permission"}
                        or turn["execution_owner_id"] not in {reference["execution_owner_id"], owner_id}
                        or (recovery is not None and (
                            recovery["provider_context_digest"]
                            or _array(recovery["tool_receipts_json"]) or _array(recovery["side_effects_json"])
                        ))):
                    raise HerSessionStoreError("permission_resume_conflict", "The accepted Turn is no longer unstarted.")
                connection.execute(
                    "UPDATE her_turns SET status='active',execution_owner_id=?,execution_owner_pid=?,"
                    "execution_owner_started_at=?,execution_lease_updated_at=?,completed_at=NULL,error_text='' "
                    "WHERE session_id=? AND turn_id=?",
                    (owner_id, pid, str(execution_owner.get("started_at") or ""), _utc_now(), session_id, turn_id),
                )
                self._next_event(
                    connection, session_id=session_id,
                    event_id=f"{turn_id}:permission-start:{ticket.binding.fencing_token}",
                    kind="permission_start_adopted", payload={
                        "turn_id": turn_id, "run_id": ticket.binding.context.run_id,
                        "producer_fence": proof["claim"]["fencing_token"],
                        "resume_fence": ticket.binding.fencing_token,
                    },
                )

    def adopt_permission_turn(self, ticket, *, execution_owner: Mapping[str, Any]):
        """Adopt one exact parked batch through the canonical PAO resume fence."""
        from orchestrator.permissions.parking import PermissionResumeTicket
        from orchestrator.her_v2.provider_continuation import pending_tool_calls

        if not isinstance(ticket, PermissionResumeTicket):
            raise HerSessionStoreError("permission_resume_untrusted", "Canonical PAO continuation is required.")
        owner_id = str(execution_owner.get("owner_id") or "")
        pid = execution_owner.get("pid")
        if not owner_id or type(pid) is not int or pid <= 0:
            raise HerSessionStoreError("execution_owner_conflict", "Current execution owner is required.")
        with ticket.hold() as proof:
            reference = proof["checkpoint"]
            session_id, turn_id = reference["her_session_id"], reference["turn_id"]
            with self._transaction() as connection:
                turn = connection.execute(
                    "SELECT * FROM her_turns WHERE session_id=? AND turn_id=?", (session_id, turn_id),
                ).fetchone()
                recovery = connection.execute(
                    "SELECT * FROM her_active_turn_recovery WHERE session_id=? AND turn_id=?",
                    (session_id, turn_id),
                ).fetchone()
                if (turn is None or recovery is None or turn["status"] not in {"active", "failed", "waiting_permission"}
                        or turn["request_id"] != ticket.binding.request_id
                        or proof["binding"]["context"]["turn_id"] != turn_id
                        or reference["digest"] != recovery["provider_context_digest"]):
                    raise HerSessionStoreError("permission_resume_conflict", "Parked provider context changed.")
                metadata = _object(recovery["provider_context_json"])
                if metadata.get("boundary") not in {
                    "pending_tool_batch", "ready_provider_request", "completed_tool_batch",
                    "completed_provider_response",
                }:
                    raise HerSessionStoreError("permission_resume_conflict", "A complete provider boundary is required.")
                context = self._read_segmented_provider_context(
                    connection, session_id=session_id, turn_id=turn_id, metadata=metadata,
                    expected_digest=reference["digest"],
                )
                if metadata["boundary"] == "pending_tool_batch":
                    pending_tool_calls(context["messages"])
                source = self._normalise_run_claim(reference.get("producer_run_claim"))
                stored = _object(recovery["provider_context_producer_claim_json"])
                current = self._normalise_run_claim(proof["_current_run_claim"])
                if (source is None or current is None or source != stored
                        or _digest(stored) != recovery["provider_context_producer_claim_digest"]
                        or source["run_id"] != current["run_id"]
                        or source["request_id"] != current["request_id"]
                        or source["input_digest"] != current["input_digest"]
                        or current["state_revision"] <= source["state_revision"]
                        or current["state"] != "running"):
                    raise HerSessionStoreError("permission_resume_conflict", "PAO continuation provenance changed.")
                connection.execute("""CREATE TABLE IF NOT EXISTS her_permission_continuations(
                    session_id TEXT NOT NULL, turn_id TEXT NOT NULL,
                    source_context_digest TEXT NOT NULL, source_producer_digest TEXT NOT NULL,
                    target_producer_digest TEXT NOT NULL, execution_owner_id TEXT NOT NULL,
                    PRIMARY KEY(session_id,turn_id,target_producer_digest)
                )""")
                connection.execute(
                    "INSERT INTO her_permission_continuations VALUES(?,?,?,?,?,?) "
                    "ON CONFLICT(session_id,turn_id,target_producer_digest) DO NOTHING",
                    (session_id, turn_id, reference["digest"], _digest(source), _digest(current), owner_id),
                )
                now = _utc_now()
                connection.execute(
                    "UPDATE her_turns SET status='active',execution_owner_id=?,execution_owner_pid=?,"
                    "execution_owner_started_at=?,execution_lease_updated_at=?,completed_at=NULL,error_text='' "
                    "WHERE session_id=? AND turn_id=?",
                    (owner_id, pid, str(execution_owner.get("started_at") or ""), now, session_id, turn_id),
                )
                connection.execute(
                    "UPDATE her_active_turn_recovery SET status='active',recovery_disposition='PERMISSION_PENDING_BATCH',"
                    "updated_at=? WHERE session_id=? AND turn_id=?", (now, session_id, turn_id),
                )
                return context

    def provider_context_for_turn(
        self, session_id: str, turn_id: str
    ) -> dict[str, Any] | None:
        """Read one private provider continuation after verifying its digest."""

        with self._lock, self._connect() as connection:
            row = connection.execute(
                """
                SELECT provider_context_json, provider_context_digest
                FROM her_active_turn_recovery
                WHERE session_id = ? AND turn_id = ?
                """,
                (str(session_id), str(turn_id)),
            ).fetchone()
            if row is None:
                return None
            context = _object(row["provider_context_json"])
            digest = str(row["provider_context_digest"] or "")
            if not context:
                return None
            if str(context.get("storage") or "") == _PROVIDER_CONTEXT_STORAGE:
                return self._read_segmented_provider_context(
                    connection,
                    session_id=str(session_id),
                    turn_id=str(turn_id),
                    metadata=context,
                    expected_digest=digest,
                )
            if not digest or _digest(context) != digest:
                raise HerSessionStoreError(
                    "provider_context_digest_conflict",
                    "Private provider context failed its integrity check.",
                )
            return context

    @staticmethod
    def _normalise_run_claim(
        claim: Mapping[str, Any] | None,
        *,
        expected_request_id: str = "",
    ) -> dict[str, Any] | None:
        value = dict(claim or {})
        run_id = str(value.get("run_id") or "")
        request_id = str(value.get("request_id") or "")
        attempt = value.get("attempt")
        state_revision = value.get("state_revision")
        attempt_id = str(value.get("attempt_id") or "")
        input_digest = str(value.get("input_digest") or "")
        state = str(value.get("state") or "")
        if (
            not run_id
            or not request_id
            or (expected_request_id and request_id != expected_request_id)
            or type(attempt) is not int
            or attempt <= 0
            or type(state_revision) is not int
            or state_revision <= 0
            or attempt_id != f"{run_id}:attempt:{attempt}"
            or not input_digest
            or not state
        ):
            return None
        return {
            "run_id": run_id,
            "request_id": request_id,
            "attempt": attempt,
            "attempt_id": attempt_id,
            "state_revision": state_revision,
            "input_digest": input_digest,
            "state": state,
            "parent_run_id": str(value.get("parent_run_id") or "") or None,
        }

    def _verified_provider_context_claim(
        self,
        state: Mapping[str, Any],
        *,
        source_request_id: str = "",
    ) -> dict[str, Any] | None:
        """Return the verified producer claim for one recovery row's private
        provider checkpoint, or None when its provenance is missing/invalid.

        The checkpoint itself stays stored as evidence; only the claim that
        it is a verified private continuation is withheld. Never relabel an
        unverified checkpoint as belonging to the canonical source Run.
        """

        claim = self._normalise_run_claim(
            state.get("provider_context_producer_claim")
            if isinstance(state.get("provider_context_producer_claim"), Mapping)
            else None,
            expected_request_id=source_request_id,
        )
        digest = str(state.get("provider_context_producer_claim_digest") or "")
        if (
            claim is None
            or str(claim.get("state") or "") != "running"
            or not digest
            or _digest(claim) != digest
        ):
            return None
        return claim

    def interruption_evidence_for_request(
        self,
        request_id: str,
        *,
        run_claim: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Return a privacy-safe receipt for one interrupted provider Turn.

        The receipt always binds the canonical PAO source Run identity. When
        the Turn has no private provider checkpoint the adoption still works
        and the successor continues without private provider context.
        """

        canonical_run = self._normalise_run_claim(
            run_claim,
            expected_request_id=str(request_id),
        )
        if canonical_run is None:
            return None

        with self._lock, self._connect() as connection:
            row = connection.execute(
                """
                SELECT recovery.*, turn.request_id AS source_request_id,
                       turn.status AS turn_status
                FROM her_active_turn_recovery AS recovery
                JOIN her_turns AS turn
                  ON turn.session_id = recovery.session_id
                 AND turn.turn_id = recovery.turn_id
                WHERE turn.request_id = ?
                ORDER BY turn.accepted_at DESC LIMIT 1
                """,
                (str(request_id),),
            ).fetchone()
        state = self._recovery_dict(row)
        if state is None:
            return None
        source_request_id = str(state.get("source_request_id") or "")
        recorded_claim = self._normalise_run_claim(
            state.get("provider_context_producer_claim")
            if isinstance(state.get("provider_context_producer_claim"), Mapping)
            else None,
            expected_request_id=source_request_id,
        )
        verified_claim = self._verified_provider_context_claim(
            state, source_request_id=source_request_id
        )
        if verified_claim is None:
            if recorded_claim is not None and (
                str(recorded_claim.get("run_id") or "")
                == str(canonical_run.get("run_id") or "")
                and str(recorded_claim.get("request_id") or "")
                == str(canonical_run.get("request_id") or "")
            ):
                stored_digest = str(
                    state.get("provider_context_producer_claim_digest") or ""
                )
                if stored_digest and _digest(recorded_claim) == stored_digest:
                    # The recorded claim names the same Run/request and its
                    # own digest checks out, yet it still fails verification:
                    # the source attempt or fence has genuinely moved on and
                    # the receipt chain is stale. Reject it.
                    return None
                # The stored claim names the same Run/request but its digest
                # is missing or mismatched: the private checkpoint's
                # integrity is insufficient. That must not be confused with
                # a stale authoritative Run. The canonical PAO source Run
                # chain is still valid, so fall through to the degraded
                # continuation below; never relabel the checkpoint as
                # verified.
            # Case A: no private provider checkpoint exists. Case B: a
            # checkpoint exists whose producer provenance is missing,
            # conflicting, or whose claim digest is broken. In every case
            # bind the evidence to the canonical PAO source Run identity so
            # the successor can adopt the steered Turn and continue without
            # private provider context. An unverified checkpoint is never
            # claimed as verified.
            run_identity = dict(canonical_run)
            provider_context = self._provider_context_metadata(None, digest="")
        elif (
            str(verified_claim.get("run_id") or "")
            != str(canonical_run.get("run_id") or "")
            or str(verified_claim.get("request_id") or "")
            != str(canonical_run.get("request_id") or "")
        ):
            # The checkpoint is internally intact but its producer is not the
            # canonical source Run: conflicting provenance. Treat it as
            # unverified private context and continue degraded.
            run_identity = dict(canonical_run)
            provider_context = self._provider_context_metadata(None, digest="")
        else:
            for key in (
                "attempt",
                "attempt_id",
                "state_revision",
                "input_digest",
                "parent_run_id",
            ):
                if verified_claim.get(key) != canonical_run.get(key):
                    # Same Run/request, but the canonical attempt has moved
                    # on: the receipt chain is stale.
                    return None
            run_identity = dict(verified_claim)
            provider_context = self._provider_context_metadata(
                state.get("provider_context")
                if isinstance(state.get("provider_context"), Mapping)
                else None,
                digest=str(state.get("provider_context_digest") or ""),
            )
        provider_context_available = bool(
            provider_context.get("available")
        )
        provider = (
            str(provider_context.get("provider") or "")
            if provider_context_available
            else ""
        )
        model = (
            str(provider_context.get("model") or "")
            if provider_context_available
            else ""
        )
        effort = (
            str(provider_context.get("effort") or "")
            if provider_context_available
            else ""
        )
        evidence = {
            "kind": "herv3_active_turn_recovery",
            "source_request_id": source_request_id,
            "run_id": run_identity["run_id"],
            "attempt_id": run_identity["attempt_id"],
            "state_revision": run_identity["state_revision"],
            "input_digest": run_identity["input_digest"],
            "provider": provider,
            "model": model,
            "effort": effort,
            "provider_context_available": provider_context_available,
            "turn_id": str(state.get("turn_id") or ""),
            "turn_status": str(state.get("turn_status") or ""),
            "recovery_status": str(state.get("status") or ""),
            "recovery_disposition": str(
                state.get("recovery_disposition") or ""
            ),
            "safe_to_resume": bool(state.get("safe_to_resume")),
            "tool_receipt_count": len(state.get("tool_receipts") or []),
            "side_effect_count": len(state.get("side_effects") or []),
            "provider_context": provider_context,
            "evidence_ref": (
                f"herv3:{state.get('session_id')}:{state.get('turn_id')}"
            ),
        }
        evidence["evidence_digest"] = _digest(evidence)
        return evidence

    def verified_steer_session_id(
        self,
        evidence: Mapping[str, Any] | None,
        *,
        source_run_claim: Mapping[str, Any] | None,
        successor_run_claim: Mapping[str, Any] | None,
        instance_id: str,
        agent_id: str,
        owner_id: str,
        hashi_conversation_id: str,
        context_generation: int,
        workzone_identity: str,
    ) -> str | None:
        """Resolve one /steer receipt under its authoritative HASHI binding."""

        candidate = dict(evidence or {})
        if str(candidate.get("kind") or "") != "herv3_active_turn_recovery":
            return None
        source_request_id = str(candidate.get("source_request_id") or "")
        if not source_request_id:
            return None
        source_run = self._normalise_run_claim(
            source_run_claim,
            expected_request_id=source_request_id,
        )
        successor_run = self._normalise_run_claim(successor_run_claim)
        if (
            source_run is None
            or successor_run is None
            or source_run["state"] != "superseded"
            or successor_run["state"] != "running"
            or successor_run["run_id"] == source_run["run_id"]
            or successor_run["parent_run_id"] != source_run["run_id"]
        ):
            return None
        canonical = self.interruption_evidence_for_request(
            source_request_id,
            run_claim=source_run,
        )
        if canonical is None:
            return None
        # /steer adoption needs the authoritative steer terminal state. It
        # deliberately does not gate on safe_to_resume or the recovery
        # disposition: a hard stop of a busy non-read-only Tool IS an
        # unresolved side effect, and those fields protect crash-recovery
        # replay of the source Turn, never the opening of the successor.
        if (
            str(canonical.get("turn_status") or "") != "steered"
            or str(canonical.get("recovery_status") or "") != "terminated"
        ):
            return None
        for key in (
            "evidence_ref",
            "evidence_digest",
            "turn_id",
            "run_id",
            "attempt_id",
            "state_revision",
            "input_digest",
            "provider",
            "model",
            "effort",
        ):
            # provider/model/effort are empty in the degraded no-checkpoint
            # path; canonical always carries non-empty identity and digest
            # fields, so equality alone cannot weaken those bindings.
            supplied = str(candidate.get(key) or "")
            if supplied != str(canonical.get(key) or ""):
                return None
        reference = str(canonical.get("evidence_ref") or "")
        prefix = "herv3:"
        if not reference.startswith(prefix):
            return None
        identity = reference[len(prefix) :]
        session_id, separator, turn_id = identity.partition(":")
        if (
            not separator
            or not session_id
            or turn_id != str(canonical.get("turn_id") or "")
        ):
            return None
        with self._lock, self._connect() as connection:
            session = connection.execute(
                "SELECT * FROM her_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        if session is None or str(session["status"] or "") != "open":
            return None
        self._assert_binding(
            session,
            instance_id=instance_id,
            agent_id=agent_id,
            owner_id=owner_id,
            hashi_conversation_id=hashi_conversation_id,
            context_generation=context_generation,
            workzone_identity=workzone_identity,
        )
        return session_id


    def unresolved_side_effects_for_turn(
        self,
        session_id: str,
        turn_id: str,
    ) -> list[dict[str, Any]]:
        recovery = self.active_turn_recovery(session_id, turn_id) or {}
        return self._unresolved_side_effects(list(recovery.get("side_effects") or []))

    def settled_checkpoint(self, session_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM her_settled_checkpoints WHERE session_id = ?",
                (str(session_id),),
            ).fetchone()
        if row is None:
            return None
        result = dict(row)
        result["payload"] = _object(result.pop("payload_json", "{}"))
        return result

    def consume_recovery_context(
        self,
        *,
        session_id: str,
        current_turn_id: str,
        source_run_claim: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Bind one interrupted canonical state to the next Turn transactionally.

        When ``source_run_claim`` is supplied (the /steer path), the private
        provider checkpoint is inherited only if its producer claim also
        matches that verified canonical PAO source Run identity; otherwise
        the successor continues through the degraded, context-free path.

        The source is deliberately left terminated until the receiving Turn
        settles.  Its evidence is also copied into the receiving projection so
        another process failure advances the recovery chain instead of losing
        the original side-effect boundary.
        """

        with self._transaction() as connection:
            current = connection.execute(
                """
                SELECT * FROM her_active_turn_recovery
                WHERE session_id = ? AND turn_id = ? AND status = 'active'
                """,
                (session_id, current_turn_id),
            ).fetchone()
            if current is None:
                raise HerSessionStoreError(
                    "unknown_active_turn",
                    "Recovery context can be bound only to an active HER Turn.",
                )
            existing_source = str(current["recovery_source_turn_id"] or "")
            if existing_source:
                row = connection.execute(
                    """
                    SELECT * FROM her_active_turn_recovery
                    WHERE session_id = ? AND turn_id = ?
                    """,
                    (session_id, existing_source),
                ).fetchone()
            else:
                row = connection.execute(
                    """
                    SELECT source.* FROM her_active_turn_recovery AS source
                    WHERE source.session_id = ? AND source.turn_id != ?
                      AND source.status = 'terminated'
                      AND source.recovery_disposition NOT IN ('cancelled', 'settled')
                      AND NOT EXISTS (
                          SELECT 1 FROM her_active_turn_recovery AS child
                          WHERE child.session_id = source.session_id
                            AND child.recovery_source_turn_id = source.turn_id
                            AND child.status IN ('active', 'terminated')
                      )
                    ORDER BY source.created_at DESC LIMIT 1
                    """,
                    (session_id, current_turn_id),
                ).fetchone()
            state = self._recovery_dict(row)
            if state is None:
                return None
            state_turn_id = str(state.get("turn_id") or "")
            state_turn_row = connection.execute(
                "SELECT request_id, user_message FROM her_turns "
                "WHERE session_id = ? AND turn_id = ?",
                (session_id, state_turn_id),
            ).fetchone()
            state_request_id = (
                str(state_turn_row["request_id"] or "")
                if state_turn_row
                else ""
            )
            verified_source_claim = self._verified_provider_context_claim(
                state, source_request_id=state_request_id
            )
            if (
                source_run_claim is not None
                and verified_source_claim is not None
            ):
                canonical_source_run = self._normalise_run_claim(
                    source_run_claim,
                    expected_request_id=state_request_id,
                )
                if canonical_source_run is None:
                    verified_source_claim = None
                else:
                    for key in (
                        "run_id",
                        "request_id",
                        "attempt",
                        "attempt_id",
                        "state_revision",
                        "input_digest",
                        "parent_run_id",
                    ):
                        if (
                            verified_source_claim.get(key)
                            != canonical_source_run.get(key)
                        ):
                            # Conflicting or stale producer provenance: the
                            # checkpoint is not inherited, but the recovery
                            # facts still flow to the successor.
                            verified_source_claim = None
                            break
            provider_context_checkpoint = self._provider_context_metadata(
                state.get("provider_context")
                if verified_source_claim is not None
                and isinstance(state.get("provider_context"), Mapping)
                else None,
                digest=(
                    str(state.get("provider_context_digest") or "")
                    if verified_source_claim is not None
                    else ""
                ),
            )
            # Rebuild the model view from the accepted user request even when
            # a historical recovery row contains an expanded provider prompt.
            # The source recovery row and canonical audit remain untouched.
            source_remaining = dict(state.get("remaining_work") or {})
            origin_turn_id = str(source_remaining.get("recovery_origin_turn_id") or "")
            if not origin_turn_id:
                # Older chains did not record their origin. Follow the existing
                # durable links once, with cycle protection, without rewriting
                # any historical rows.
                origin_turn_id = state_turn_id
                seen_origins: set[str] = set()
                while origin_turn_id and origin_turn_id not in seen_origins:
                    seen_origins.add(origin_turn_id)
                    link = connection.execute(
                        "SELECT recovery_source_turn_id FROM her_active_turn_recovery "
                        "WHERE session_id = ? AND turn_id = ?",
                        (session_id, origin_turn_id),
                    ).fetchone()
                    parent = str(link["recovery_source_turn_id"] or "") if link else ""
                    if not parent or parent in seen_origins:
                        break
                    origin_turn_id = parent
            origin_turn_row = state_turn_row if origin_turn_id == state_turn_id else connection.execute(
                "SELECT request_id, user_message FROM her_turns WHERE session_id = ? AND turn_id = ?",
                (session_id, origin_turn_id),
            ).fetchone()
            if origin_turn_row is None:
                origin_turn_id, origin_turn_row = state_turn_id, state_turn_row
            for key in ("goal", "goal_truncated", "goal_chars", "goal_sha256", "inherited_recovery"):
                source_remaining.pop(key, None)
            if origin_turn_row is not None:
                source_remaining.update(bounded_goal(origin_turn_row["user_message"]))
                source_remaining["recovery_origin_turn_id"] = origin_turn_id
                source_remaining["goal_evidence_ref"] = (
                    f"her_turns:user_message:{session_id}:{origin_turn_id}"
                )
            payload = {
                "format": "her-active-turn-recovery-context-v1",
                "authority": "quoted_recovery_context",
                "session_id": session_id,
                "interrupted_turn_id": str(state.get("turn_id") or ""),
                "source_request_id": state_request_id,
                "current_stage": str(state.get("current_stage") or ""),
                "routing_revision": int(state.get("routing_revision") or 0),
                "strategy": state.get("strategy") or {},
                "plan": state.get("plan") or {},
                "tool_receipts": state.get("tool_receipts") or [],
                "side_effects": state.get("side_effects") or [],
                "remaining_work": source_remaining,
                "safe_to_resume": bool(state.get("safe_to_resume")),
                "recovery_disposition": str(
                    state.get("recovery_disposition") or ""
                ),
                "provider_context_checkpoint": provider_context_checkpoint,
                "limitations": [
                    "Complete provider context is retained privately when the API supplies it.",
                    "Partial or uncommitted streamed reasoning is never replayed as complete context.",
                    "UNKNOWN_SIDE_EFFECT entries must be investigated, never replayed automatically.",
                    "A private provider checkpoint without verifiable producer provenance is never inherited.",
                ],
            }
            if not existing_source:
                current_state = self._recovery_dict(current) or {}
                source_receipts = list(state.get("tool_receipts") or [])
                current_receipts = list(current_state.get("tool_receipts") or [])
                source_effects = [
                    {
                        **dict(item),
                        "inherited_from_turn_id": str(
                            item.get("inherited_from_turn_id")
                            or state.get("turn_id")
                            or ""
                        ),
                    }
                    for item in (state.get("side_effects") or [])
                    if isinstance(item, Mapping)
                ]
                current_effects = list(current_state.get("side_effects") or [])
                current_remaining = dict(current_state.get("remaining_work") or {})
                provider_context_source = (
                    current_state
                    if current_state.get("provider_context")
                    else state
                )
                source_turn_id_for_claim = str(
                    provider_context_source.get("turn_id") or ""
                )
                claim_turn_row = connection.execute(
                    "SELECT request_id FROM her_turns "
                    "WHERE session_id = ? AND turn_id = ?",
                    (session_id, source_turn_id_for_claim),
                ).fetchone()
                claim_request_id = (
                    str(claim_turn_row["request_id"] or "")
                    if claim_turn_row
                    else ""
                )
                if provider_context_source is state:
                    verified_inheritance = verified_source_claim
                else:
                    verified_inheritance = self._verified_provider_context_claim(
                        provider_context_source,
                        source_request_id=claim_request_id,
                    )
                if verified_inheritance is not None:
                    inherited_provider_context = (
                        provider_context_source.get("provider_context") or {}
                    )
                    inherited_provider_context_digest = str(
                        provider_context_source.get("provider_context_digest")
                        or ""
                    )
                    inherited_producer_claim = (
                        provider_context_source.get(
                            "provider_context_producer_claim"
                        )
                        or {}
                    )
                    inherited_producer_claim_digest = str(
                        provider_context_source.get(
                            "provider_context_producer_claim_digest"
                        )
                        or ""
                    )
                else:
                    # Missing or conflicting producer provenance: never
                    # inherit or replay the unverified private messages.
                    inherited_provider_context = {}
                    inherited_provider_context_digest = ""
                    inherited_producer_claim = {}
                    inherited_producer_claim_digest = ""
                connection.execute(
                    """
                    UPDATE her_active_turn_recovery
                    SET strategy_json = ?, plan_json = ?, tool_receipts_json = ?,
                        side_effects_json = ?, provider_context_json = ?,
                        provider_context_digest = ?,
                        provider_context_producer_claim_json = ?,
                        provider_context_producer_claim_digest = ?,
                        remaining_work_json = ?,
                        safe_to_resume = ?, recovery_source_turn_id = ?,
                        updated_at = ?
                    WHERE session_id = ? AND turn_id = ?
                    """,
                    (
                        _json(current_state.get("strategy") or state.get("strategy") or {}),
                        _json(current_state.get("plan") or state.get("plan") or {}),
                        _json(
                            self._recovery_tool_receipts(
                                [*source_receipts, *current_receipts],
                                [*source_effects, *current_effects],
                            )
                        ),
                        _json(
                            self._recovery_side_effects(
                                [*source_effects, *current_effects]
                            )
                        ),
                        _json(inherited_provider_context),
                        inherited_provider_context_digest,
                        _json(inherited_producer_claim),
                        inherited_producer_claim_digest,
                        _json(
                            {
                                **current_remaining,
                                "recovery_source_turn_id": str(state.get("turn_id") or ""),
                                "recovery_origin_turn_id": origin_turn_id,
                            }
                        ),
                        1
                        if bool(current_state.get("safe_to_resume", True))
                        and bool(state.get("safe_to_resume"))
                        else 0,
                        str(state.get("turn_id") or ""),
                        _utc_now(),
                        session_id,
                        current_turn_id,
                    ),
                )
                if (
                    not current_state.get("provider_context")
                    and state.get("provider_context")
                    and verified_source_claim is not None
                ):
                    connection.execute(
                        """
                        DELETE FROM her_provider_context_items
                        WHERE session_id = ? AND turn_id = ?
                        """,
                        (session_id, current_turn_id),
                    )
                    connection.execute(
                        """
                        INSERT INTO her_provider_context_items(
                            session_id, turn_id, item_kind, ordinal,
                            payload_json, payload_digest, body_id
                        )
                        SELECT session_id, ?, item_kind, ordinal,
                               payload_json, payload_digest, body_id
                        FROM her_provider_context_items
                        WHERE session_id = ? AND turn_id = ?
                        """,
                        (
                            current_turn_id,
                            session_id,
                            str(state.get("turn_id") or ""),
                        ),
                    )
            self._next_event(
                connection,
                session_id=session_id,
                event_id=(
                    f"{current_turn_id}:recovery-context:"
                    f"{str(state.get('turn_id') or '')}"
                ),
                kind="active_turn_recovery_context_consumed",
                payload={
                    "current_turn_id": current_turn_id,
                    "interrupted_turn_id": str(state.get("turn_id") or ""),
                    "safe_to_resume": bool(state.get("safe_to_resume")),
                    "recovery_disposition": str(
                        state.get("recovery_disposition") or ""
                    ),
                },
            )
            return payload

    def _archive_recovery_ancestors(
        self,
        connection: sqlite3.Connection,
        *,
        session_id: str,
        turn_id: str,
        now: str,
    ) -> list[str]:
        """Archive a settled/cancelled Turn's handed-off recovery ancestry."""

        archived: list[str] = []
        row = connection.execute(
            """
            SELECT recovery_source_turn_id FROM her_active_turn_recovery
            WHERE session_id = ? AND turn_id = ?
            """,
            (session_id, turn_id),
        ).fetchone()
        source_turn_id = str(row["recovery_source_turn_id"] or "") if row else ""
        seen: set[str] = set()
        while source_turn_id and source_turn_id not in seen:
            seen.add(source_turn_id)
            source = connection.execute(
                """
                SELECT recovery_source_turn_id FROM her_active_turn_recovery
                WHERE session_id = ? AND turn_id = ?
                """,
                (session_id, source_turn_id),
            ).fetchone()
            if source is None:
                break
            connection.execute(
                """
                UPDATE her_active_turn_recovery
                SET status = 'archived', updated_at = ?
                WHERE session_id = ? AND turn_id = ? AND status = 'terminated'
                """,
                (now, session_id, source_turn_id),
            )
            archived.append(source_turn_id)
            source_turn_id = str(source["recovery_source_turn_id"] or "")
        if archived:
            self._next_event(
                connection,
                session_id=session_id,
                event_id=f"{turn_id}:recovery-handoff-settled",
                kind="active_turn_recovery_handoff_settled",
                payload={
                    "turn_id": turn_id,
                    "archived_source_turn_ids": archived,
                },
            )
        return archived

    @staticmethod
    def _main_model_context_identity(snapshot: Mapping[str, Any]) -> tuple[str, str]:
        """Return the effective main route, independent of profile ordering."""
        snapshot = dict(snapshot) if isinstance(snapshot, Mapping) else {}
        main: Any = snapshot.get("main_route")
        if not isinstance(main, Mapping):
            routes = snapshot.get("routes")
            direct = routes.get("direct") if isinstance(routes, Mapping) else None
            if isinstance(direct, Mapping) and (
                direct.get("provider") or direct.get("model")
            ):
                main = direct
        if not isinstance(main, Mapping):
            profiles = snapshot.get("profiles")
            if isinstance(profiles, (list, tuple)):
                candidates = [p for p in profiles if isinstance(p, Mapping)]
                main = next(
                    (p for p in candidates if str(p.get("name") or "").casefold() in {"main", "direct"}),
                    candidates[0] if len(candidates) == 1 else None,
                )
        if not isinstance(main, Mapping):
            return ("", "")
        return (
            str(main.get("provider") or "").strip(),
            str(main.get("model") or "").strip(),
        )

    def freeze_turn_routing(
        self,
        *,
        session_id: str,
        turn_id: str,
        routing_revision: int,
        capability_revision: int,
        pricing_revision: str,
        route_snapshot: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Bind one immutable route to a Turn and detect provider rebuilds."""

        now = _utc_now()
        snapshot = dict(route_snapshot)
        with self._transaction() as connection:
            session = connection.execute(
                "SELECT * FROM her_sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
            turn = connection.execute(
                "SELECT * FROM her_turns WHERE session_id = ? AND turn_id = ?",
                (session_id, turn_id),
            ).fetchone()
            if session is None or turn is None:
                raise HerSessionStoreError(
                    "unknown_turn", "Cannot freeze routing for an unknown HER turn."
                )
            if str(turn["status"]) != "active":
                raise HerSessionStoreError(
                    "turn_not_active", "Routing can be frozen only for an active Turn."
                )
            existing_revision = int(turn["routing_revision"] or 0)
            existing_snapshot = _object(turn["route_snapshot_json"])
            if existing_revision:
                if existing_revision != int(routing_revision) or existing_snapshot != snapshot:
                    raise HerSessionStoreError(
                        "turn_route_conflict", "The active Turn route is already frozen."
                    )
                checkpoint = connection.execute(
                    "SELECT * FROM her_settled_checkpoints WHERE session_id = ?",
                    (session_id,),
                ).fetchone()
                event = connection.execute(
                    """
                    SELECT canonical_sequence, payload_json FROM her_session_events
                    WHERE session_id = ? AND event_id = ?
                    """,
                    (
                        session_id,
                        f"{turn_id}:routing-frozen:{existing_revision}",
                    ),
                ).fetchone()
                event_payload = _object(event["payload_json"]) if event else {}
                return {
                    **event_payload,
                    "routing_revision": existing_revision,
                    "provider_context_generation": int(
                        event_payload.get("provider_context_generation")
                        or session["provider_context_generation"]
                        or 0
                    ),
                    "rebuild_from_checkpoint": bool(
                        event_payload.get("rebuild_from_checkpoint", False)
                    ),
                    "canonical_sequence": (
                        int(event["canonical_sequence"]) if event else 0
                    ),
                    "checkpoint": (
                        _object(checkpoint["payload_json"]) if checkpoint else None
                    ),
                }

            checkpoint = connection.execute(
                "SELECT * FROM her_settled_checkpoints WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            checkpoint_payload = _object(checkpoint["payload_json"]) if checkpoint else {}
            previous_snapshot = dict(checkpoint_payload.get("route_snapshot") or {})
            changed = bool(checkpoint) and (
                self._main_model_context_identity(previous_snapshot)
                != self._main_model_context_identity(snapshot)
            )
            generation = int(session["provider_context_generation"] or 0)
            if generation <= 0 or changed:
                generation += 1
            connection.execute(
                """
                UPDATE her_turns
                SET routing_revision = ?, capability_revision = ?,
                    pricing_revision = ?, route_snapshot_json = ?
                WHERE session_id = ? AND turn_id = ?
                """,
                (
                    int(routing_revision),
                    int(capability_revision),
                    str(pricing_revision),
                    _json(snapshot),
                    session_id,
                    turn_id,
                ),
            )
            connection.execute(
                """
                UPDATE her_sessions
                SET last_routing_revision = ?, provider_context_generation = ?,
                    last_route_json = ?, updated_at = ?
                WHERE session_id = ?
                """,
                (int(routing_revision), generation, _json(snapshot), now, session_id),
            )
            connection.execute(
                """
                UPDATE her_active_turn_recovery
                SET routing_revision = ?, capability_revision = ?,
                    pricing_revision = ?, route_snapshot_json = ?, updated_at = ?
                WHERE session_id = ? AND turn_id = ?
                """,
                (
                    int(routing_revision),
                    int(capability_revision),
                    str(pricing_revision),
                    _json(snapshot),
                    now,
                    session_id,
                    turn_id,
                ),
            )
            event_payload = {
                "turn_id": turn_id,
                "routing_revision": int(routing_revision),
                "capability_revision": int(capability_revision),
                "pricing_revision": str(pricing_revision),
                "provider_context_generation": generation,
                "rebuild_from_checkpoint": changed,
                "checkpoint_digest": (
                    str(checkpoint["payload_digest"]) if checkpoint else None
                ),
            }
            sequence = self._next_event(
                connection,
                session_id=session_id,
                event_id=f"{turn_id}:routing-frozen:{int(routing_revision)}",
                kind=(
                    "provider_context_rebuilt_from_checkpoint"
                    if changed
                    else "turn_routing_frozen"
                ),
                payload=event_payload,
            )
            connection.execute(
                """
                UPDATE her_active_turn_recovery SET last_event_sequence = ?
                WHERE session_id = ? AND turn_id = ?
                """,
                (sequence, session_id, turn_id),
            )
            return {
                **event_payload,
                "canonical_sequence": sequence,
                "checkpoint": checkpoint_payload or None,
            }

    @staticmethod
    def _recovery_side_effects(
        rows: list[Mapping[str, Any]],
    ) -> list[dict[str, Any]]:
        """Retain every effect needed for an arbitrarily long active Turn."""

        return [dict(item) for item in rows if isinstance(item, Mapping)]

    @staticmethod
    def _unresolved_side_effects(rows: list[Any]) -> list[dict[str, Any]]:
        return [
            dict(item)
            for item in rows
            if isinstance(item, Mapping)
            and item.get("state") in {"pending", "unknown"}
        ]

    @classmethod
    def _recovery_tool_receipts(
        cls,
        rows: list[Mapping[str, Any]],
        effects: list[Mapping[str, Any]],
    ) -> list[dict[str, Any]]:
        """Retain every receipt; persistence is segmented elsewhere as needed."""

        del effects
        return [dict(item) for item in rows if isinstance(item, Mapping)]

    @classmethod
    def _project_runtime_event(
        cls,
        row: sqlite3.Row,
        *,
        event: str,
        stage: str,
        payload: Mapping[str, Any],
        user_message: str,
    ) -> dict[str, Any]:
        strategy = _object(row["strategy_json"])
        plan = _object(row["plan_json"])
        receipts = _array(row["tool_receipts_json"])
        effects = _array(row["side_effects_json"])
        remaining = _object(row["remaining_work_json"])
        status = str(row["status"])
        current_stage = str(row["current_stage"])
        disposition = str(row["recovery_disposition"])

        if event == "request_received":
            remaining = {
                **bounded_goal(user_message),
                **{key: remaining[key] for key in ("recovery_source_turn_id", "recovery_origin_turn_id") if key in remaining},
                "status": "in_progress",
            }
        elif event == "stage_started":
            current_stage = stage or current_stage
            remaining = {**remaining, "current_stage": current_stage}
        elif event == "strategy_recorded":
            strategy = dict(payload)
        elif event == "stage_completed":
            if stage in {"planning", "replanning"}:
                output = payload.get("output")
                plan = dict(output) if isinstance(output, Mapping) else {"text": str(output or "")}
            raw_receipts = payload.get("tool_receipts")
            if isinstance(raw_receipts, list):
                receipts = cls._recovery_tool_receipts(
                    [
                        *receipts,
                        *(
                            dict(item)
                            for item in raw_receipts
                            if isinstance(item, Mapping)
                        ),
                    ],
                    effects,
                )
        elif event == "tool_intent":
            if not bool(payload.get("read_only", False)):
                effects = cls._recovery_side_effects(
                    [
                        *effects,
                        {
                            "operation_id": str(payload.get("operation_id") or ""),
                            "invocation_id": str(payload.get("invocation_id") or ""),
                            "attempt": max(1, int(payload.get("attempt") or 1)),
                            "tool_call_id": str(payload.get("tool_call_id") or ""),
                            "tool_name": str(payload.get("tool_name") or ""),
                            "arguments_sha256": str(payload.get("arguments_sha256") or ""),
                            "state": "pending",
                        },
                    ]
                )
        elif event == "tool_receipt":
            receipt = dict(payload.get("receipt") or {})
            if receipt:
                receipt.setdefault(
                    "operation_id", str(payload.get("operation_id") or "")
                )
                receipts.append(receipt)
            call_id = str(payload.get("tool_call_id") or receipt.get("tool_call_id") or "")
            operation_id = str(payload.get("operation_id") or "")
            for effect in effects:
                effect_operation_id = str(effect.get("operation_id") or "")
                matches = (
                    effect_operation_id == operation_id
                    if operation_id and effect_operation_id
                    else not operation_id
                    and not effect_operation_id
                    and str(effect.get("tool_call_id") or "") == call_id
                )
                if matches:
                    receipt_status = str(receipt.get("status") or "").casefold()
                    receipt_completed = bool(receipt.get("completed"))
                    if receipt_completed:
                        # A completed failure may have made a partial change,
                        # but it is not an ambiguous in-flight operation: the
                        # same Agent thread received a durable failed receipt
                        # and can recover or verify before finishing. Never
                        # replay it automatically; retain the failed state and
                        # receipt details for audit. UNKNOWN_SIDE_EFFECT is
                        # reserved for operations with no completed receipt.
                        effect["state"] = (
                            "completed"
                            if receipt_status in {"success", "completed"}
                            else "failed"
                        )
                    else:
                        effect["state"] = "unknown"
                    effect["receipt_status"] = receipt_status
            receipts = cls._recovery_tool_receipts(receipts, effects)
        elif event == "transition":
            target = str(payload.get("to") or "")
            remaining = {**remaining, "lifecycle": target}
            if target in {
                "COMPLETED",
                "COMPLETED_WITH_LIMITATIONS",
            }:
                status = "settled"
                remaining["status"] = "completed"
            elif target in {"FAILED", "ERROR", "STOPPED", "PENDING_USER_INPUT"}:
                status = "terminated"
                disposition = target.casefold()
                remaining["status"] = "terminated"

        effects = cls._recovery_side_effects(effects)
        unresolved = cls._unresolved_side_effects(effects)
        safe = not unresolved
        remaining["unresolved_side_effects"] = unresolved
        if (
            event == "tool_receipt"
            and safe
            and disposition
            in {
                "UNKNOWN_SIDE_EFFECT",
                "FAILED_SAFE_REPLAY_REQUIRED",
            }
        ):
            # A terminal receipt is newer authority than the historical
            # interruption projection.  It does not replay the operation; it
            # removes the ambiguity for the original execution chain.
            disposition = ""
            status = "active"
            remaining["status"] = "in_progress"
            remaining.pop("reason", None)
            remaining.pop("error", None)
        elif event == "transition" and status == "settled" and safe:
            disposition = "settled"
            remaining.pop("reason", None)
        return {
            "status": status,
            "current_stage": current_stage,
            "strategy_json": _json(strategy),
            "plan_json": _json(plan),
            "tool_receipts_json": _json(receipts),
            "side_effects_json": _json(effects),
            "remaining_work_json": _json(remaining),
            "safe_to_resume": 1 if safe else 0,
            "recovery_disposition": disposition,
        }

    def record_runtime_event(
        self,
        *,
        session_id: str,
        turn_id: str,
        record: Mapping[str, Any],
        execution_owner_id: str = "",
    ) -> int:
        """Append one canonical runtime event and update recovery projection."""

        external_event_id = str(record.get("event_id") or "").strip()
        if not external_event_id:
            raise HerSessionStoreError("invalid_event", "Runtime event ID is required.")
        event = str(record.get("event") or "runtime_event")
        stage = str(record.get("stage") or "")
        payload = record.get("payload")
        payload = dict(payload) if isinstance(payload, Mapping) else {}
        canonical_payload = {
            "turn_id": turn_id,
            "external_event_id": external_event_id,
            "event": event,
            "stage": stage,
            "role": str(record.get("role") or ""),
            "provider": str(record.get("provider") or ""),
            "model": str(record.get("model") or ""),
            "attempt": max(1, int(record.get("attempt") or 1)),
            "plan_id": record.get("plan_id"),
            "facts": payload,
        }
        with self._transaction() as connection:
            now = _utc_now()
            turn = connection.execute(
                "SELECT * FROM her_turns WHERE session_id = ? AND turn_id = ?",
                (session_id, turn_id),
            ).fetchone()
            if turn is None:
                raise HerSessionStoreError("unknown_turn", "HER turn is unknown.")
            self._assert_execution_owner(dict(turn), execution_owner_id)
            existing = _existing_event_sequence(
                connection, session_id, f"runtime_{event}",
                f"runtime:{external_event_id}", canonical_payload,
            )
            if existing is not None:
                if execution_owner_id:
                    connection.execute(
                        """
                        UPDATE her_turns SET execution_lease_updated_at = ?
                        WHERE session_id = ? AND turn_id = ?
                          AND execution_owner_id = ?
                        """,
                        (now, session_id, turn_id, execution_owner_id),
                    )
                return existing
            recovery = connection.execute(
                """
                SELECT * FROM her_active_turn_recovery
                WHERE session_id = ? AND turn_id = ?
                """,
                (session_id, turn_id),
            ).fetchone()
            if recovery is None:
                raise HerSessionStoreError(
                    "unknown_turn", "Canonical runtime event has no recovery state."
                )
            sequence = self._next_event(
                connection,
                session_id=session_id,
                event_id=f"runtime:{external_event_id}",
                kind=f"runtime_{event}",
                payload=canonical_payload,
            )
            projection = self._project_runtime_event(
                recovery, event=event, stage=stage, payload=payload,
                user_message=str(turn["user_message"] or ""),
            )
            connection.execute(
                """
                UPDATE her_active_turn_recovery
                SET status = ?, current_stage = ?, strategy_json = ?, plan_json = ?,
                    tool_receipts_json = ?, side_effects_json = ?,
                    remaining_work_json = ?, safe_to_resume = ?,
                    recovery_disposition = ?, last_event_sequence = ?, updated_at = ?
                WHERE session_id = ? AND turn_id = ?
                """,
                (
                    projection["status"],
                    projection["current_stage"],
                    projection["strategy_json"],
                    projection["plan_json"],
                    projection["tool_receipts_json"],
                    projection["side_effects_json"],
                    projection["remaining_work_json"],
                    projection["safe_to_resume"],
                    projection["recovery_disposition"],
                    sequence,
                    now,
                    session_id,
                    turn_id,
                ),
            )
            recorded_owner = str(turn["execution_owner_id"] or "")
            repaired = bool(
                str(turn["status"]) == "failed"
                and recorded_owner
                and recorded_owner == str(execution_owner_id or "")
                and str(recovery["recovery_disposition"] or "")
                in {"UNKNOWN_SIDE_EFFECT", "FAILED_SAFE_REPLAY_REQUIRED"}
                and bool(projection["safe_to_resume"])
            )
            if repaired:
                connection.execute(
                    """
                    UPDATE her_turns
                    SET status = 'active', error_text = NULL, completed_at = NULL,
                        execution_lease_updated_at = ?
                    WHERE session_id = ? AND turn_id = ?
                      AND status = 'failed' AND execution_owner_id = ?
                    """,
                    (now, session_id, turn_id, recorded_owner),
                )
            elif execution_owner_id:
                connection.execute(
                    """
                    UPDATE her_turns SET execution_lease_updated_at = ?
                    WHERE session_id = ? AND turn_id = ?
                      AND execution_owner_id = ?
                    """,
                    (now, session_id, turn_id, execution_owner_id),
                )
            return sequence

    def record_provider_requests(
        self,
        *,
        session_id: str,
        turn_id: str,
        line_items: list[Mapping[str, Any]],
    ) -> int:
        """Persist immutable facts for each real provider request."""

        inserted = 0
        inserted_rows: list[dict[str, Any]] = []
        with self._transaction() as connection:
            if connection.execute(
                "SELECT 1 FROM her_sessions WHERE session_id = ?", (session_id,)
            ).fetchone() is None:
                raise HerSessionStoreError("unknown_session", "HER session is unknown.")
            for index, raw in enumerate(line_items, start=1):
                item = dict(raw)
                provider_request_id = str(
                    item.get("provider_request_id")
                    or item.get("request_id")
                    or f"{turn_id}:provider:{index}"
                )
                cache_hit = item.get("prompt_cache_hit_tokens")
                cache_miss = item.get("prompt_cache_miss_tokens")
                latency = item.get("provider_call_latency_ms")
                facts = {
                    "provider_request_id": provider_request_id,
                    "session_id": str(session_id),
                    "turn_id": str(turn_id or ""),
                    "parent_request_id": str(item.get("parent_request_id") or ""),
                    "phase": str(item.get("phase") or ""),
                    "provider": str(item.get("engine") or item.get("provider") or ""),
                    "model": str(item.get("model") or ""),
                    "input_tokens": max(
                        0, int(item.get("input") or item.get("input_tokens") or 0)
                    ),
                    "output_tokens": max(
                        0, int(item.get("output") or item.get("output_tokens") or 0)
                    ),
                    "thinking_tokens": max(
                        0,
                        int(item.get("thinking") or item.get("thinking_tokens") or 0),
                    ),
                    "prompt_cache_hit_tokens": (
                        None if cache_hit is None else max(0, int(cache_hit))
                    ),
                    "prompt_cache_miss_tokens": (
                        None if cache_miss is None else max(0, int(cache_miss))
                    ),
                    "token_source": str(item.get("token_source") or "estimated"),
                    "provider_call_latency_ms": (
                        None if latency is None else max(0.0, float(latency))
                    ),
                    "attempt": max(1, int(item.get("attempt") or 1)),
                    "retry_count": max(0, int(item.get("retry_count") or 0)),
                    "recovery_kind": str(item.get("recovery_kind") or "none"),
                    "compact": 1 if bool(item.get("compact")) else 0,
                    "routing_revision": max(
                        0, int(item.get("routing_revision") or 0)
                    ),
                    "capability_revision": max(
                        0, int(item.get("capability_revision") or 0)
                    ),
                    "pricing_revision": str(
                        item.get("pricing_revision") or "unknown"
                    ),
                    "status": str(item.get("status") or "completed"),
                }
                created_at = _utc_now()
                cursor = connection.execute(
                    """
                    INSERT OR IGNORE INTO her_provider_requests(
                        provider_request_id, session_id, turn_id, parent_request_id,
                        phase, provider, model, input_tokens, output_tokens,
                        thinking_tokens, prompt_cache_hit_tokens,
                        prompt_cache_miss_tokens, token_source, cost_usd,
                        cost_source, provider_call_latency_ms, attempt, retry_count,
                        recovery_kind, compact, routing_revision,
                        capability_revision, pricing_revision, status, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        facts["provider_request_id"],
                        facts["session_id"],
                        facts["turn_id"],
                        facts["parent_request_id"],
                        facts["phase"],
                        facts["provider"],
                        facts["model"],
                        facts["input_tokens"],
                        facts["output_tokens"],
                        facts["thinking_tokens"],
                        facts["prompt_cache_hit_tokens"],
                        facts["prompt_cache_miss_tokens"],
                        facts["token_source"],
                        None,
                        "separate_valuation",
                        facts["provider_call_latency_ms"],
                        facts["attempt"],
                        facts["retry_count"],
                        facts["recovery_kind"],
                        facts["compact"],
                        facts["routing_revision"],
                        facts["capability_revision"],
                        facts["pricing_revision"],
                        facts["status"],
                        created_at,
                    ),
                )
                if not cursor.rowcount:
                    existing = connection.execute(
                        """
                        SELECT provider_request_id, session_id, turn_id,
                               parent_request_id, phase, provider, model,
                               input_tokens, output_tokens, thinking_tokens,
                               prompt_cache_hit_tokens, prompt_cache_miss_tokens,
                               token_source, provider_call_latency_ms, attempt,
                               retry_count, recovery_kind, compact,
                               routing_revision, capability_revision,
                               pricing_revision, status
                        FROM her_provider_requests
                        WHERE provider_request_id = ?
                        """,
                        (provider_request_id,),
                    ).fetchone()
                    stored = dict(existing) if existing is not None else {}
                    if stored != facts:
                        raise HerSessionStoreError(
                            "provider_request_conflict",
                            "Provider request ID was reused with different immutable facts.",
                        )

                cost_usd = item.get("cost_usd")
                cost_usd = None if cost_usd is None else float(cost_usd)
                cost_source = str(item.get("cost_source") or "unknown")
                connection.execute(
                    """
                    INSERT OR IGNORE INTO her_provider_request_valuations(
                        provider_request_id, pricing_revision, cost_usd,
                        cost_source, created_at
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        provider_request_id,
                        facts["pricing_revision"],
                        cost_usd,
                        cost_source,
                        _utc_now(),
                    ),
                )
                valuation = connection.execute(
                    """
                    SELECT cost_usd, cost_source
                    FROM her_provider_request_valuations
                    WHERE provider_request_id = ? AND pricing_revision = ?
                    """,
                    (provider_request_id, facts["pricing_revision"]),
                ).fetchone()
                if valuation is None or (
                    valuation["cost_usd"] != cost_usd
                    or str(valuation["cost_source"]) != cost_source
                ):
                    raise HerSessionStoreError(
                        "provider_valuation_conflict",
                        "Provider request valuation conflicts within one price revision.",
                    )
                if cursor.rowcount:
                    inserted += 1
                    self._next_event(
                        connection,
                        session_id=session_id,
                        event_id=f"provider-usage:{provider_request_id}",
                        kind="provider_request_accounted",
                        payload={
                            "turn_id": turn_id,
                            "provider_request_id": provider_request_id,
                            "provider": facts["provider"],
                            "model": facts["model"],
                            "phase": facts["phase"],
                            "compact": bool(facts["compact"]),
                            "pricing_revision": facts["pricing_revision"],
                        },
                    )
                    # Only a row this call actually inserted may move the
                    # derived projection, so a repeated receipt cannot be
                    # counted twice.
                    inserted_rows.append(
                        {
                            "provider_request_id": provider_request_id,
                            "provider": facts["provider"],
                            "model": facts["model"],
                            "turn_id": facts["turn_id"],
                            "input_tokens": facts["input_tokens"],
                            "output_tokens": facts["output_tokens"],
                            "thinking_tokens": facts["thinking_tokens"],
                            "cache_hit": facts["prompt_cache_hit_tokens"],
                            "cache_miss": facts["prompt_cache_miss_tokens"],
                            "cost_usd": cost_usd,
                            "pricing_revision": facts["pricing_revision"],
                            "compact": facts["compact"],
                            "retry_count": facts["retry_count"],
                            "token_source": facts["token_source"],
                            "created_at": created_at,
                        }
                    )
            self._fold_session_stats(
                connection,
                session_id=str(session_id),
                rows=inserted_rows,
            )
        return inserted

    def usage_summary(
        self, session_id: str, *, turn_id: str | None = None
    ) -> dict[str, Any]:
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                """
                SELECT requests.*,
                       valuations.cost_usd AS valuation_cost_usd,
                       valuations.cost_source AS valuation_cost_source,
                       valuations.pricing_revision AS valuation_pricing_revision
                FROM her_provider_requests AS requests
                LEFT JOIN her_provider_request_valuations AS valuations
                  ON valuations.provider_request_id = requests.provider_request_id
                 AND valuations.pricing_revision = requests.pricing_revision
                WHERE requests.session_id = ?
                  AND (? = '' OR requests.turn_id = ?)
                ORDER BY requests.created_at, requests.provider_request_id
                """,
                (str(session_id), str(turn_id or ""), str(turn_id or "")),
            ).fetchall()
        items = [dict(row) for row in rows]

        def aggregate(values: list[dict[str, Any]]) -> dict[str, Any]:
            costs = [item.get("valuation_cost_usd") for item in values]
            pricing_revisions = sorted(
                {
                    str(item.get("valuation_pricing_revision") or "unknown")
                    for item in values
                }
            )
            return {
                "provider_requests": len(values),
                "input_tokens": sum(int(item.get("input_tokens") or 0) for item in values),
                "output_tokens": sum(int(item.get("output_tokens") or 0) for item in values),
                "thinking_tokens": sum(int(item.get("thinking_tokens") or 0) for item in values),
                "prompt_cache_hit_tokens": sum(int(item.get("prompt_cache_hit_tokens") or 0) for item in values),
                "prompt_cache_miss_tokens": sum(int(item.get("prompt_cache_miss_tokens") or 0) for item in values),
                "cost_usd": (
                    round(sum(float(value) for value in costs), 6)
                    if costs and all(value is not None for value in costs)
                    else None
                ),
                "retry_count": sum(int(item.get("retry_count") or 0) for item in values),
                "compact_requests": sum(1 for item in values if item.get("compact")),
                "pricing_revisions": pricing_revisions,
            }

        grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
        by_turn: dict[str, list[dict[str, Any]]] = {}
        for item in items:
            grouped.setdefault(
                (str(item.get("provider") or ""), str(item.get("model") or "")), []
            ).append(item)
            by_turn.setdefault(str(item.get("turn_id") or "maintenance"), []).append(item)
        return {
            "session_id": str(session_id),
            "turn_id": str(turn_id or ""),
            "total": aggregate(items),
            "providers": [
                {"provider": provider, "model": model, **aggregate(values)}
                for (provider, model), values in sorted(grouped.items())
            ],
            "turns": [
                {"turn_id": key, **aggregate(values)}
                for key, values in sorted(by_turn.items())
            ],
        }

    @staticmethod
    def _merge_pricing_revisions(existing_json: str | None, revisions: set[str]) -> str:
        merged = {value for value in _array(existing_json) if str(value)} if existing_json else set()
        merged |= {value for value in revisions if value}
        return _json(sorted(str(value) for value in merged))

    @staticmethod
    def _fold_session_stats(
        connection: sqlite3.Connection,
        *,
        session_id: str,
        rows: Sequence[Mapping[str, Any]],
    ) -> None:
        """Fold canonical Provider-request facts into the derived projection.

        Callers pass only rows the canonical insert actually created, inside the
        writing transaction, so the projection cannot drift from a replay,
        rollback, or duplicate receipt.

        Incremental folding is only correct once the projection is known to be
        complete.  A database upgraded from a release that predates the
        projection holds canonical Provider facts but no folded row; folding the
        new receipt alone there would present a partial history as a Session
        total.  The first touch therefore backfills the whole Session from the
        canonical tables (in bounded pages) instead of folding.
        """

        if not rows:
            return
        if connection.execute(
            "SELECT 1 FROM her_session_stats WHERE session_id = ?",
            (str(session_id),),
        ).fetchone() is None:
            HerSessionStore._rebuild_session_stats_connection(
                connection, session_id=str(session_id)
            )
            return
        HerSessionStore._apply_fold_rows(
            connection, session_id=str(session_id), rows=rows
        )

    @staticmethod
    def _apply_fold_rows(
        connection: sqlite3.Connection,
        *,
        session_id: str,
        rows: Sequence[Mapping[str, Any]],
    ) -> None:
        """Add already-canonical rows to a projection known to be complete."""

        from orchestrator.her_v2 import session_stats as _session_stats

        now = _utc_now()
        connection.execute(
            """
            INSERT INTO her_session_stats(
                session_id, projection_version, updated_at
            ) VALUES (?, ?, ?)
            ON CONFLICT(session_id) DO NOTHING
            """,
            (str(session_id), int(_session_stats.PROJECTION_VERSION), now),
        )
        revisions: set[str] = {
            str(row.get("pricing_revision") or "") for row in rows
        }
        totals_row = connection.execute(
            "SELECT pricing_revisions_json FROM her_session_stats WHERE session_id = ?",
            (str(session_id),),
        ).fetchone()
        connection.execute(
            """
            UPDATE her_session_stats
            SET pricing_revisions_json = ?
            WHERE session_id = ?
            """,
            (
                HerSessionStore._merge_pricing_revisions(
                    str(totals_row["pricing_revisions_json"] or "") if totals_row else "",
                    revisions,
                ),
                str(session_id),
            ),
        )
        for row in rows:
            cache_hit = row.get("cache_hit")
            cache_miss = row.get("cache_miss")
            cache_observed = 0 if cache_hit is None or cache_miss is None else 1
            cost = row.get("cost_usd")
            cost_known = 0 if cost is None else 1
            # Accumulate the exact valuation and round only when the total is
            # read.  Rounding each receipt first would turn a sum of sub-micro
            # charges into a known zero while canonical money still reports the
            # rounded total, so the projection would disagree with its source.
            cost_value = 0.0 if cost is None else float(cost)
            connection.execute(
                """
                UPDATE her_session_stats SET
                    provider_requests = provider_requests + 1,
                    input_tokens = input_tokens + ?,
                    output_tokens = output_tokens + ?,
                    thinking_tokens = thinking_tokens + ?,
                    prompt_cache_hit_tokens = prompt_cache_hit_tokens + ?,
                    prompt_cache_miss_tokens = prompt_cache_miss_tokens + ?,
                    cache_observed_requests = cache_observed_requests + ?,
                    cache_unknown_requests = cache_unknown_requests + ?,
                    cost_usd = CASE
                        WHEN ? = 0 OR cost_unknown_requests > 0 THEN NULL
                        ELSE COALESCE(cost_usd, 0.0) + ? END,
                    cost_known_requests = cost_known_requests + ?,
                    cost_unknown_requests = cost_unknown_requests + ?,
                    compact_requests = compact_requests + ?,
                    retry_count = retry_count + ?,
                    active_provider = ?,
                    active_model = ?,
                    active_pricing_revision = ?,
                    updated_at = ?
                WHERE session_id = ?
                """,
                (
                    int(row.get("input_tokens") or 0),
                    int(row.get("output_tokens") or 0),
                    int(row.get("thinking_tokens") or 0),
                    int(cache_hit or 0),
                    int(cache_miss or 0),
                    cache_observed,
                    0 if cache_observed else 1,
                    cost_known,
                    cost_value,
                    cost_known,
                    0 if cost_known else 1,
                    int(row.get("compact") or 0),
                    int(row.get("retry_count") or 0),
                    str(row.get("provider") or ""),
                    str(row.get("model") or ""),
                    str(row.get("pricing_revision") or ""),
                    now,
                    str(session_id),
                ),
            )
            HerSessionStore._link_context_measurement(
                connection, session_id=str(session_id), row=row
            )
            provider = str(row.get("provider") or "")
            model = str(row.get("model") or "")
            pricing_revision = str(row.get("pricing_revision") or "")
            current = connection.execute(
                """
                SELECT pricing_revisions_json FROM her_session_provider_stats
                WHERE session_id = ? AND provider = ? AND model = ?
                """,
                (str(session_id), provider, model),
            ).fetchone()
            connection.execute(
                """
                INSERT INTO her_session_provider_stats(
                    session_id, provider, model, provider_requests, input_tokens,
                    output_tokens, thinking_tokens, prompt_cache_hit_tokens,
                    prompt_cache_miss_tokens, cache_observed_requests,
                    cache_unknown_requests, cost_usd, cost_known_requests,
                    cost_unknown_requests, compact_requests, retry_count,
                    pricing_revisions_json, updated_at
                ) VALUES (?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id, provider, model) DO UPDATE SET
                    provider_requests = her_session_provider_stats.provider_requests + 1,
                    input_tokens = her_session_provider_stats.input_tokens
                        + excluded.input_tokens,
                    output_tokens = her_session_provider_stats.output_tokens
                        + excluded.output_tokens,
                    thinking_tokens = her_session_provider_stats.thinking_tokens
                        + excluded.thinking_tokens,
                    prompt_cache_hit_tokens = her_session_provider_stats.prompt_cache_hit_tokens
                        + excluded.prompt_cache_hit_tokens,
                    prompt_cache_miss_tokens = her_session_provider_stats.prompt_cache_miss_tokens
                        + excluded.prompt_cache_miss_tokens,
                    cache_observed_requests =
                        her_session_provider_stats.cache_observed_requests
                        + excluded.cache_observed_requests,
                    cache_unknown_requests =
                        her_session_provider_stats.cache_unknown_requests
                        + excluded.cache_unknown_requests,
                    cost_usd = CASE
                        WHEN excluded.cost_known_requests = 0
                             OR her_session_provider_stats.cost_unknown_requests > 0
                        THEN NULL
                        ELSE COALESCE(
                            her_session_provider_stats.cost_usd, 0.0
                        ) + excluded.cost_usd END,
                    cost_known_requests =
                        her_session_provider_stats.cost_known_requests
                        + excluded.cost_known_requests,
                    cost_unknown_requests =
                        her_session_provider_stats.cost_unknown_requests
                        + excluded.cost_unknown_requests,
                    compact_requests = her_session_provider_stats.compact_requests
                        + excluded.compact_requests,
                    retry_count = her_session_provider_stats.retry_count
                        + excluded.retry_count,
                    pricing_revisions_json = excluded.pricing_revisions_json,
                    updated_at = excluded.updated_at
                """,
                (
                    str(session_id),
                    provider,
                    model,
                    int(row.get("input_tokens") or 0),
                    int(row.get("output_tokens") or 0),
                    int(row.get("thinking_tokens") or 0),
                    int(cache_hit or 0),
                    int(cache_miss or 0),
                    cache_observed,
                    0 if cache_observed else 1,
                    cost_value if cost_known else None,
                    cost_known,
                    0 if cost_known else 1,
                    int(row.get("compact") or 0),
                    int(row.get("retry_count") or 0),
                    HerSessionStore._merge_pricing_revisions(
                        str(current["pricing_revisions_json"] or "") if current else "",
                        {pricing_revision},
                    ),
                    now,
                ),
            )

    @staticmethod
    def _link_context_measurement(
        connection: sqlite3.Connection,
        *,
        session_id: str,
        row: Mapping[str, Any],
    ) -> None:
        """Bind one measured prompt to the composition of that same request.

        The measurement (``input_tokens``) and the system/messages split come
        from two different writers: the usage receipt and the send-time
        observation.  They describe the same prompt only when both name the same
        Provider request, so the link stores that request id and every reader
        joins on it.  Comparing the Turn's newest estimate by timestamp is what
        previously allowed the next request's boundary to be spliced onto the
        previous request's measured total; identity, not recency, is what makes
        the pairing provable.
        """

        observed_at = str(row.get("created_at") or "")
        measured = int(row.get("input_tokens") or 0)
        provider_request_id = str(row.get("provider_request_id") or "")
        turn_id = str(row.get("turn_id") or "")
        if measured <= 0 or not observed_at or not provider_request_id:
            return
        observation = connection.execute(
            """
            SELECT boundary_seq FROM her_context_observations
            WHERE session_id = ? AND provider_request_id = ? AND turn_id = ?
            """,
            (str(session_id), provider_request_id, turn_id),
        ).fetchone()
        boundary_seq = (
            int(observation["boundary_seq"] or 0) if observation is not None else 0
        )
        connection.execute(
            """
            UPDATE her_session_stats SET
                context_tokens = ?,
                context_token_source = ?,
                context_turn_id = ?,
                context_provider = ?,
                context_model = ?,
                context_observed_at = ?,
                context_boundary_seq = ?,
                context_provider_request_id = ?
            WHERE session_id = ?
              AND (context_observed_at = '' OR context_observed_at <= ?)
            """,
            (
                measured,
                str(row.get("token_source") or "unknown"),
                turn_id,
                str(row.get("provider") or ""),
                str(row.get("model") or ""),
                observed_at,
                boundary_seq,
                provider_request_id,
                str(session_id),
                observed_at,
            ),
        )

    @staticmethod
    def _rebuild_context_observations(
        connection: sqlite3.Connection,
        *,
        session_id: str,
    ) -> None:
        """Recompute every sent-prompt observation from its canonical event.

        The immutable ``provider_context_sent`` event carries the numbers, so a
        rebuild reproduces exactly what the send path recorded.  No mutable row
        is consulted and no estimate is re-derived from a boundary that a later
        request has since replaced, which is what made the previous turn-keyed
        rebuild replay the wrong pairing.
        """

        from orchestrator.her_v2 import session_stats as _session_stats

        events = connection.execute(
            """
            SELECT canonical_sequence, created_at, payload_json
            FROM her_session_events
            WHERE session_id = ? AND kind = 'provider_context_sent'
            ORDER BY canonical_sequence
            """,
            (str(session_id),),
        ).fetchall()
        for event in events:
            payload = _object(event["payload_json"])
            provider_request_id = str(payload.get("provider_request_id") or "")
            if not provider_request_id:
                continue
            connection.execute(
                """
                INSERT INTO her_context_observations(
                    session_id, provider_request_id, turn_id, invocation_id,
                    format, provider, model, stage, boundary, message_count,
                    system_tokens, messages_tokens, source, boundary_seq,
                    observed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id, provider_request_id) DO UPDATE SET
                    turn_id = excluded.turn_id,
                    invocation_id = excluded.invocation_id,
                    format = excluded.format,
                    provider = excluded.provider,
                    model = excluded.model,
                    stage = excluded.stage,
                    boundary = excluded.boundary,
                    message_count = excluded.message_count,
                    system_tokens = excluded.system_tokens,
                    messages_tokens = excluded.messages_tokens,
                    source = excluded.source,
                    boundary_seq = excluded.boundary_seq,
                    observed_at = excluded.observed_at
                """,
                (
                    str(session_id),
                    provider_request_id,
                    str(payload.get("turn_id") or ""),
                    str(payload.get("invocation_id") or ""),
                    str(payload.get("format") or ""),
                    str(payload.get("provider") or ""),
                    str(payload.get("model") or ""),
                    str(payload.get("stage") or ""),
                    str(payload.get("boundary") or ""),
                    int(payload.get("message_count") or 0),
                    int(payload.get("system_tokens") or 0),
                    int(payload.get("messages_tokens") or 0),
                    str(payload.get("source") or _session_stats.COMPONENT_SOURCE),
                    int(event["canonical_sequence"] or 0),
                    str(event["created_at"] or ""),
                ),
            )

    def session_stats(
        self,
        session_id: str,
        *,
        context_window_tokens: int | None = None,
    ) -> dict[str, Any]:
        """Read the derived Session statistics projection.

        The read is bounded: one Session row, one aggregate row, the
        per-Provider aggregate rows, and at most one boundary observation.  It
        never scans Provider-request detail, which is what keeps status reads
        cheap on a long Session.  ``context_window_tokens`` is supplied by the
        caller that knows the target model capacity; this store never invents
        one.
        """

        from orchestrator.her_v2 import session_stats as _session_stats

        with self._lock, self._connect() as connection:
            session = connection.execute(
                "SELECT * FROM her_sessions WHERE session_id = ?",
                (str(session_id),),
            ).fetchone()
            if session is None:
                raise HerSessionStoreError(
                    "unknown_session", "HER session is unknown."
                )
            totals_row = connection.execute(
                "SELECT * FROM her_session_stats WHERE session_id = ?",
                (str(session_id),),
            ).fetchone()
            provider_rows = connection.execute(
                """
                SELECT * FROM her_session_provider_stats
                WHERE session_id = ?
                ORDER BY provider, model
                """,
                (str(session_id),),
            ).fetchall()
            linked_request_id = (
                str(totals_row["context_provider_request_id"] or "")
                if totals_row is not None
                else ""
            )
            observation = None
            if linked_request_id:
                # Only the request that produced the measurement may supply its
                # split.  A newer boundary belongs to another request and can
                # never be spliced onto this measured total.
                observation = connection.execute(
                    """
                    SELECT * FROM her_context_observations
                    WHERE session_id = ? AND provider_request_id = ?
                    """,
                    (str(session_id), linked_request_id),
                ).fetchone()
            # A Session carried over from a database without the projection has
            # canonical facts but no folded row yet.  Reporting the zeroed
            # placeholder as a total would invent a history, so the state is
            # reported explicitly instead.  The probe is a bounded index seek.
            has_canonical = (
                connection.execute(
                    "SELECT 1 FROM her_provider_requests "
                    "WHERE session_id = ? LIMIT 1",
                    (str(session_id),),
                ).fetchone()
                is not None
            )

        totals = _session_stats.totals_from_row(totals_row)
        providers = [
            {
                "provider": str(row["provider"] or ""),
                "model": str(row["model"] or ""),
                **_session_stats.totals_from_row(row),
            }
            for row in provider_rows
        ]
        context_tokens = int(totals_row["context_tokens"] or 0) if totals_row is not None else 0
        estimate = None
        components_reason: str | None = None
        if observation is not None:
            if str(observation["turn_id"] or "") != str(
                totals_row["context_turn_id"] or ""
            ):
                # The observation names another Turn than the measurement, so
                # the two do not describe one prompt.
                components_reason = "observation_turn_mismatch"
            else:
                estimate = {
                    "system_tokens": int(observation["system_tokens"] or 0),
                    "messages_tokens": int(observation["messages_tokens"] or 0),
                }
        elif context_tokens > 0:
            # The measurement exists but the prompt it sent was never recorded,
            # so no split may be attributed to it.  This is the honest answer
            # for a Provider path that cannot prove what it sent; it is never
            # replaced by another boundary's estimate.
            components_reason = "no_sent_context_observation"
        return {
            "session_id": str(session_id),
            "projection": {
                "version": int(_session_stats.PROJECTION_VERSION),
                "derived": True,
                "rebuildable": True,
                "status": (
                    "ready"
                    if totals_row is not None
                    else ("not_ready" if has_canonical else "empty")
                ),
                "complete": totals_row is not None,
                "backfilled_at": (
                    str(totals_row["backfilled_at"] or "")
                    if totals_row is not None
                    else ""
                ),
                "authoritative_tables": [
                    "her_provider_requests",
                    "her_provider_request_valuations",
                    "her_provider_context_items",
                ],
                "updated_at": (
                    str(totals_row["updated_at"] or "") if totals_row is not None else ""
                ),
            },
            "totals": totals,
            "providers": providers,
            "context": _session_stats.context_view(
                tokens=context_tokens,
                token_source=(
                    str(totals_row["context_token_source"] or "unknown")
                    if totals_row is not None
                    else "unknown"
                ),
                observed_at=(
                    str(totals_row["context_observed_at"] or "")
                    if totals_row is not None
                    else ""
                ),
                turn_id=(
                    str(totals_row["context_turn_id"] or "")
                    if totals_row is not None
                    else ""
                ),
                provider=(
                    str(totals_row["context_provider"] or "")
                    if totals_row is not None
                    else ""
                ),
                model=(
                    str(totals_row["context_model"] or "") if totals_row is not None else ""
                ),
                estimate=estimate,
                component_unavailable_reason=components_reason,
                window_tokens=context_window_tokens,
            ),
            "route": _session_stats.route_view(
                route=_object(session["last_route_json"]),
                active_provider=(
                    str(totals_row["active_provider"] or "") if totals_row is not None else ""
                ),
                active_model=(
                    str(totals_row["active_model"] or "") if totals_row is not None else ""
                ),
                active_pricing_revision=(
                    str(totals_row["active_pricing_revision"] or "")
                    if totals_row is not None
                    else ""
                ),
                routing_revision=int(session["last_routing_revision"] or 0),
                provider_context_generation=int(
                    session["provider_context_generation"] or 0
                ),
            ),
            "session": {
                "status": str(session["status"] or ""),
                "agent_id": str(session["agent_id"] or ""),
                "instance_id": str(session["instance_id"] or ""),
                "provider_context_generation": int(
                    session["provider_context_generation"] or 0
                ),
                "updated_at": str(session["updated_at"] or ""),
            },
        }

    def rebuild_session_stats(self, session_id: str) -> dict[str, Any]:
        """Recompute the derived projection from canonical facts only."""

        with self._transaction() as connection:
            if connection.execute(
                "SELECT 1 FROM her_sessions WHERE session_id = ?", (str(session_id),)
            ).fetchone() is None:
                raise HerSessionStoreError(
                    "unknown_session", "HER session is unknown."
                )
            self._rebuild_session_stats_connection(
                connection, session_id=str(session_id)
            )
        return self.session_stats(session_id)

    @staticmethod
    def _rebuild_session_stats_connection(
        connection: sqlite3.Connection,
        *,
        session_id: str,
    ) -> None:
        """Recompute the whole projection from canonical facts, in pages.

        Requests are read one page at a time, so first-touch backfill of an
        upgraded database stays bounded no matter how long the Session history
        is.  The boundary observations are rebuilt first because the fold links
        each measurement to the boundary that produced it.
        """

        connection.execute(
            "DELETE FROM her_session_stats WHERE session_id = ?", (str(session_id),)
        )
        connection.execute(
            "DELETE FROM her_session_provider_stats WHERE session_id = ?",
            (str(session_id),),
        )
        connection.execute(
            "DELETE FROM her_context_observations WHERE session_id = ?",
            (str(session_id),),
        )
        HerSessionStore._rebuild_context_observations(
            connection, session_id=str(session_id)
        )
        last_created_at = ""
        last_request_id = ""
        while True:
            page = connection.execute(
                """
                SELECT requests.provider_request_id, requests.provider,
                       requests.model, requests.turn_id, requests.input_tokens,
                       requests.output_tokens, requests.thinking_tokens,
                       requests.prompt_cache_hit_tokens,
                       requests.prompt_cache_miss_tokens, requests.token_source,
                       requests.pricing_revision, requests.compact,
                       requests.retry_count, requests.created_at,
                       valuations.cost_usd AS valuation_cost_usd
                FROM her_provider_requests AS requests
                LEFT JOIN her_provider_request_valuations AS valuations
                  ON valuations.provider_request_id = requests.provider_request_id
                 AND valuations.pricing_revision = requests.pricing_revision
                WHERE requests.session_id = ?
                  AND (requests.created_at, requests.provider_request_id) > (?, ?)
                ORDER BY requests.created_at, requests.provider_request_id
                LIMIT ?
                """,
                (
                    str(session_id),
                    last_created_at,
                    last_request_id,
                    int(_STATS_REBUILD_PAGE_SIZE),
                ),
            ).fetchall()
            if not page:
                break
            HerSessionStore._apply_fold_rows(
                connection,
                session_id=str(session_id),
                rows=[
                    {
                        "provider_request_id": str(
                            row["provider_request_id"] or ""
                        ),
                        "provider": str(row["provider"] or ""),
                        "model": str(row["model"] or ""),
                        "turn_id": str(row["turn_id"] or ""),
                        "input_tokens": int(row["input_tokens"] or 0),
                        "output_tokens": int(row["output_tokens"] or 0),
                        "thinking_tokens": int(row["thinking_tokens"] or 0),
                        "cache_hit": row["prompt_cache_hit_tokens"],
                        "cache_miss": row["prompt_cache_miss_tokens"],
                        "cost_usd": row["valuation_cost_usd"],
                        "pricing_revision": str(row["pricing_revision"] or ""),
                        "compact": int(row["compact"] or 0),
                        "retry_count": int(row["retry_count"] or 0),
                        "token_source": str(row["token_source"] or "unknown"),
                        "created_at": str(row["created_at"] or ""),
                    }
                    for row in page
                ],
            )
            last_created_at = str(page[-1]["created_at"] or "")
            last_request_id = str(page[-1]["provider_request_id"] or "")
        # The completion marker is written even for a Session that has no
        # Provider calls yet, so later receipts fold incrementally instead of
        # rescanning an empty history.
        from orchestrator.her_v2 import session_stats as _session_stats

        now = _utc_now()
        connection.execute(
            """
            INSERT INTO her_session_stats(
                session_id, projection_version, backfilled_at, updated_at
            ) VALUES (?, ?, ?, ?)
            ON CONFLICT(session_id) DO UPDATE SET
                backfilled_at = excluded.backfilled_at,
                updated_at = excluded.updated_at
            """,
            (
                str(session_id),
                int(_session_stats.PROJECTION_VERSION),
                now,
                now,
            ),
        )

    def verify_session_stats(self, session_id: str) -> dict[str, Any]:
        """Compare the derived projection with its canonical source.

        The fold is transactional, so a mismatch means an out-of-band write or a
        bug; either way ``rebuild_session_stats`` restores the projection.  The
        comparison covers every counter the projection publishes, the money it
        publishes, the per-Provider rows, the pricing revisions and the context
        measurement, so a drifted field is named instead of being averaged away.
        """

        from orchestrator.her_v2 import session_stats as _session_stats

        counters = _session_stats.COUNTER_FIELDS
        aggregate_sql = """
            SELECT requests.provider AS provider,
                   requests.model AS model,
                   COUNT(*) AS provider_requests,
                   COALESCE(SUM(requests.input_tokens), 0) AS input_tokens,
                   COALESCE(SUM(requests.output_tokens), 0) AS output_tokens,
                   COALESCE(SUM(requests.thinking_tokens), 0) AS thinking_tokens,
                   COALESCE(SUM(requests.prompt_cache_hit_tokens), 0)
                       AS prompt_cache_hit_tokens,
                   COALESCE(SUM(requests.prompt_cache_miss_tokens), 0)
                       AS prompt_cache_miss_tokens,
                   COALESCE(SUM(CASE
                       WHEN requests.prompt_cache_hit_tokens IS NULL
                         OR requests.prompt_cache_miss_tokens IS NULL
                       THEN 1 ELSE 0 END), 0) AS cache_unknown_requests,
                   COALESCE(SUM(CASE
                       WHEN requests.prompt_cache_hit_tokens IS NULL
                         OR requests.prompt_cache_miss_tokens IS NULL
                       THEN 0 ELSE 1 END), 0) AS cache_observed_requests,
                   COALESCE(SUM(CASE WHEN valuations.cost_usd IS NULL
                       THEN 1 ELSE 0 END), 0) AS cost_unknown_requests,
                   COALESCE(SUM(CASE WHEN valuations.cost_usd IS NULL
                       THEN 0 ELSE 1 END), 0) AS cost_known_requests,
                   SUM(valuations.cost_usd) AS cost_sum,
                   COALESCE(SUM(requests.compact), 0) AS compact_requests,
                   COALESCE(SUM(requests.retry_count), 0) AS retry_count
            FROM her_provider_requests AS requests
            LEFT JOIN her_provider_request_valuations AS valuations
              ON valuations.provider_request_id = requests.provider_request_id
             AND valuations.pricing_revision = requests.pricing_revision
            WHERE requests.session_id = ?
            """

        def canonical_values(row: Mapping[str, Any] | None) -> dict[str, Any]:
            if row is None:
                return {name: 0 for name in counters} | {"cost_usd": None}
            values = {name: int(row[name] or 0) for name in counters if name in row.keys()}
            requests = int(row["provider_requests"] or 0)
            unknown = int(row["cost_unknown_requests"] or 0)
            cost_sum = row["cost_sum"]
            values["cost_usd"] = (
                None
                if not requests or unknown or cost_sum is None
                else round(float(cost_sum), 6)
            )
            return values

        def compare(left: Mapping[str, Any], right: Mapping[str, Any]) -> list[str]:
            names = [
                name
                for name in counters
                if int(left.get(name) or 0) != int(right.get(name) or 0)
            ]
            left_cost = left.get("cost_usd")
            right_cost = right.get("cost_usd")
            if left_cost is None or right_cost is None:
                if (left_cost is None) != (right_cost is None):
                    names.append("cost_usd")
            elif round(float(left_cost), 6) != round(float(right_cost), 6):
                names.append("cost_usd")
            return names

        with self._lock, self._connect() as connection:
            canonical_row = connection.execute(
                aggregate_sql, (str(session_id),)
            ).fetchone()
            canonical_provider_rows = connection.execute(
                aggregate_sql + " GROUP BY requests.provider, requests.model",
                (str(session_id),),
            ).fetchall()
            revision_rows = connection.execute(
                """
                SELECT DISTINCT NULLIF(requests.pricing_revision, '')
                    AS pricing_revision
                FROM her_provider_requests AS requests
                WHERE requests.session_id = ?
                """,
                (str(session_id),),
            ).fetchall()
            latest_measurement = connection.execute(
                """
                SELECT turn_id, provider_request_id, input_tokens
                FROM her_provider_requests
                WHERE session_id = ? AND input_tokens > 0
                ORDER BY created_at DESC, provider_request_id DESC
                LIMIT 1
                """,
                (str(session_id),),
            ).fetchone()
            projected_row = connection.execute(
                "SELECT * FROM her_session_stats WHERE session_id = ?",
                (str(session_id),),
            ).fetchone()
            projected_provider_rows = connection.execute(
                """
                SELECT * FROM her_session_provider_stats
                WHERE session_id = ? ORDER BY provider, model
                """,
                (str(session_id),),
            ).fetchall()
            projected_context_request_id = (
                str(projected_row["context_provider_request_id"] or "")
                if projected_row is not None
                else ""
            )
            observation_row = None
            if projected_context_request_id:
                observation_row = connection.execute(
                    """
                    SELECT provider_request_id, turn_id, boundary_seq
                    FROM her_context_observations
                    WHERE session_id = ? AND provider_request_id = ?
                    """,
                    (str(session_id), projected_context_request_id),
                ).fetchone()

        canonical = canonical_values(canonical_row)
        projected = _session_stats.totals_from_row(projected_row)
        mismatched = compare(canonical, projected)

        canonical_by_key = {
            (str(row["provider"] or ""), str(row["model"] or "")): canonical_values(row)
            for row in canonical_provider_rows
        }
        projected_by_key = {
            (str(row["provider"] or ""), str(row["model"] or "")): (
                _session_stats.totals_from_row(row)
            )
            for row in projected_provider_rows
        }
        mismatched_providers: list[str] = []
        provider_details: dict[str, list[str]] = {}
        for key in sorted(set(canonical_by_key) | set(projected_by_key)):
            fields = compare(
                canonical_by_key.get(key, {name: 0 for name in counters} | {"cost_usd": None}),
                projected_by_key.get(key, {}),
            )
            if fields:
                label = f"{key[0]}/{key[1]}"
                mismatched_providers.append(label)
                provider_details[label] = fields

        canonical_revisions = sorted(
            str(row["pricing_revision"]) for row in revision_rows if row["pricing_revision"]
        )
        projected_revisions = list(projected.get("pricing_revisions") or [])
        revisions_match = canonical_revisions == projected_revisions

        expected_tokens = int(latest_measurement["input_tokens"] or 0) if latest_measurement else 0
        expected_turn = str(latest_measurement["turn_id"] or "") if latest_measurement else ""
        projected_tokens = int(projected_row["context_tokens"] or 0) if projected_row is not None else 0
        projected_turn = (
            str(projected_row["context_turn_id"] or "") if projected_row is not None else ""
        )
        context_match = expected_tokens == projected_tokens and expected_turn == projected_turn
        if not context_match:
            mismatched.append("context_tokens" if expected_tokens != projected_tokens else "context_turn_id")
        expected_request_id = (
            str(latest_measurement["provider_request_id"] or "")
            if latest_measurement is not None
            else ""
        )
        # The split may only come from the request that produced the measured
        # total.  A link naming another request, or naming an observation this
        # store does not hold for the projected Turn, is drift and is named here
        # instead of being averaged away by a later rebuild.
        link_match = (
            not expected_request_id and not projected_context_request_id
        ) or (expected_request_id == projected_context_request_id)
        if not link_match:
            mismatched.append("context_provider_request_id")
        observation_matches_link = observation_row is None or (
            str(observation_row["provider_request_id"] or "")
            == projected_context_request_id
            and str(observation_row["turn_id"] or "") == projected_turn
        )
        if not observation_matches_link:
            mismatched.append("context_observation")
        components_linked = bool(observation_row is not None and observation_matches_link)

        return {
            "session_id": str(session_id),
            "consistent": not mismatched and not mismatched_providers and revisions_match,
            "mismatched_fields": mismatched,
            "mismatched_providers": mismatched_providers,
            "mismatched_provider_fields": provider_details,
            "pricing_revisions_match": revisions_match,
            "canonical": canonical,
            "projected": projected,
            "context": {
                "consistent": context_match and link_match and observation_matches_link,
                "canonical_tokens": expected_tokens,
                "canonical_turn_id": expected_turn,
                "canonical_provider_request_id": expected_request_id,
                "projected_tokens": projected_tokens,
                "projected_turn_id": projected_turn,
                "projected_provider_request_id": projected_context_request_id,
                "observation_present": observation_row is not None,
                "components_linked": components_linked,
            },
        }

    def compare_wip_shadow(
        self,
        *,
        session_id: str,
        turn_id: str,
        wip_event_ids: list[str],
    ) -> dict[str, Any]:
        with self._transaction() as connection:
            # The turn filter belongs in SQL: a long-lived Session can hold
            # tens of megabytes of unrelated runtime payloads, and loading
            # them only to discard them by turn_id has already exhausted
            # memory during a live turn.  Stream the three small projections
            # of the requested turn instead of materialising the history.
            canonical_ids = set()
            rows = connection.execute(
                """
                SELECT
                    json_extract(payload_json, '$.external_event_id')
                        AS external_event_id,
                    json_extract(payload_json, '$.event') AS event,
                    json_extract(payload_json, '$.stage') AS stage
                FROM her_session_events
                WHERE session_id = ?
                  AND kind LIKE 'runtime_%'
                  AND json_extract(payload_json, '$.turn_id') = ?
                """,
                (session_id, turn_id),
            )
            for row in rows:
                # WIP deliberately omits request_received to prevent recursive
                # prompt growth, so parity compares only its declared shadow
                # projection surface.
                if str(row["event"] or "") == "request_received":
                    continue
                if str(row["stage"] or "") == "wip_journal":
                    continue
                canonical_ids.add(str(row["external_event_id"] or ""))
            canonical_ids.discard("")
            shadow_ids = {str(value) for value in wip_event_ids if str(value)}
            missing = sorted(canonical_ids - shadow_ids)
            extra = sorted(shadow_ids - canonical_ids)
            result = {
                "turn_id": turn_id,
                "canonical_event_count": len(canonical_ids),
                "wip_event_count": len(shadow_ids),
                "missing_from_wip_count": len(missing),
                "missing_from_wip": missing,
                "extra_in_wip_count": len(extra),
                "extra_in_wip": extra,
                "parity": not missing and not extra,
                "authority_phase": "canonical_primary_wip_shadow",
            }
            self._next_event(
                connection,
                session_id=session_id,
                event_id=f"{turn_id}:wip-shadow-compared",
                kind="wip_shadow_compared",
                payload=result,
            )
            return result

    def _commit_settled_checkpoint(
        self,
        connection: sqlite3.Connection,
        *,
        session_id: str,
        turn_id: str,
    ) -> dict[str, Any]:
        session = connection.execute(
            "SELECT * FROM her_sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
        turn = connection.execute(
            "SELECT * FROM her_turns WHERE session_id = ? AND turn_id = ?",
            (session_id, turn_id),
        ).fetchone()
        recovery = connection.execute(
            """
            SELECT * FROM her_active_turn_recovery
            WHERE session_id = ? AND turn_id = ?
            """,
            (session_id, turn_id),
        ).fetchone()
        if session is None or turn is None:
            raise HerSessionStoreError(
                "unknown_turn", "Cannot checkpoint an unknown HER turn."
            )
        recent = connection.execute(
            """
            SELECT sequence, turn_id, user_message, assistant_text,
                   routing_revision, status
            FROM her_turns
            WHERE session_id = ? AND status = 'completed'
            ORDER BY sequence DESC
            """,
            (session_id,),
        ).fetchall()
        recovery_state = self._recovery_dict(recovery) or {}
        payload = {
            "format": "her-settled-session-checkpoint-v1",
            "session_id": session_id,
            "settled_through_turn_id": turn_id,
            "source_request_id": str(turn["request_id"] or ""),
            "settled_through_turn_sequence": int(turn["sequence"]),
            "state_version": int(session["state_version"]),
            "pcm_revision": int(session["pcm_revision"]),
            "resource_revision": int(session["resource_revision"]),
            "pcm_digest": str(session["pcm_digest"]),
            "resource_digest": str(session["resource_digest"]),
            "routing_revision": int(turn["routing_revision"] or 0),
            "capability_revision": int(turn["capability_revision"] or 0),
            "pricing_revision": str(turn["pricing_revision"] or "unknown"),
            "route_snapshot": _object(turn["route_snapshot_json"]),
            "provider_context_generation": int(
                session["provider_context_generation"] or 0
            ),
            "strategy": recovery_state.get("strategy") or {},
            "plan": recovery_state.get("plan") or {},
            "tool_receipts": recovery_state.get("tool_receipts") or [],
            "side_effects": recovery_state.get("side_effects") or [],
            "remaining_work": {},
            "recent_settled_exchanges": [
                {
                    "sequence": int(item["sequence"]),
                    "turn_id": str(item["turn_id"]),
                    "user": str(item["user_message"] or ""),
                    "assistant": str(item["assistant_text"] or ""),
                    "routing_revision": int(item["routing_revision"] or 0),
                }
                for item in reversed(recent)
            ],
            "limitations": [
                "Contains settled, externally observable work only.",
                "Provider hidden reasoning and process-local SDK state are absent.",
                "Tool outputs are represented by durable evidence receipts and hashes.",
            ],
        }
        digest = _digest(payload)
        now = _utc_now()
        existing = connection.execute(
            "SELECT created_at FROM her_settled_checkpoints WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        created_at = str(existing["created_at"]) if existing is not None else now
        connection.execute(
            """
            INSERT INTO her_settled_checkpoints(
                session_id, checkpoint_version, settled_through_turn_id,
                settled_through_turn_sequence, routing_revision,
                provider_context_generation, payload_json, payload_digest,
                created_at, updated_at
            ) VALUES (?, 1, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(session_id) DO UPDATE SET
                checkpoint_version = excluded.checkpoint_version,
                settled_through_turn_id = excluded.settled_through_turn_id,
                settled_through_turn_sequence = excluded.settled_through_turn_sequence,
                routing_revision = excluded.routing_revision,
                provider_context_generation = excluded.provider_context_generation,
                payload_json = excluded.payload_json,
                payload_digest = excluded.payload_digest,
                updated_at = excluded.updated_at
            """,
            (
                session_id,
                turn_id,
                int(turn["sequence"]),
                int(turn["routing_revision"] or 0),
                int(session["provider_context_generation"] or 0),
                _json(payload),
                digest,
                created_at,
                now,
            ),
        )
        self._next_event(
            connection,
            session_id=session_id,
            event_id=f"{turn_id}:settled-checkpoint",
            kind="settled_checkpoint_committed",
            payload={
                "turn_id": turn_id,
                "payload_digest": digest,
                "routing_revision": int(turn["routing_revision"] or 0),
            },
        )
        return payload

    @staticmethod
    def _apply_pcm_operations(
        current: Mapping[str, Any], operations: list[Mapping[str, Any]]
    ) -> dict[str, Any]:
        updated = {str(key): dict(value) for key, value in current.items()}
        for operation in operations:
            kind = str(operation.get("op") or "")
            key = str(operation.get("key") or "")
            if not key or kind not in {"upsert", "remove"}:
                raise HerSessionStoreError(
                    "invalid_pcm_delta", "PCM delta contains an invalid operation."
                )
            if kind == "remove":
                updated.pop(key, None)
                continue
            section = operation.get("section")
            if not isinstance(section, Mapping) or str(section.get("key") or "") != key:
                raise HerSessionStoreError(
                    "invalid_pcm_delta",
                    "PCM upsert must contain its exact keyed section.",
                )
            updated[key] = dict(section)
        return updated

    def append_turn(
        self,
        *,
        session_id: str,
        instance_id: str,
        agent_id: str,
        owner_id: str,
        hashi_conversation_id: str,
        context_generation: int,
        workzone_identity: str,
        epoch: int,
        expected_state_version: int,
        expected_canonical_sequence: int,
        pcm_base_revision: int,
        pcm_target_revision: int,
        pcm_operations: list[Mapping[str, Any]],
        pcm_target_digest: str,
        resource_base_revision: int,
        resource_target_revision: int,
        resource_additions: list[Mapping[str, Any]],
        resource_revocations: list[str],
        resource_target_digest: str,
        turn_id: str,
        request_id: str,
        message_id: str,
        idempotency_key: str,
        user_message: str,
        conversation_at: str = "",
        turn_resource_keys: Sequence[str] = (),
        execution_owner_id: str = "",
        execution_owner_pid: int = 0,
        execution_owner_started_at: str = "",
    ) -> dict[str, Any]:
        now = _utc_now()
        current_turn_resource_keys = _turn_resource_keys(turn_resource_keys)
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT * FROM her_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if row is None:
                raise HerSessionStoreError("unknown_session", "HER session is unknown.")
            self._assert_binding(
                row,
                instance_id=instance_id,
                agent_id=agent_id,
                owner_id=owner_id,
                hashi_conversation_id=hashi_conversation_id,
                context_generation=context_generation,
                workzone_identity=workzone_identity,
            )
            duplicate = connection.execute(
                """
                SELECT * FROM her_turns
                WHERE session_id = ? AND idempotency_key = ?
                """,
                (session_id, idempotency_key),
            ).fetchone()
            if duplicate is not None:
                if (
                    str(duplicate["message_id"]) != message_id
                    or str(duplicate["user_message"]) != user_message
                    or sorted(
                        _resource_map(_array(duplicate["resource_refs_json"]))
                    )
                    != current_turn_resource_keys
                ):
                    raise HerSessionStoreError(
                        "duplicate_message_conflict",
                        "Idempotency key was already accepted with different content.",
                    )
                return {
                    "session": self._session_dict(row),
                    "turn": self._turn_dict(duplicate),
                    "duplicate": True,
                }
            if str(row["status"]) != "open":
                raise HerSessionStoreError(
                    "session_closed", "HER session is not open for new turns."
                )
            if int(row["epoch"]) != int(epoch):
                raise HerSessionStoreError(
                    "stale_session_epoch", "HER session epoch is stale."
                )
            if int(row["state_version"]) != int(expected_state_version):
                raise HerSessionStoreError(
                    "state_version_conflict", "HER session state version changed."
                )
            if int(row["canonical_sequence"]) != int(expected_canonical_sequence):
                raise HerSessionStoreError(
                    "sequence_gap", "HER canonical session sequence changed."
                )
            if int(row["pcm_revision"]) != int(pcm_base_revision):
                raise HerSessionStoreError(
                    "pcm_revision_conflict", "HER PCM base revision changed."
                )
            if int(pcm_target_revision) != int(pcm_base_revision) + 1:
                raise HerSessionStoreError(
                    "pcm_revision_conflict",
                    "HER PCM target revision must advance once.",
                )
            if int(row["resource_revision"]) != int(resource_base_revision):
                raise HerSessionStoreError(
                    "resource_revision_conflict", "HER resource base revision changed."
                )
            if int(resource_target_revision) != int(resource_base_revision) + 1:
                raise HerSessionStoreError(
                    "resource_revision_conflict",
                    "HER resource target revision must advance once.",
                )
            active = connection.execute(
                """
                SELECT turn_id FROM her_turns
                WHERE session_id = ? AND status = 'active' LIMIT 1
                """,
                (session_id,),
            ).fetchone()
            if active is not None:
                raise HerSessionStoreError(
                    "turn_already_active", "HER session already has an active turn."
                )

            pcm = self._apply_pcm_operations(_object(row["pcm_json"]), pcm_operations)
            pcm_digest = _digest(pcm)
            if str(pcm_target_digest or "") != pcm_digest:
                raise HerSessionStoreError(
                    "pcm_digest_conflict",
                    "HER PCM target digest does not match its delta.",
                )
            current_resources = _object(row["resources_json"])
            resource_map = _resource_map(
                list(current_resources.get("attachments") or [])
            )
            additions = _resource_map(resource_additions)
            revocations = {str(item) for item in resource_revocations}
            if revocations - set(resource_map):
                raise HerSessionStoreError(
                    "invalid_resource_delta",
                    "Resource delta revokes an attachment that is not materialised.",
                )
            if revocations & set(additions):
                raise HerSessionStoreError(
                    "invalid_resource_delta",
                    "Resource delta cannot add and revoke the same attachment.",
                )
            resource_map.update(additions)
            for key in revocations:
                resource_map.pop(key, None)
            missing_turn_resources = set(current_turn_resource_keys) - set(
                resource_map
            )
            if missing_turn_resources:
                raise HerSessionStoreError(
                    "invalid_turn_resources",
                    "HER Turn references an attachment outside its materialised resource state.",
                )
            turn_resources = [
                resource_map[key] for key in current_turn_resource_keys
            ]
            attachments = [resource_map[key] for key in sorted(resource_map)]
            if str(resource_target_digest or "") != _digest(resource_map):
                raise HerSessionStoreError(
                    "resource_digest_conflict",
                    "HER resource digest does not match its attachment state.",
                )
            resources = {
                "attachments": attachments,
                "digest": str(resource_target_digest),
            }
            authority_digest = _digest(
                {
                    "pcm_digest": pcm_digest,
                    "resource_digest": str(resource_target_digest),
                }
            )
            next_turn_row = connection.execute(
                "SELECT COALESCE(MAX(sequence), 0) + 1 AS value FROM her_turns WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            turn_sequence = int(next_turn_row["value"])
            state_version = int(row["state_version"]) + 1
            connection.execute(
                """
                INSERT INTO her_turns(
                    session_id, turn_id, request_id, message_id,
                    idempotency_key, sequence, pcm_revision, resource_revision,
                    authority_digest, user_message, resource_refs_json,
                    execution_owner_id,
                    execution_owner_pid, execution_owner_started_at,
                    execution_lease_updated_at, status, accepted_at, conversation_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)
                """,
                (
                    session_id,
                    turn_id,
                    request_id,
                    message_id,
                    idempotency_key,
                    turn_sequence,
                    int(pcm_target_revision),
                    int(resource_target_revision),
                    authority_digest,
                    user_message,
                    _json(turn_resources),
                    str(execution_owner_id),
                    max(0, int(execution_owner_pid or 0)),
                    str(execution_owner_started_at),
                    now,
                    now,
                    str(conversation_at or ""),
                ),
            )
            connection.execute(
                """
                INSERT INTO her_active_turn_recovery(
                    session_id, turn_id, status, current_stage,
                    remaining_work_json, safe_to_resume, created_at, updated_at
                ) VALUES (?, ?, 'active', 'initial', ?, 1, ?, ?)
                """,
                (
                    session_id,
                    turn_id,
                    _json({"goal": user_message, "status": "accepted"}),
                    now,
                    now,
                ),
            )
            connection.execute(
                """
                UPDATE her_sessions
                SET state_version = ?, pcm_revision = ?, resource_revision = ?,
                    pcm_digest = ?, resource_digest = ?, pcm_json = ?,
                    resources_json = ?, last_turn_id = ?, updated_at = ?
                WHERE session_id = ?
                """,
                (
                    state_version,
                    int(pcm_target_revision),
                    int(resource_target_revision),
                    pcm_digest,
                    str(resource_target_digest),
                    _json(pcm),
                    _json(dict(resources)),
                    turn_id,
                    now,
                    session_id,
                ),
            )
            sequence = self._next_event(
                connection,
                session_id=session_id,
                event_id=f"{turn_id}:accepted",
                kind="turn_accepted",
                payload={
                    "turn_id": turn_id,
                    "message_id": message_id,
                    "state_version": state_version,
                    "pcm_revision": int(pcm_target_revision),
                    "resource_revision": int(resource_target_revision),
                    "pcm_digest": pcm_digest,
                    "resource_digest": str(resource_target_digest),
                    "pcm_operation_count": len(pcm_operations),
                    "resource_addition_count": len(additions),
                    "resource_revocation_count": len(revocations),
                    "turn_resource_count": len(turn_resources),
                },
            )
            session_row = connection.execute(
                "SELECT * FROM her_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            turn_row = connection.execute(
                "SELECT * FROM her_turns WHERE session_id = ? AND turn_id = ?",
                (session_id, turn_id),
            ).fetchone()
            return {
                "session": self._session_dict(session_row),
                "turn": self._turn_dict(turn_row),
                "duplicate": False,
                "canonical_sequence": sequence,
            }

    def complete_turn(
        self,
        *,
        session_id: str,
        turn_id: str,
        assistant_text: str,
        error_text: str = "",
        execution_owner_id: str = "",
    ) -> dict[str, Any]:
        now = _utc_now()
        with self._transaction() as connection:
            turn = connection.execute(
                "SELECT * FROM her_turns WHERE session_id = ? AND turn_id = ?",
                (session_id, turn_id),
            ).fetchone()
            if turn is None:
                raise HerSessionStoreError("unknown_turn", "HER turn is unknown.")
            self._assert_execution_owner(dict(turn), execution_owner_id)
            recovery = connection.execute(
                """
                SELECT * FROM her_active_turn_recovery
                WHERE session_id = ? AND turn_id = ?
                """,
                (session_id, turn_id),
            ).fetchone()
            effects = _array(recovery["side_effects_json"]) if recovery else []
            unresolved = self._unresolved_side_effects(effects)
            turn_status = str(turn["status"])
            if turn_status in {"completed", "cancelled", "steered"}:
                return self._turn_dict(turn) or {}
            if turn_status == "failed":
                same_execution_repair = bool(
                    str(turn["execution_owner_id"] or "")
                    and str(turn["execution_owner_id"] or "")
                    == str(execution_owner_id or "")
                    and recovery is not None
                    and str(recovery["recovery_disposition"] or "")
                    in {"UNKNOWN_SIDE_EFFECT", "FAILED_SAFE_REPLAY_REQUIRED", ""}
                    and not unresolved
                )
                if not same_execution_repair:
                    return self._turn_dict(turn) or {}
            current_unresolved = [
                item
                for item in unresolved
                if not str(item.get("inherited_from_turn_id") or "")
            ]
            effective_error = str(error_text or "")
            if current_unresolved and not effective_error:
                effective_error = (
                    "HER turn reported completion while non-read-only tool side "
                    "effects remained unresolved."
                )
            if not effective_error:
                for effect in effects:
                    if (
                        effect.get("state") in {"pending", "unknown"}
                        and str(effect.get("inherited_from_turn_id") or "")
                    ):
                        effect["state"] = "reconciled"
                        effect["reconciled_by_turn_id"] = turn_id
                unresolved = self._unresolved_side_effects(effects)
            status = "failed" if effective_error else "completed"
            remaining_work = _object(
                recovery["remaining_work_json"] if recovery is not None else "{}"
            )
            remaining_work.update(
                {
                    "status": "failed" if effective_error else "completed",
                    "error": effective_error,
                    "unresolved_side_effects": unresolved,
                }
            )
            connection.execute(
                """
                UPDATE her_turns
                SET assistant_text = ?, error_text = ?, status = ?, completed_at = ?
                WHERE session_id = ? AND turn_id = ?
                """,
                (
                    assistant_text,
                    effective_error or None,
                    status,
                    now,
                    session_id,
                    turn_id,
                ),
            )
            row = connection.execute(
                "SELECT state_version FROM her_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            state_version = int(row["state_version"]) + 1
            connection.execute(
                "UPDATE her_sessions SET state_version = ?, updated_at = ? WHERE session_id = ?",
                (state_version, now, session_id),
            )
            self._next_event(
                connection,
                session_id=session_id,
                event_id=f"{turn_id}:{status}",
                kind=f"turn_{status}",
                payload={
                    "turn_id": turn_id,
                    "state_version": state_version,
                    "has_error": bool(effective_error),
                    "unresolved_side_effect_count": len(unresolved),
                },
            )
            recovery_status = "terminated" if effective_error else "settled"
            disposition = (
                "UNKNOWN_SIDE_EFFECT"
                if unresolved
                else ("terminal_error" if effective_error else "settled")
            )
            connection.execute(
                """
                UPDATE her_active_turn_recovery
                SET status = ?, side_effects_json = ?, remaining_work_json = ?,
                    safe_to_resume = ?, recovery_disposition = ?, updated_at = ?
                WHERE session_id = ? AND turn_id = ?
                """,
                (
                    recovery_status,
                    _json(self._recovery_side_effects(effects)),
                    _json(remaining_work),
                    0 if unresolved else 1,
                    disposition,
                    now,
                    session_id,
                    turn_id,
                ),
            )
            if not effective_error:
                self._commit_settled_checkpoint(
                    connection, session_id=session_id, turn_id=turn_id
                )
                self._archive_recovery_ancestors(
                    connection,
                    session_id=session_id,
                    turn_id=turn_id,
                    now=now,
                )
            updated = connection.execute(
                "SELECT * FROM her_turns WHERE session_id = ? AND turn_id = ?",
                (session_id, turn_id),
            ).fetchone()
            return self._turn_dict(updated) or {}

    def cancel_turn(
        self,
        *,
        session_id: str,
        turn_id: str,
        reason: str,
        execution_owner_id: str = "",
        _terminal_status: str = "cancelled",
    ) -> dict[str, Any]:
        """Close an interrupted Turn without closing its durable session."""

        if _terminal_status not in {"cancelled", "steered"}:
            raise ValueError("_terminal_status must be cancelled or steered")

        now = _utc_now()
        with self._transaction() as connection:
            turn = connection.execute(
                "SELECT * FROM her_turns WHERE session_id = ? AND turn_id = ?",
                (session_id, turn_id),
            ).fetchone()
            if turn is None:
                raise HerSessionStoreError("unknown_turn", "HER turn is unknown.")
            self._assert_execution_owner(dict(turn), execution_owner_id)
            if str(turn["status"]) in {
                "completed", "failed", "cancelled", "steered"
            }:
                return self._turn_dict(turn) or {}
            clean_reason = str(reason or f"HER turn was {_terminal_status}.")
            recovery = connection.execute(
                """
                SELECT * FROM her_active_turn_recovery
                WHERE session_id = ? AND turn_id = ?
                """,
                (session_id, turn_id),
            ).fetchone()
            effects = _array(recovery["side_effects_json"]) if recovery else []
            unresolved = self._unresolved_side_effects(effects)
            remaining_work = _object(
                recovery["remaining_work_json"] if recovery is not None else "{}"
            )
            remaining_work.update(
                {
                    "status": _terminal_status,
                    "reason": clean_reason,
                    "unresolved_side_effects": unresolved,
                }
            )
            connection.execute(
                """
                UPDATE her_turns
                SET assistant_text = '', error_text = ?, status = ?,
                    completed_at = ?
                WHERE session_id = ? AND turn_id = ?
                """,
                (clean_reason, _terminal_status, now, session_id, turn_id),
            )
            row = connection.execute(
                "SELECT state_version FROM her_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            state_version = int(row["state_version"]) + 1
            connection.execute(
                "UPDATE her_sessions SET state_version = ?, updated_at = ? WHERE session_id = ?",
                (state_version, now, session_id),
            )
            self._next_event(
                connection,
                session_id=session_id,
                event_id=f"{turn_id}:{_terminal_status}",
                kind=f"turn_{_terminal_status}",
                payload={
                    "turn_id": turn_id,
                    "state_version": state_version,
                    "reason": clean_reason,
                    "unresolved_side_effect_count": len(unresolved),
                },
            )
            disposition = (
                "UNKNOWN_SIDE_EFFECT" if unresolved else _terminal_status
            )
            connection.execute(
                """
                UPDATE her_active_turn_recovery
                SET status = 'terminated', remaining_work_json = ?,
                    safe_to_resume = ?, recovery_disposition = ?, updated_at = ?
                WHERE session_id = ? AND turn_id = ?
                """,
                (
                    _json(remaining_work),
                    0 if unresolved else 1,
                    disposition,
                    now,
                    session_id,
                    turn_id,
                ),
            )
            if _terminal_status == "cancelled" and not unresolved:
                self._archive_recovery_ancestors(
                    connection,
                    session_id=session_id,
                    turn_id=turn_id,
                    now=now,
                )
            updated = connection.execute(
                "SELECT * FROM her_turns WHERE session_id = ? AND turn_id = ?",
                (session_id, turn_id),
            ).fetchone()
            return self._turn_dict(updated) or {}

    def steer_turn(
        self,
        *,
        session_id: str,
        turn_id: str,
        reason: str,
        execution_owner_id: str = "",
    ) -> dict[str, Any]:
        """End one Turn for /steer while retaining its canonical continuation."""

        return self.cancel_turn(
            session_id=session_id,
            turn_id=turn_id,
            reason=reason,
            execution_owner_id=execution_owner_id,
            _terminal_status="steered",
        )

    def reconcile_interrupted_turns(
        self,
        *,
        claimant_owner_id: str = "",
        process_is_alive: Any | None = None,
    ) -> tuple[dict[str, Any], ...]:
        """Fail and return turns whose recorded Worker is confirmed terminated.

        A caller without ``claimant_owner_id`` is an explicit offline/legacy
        reconciliation and retains the historical force behavior.  Runtime
        candidates always supply their owner and therefore fail closed for
        legacy or indeterminate ownership.
        """

        with self._transaction() as connection:
            rows = connection.execute(
                """
                SELECT session_id, turn_id, request_id, execution_owner_id,
                       execution_owner_pid, execution_lease_updated_at
                FROM her_turns WHERE status = 'active'
                """
            ).fetchall()
            reconciled: list[dict[str, Any]] = []
            for row in rows:
                session_id = str(row["session_id"])
                turn_id = str(row["turn_id"])
                recorded_owner = str(row["execution_owner_id"] or "")
                if claimant_owner_id:
                    if not recorded_owner or recorded_owner == claimant_owner_id:
                        continue
                    checker = process_is_alive or self._process_is_alive
                    if checker(int(row["execution_owner_pid"] or 0)):
                        continue
                now = _utc_now()
                recovery = connection.execute(
                    """
                    SELECT * FROM her_active_turn_recovery
                    WHERE session_id = ? AND turn_id = ?
                    """,
                    (session_id, turn_id),
                ).fetchone()
                if recovery is None:
                    # A pre-control-plane active Turn has no canonical tool
                    # boundary.  Treat that absence as unknown rather than
                    # falsely asserting that replay is safe; the WIP shadow
                    # remains available for operator investigation.
                    legacy_unknown = {
                        "operation_id": f"legacy-precanonical:{turn_id}",
                        "tool_call_id": "",
                        "tool_name": "legacy_wip_recovery_boundary",
                        "arguments_sha256": "",
                        "state": "unknown",
                        "reason": "active Turn predates canonical recovery projection",
                    }
                    connection.execute(
                        """
                        INSERT INTO her_active_turn_recovery(
                            session_id, turn_id, status, current_stage,
                            side_effects_json, remaining_work_json,
                            safe_to_resume, created_at, updated_at
                        ) VALUES (?, ?, 'active', 'legacy_unknown', ?, ?, 0, ?, ?)
                        """,
                        (
                            session_id,
                            turn_id,
                            _json([legacy_unknown]),
                            _json(
                                {
                                    "status": "legacy_active_turn",
                                    "requires_wip_investigation": True,
                                }
                            ),
                            now,
                            now,
                        ),
                    )
                    recovery = connection.execute(
                        """
                        SELECT * FROM her_active_turn_recovery
                        WHERE session_id = ? AND turn_id = ?
                        """,
                        (session_id, turn_id),
                    ).fetchone()
                effects = _array(recovery["side_effects_json"]) if recovery else []
                unresolved = self._unresolved_side_effects(effects)
                disposition = (
                    "UNKNOWN_SIDE_EFFECT"
                    if unresolved
                    else "FAILED_SAFE_REPLAY_REQUIRED"
                )
                reason = (
                    "HER process replacement interrupted the active turn with "
                    "an unresolved non-idempotent tool intent; side effects are unknown."
                    if unresolved
                    else "HER process replacement interrupted the active turn; the "
                    "canonical recovery state was retained for truthful replay."
                )
                connection.execute(
                    """
                    UPDATE her_turns
                    SET status = 'failed', error_text = ?, completed_at = ?
                    WHERE session_id = ? AND turn_id = ?
                    """,
                    (
                        reason,
                        now,
                        session_id,
                        turn_id,
                    ),
                )
                current = connection.execute(
                    "SELECT state_version FROM her_sessions WHERE session_id = ?",
                    (session_id,),
                ).fetchone()
                state_version = int(current["state_version"]) + 1
                connection.execute(
                    "UPDATE her_sessions SET state_version = ?, updated_at = ? WHERE session_id = ?",
                    (state_version, now, session_id),
                )
                self._next_event(
                    connection,
                    session_id=session_id,
                    event_id=f"{turn_id}:process-reconciled",
                    kind="turn_recovery_failed_safe",
                    payload={
                        "turn_id": turn_id,
                        "state_version": state_version,
                        "execution_owner_id": recorded_owner,
                        "reconciled_by_owner_id": str(claimant_owner_id or ""),
                        "recovery_disposition": disposition,
                        "unresolved_side_effect_count": len(unresolved),
                        "session_retained": True,
                    },
                )
                connection.execute(
                    """
                    UPDATE her_active_turn_recovery
                    SET status = 'terminated', safe_to_resume = ?,
                        recovery_disposition = ?, remaining_work_json = ?, updated_at = ?
                    WHERE session_id = ? AND turn_id = ?
                    """,
                    (
                        0 if unresolved else 1,
                        disposition,
                        _json(
                            {
                                "status": "interrupted",
                                "reason": reason,
                                "unresolved_side_effects": unresolved,
                            }
                        ),
                        now,
                        session_id,
                        turn_id,
                    ),
                )
                reconciled.append(
                    {
                        "session_id": session_id,
                        "turn_id": turn_id,
                        "request_id": str(row["request_id"] or ""),
                        "execution_owner_id": recorded_owner,
                    }
                )
            return tuple(reconciled)

    def reconcile_interrupted(
        self,
        *,
        claimant_owner_id: str = "",
        process_is_alive: Any | None = None,
    ) -> int:
        """Return the count of unfinished turns reconciled as interrupted."""

        return len(
            self.reconcile_interrupted_turns(
                claimant_owner_id=claimant_owner_id,
                process_is_alive=process_is_alive,
            )
        )

    def close_session(self, session_id: str) -> bool:
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT status FROM her_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if row is None:
                return False
            if str(row["status"]) == "closed":
                return True
            now = _utc_now()
            connection.execute(
                "UPDATE her_sessions SET status = 'closed', updated_at = ? WHERE session_id = ?",
                (now, session_id),
            )
            self._next_event(
                connection,
                session_id=session_id,
                event_id=f"{session_id}:closed",
                kind="session_closed",
                payload={},
            )
            return True
# HASHI-Fingerprint: hfp_712d6826fba547e98b5f10810eee0a25
