"""HAL v0.1 durable store.

A private SQLite file, deliberately separate from the Session database so HAL
data can never collide with production conversation state and so the whole HAL
feature can be removed by deleting one file. Single-process access is expected
(the Workbench API server owns the runtime loop and the rule endpoints); a
module-level lock keeps concurrent requests honest.
"""
from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Mapping, Sequence

from hal.runtime import (
    EXEC_ACTIVE,
    EXEC_FAILED,
    RECEIPT_DISPATCHED,
    RECEIPT_FAILED,
    program_to_json,
)
from orchestrator.automation_events import hal_takeover_round

_LOCK = threading.Lock()
# What ``hal_notices.delivered`` holds when the notice exists but the card
# comment never landed. The prefix is the retry marker: the same row is offered
# again on a later pass until a comment is accepted, so a failed delivery stays
# redeliverable instead of being lost. Shared with the service, which writes it.
NOTICE_PENDING_PREFIX = "not delivered: "
_WAL_PRAGMAS = ("PRAGMA journal_mode=WAL;", "PRAGMA synchronous=NORMAL;")
# Canvas node binding encoded by the Workbench HAL panel. Only the shape is
# trusted here: the Canvas document remains the authority on node existence.
_CANVAS_MIGRATION_KEY = re.compile(r"^canvas:([^:]+):(.+)$", re.DOTALL)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS hal_rules (
    rule_id      TEXT PRIMARY KEY,
    owner_id     TEXT NOT NULL,
    name         TEXT NOT NULL,
    script       TEXT NOT NULL,
    revision     INTEGER NOT NULL DEFAULT 1,
    enabled      INTEGER NOT NULL DEFAULT 0,
    enable_cursor INTEGER,
    wb_enable_cursor INTEGER,
    migration_key TEXT,
    save_id      TEXT,
    canvas_id    TEXT,
    node_id      TEXT,
    node_verified INTEGER NOT NULL DEFAULT 1,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_hal_rules_owner ON hal_rules(owner_id);

-- Canvas ownership and lifecycle for HAL rules. The Canvas is the single
-- source of truth: a rule may only run while its canvas is open and is the
-- owner's active canvas. Closing a canvas stops its rules without destroying
-- them; deleting a canvas removes them explicitly.
CREATE TABLE IF NOT EXISTS hal_canvases (
    owner_id  TEXT NOT NULL,
    canvas_id TEXT NOT NULL,
    state     TEXT NOT NULL DEFAULT 'open',
    active    INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (owner_id, canvas_id)
);
CREATE INDEX IF NOT EXISTS idx_hal_canvases_active
    ON hal_canvases(owner_id, active, state);

CREATE TABLE IF NOT EXISTS hal_workflow_execs (
    exec_id          TEXT PRIMARY KEY,
    owner_id         TEXT NOT NULL,
    rule_id          TEXT NOT NULL,
    rule_revision    INTEGER NOT NULL,
    rule_name        TEXT NOT NULL,
    workflow_index   INTEGER NOT NULL DEFAULT 0,
    stage            INTEGER NOT NULL,
    state            TEXT NOT NULL,
    trigger_event_id TEXT NOT NULL,
    trigger_agent    TEXT,
    trigger_kind     TEXT,
    program_blob     TEXT NOT NULL,
    context_blob     TEXT,
    detail           TEXT,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_hal_exec_rule_event
    ON hal_workflow_execs(rule_id, workflow_index, trigger_event_id);
CREATE INDEX IF NOT EXISTS idx_hal_exec_owner ON hal_workflow_execs(owner_id, created_at);

CREATE TABLE IF NOT EXISTS hal_dispatch_receipts (
    exec_id         TEXT NOT NULL,
    stage           INTEGER NOT NULL,
    idempotency_key TEXT NOT NULL,
    kind            TEXT NOT NULL,
    target          TEXT,
    payload         TEXT NOT NULL,
    state           TEXT NOT NULL,
    detail          TEXT,
    attempts        INTEGER NOT NULL DEFAULT 0,
    next_retry_at   REAL,
    accepted_round  INTEGER,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    PRIMARY KEY (exec_id, stage)
);

CREATE TABLE IF NOT EXISTS hal_exec_events (
    exec_id  TEXT NOT NULL,
    event_id TEXT NOT NULL,
    PRIMARY KEY (exec_id, event_id)
);

CREATE TABLE IF NOT EXISTS hal_feed_cursor (
    owner_id TEXT PRIMARY KEY,
    cursor   INTEGER NOT NULL
);

-- Whiteboard stage-transition cursor. A separate sequence from the Run feed,
-- so neither source can rewind the other.
CREATE TABLE IF NOT EXISTS hal_whiteboard_cursor (
    owner_id TEXT PRIMARY KEY,
    cursor   INTEGER NOT NULL
);

-- Human-facing notices produced by a deliberate stop (circuit breaker, human
-- gate, exhausted round budget). Deduped per (card, revision, kind).
CREATE TABLE IF NOT EXISTS hal_notices (
    notice_id  TEXT PRIMARY KEY,
    owner_id   TEXT NOT NULL,
    card_id    TEXT,
    kind       TEXT NOT NULL,
    detail     TEXT NOT NULL,
    delivered  TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_hal_notices_owner ON hal_notices(owner_id, created_at);

-- Batch ledger (Phase 3b): which cards were already counted into a dispatched
-- batch of one (rule, workflow, stage). Written only after the dispatch was
-- accepted, so a failed dispatch never burns four cards. A card re-entering the
-- stage with a new revision updates its row and counts again.
CREATE TABLE IF NOT EXISTS hal_batch_receipts (
    owner_id       TEXT NOT NULL,
    rule_id        TEXT NOT NULL,
    workflow_index INTEGER NOT NULL,
    stage          TEXT NOT NULL,
    card_id        TEXT NOT NULL,
    revision       INTEGER,
    batch_id       TEXT NOT NULL,
    dispatched_at  TEXT NOT NULL,
    PRIMARY KEY (owner_id, rule_id, workflow_index, stage, card_id)
);
CREATE INDEX IF NOT EXISTS idx_hal_batch_rule
    ON hal_batch_receipts(owner_id, rule_id, workflow_index, stage);

-- Rework round-trip bookkeeping per card (one row per live card HAL has judged).
-- ``baseline`` is the board round this batch started at, so the board's own
-- historical ``round`` stays the audit record while HAL still counts only the
-- trips of the CURRENT unattended stretch. ``escalated`` remembers that the one
-- automatic takeover was already spent, so a second exhaustion stops instead of
-- escalating again.
CREATE TABLE IF NOT EXISTS hal_card_rework (
    owner_id     TEXT NOT NULL,
    card_id      TEXT NOT NULL,
    baseline     INTEGER NOT NULL,
    escalated    INTEGER NOT NULL DEFAULT 0,
    escalated_at TEXT,
    updated_at   TEXT NOT NULL,
    PRIMARY KEY (owner_id, card_id)
);

-- One QUEUED automatic takeover per card. A takeover is committed to
-- hal_card_rework (new baseline + ``escalated``) only once its dispatch was
-- ACCEPTED; until then this row is what lets exactly that execution past the
-- fuse it is trying to relieve. A takeover that is rejected forever leaves no
-- row behind: the one-shot stays unspent and the original fuse stays closed.
CREATE TABLE IF NOT EXISTS hal_card_escalation (
    owner_id   TEXT NOT NULL,
    card_id    TEXT NOT NULL,
    exec_id    TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (owner_id, card_id)
);

-- Which ENTRY of a stage the card currently stands on, per (card, stage).
-- The board emits one transition document per move, and its revision is the
-- identity of that entry. A page can carry "claimed -> working -> claimed" for
-- one card, so the newest entry is recorded BEFORE any of them dispatches: the
-- older claim is then superseded and never orders a second start-work. A plain
-- field edit raises the card revision without a transition, so it never moves
-- this row and the entry it belongs to stays dispatchable.
CREATE TABLE IF NOT EXISTS hal_stage_entries (
    owner_id   TEXT NOT NULL,
    card_id    TEXT NOT NULL,
    stage      TEXT NOT NULL,
    revision   INTEGER NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (owner_id, card_id, stage)
);
"""


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()) + "Z"


class HalStoreError(ValueError):
    pass


class HalStore:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False, timeout=30)
        self._conn.row_factory = sqlite3.Row
        with _LOCK:
            for pragma in _WAL_PRAGMAS:
                self._conn.execute(pragma)
            # Read BEFORE the schema script creates the table: only the single
            # migration that introduces the Canvas registry may pick an active
            # Canvas on the operator's behalf. Doing it on every start would
            # silently reopen a Canvas the operator had closed.
            canvas_registry_existed = bool(
                self._conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='hal_canvases'"
                ).fetchone()
            )
            self._conn.executescript(_SCHEMA)
            self._migrate_exec_dedupe_index()
            self._migrate_rule_enable_cursor()
            self._migrate_rule_migration_key()
            self._migrate_receipt_retry()
            self._migrate_whiteboard_source()
            self._migrate_rule_canvas_binding(adopt_active=not canvas_registry_existed)
            self._migrate_rule_node_verification()
            rule_columns = {row["name"] for row in self._conn.execute("PRAGMA table_info(hal_rules)")}
            if "save_id" not in rule_columns:
                self._conn.execute("ALTER TABLE hal_rules ADD COLUMN save_id TEXT")
            self._conn.commit()

    def _migrate_exec_dedupe_index(self) -> None:
        """Recreate the exec dedupe index with workflow_index.

        v0.1 once shipped the unique index as (rule_id, trigger_event_id); a rule
        with two workflows triggered by the same event would collide and drop one
        execution. Drop the stale single-column index when present and recreate
        the composite one so the two workflows stay distinct.

        Caller must already hold ``_LOCK`` (this runs inside ``__init__``).
        """
        try:
            self._conn.execute("DROP INDEX IF EXISTS idx_hal_exec_rule_event")
        except sqlite3.Error:
            pass
        self._conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_hal_exec_rule_event "
            "ON hal_workflow_execs(rule_id, workflow_index, trigger_event_id)"
        )

    def _migrate_rule_enable_cursor(self) -> None:
        """Add the per-rule enable baseline column to pre-existing stores.

        v0.1 anchored only an owner cursor; a second rule enabled after events
        were already written (but not yet consumed) would replay that history.
        Each rule now records the feed position captured at enable time.
        """
        cols = {row["name"] for row in self._conn.execute("PRAGMA table_info(hal_rules)")}
        if "enable_cursor" not in cols:
            self._conn.execute("ALTER TABLE hal_rules ADD COLUMN enable_cursor INTEGER")

    def _migrate_whiteboard_source(self) -> None:
        """Add the whiteboard baseline and card-context columns.

        Both are additive: a pre-existing store keeps every rule and execution,
        and rows without a whiteboard baseline simply never match a whiteboard
        event until the rule is re-enabled.

        Caller must already hold ``_LOCK`` (this runs inside ``__init__``).
        """
        rule_cols = {row["name"] for row in self._conn.execute("PRAGMA table_info(hal_rules)")}
        if "wb_enable_cursor" not in rule_cols:
            self._conn.execute("ALTER TABLE hal_rules ADD COLUMN wb_enable_cursor INTEGER")
        exec_cols = {
            row["name"] for row in self._conn.execute("PRAGMA table_info(hal_workflow_execs)")
        }
        if "context_blob" not in exec_cols:
            self._conn.execute("ALTER TABLE hal_workflow_execs ADD COLUMN context_blob TEXT")

    def _migrate_rule_migration_key(self) -> None:
        """Add the optional migration-key column to pre-existing stores.

        The key is a stable, client-supplied identity (e.g. the source HEA rule
        id + target instance) used to make a migration create idempotent: a
        repeated create with the same key returns the SAME draft instead of a
        duplicate. It is never used to rewrite or disable an existing rule.

        Caller must already hold ``_LOCK`` (this runs inside ``__init__``).
        """
        cols = {row["name"] for row in self._conn.execute("PRAGMA table_info(hal_rules)")}
        if "migration_key" not in cols:
            self._conn.execute("ALTER TABLE hal_rules ADD COLUMN migration_key TEXT")
        # The unique index is created here (not in _SCHEMA) so it is only built
        # AFTER the column exists on both fresh and pre-existing stores.
        self._conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_hal_rules_migration_key "
            "ON hal_rules(owner_id, migration_key)"
        )

    def _migrate_rule_canvas_binding(self, *, adopt_active: bool = False) -> None:
        """Add canvas ownership and enforce "no enabled rule outside a canvas".

        The Canvas is the single source of truth for HAL rules. Pre-existing
        rules gain ``canvas_id``/``node_id`` from their migration key
        (``canvas:<canvas_id>:<node_id>``) when one is present. A legacy rule
        with NO canvas provenance cannot be seen or edited on any canvas, so it
        is stopped (kept as a draft) and a notice records why; it is never
        silently deleted.

        ``adopt_active`` is true only on the migration that first introduces
        the Canvas registry. It adopts the owner's active canvas once from the
        most recently updated enabled rule. Later starts pass ``False``: a
        Canvas the operator closed must stay closed (opening it again is an
        explicit action), and a restart must never quietly resume dispatch.

        Caller must already hold ``_LOCK`` (this runs inside ``__init__``).
        """
        cols = {row["name"] for row in self._conn.execute("PRAGMA table_info(hal_rules)")}
        if "canvas_id" not in cols:
            self._conn.execute("ALTER TABLE hal_rules ADD COLUMN canvas_id TEXT")
        if "node_id" not in cols:
            self._conn.execute("ALTER TABLE hal_rules ADD COLUMN node_id TEXT")
        # Created here (not in _SCHEMA) so it is only built after the column
        # exists on both fresh and pre-existing stores.
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_hal_rules_canvas "
            "ON hal_rules(owner_id, canvas_id)"
        )

        rows = self._conn.execute(
            "SELECT rule_id, owner_id, name, enabled, migration_key, canvas_id, "
            "node_id, created_at, updated_at FROM hal_rules"
        ).fetchall()
        now = _now()
        for row in rows:
            canvas_id = str(row["canvas_id"] or "").strip()
            if not canvas_id:
                match = _CANVAS_MIGRATION_KEY.match(str(row["migration_key"] or "").strip())
                if match:
                    candidate_canvas, candidate_node = match.group(1).strip(), match.group(2).strip()
                    if (
                        candidate_canvas
                        and candidate_node
                        and len(candidate_canvas) <= 160
                        and len(candidate_node) <= 160
                    ):
                        self._conn.execute(
                            "UPDATE hal_rules SET canvas_id=?, node_id=? "
                            "WHERE rule_id=? AND owner_id=? AND canvas_id IS NULL",
                            (candidate_canvas, candidate_node, row["rule_id"], row["owner_id"]),
                        )
                        canvas_id = candidate_canvas
            if canvas_id:
                self._conn.execute(
                    "INSERT INTO hal_canvases (owner_id, canvas_id, state, active, updated_at) "
                    "VALUES (?,?,'open',0,?) "
                    "ON CONFLICT(owner_id, canvas_id) DO NOTHING",
                    (row["owner_id"], canvas_id, now),
                )

        orphans = self._conn.execute(
            "SELECT rule_id, owner_id, name FROM hal_rules "
            "WHERE enabled=1 AND (canvas_id IS NULL OR TRIM(canvas_id)='')"
        ).fetchall()
        for row in orphans:
            self._conn.execute(
                "UPDATE hal_rules SET enabled=0, updated_at=? WHERE rule_id=? AND owner_id=?",
                (now, row["rule_id"], row["owner_id"]),
            )
            self._conn.execute(
                "INSERT INTO hal_notices "
                "(notice_id, owner_id, card_id, kind, detail, delivered, created_at) "
                "VALUES (?,?,NULL,'canvas_orphan_disabled',?,NULL,?)",
                (
                    f"hn{uuid.uuid4().hex}",
                    row["owner_id"],
                    f"规则 {row['name']}（{row['rule_id']}）没有画布归属，"
                    "升级时已停用；请在画布上重新绑定后再启用。",
                    now,
                ),
            )

        if not adopt_active:
            # The registry already existed: the active Canvas (if any) is the
            # operator's recorded choice, and a closed Canvas stays closed.
            return

        owners = {row["owner_id"] for row in rows if row["enabled"]}
        for owner_id in owners:
            current = self._conn.execute(
                "SELECT 1 FROM hal_canvases WHERE owner_id=? AND active=1 AND state='open'",
                (owner_id,),
            ).fetchone()
            if current is not None:
                continue
            candidate = self._conn.execute(
                "SELECT canvas_id FROM hal_rules WHERE owner_id=? AND enabled=1 "
                "AND canvas_id IS NOT NULL AND TRIM(canvas_id)<>'' "
                "ORDER BY updated_at DESC, created_at DESC LIMIT 1",
                (owner_id,),
            ).fetchone()
            if candidate is None:
                continue
            self._conn.execute(
                "UPDATE hal_canvases SET active=0 WHERE owner_id=?", (owner_id,)
            )
            self._conn.execute(
                "INSERT INTO hal_canvases (owner_id, canvas_id, state, active, updated_at) "
                "VALUES (?,?,'open',1,?) ON CONFLICT(owner_id, canvas_id) DO UPDATE SET "
                "state='open', active=1, updated_at=excluded.updated_at",
                (owner_id, candidate["canvas_id"], now),
            )

    def _migrate_rule_node_verification(self) -> None:
        """Add per-rule Canvas-node confirmation and distrust every legacy binding.

        A pre-existing rule's ``canvas_id``/``node_id`` was inferred from its
        migration key, so HAL never saw that node on the Canvas: it may have
        been deleted before the upgrade. This one-time migration marks every
        already-bound rule as UNCONFIRMED (0). An unconfirmed rule cannot be
        enabled or dispatched until its Canvas is activated with the Canvas's
        real node list, which confirms the rules whose node still exists and
        stops the ones whose node is gone.

        Rules created or bound through the API afterwards are confirmed by
        their caller (the Canvas owns the nodes), so the column defaults to 1.

        Caller must already hold ``_LOCK`` (this runs inside ``__init__``).
        """
        cols = {row["name"] for row in self._conn.execute("PRAGMA table_info(hal_rules)")}
        if "node_verified" in cols:
            return
        self._conn.execute(
            "ALTER TABLE hal_rules ADD COLUMN node_verified INTEGER NOT NULL DEFAULT 1"
        )
        self._conn.execute(
            "UPDATE hal_rules SET node_verified=0 "
            "WHERE canvas_id IS NOT NULL AND TRIM(canvas_id)<>''"
        )

    def _migrate_receipt_retry(self) -> None:
        """Add retry bookkeeping and accepted takeover evidence to older stores."""
        cols = {row["name"] for row in self._conn.execute("PRAGMA table_info(hal_dispatch_receipts)")}
        if "attempts" not in cols:
            self._conn.execute(
                "ALTER TABLE hal_dispatch_receipts ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0"
            )
        if "next_retry_at" not in cols:
            self._conn.execute(
                "ALTER TABLE hal_dispatch_receipts ADD COLUMN next_retry_at REAL"
            )
        if "accepted_round" not in cols:
            self._conn.execute(
                "ALTER TABLE hal_dispatch_receipts ADD COLUMN accepted_round INTEGER"
            )

    def close(self):
        with _LOCK:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass

    # --- rules -----------------------------------------------------------

    def upsert_rule(
        self,
        *,
        owner_id: str,
        name: str,
        script: str,
        rule_id: str | None = None,
        expected_revision: int | None = None,
        migration_key: str | None = None,
        canvas_id: str | None = None,
        node_id: str | None = None,
        save_id: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        name = (name or "").strip()
        if not name:
            raise HalStoreError("rule name is required")
        if not (script or "").strip():
            raise HalStoreError("rule script is required")
        canvas_id = (canvas_id or "").strip() or None
        node_id = (node_id or "").strip() or None
        now = _now()
        with _LOCK:
            created = False
            if rule_id is None:
                rule_id = f"hl{uuid.uuid4().hex}"
                created = True
                self._conn.execute(
                    "INSERT INTO hal_rules (rule_id, owner_id, name, script, revision, "
                    "enabled, migration_key, canvas_id, node_id, node_verified, save_id, "
                    "created_at, updated_at) "
                    "VALUES (?,?,?,?,1,0,?,?,?,?,?,?,?)",
                    (rule_id, owner_id, name, script, migration_key,
                     canvas_id, node_id, 1 if node_id else 0, save_id, now, now),
                )
            else:
                row = self._conn.execute(
                    "SELECT revision, canvas_id, node_id FROM hal_rules "
                    "WHERE rule_id=? AND owner_id=?",
                    (rule_id, owner_id),
                ).fetchone()
                if row is None:
                    created = True
                    self._conn.execute(
                        "INSERT INTO hal_rules (rule_id, owner_id, name, script, revision, "
                        "enabled, migration_key, canvas_id, node_id, node_verified, save_id, "
                        "created_at, updated_at) "
                        "VALUES (?,?,?,?,1,0,?,?,?,?,?,?,?)",
                        (rule_id, owner_id, name, script, migration_key,
                         canvas_id, node_id, 1 if node_id else 0, save_id, now, now),
                    )
                else:
                    if expected_revision is not None and int(row["revision"]) != expected_revision:
                        raise HalStoreError("rule revision conflict; refresh before saving")
                    bound = str(row["canvas_id"] or "").strip()
                    if canvas_id and bound and bound != canvas_id:
                        # A rule may be bound once; moving it to another canvas
                        # would silently change which document owns it.
                        raise HalStoreError(
                            "rule already belongs to another canvas; create a new rule there"
                        )
                    bound_node = str(row["node_id"] or "").strip()
                    if node_id and bound_node and node_id != bound_node:
                        # Two nodes must never share one rule: that is exactly
                        # how an enabled rule becomes invisible behind the wrong
                        # node. A duplicated node has to create its own rule.
                        raise HalStoreError(
                            "rule already belongs to another Canvas node; create a new rule"
                        )
                    next_canvas = bound or canvas_id
                    next_node = node_id or bound_node or None
                    # v0.1 draft semantics: any save to an existing rule returns
                    # it to draft (disabled); the client re-enables explicitly.
                    # Naming a Canvas node here confirms it: the Canvas owns the
                    # node list, so a node the caller binds is a node it holds.
                    self._conn.execute(
                        "UPDATE hal_rules SET name=?, script=?, revision=revision+1, "
                        "enabled=0, canvas_id=?, node_id=?, "
                        "node_verified=CASE WHEN ?=1 THEN 1 ELSE node_verified END, "
                        "save_id=?, updated_at=? "
                        "WHERE rule_id=? AND owner_id=?",
                        (
                            name, script, next_canvas, next_node,
                            1 if node_id else 0, save_id, now, rule_id, owner_id,
                        ),
                    )
            self._conn.commit()
            rule = self._conn.execute(
                "SELECT * FROM hal_rules WHERE rule_id=? AND owner_id=?",
                (rule_id, owner_id),
            ).fetchone()
        return dict(rule), created

    def get_rule(self, owner_id: str, rule_id: str) -> dict[str, Any] | None:
        with _LOCK:
            row = self._conn.execute(
                "SELECT * FROM hal_rules WHERE rule_id=? AND owner_id=?",
                (rule_id, owner_id),
            ).fetchone()
        return dict(row) if row is not None else None

    def find_rule_by_migration_key(
        self, owner_id: str, migration_key: str
    ) -> dict[str, Any] | None:
        with _LOCK:
            row = self._conn.execute(
                "SELECT * FROM hal_rules WHERE owner_id=? AND migration_key=?",
                (owner_id, migration_key),
            ).fetchone()
        return dict(row) if row is not None else None

    def list_rules(self, owner_id: str) -> list[dict[str, Any]]:
        with _LOCK:
            rows = self._conn.execute(
                "SELECT * FROM hal_rules WHERE owner_id=? ORDER BY created_at ASC",
                (owner_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def set_enabled(
        self,
        owner_id: str,
        rule_id: str,
        enabled: bool,
        expected_revision: int | None = None,
        canvas_binding: tuple[str, str] | None = None,
    ) -> dict[str, Any] | None:
        with _LOCK:
            row = self._conn.execute(
                "SELECT revision, canvas_id, node_id FROM hal_rules WHERE rule_id=? AND owner_id=?",
                (rule_id, owner_id),
            ).fetchone()
            if row is None:
                return None
            if canvas_binding is not None and (row["canvas_id"], row["node_id"]) != canvas_binding:
                # This node no longer owns the rule. Its removal is a no-op.
                return None
            if expected_revision is not None and int(row["revision"]) != expected_revision:
                raise HalStoreError("rule revision conflict; refresh before saving")
            self._conn.execute(
                "UPDATE hal_rules SET enabled=?, updated_at=?, "
                "node_verified=CASE WHEN ? THEN 0 ELSE node_verified END "
                "WHERE rule_id=? AND owner_id=?",
                (1 if enabled else 0, _now(), canvas_binding is not None, rule_id, owner_id),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM hal_rules WHERE rule_id=? AND owner_id=?",
                (rule_id, owner_id),
            ).fetchone()
        return dict(row) if row is not None else None

    def set_rule_enable_cursor(self, owner_id: str, rule_id: str, cursor: int) -> None:
        """Record the feed position a rule was enabled at (per-rule baseline)."""
        with _LOCK:
            self._conn.execute(
                "UPDATE hal_rules SET enable_cursor=?, updated_at=? WHERE rule_id=? AND owner_id=?",
                (int(cursor), _now(), rule_id, owner_id),
            )
            self._conn.commit()

    def set_rule_wb_enable_cursor(self, owner_id: str, rule_id: str, cursor: int) -> None:
        """Record the whiteboard position a rule was enabled at."""
        with _LOCK:
            self._conn.execute(
                "UPDATE hal_rules SET wb_enable_cursor=?, updated_at=? "
                "WHERE rule_id=? AND owner_id=?",
                (int(cursor), _now(), rule_id, owner_id),
            )
            self._conn.commit()

    def enable_rule(
        self,
        *,
        owner_id: str,
        rule_id: str,
        expected_revision: int | None,
        baseline_cursor: int,
        wb_baseline_cursor: int | None = None,
    ) -> dict[str, Any] | None:
        """Atomically enable one rule.

        The revision check, per-rule enable baseline, enabled-state update and
        the initial owner-cursor anchor all happen under ONE lock acquisition and
        ONE commit, so a concurrent enable/edit cannot interleave and corrupt a
        baseline. Raises :class:`HalStoreError` on revision conflict; returns
        ``None`` when the rule does not exist. On conflict nothing is written,
        including the owner cursor.
        """
        now = _now()
        with _LOCK:
            row = self._conn.execute(
                "SELECT revision FROM hal_rules WHERE rule_id=? AND owner_id=?",
                (rule_id, owner_id),
            ).fetchone()
            if row is None:
                return None
            if expected_revision is not None and int(row["revision"]) != expected_revision:
                raise HalStoreError("rule revision conflict; refresh before saving")
            self._conn.execute(
                "UPDATE hal_rules SET enabled=1, enable_cursor=?, wb_enable_cursor=?, "
                "updated_at=? WHERE rule_id=? AND owner_id=?",
                (
                    int(baseline_cursor),
                    int(wb_baseline_cursor) if wb_baseline_cursor is not None else None,
                    now,
                    rule_id,
                    owner_id,
                ),
            )
            # Anchor the owner cursor only when absent; never overwrite an
            # existing owner cursor, which would drop already-consumed history
            # for other enabled rules on the same owner.
            self._conn.execute(
                "INSERT INTO hal_feed_cursor (owner_id, cursor) VALUES (?,?) "
                "ON CONFLICT(owner_id) DO NOTHING",
                (owner_id, int(baseline_cursor)),
            )
            if wb_baseline_cursor is not None:
                self._conn.execute(
                    "INSERT INTO hal_whiteboard_cursor (owner_id, cursor) VALUES (?,?) "
                    "ON CONFLICT(owner_id) DO NOTHING",
                    (owner_id, int(wb_baseline_cursor)),
                )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM hal_rules WHERE rule_id=? AND owner_id=?",
                (rule_id, owner_id),
            ).fetchone()
        return dict(row) if row is not None else None

    def enabled_owner_ids(self) -> list[str]:
        with _LOCK:
            rows = self._conn.execute(
                "SELECT DISTINCT owner_id FROM hal_rules WHERE enabled=1"
            ).fetchall()
        return [str(r["owner_id"]) for r in rows]

    def enabled_rule_count(self, owner_id: str | None = None) -> int:
        with _LOCK:
            if owner_id is None:
                row = self._conn.execute("SELECT COUNT(*) AS n FROM hal_rules WHERE enabled=1").fetchone()
            else:
                row = self._conn.execute(
                    "SELECT COUNT(*) AS n FROM hal_rules WHERE enabled=1 AND owner_id=?",
                    (owner_id,),
                ).fetchone()
        return int(row["n"])

    # --- canvas ownership ------------------------------------------------

    def get_canvas(self, owner_id: str, canvas_id: str) -> dict[str, Any] | None:
        with _LOCK:
            row = self._conn.execute(
                "SELECT * FROM hal_canvases WHERE owner_id=? AND canvas_id=?",
                (owner_id, canvas_id),
            ).fetchone()
        return dict(row) if row is not None else None

    def list_canvases(self, owner_id: str) -> list[dict[str, Any]]:
        with _LOCK:
            rows = self._conn.execute(
                "SELECT c.canvas_id, c.state, c.active, c.updated_at, "
                "(SELECT COUNT(*) FROM hal_rules r "
                " WHERE r.owner_id=c.owner_id AND r.canvas_id=c.canvas_id) AS rule_count, "
                "(SELECT COUNT(*) FROM hal_rules r "
                " WHERE r.owner_id=c.owner_id AND r.canvas_id=c.canvas_id "
                " AND r.enabled=1) AS enabled_count "
                "FROM hal_canvases c WHERE c.owner_id=? "
                "ORDER BY c.active DESC, c.updated_at DESC",
                (owner_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def ensure_canvas(self, owner_id: str, canvas_id: str) -> dict[str, Any]:
        """Register a canvas as open without changing which canvas is active."""
        now = _now()
        with _LOCK:
            self._conn.execute(
                "INSERT INTO hal_canvases (owner_id, canvas_id, state, active, updated_at) "
                "VALUES (?,?,'open',0,?) ON CONFLICT(owner_id, canvas_id) DO NOTHING",
                (owner_id, canvas_id, now),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM hal_canvases WHERE owner_id=? AND canvas_id=?",
                (owner_id, canvas_id),
            ).fetchone()
        return dict(row)

    def open_canvas(self, owner_id: str, canvas_id: str) -> dict[str, Any]:
        """Reopen a Canvas WITHOUT taking over the active slot.

        Opening is an explicit operator action, so a closed Canvas becomes open
        again (its rules may be enabled). It does not steal dispatch from the
        Canvas that is currently active: activation stays a separate step.
        """
        now = _now()
        with _LOCK:
            self._conn.execute(
                "INSERT INTO hal_canvases (owner_id, canvas_id, state, active, updated_at) "
                "VALUES (?,?,'open',0,?) ON CONFLICT(owner_id, canvas_id) DO UPDATE SET "
                "state='open', updated_at=excluded.updated_at",
                (owner_id, canvas_id, now),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM hal_canvases WHERE owner_id=? AND canvas_id=?",
                (owner_id, canvas_id),
            ).fetchone()
        return dict(row)

    def active_canvas_id(self, owner_id: str) -> str | None:
        """The one canvas whose rules may run; closed canvases never qualify."""
        with _LOCK:
            row = self._conn.execute(
                "SELECT canvas_id FROM hal_canvases "
                "WHERE owner_id=? AND active=1 AND state='open'",
                (owner_id,),
            ).fetchone()
        return str(row["canvas_id"]) if row is not None else None

    def activate_canvas(
        self,
        owner_id: str,
        canvas_id: str,
        node_bindings: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        """Activate the Canvas and settle the reported node-to-rule bindings."""
        now = _now()
        with _LOCK:
            verification = None
            if node_bindings is not None:
                verification = self._verify_canvas_nodes(
                    owner_id, canvas_id, node_bindings, now
                )
            self._conn.execute(
                "UPDATE hal_canvases SET active=0 WHERE owner_id=? AND canvas_id<>?",
                (owner_id, canvas_id),
            )
            self._conn.execute(
                "INSERT INTO hal_canvases (owner_id, canvas_id, state, active, updated_at) "
                "VALUES (?,?,'open',1,?) ON CONFLICT(owner_id, canvas_id) DO UPDATE SET "
                "state='open', active=1, updated_at=excluded.updated_at",
                (owner_id, canvas_id, now),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM hal_canvases WHERE owner_id=? AND canvas_id=?",
                (owner_id, canvas_id),
            ).fetchone()
        canvas = dict(row)
        if verification is not None:
            canvas["verification"] = verification
        return canvas

    def _verify_canvas_nodes(
        self, owner_id: str, canvas_id: str, node_bindings: Mapping[str, str], now: str
    ) -> dict[str, Any]:
        """Confirm or stop every rule bound to ``canvas_id`` against real nodes.

        Called inside ``activate_canvas``'s transaction, so the confirmed set
        and the activation land together. Stopping is never deletion: an
        operator who restores the node can re-bind and enable the same rule,
        and the notice explains what happened.

        Caller must already hold ``_LOCK``.
        """
        rows = self._conn.execute(
            "SELECT rule_id, name, node_id, enabled, node_verified FROM hal_rules "
            "WHERE owner_id=? AND canvas_id=?",
            (owner_id, canvas_id),
        ).fetchall()
        confirmed: list[str] = []
        stopped: list[dict[str, Any]] = []
        for row in rows:
            rule_id = str(row["rule_id"])
            node_id = str(row["node_id"] or "").strip()
            if node_id and node_bindings.get(node_id) == rule_id:
                confirmed.append(rule_id)
                if not int(row["node_verified"] or 0):
                    self._conn.execute(
                        "UPDATE hal_rules SET node_verified=1, updated_at=? "
                        "WHERE rule_id=? AND owner_id=?",
                        (now, rule_id, owner_id),
                    )
                continue
            if not (int(row["node_verified"] or 0) or int(row["enabled"] or 0)):
                continue
            stopped.append({"rule_id": rule_id, "name": str(row["name"])})
            self._conn.execute(
                "UPDATE hal_rules SET node_verified=0, enabled=0, updated_at=? "
                "WHERE rule_id=? AND owner_id=?",
                (now, rule_id, owner_id),
            )
            self._conn.execute(
                "UPDATE hal_workflow_execs SET state='disabled', detail=?, updated_at=? "
                "WHERE owner_id=? AND rule_id=? AND state='active'",
                ("canvas node binding missing; execution settled", now, owner_id, rule_id),
            )
            self._conn.execute(
                "INSERT INTO hal_notices "
                "(notice_id, owner_id, card_id, kind, detail, delivered, created_at) "
                "VALUES (?,?,NULL,'canvas_node_missing',?,NULL,?)",
                (
                    f"hn{uuid.uuid4().hex}",
                    owner_id,
                    f"规则 {row['name']}（{rule_id}）的节点绑定已移除，"
                    "已停用；请在画布上重新绑定节点后再启用。",
                    now,
                ),
            )
        return {
            "canvas_id": canvas_id,
            "node_count": len(node_bindings),
            "confirmed_rule_ids": confirmed,
            "stopped_rules": stopped,
        }

    def close_canvas(self, owner_id: str, canvas_id: str) -> dict[str, Any]:
        """Close a canvas: its rules stay stored but none may dispatch."""
        now = _now()
        with _LOCK:
            self._conn.execute(
                "INSERT INTO hal_canvases (owner_id, canvas_id, state, active, updated_at) "
                "VALUES (?,?,'closed',0,?) ON CONFLICT(owner_id, canvas_id) DO UPDATE SET "
                "state='closed', active=0, updated_at=excluded.updated_at",
                (owner_id, canvas_id, now),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM hal_canvases WHERE owner_id=? AND canvas_id=?",
                (owner_id, canvas_id),
            ).fetchone()
        return dict(row)

    def set_rule_canvas(
        self, owner_id: str, rule_id: str, canvas_id: str, node_id: str | None = None
    ) -> dict[str, Any] | None:
        """Bind a draft rule to a canvas; never move an already-bound rule."""
        with _LOCK:
            row = self._conn.execute(
                "SELECT canvas_id, node_id FROM hal_rules WHERE rule_id=? AND owner_id=?",
                (rule_id, owner_id),
            ).fetchone()
            if row is None:
                return None
            bound = str(row["canvas_id"] or "").strip()
            if bound and bound != canvas_id:
                raise HalStoreError(
                    "rule already belongs to another canvas; create a new rule there"
                )
            bound_node = str(row["node_id"] or "").strip()
            if node_id and bound_node and node_id.strip() != bound_node:
                raise HalStoreError(
                    "rule already belongs to another Canvas node; create a new rule"
                )
            # Binding a node is itself the confirmation: the Canvas that owns
            # the node list is the only caller that can name one.
            self._conn.execute(
                "UPDATE hal_rules SET canvas_id=?, node_id=COALESCE(?, node_id), "
                "node_verified=CASE WHEN ? IS NOT NULL THEN 1 ELSE node_verified END, "
                "updated_at=? "
                "WHERE rule_id=? AND owner_id=?",
                (
                    canvas_id,
                    (node_id or "").strip() or None,
                    (node_id or "").strip() or None,
                    _now(),
                    rule_id,
                    owner_id,
                ),
            )
            self._conn.commit()
            updated = self._conn.execute(
                "SELECT * FROM hal_rules WHERE rule_id=? AND owner_id=?",
                (rule_id, owner_id),
            ).fetchone()
        return dict(updated) if updated is not None else None

    def delete_rule(self, owner_id: str, rule_id: str) -> bool:
        """Remove a rule and settle its in-flight executions.

        Execution/receipt history is retained for audit, but no active
        execution may keep running after its rule is gone.
        """
        now = _now()
        with _LOCK:
            row = self._conn.execute(
                "SELECT 1 FROM hal_rules WHERE rule_id=? AND owner_id=?",
                (rule_id, owner_id),
            ).fetchone()
            if row is None:
                return False
            self._conn.execute(
                "UPDATE hal_workflow_execs SET state='disabled', detail=?, updated_at=? "
                "WHERE owner_id=? AND rule_id=? AND state='active'",
                ("rule deleted with its canvas node; execution settled", now, owner_id, rule_id),
            )
            self._conn.execute(
                "DELETE FROM hal_batch_receipts WHERE owner_id=? AND rule_id=?",
                (owner_id, rule_id),
            )
            self._conn.execute(
                "DELETE FROM hal_rules WHERE rule_id=? AND owner_id=?",
                (rule_id, owner_id),
            )
            self._conn.commit()
        return True

    def delete_canvas(self, owner_id: str, canvas_id: str) -> int:
        """Delete a canvas and every rule bound to it; returns rules removed."""
        now = _now()
        with _LOCK:
            rows = self._conn.execute(
                "SELECT rule_id FROM hal_rules WHERE owner_id=? AND canvas_id=?",
                (owner_id, canvas_id),
            ).fetchall()
            for row in rows:
                self._conn.execute(
                    "UPDATE hal_workflow_execs SET state='disabled', detail=?, updated_at=? "
                    "WHERE owner_id=? AND rule_id=? AND state='active'",
                    ("canvas deleted; execution settled", now, owner_id, row["rule_id"]),
                )
                self._conn.execute(
                    "DELETE FROM hal_batch_receipts WHERE owner_id=? AND rule_id=?",
                    (owner_id, row["rule_id"]),
                )
            self._conn.execute(
                "DELETE FROM hal_rules WHERE owner_id=? AND canvas_id=?",
                (owner_id, canvas_id),
            )
            self._conn.execute(
                "DELETE FROM hal_canvases WHERE owner_id=? AND canvas_id=?",
                (owner_id, canvas_id),
            )
            self._conn.commit()
        return len(rows)

    # --- workflow executions ---------------------------------------------

    def create_exec(
        self,
        *,
        owner_id: str,
        rule_id: str,
        rule_revision: int,
        rule_name: str,
        workflow_index: int,
        exec_id: str,
        trigger_event_id: str,
        trigger_agent: str | None,
        trigger_kind: str,
        program_blob: Any,
        detail: str | None = None,
        context_blob: str | None = None,
    ) -> bool:
        """True when the row was newly created (unique per rule+event)."""
        now = _now()
        with _LOCK:
            try:
                self._conn.execute(
                    "INSERT INTO hal_workflow_execs (exec_id, owner_id, rule_id, "
                    "rule_revision, rule_name, workflow_index, stage, state, "
                    "trigger_event_id, trigger_agent, trigger_kind, program_blob, "
                    "context_blob, detail, created_at, updated_at) "
                    "VALUES (?,?,?,?,?,?,0,?,?,?,?,?,?,?,?,?)",
                    (
                        exec_id,
                        owner_id,
                        rule_id,
                        rule_revision,
                        rule_name,
                        workflow_index,
                        EXEC_ACTIVE,
                        trigger_event_id,
                        trigger_agent,
                        trigger_kind,
                        json.dumps(program_to_json(program_blob)),
                        context_blob,
                        detail,
                        now,
                        now,
                    ),
                )
                self._conn.commit()
                return True
            except sqlite3.IntegrityError:
                return False

    def update_exec(
        self,
        exec_id: str,
        *,
        stage: int | None = None,
        state: str | None = None,
        detail: str | None = None,
    ) -> None:
        sets: list[str] = ["updated_at=?"]
        values: list[Any] = [_now()]
        if stage is not None:
            sets.append("stage=?")
            values.append(stage)
        if state is not None:
            sets.append("state=?")
            values.append(state)
        if detail is not None:
            sets.append("detail=?")
            values.append(detail)
        values.append(exec_id)
        with _LOCK:
            self._conn.execute(
                f"UPDATE hal_workflow_execs SET {', '.join(sets)} WHERE exec_id=?",
                values,
            )
            self._conn.commit()

    def advance_exec_if_active(
        self,
        *,
        owner_id: str,
        exec_id: str,
        stage: int,
        state: str,
        detail: str | None = None,
    ) -> bool:
        """Conditionally advance an execution only if it is still active.

        A concurrent disable settles the execution to ``disabled``; this update
        must never overwrite that settlement. Returns ``True`` when the update
        applied and ``False`` when the execution was settled concurrently.
        """
        now = _now()
        with _LOCK:
            cursor = self._conn.execute(
                "UPDATE hal_workflow_execs SET stage=?, state=?, detail=?, updated_at=? "
                "WHERE exec_id=? AND owner_id=? AND state=?",
                (int(stage), state, detail, now, exec_id, owner_id, EXEC_ACTIVE),
            )
            self._conn.commit()
            return cursor.rowcount == 1

    def fail_exec_if_active(
        self,
        *,
        owner_id: str,
        exec_id: str,
        detail: str | None = None,
    ) -> bool:
        """Conditionally fail an execution only if it is still active.

        Never overwrites a concurrent disable/settlement. Returns ``True`` when
        the execution was transitioned to ``failed``.
        """
        now = _now()
        with _LOCK:
            cursor = self._conn.execute(
                "UPDATE hal_workflow_execs SET state=?, detail=?, updated_at=? "
                "WHERE exec_id=? AND owner_id=? AND state=?",
                (EXEC_FAILED, detail, now, exec_id, owner_id, EXEC_ACTIVE),
            )
            self._conn.commit()
            return cursor.rowcount == 1

    def get_exec(self, owner_id: str, exec_id: str) -> dict[str, Any] | None:
        with _LOCK:
            row = self._conn.execute(
                "SELECT * FROM hal_workflow_execs WHERE exec_id=? AND owner_id=?",
                (exec_id, owner_id),
            ).fetchone()
        return dict(row) if row is not None else None

    def list_active_execs(self, owner_id: str) -> list[dict[str, Any]]:
        with _LOCK:
            rows = self._conn.execute(
                "SELECT * FROM hal_workflow_execs WHERE owner_id=? AND state=? "
                "ORDER BY created_at ASC",
                (owner_id, EXEC_ACTIVE),
            ).fetchall()
        return [dict(r) for r in rows]

    def list_execs(
        self, owner_id: str, limit: int = 50, rule_id: str | None = None
    ) -> list[dict[str, Any]]:
        # Filtering by rule belongs in the query: applying the limit first and
        # filtering afterwards would let other rules' runs crowd out the
        # history of the rule being inspected.
        where = "owner_id=?"
        params: list[Any] = [owner_id]
        if rule_id:
            where += " AND rule_id=?"
            params.append(rule_id)
        params.append(max(1, min(int(limit), 200)))
        with _LOCK:
            rows = self._conn.execute(
                "SELECT exec_id, rule_id, rule_name, rule_revision, workflow_index, "
                "stage, state, trigger_event_id, trigger_agent, trigger_kind, detail, "
                "created_at, updated_at FROM hal_workflow_execs WHERE " + where + " "
                "ORDER BY created_at DESC LIMIT ?",
                tuple(params),
            ).fetchall()
        return [dict(r) for r in rows]

    def mark_rule_execs_disabled(
        self, owner_id: str, rule_id: str, detail: str
    ) -> int:
        """Explicitly settle a rule's in-flight executions when it is disabled.

        Returns the number of active executions that were moved to 'disabled'.
        """
        with _LOCK:
            cursor = self._conn.execute(
                "UPDATE hal_workflow_execs SET state='disabled', detail=?, "
                "updated_at=? WHERE owner_id=? AND rule_id=? AND state='active'",
                (detail, _now(), owner_id, rule_id),
            )
            self._conn.commit()
            return cursor.rowcount

    # --- receipts and consumed events -------------------------------------

    def upsert_receipt(
        self,
        *,
        exec_id: str,
        stage: int,
        idempotency_key: str,
        kind: str,
        target: str | None,
        payload: str,
        state: str,
        detail: str | None,
        attempts: int | None = None,
        next_retry_at: float | None = None,
        accepted_round: int | None = None,
    ) -> None:
        """Persist a dispatch receipt.

        ``attempts`` and ``next_retry_at`` are only written when explicitly
        supplied; omitted values leave the existing bookkeeping untouched so a
        pre-dispatch state write can never reset a retry counter. The first
        accepted takeover round is preserved with the dispatched receipt.
        """
        now = _now()
        attempts_val = 0 if attempts is None else int(attempts)
        next_retry_val = None if next_retry_at is None else float(next_retry_at)
        accepted_round = (
            hal_takeover_round(accepted_round)
            if stage == 0 and kind == "prompt" and state == RECEIPT_DISPATCHED
            else None
        )
        update_extra = []
        if accepted_round is not None:
            update_extra.append(
                "accepted_round=COALESCE(hal_dispatch_receipts.accepted_round, excluded.accepted_round)"
            )
        if attempts is not None:
            update_extra.append("attempts=excluded.attempts")
        if next_retry_at is not None:
            update_extra.append("next_retry_at=excluded.next_retry_at")
        conflict = (
            "state=excluded.state, detail=excluded.detail, updated_at=excluded.updated_at"
            + (", " + ", ".join(update_extra) if update_extra else "")
        )
        with _LOCK:
            self._conn.execute(
                "INSERT INTO hal_dispatch_receipts (exec_id, stage, idempotency_key, "
                "kind, target, payload, state, detail, attempts, next_retry_at, "
                "accepted_round, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) "
                f"ON CONFLICT(exec_id, stage) DO UPDATE SET {conflict}",
                (
                    exec_id,
                    stage,
                    idempotency_key,
                    kind,
                    target,
                    payload,
                    state,
                    detail,
                    attempts_val,
                    next_retry_val,
                    accepted_round,
                    now,
                    now,
                ),
            )
            self._conn.commit()

    def admit_stage_dispatch(
        self,
        *,
        owner_id: str,
        rule_id: str,
        exec_id: str,
        stage: int,
        idempotency_key: str,
        kind: str,
        target: str | None,
        payload: str,
        pre_state: str,
        detail: str | None = None,
    ) -> str:
        """Atomically admit one stage dispatch.

        In a single lock acquisition + commit: verify the rule is still enabled,
        still bound to an open and active Canvas, and the execution is still
        active, then write the pre-dispatch receipt. This closes the window
        where a concurrent disable, Canvas switch or node unbind lands between
        the state check and the receipt write.

        Returns one of ``admitted``, ``rule_disabled``, ``canvas_inactive``,
        ``rule_unconfirmed``, ``exec_not_active`` or ``already_terminal``. A terminal
        (dispatched/failed) receipt is never overwritten; the pre-state write
        never resets retry bookkeeping.
        """
        now = _now()
        with _LOCK:
            rule_row = self._conn.execute(
                "SELECT r.enabled AS enabled, r.canvas_id AS canvas_id, "
                "r.node_id AS node_id, r.node_verified AS node_verified, "
                "c.state AS canvas_state, "
                "c.active AS canvas_active "
                "FROM hal_rules r LEFT JOIN hal_canvases c "
                "ON c.owner_id=r.owner_id AND c.canvas_id=r.canvas_id "
                "WHERE r.rule_id=? AND r.owner_id=?",
                (rule_id, owner_id),
            ).fetchone()
            if rule_row is None or not int(rule_row["enabled"]):
                return "rule_disabled"
            # Canvas eligibility is part of the SAME transaction as the receipt
            # write. Filtering only at rule-load time left a window where a
            # dispatch already in flight (or a retry) still reached the adapter
            # after the operator switched to another Canvas.
            if (
                not str(rule_row["canvas_id"] or "").strip()
                or not str(rule_row["node_id"] or "").strip()
                or rule_row["canvas_state"] is None
                or str(rule_row["canvas_state"]) != "open"
                or not int(rule_row["canvas_active"] or 0)
            ):
                return "canvas_inactive"
            # The binding must have been confirmed against the Canvas's real
            # node list. A legacy binding inferred from a migration key points
            # at a node that may already be gone; it never dispatches until a
            # Canvas activation confirms it.
            if not int(rule_row["node_verified"] or 0):
                return "rule_unconfirmed"
            exec_row = self._conn.execute(
                "SELECT state FROM hal_workflow_execs WHERE exec_id=? AND owner_id=?",
                (exec_id, owner_id),
            ).fetchone()
            if exec_row is None or str(exec_row["state"]) != EXEC_ACTIVE:
                return "exec_not_active"
            existing = self._conn.execute(
                "SELECT state FROM hal_dispatch_receipts WHERE exec_id=? AND stage=?",
                (exec_id, stage),
            ).fetchone()
            if existing is not None and str(existing["state"]) in (
                RECEIPT_DISPATCHED,
                RECEIPT_FAILED,
            ):
                return "already_terminal"
            self._conn.execute(
                "INSERT INTO hal_dispatch_receipts (exec_id, stage, idempotency_key, "
                "kind, target, payload, state, detail, attempts, next_retry_at, "
                "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,0,NULL,?,?) "
                "ON CONFLICT(exec_id, stage) DO UPDATE SET "
                "state=excluded.state, detail=excluded.detail, updated_at=excluded.updated_at",
                (
                    exec_id,
                    stage,
                    idempotency_key,
                    kind,
                    target,
                    payload,
                    pre_state,
                    detail,
                    now,
                    now,
                ),
            )
            self._conn.commit()
            return "admitted"

    def get_receipt(self, exec_id: str, stage: int) -> dict[str, Any] | None:
        with _LOCK:
            row = self._conn.execute(
                "SELECT * FROM hal_dispatch_receipts WHERE exec_id=? AND stage=?",
                (exec_id, stage),
            ).fetchone()
        return dict(row) if row is not None else None

    def list_receipts(self, exec_id: str) -> list[dict[str, Any]]:
        with _LOCK:
            rows = self._conn.execute(
                "SELECT * FROM hal_dispatch_receipts WHERE exec_id=? ORDER BY stage ASC",
                (exec_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def mark_exec_event_consumed(self, exec_id: str, event_id: str) -> bool:
        """False when the event was already consumed (idempotent advancement)."""
        with _LOCK:
            try:
                self._conn.execute(
                    "INSERT INTO hal_exec_events (exec_id, event_id) VALUES (?,?)",
                    (exec_id, event_id),
                )
                self._conn.commit()
                return True
            except sqlite3.IntegrityError:
                return False

    # --- feed cursor ------------------------------------------------------

    def get_cursor(self, owner_id: str) -> int:
        with _LOCK:
            row = self._conn.execute(
                "SELECT cursor FROM hal_feed_cursor WHERE owner_id=?", (owner_id,)
            ).fetchone()
        return int(row["cursor"]) if row is not None else -1

    def set_cursor(self, owner_id: str, cursor: int) -> None:
        with _LOCK:
            self._conn.execute(
                "INSERT INTO hal_feed_cursor (owner_id, cursor) VALUES (?,?) "
                "ON CONFLICT(owner_id) DO UPDATE SET cursor=excluded.cursor",
                (owner_id, int(cursor)),
            )
            self._conn.commit()

    # --- whiteboard cursor and notices ------------------------------------

    def get_wb_cursor(self, owner_id: str) -> int:
        with _LOCK:
            row = self._conn.execute(
                "SELECT cursor FROM hal_whiteboard_cursor WHERE owner_id=?", (owner_id,)
            ).fetchone()
        return int(row["cursor"]) if row is not None else -1

    def set_wb_cursor(self, owner_id: str, cursor: int) -> None:
        with _LOCK:
            self._conn.execute(
                "INSERT INTO hal_whiteboard_cursor (owner_id, cursor) VALUES (?,?) "
                "ON CONFLICT(owner_id) DO UPDATE SET cursor=excluded.cursor",
                (owner_id, int(cursor)),
            )
            self._conn.commit()

    def list_batch_receipts(
        self,
        owner_id: str,
        rule_id: str,
        workflow_index: int,
        stage: str | None = None,
    ) -> list[dict[str, Any]]:
        """Cards already counted into a batch of this rule/workflow (and stage)."""
        query = (
            "SELECT card_id, revision, stage, batch_id, dispatched_at, rule_id, "
            "workflow_index FROM hal_batch_receipts "
            "WHERE owner_id=? AND rule_id=? AND workflow_index=?"
        )
        params: list[Any] = [owner_id, rule_id, int(workflow_index)]
        if stage is not None:
            query += " AND stage=?"
            params.append(str(stage))
        with _LOCK:
            rows = self._conn.execute(query, tuple(params)).fetchall()
        return [dict(row) for row in rows]

    def record_batch(
        self,
        *,
        owner_id: str,
        rule_id: str,
        workflow_index: int,
        stage: str,
        batch_id: str,
        cards: Sequence[tuple[str, int | None]],
    ) -> int:
        """Remember the cards of one dispatched batch. Returns rows written."""
        now = _now()
        written = 0
        with _LOCK:
            for card_id, revision in cards:
                if not str(card_id or "").strip():
                    continue
                self._conn.execute(
                    "INSERT INTO hal_batch_receipts (owner_id, rule_id, "
                    "workflow_index, stage, card_id, revision, batch_id, "
                    "dispatched_at) VALUES (?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(owner_id, rule_id, workflow_index, stage, card_id) "
                    "DO UPDATE SET revision=excluded.revision, "
                    "batch_id=excluded.batch_id, dispatched_at=excluded.dispatched_at",
                    (
                        owner_id,
                        rule_id,
                        int(workflow_index),
                        str(stage),
                        str(card_id),
                        None if revision is None else int(revision),
                        str(batch_id),
                        now,
                    ),
                )
                written += 1
            self._conn.commit()
        return written

    def clear_batch_receipts_for_card_stage(
        self,
        owner_id: str,
        card_id: str,
        stage: str,
        *,
        entered_revision: int | None = None,
    ) -> int:
        """Forget a card's ledger rows for one stage.

        Called when the board reports the card ENTERING that stage again: a
        genuine re-entry is new work and must count again, while a plain content
        edit never produces a transition and therefore never clears the row.

        ``entered_revision`` makes the entry identity explicit. A whole page of
        transitions can be processed after the board already shows every card in
        the stage, so the rows written for the batch carry revisions the older
        events in that same page also describe. Only an entry NEWER than the
        counted one (``revision`` is monotonically increasing per card) is a
        real re-entry; an equal or older revision belongs to the batch that
        already counted it and must not delete its own ledger.
        """
        query = "DELETE FROM hal_batch_receipts WHERE owner_id=? AND card_id=? AND stage=?"
        params: list[Any] = [owner_id, str(card_id), str(stage)]
        if entered_revision is not None:
            query += " AND (revision IS NULL OR revision < ?)"
            params.append(int(entered_revision))
        with _LOCK:
            cursor = self._conn.execute(query, tuple(params))
            self._conn.commit()
            return int(cursor.rowcount or 0)

    def record_stage_entry(
        self, owner_id: str, card_id: str, stage: str, revision: int
    ) -> int:
        """Record ONE entry into a stage; return the newest revision known.

        Only a strictly newer transition replaces the row. A replayed OLDER
        event must never drag the ledger back, because the revision is the
        identity of the entry that actually owns the stage now.
        """
        card_id = str(card_id or "").strip()
        stage = str(stage or "").strip()
        if not card_id or not stage:
            return int(revision)
        with _LOCK:
            self._conn.execute(
                "INSERT INTO hal_stage_entries "
                "(owner_id, card_id, stage, revision, updated_at) VALUES (?,?,?,?,?) "
                "ON CONFLICT(owner_id, card_id, stage) DO UPDATE SET "
                "revision = MAX(hal_stage_entries.revision, excluded.revision), "
                "updated_at = CASE WHEN excluded.revision > hal_stage_entries.revision "
                "THEN excluded.updated_at ELSE hal_stage_entries.updated_at END",
                (owner_id, card_id, stage, int(revision), _now()),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT revision FROM hal_stage_entries "
                "WHERE owner_id=? AND card_id=? AND stage=?",
                (owner_id, card_id, stage),
            ).fetchone()
        return int(row["revision"]) if row is not None else int(revision)

    def get_stage_entry(
        self, owner_id: str, card_id: str, stage: str
    ) -> int | None:
        """The revision of the entry this card currently stands on, if known."""
        card_id = str(card_id or "").strip()
        stage = str(stage or "").strip()
        if not card_id or not stage:
            return None
        with _LOCK:
            row = self._conn.execute(
                "SELECT revision FROM hal_stage_entries "
                "WHERE owner_id=? AND card_id=? AND stage=?",
                (owner_id, card_id, stage),
            ).fetchone()
        return int(row["revision"]) if row is not None else None

    def get_card_rework(self, owner_id: str, card_id: str) -> dict[str, Any] | None:
        """This card's rework batch (baseline round + escalation flag) or None."""
        card_id = str(card_id or "").strip()
        if not card_id:
            return None
        with _LOCK:
            row = self._conn.execute(
                "SELECT owner_id, card_id, baseline, escalated, escalated_at, updated_at "
                "FROM hal_card_rework WHERE owner_id=? AND card_id=?",
                (owner_id, card_id),
            ).fetchone()
        if row is None:
            return None
        record = dict(row)
        record["escalated"] = bool(record.get("escalated"))
        return record

    def open_rework_batch(
        self,
        *,
        owner_id: str,
        card_id: str,
        baseline: int,
        escalated: bool | None = None,
    ) -> None:
        """Start a new round-trip batch for one card.

        ``baseline`` is the board round the batch starts at: the trips that
        follow are ``baseline + 1 .. baseline + max_rounds``. ``escalated`` is
        written only when given, so reopening a batch after a human
        intervention can clear the flag while an escalation can set it.
        """
        card_id = str(card_id or "").strip()
        if not card_id:
            return
        now = _now()
        escalated_at = now if escalated else None
        with _LOCK:
            self._conn.execute(
                "INSERT INTO hal_card_rework "
                "(owner_id, card_id, baseline, escalated, escalated_at, updated_at) "
                "VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(owner_id, card_id) DO UPDATE SET "
                "baseline=excluded.baseline, "
                "escalated=COALESCE(?, hal_card_rework.escalated), "
                "escalated_at=CASE WHEN ? IS NULL THEN hal_card_rework.escalated_at "
                "ELSE ? END, "
                "updated_at=excluded.updated_at",
                (
                    owner_id,
                    card_id,
                    int(baseline),
                    1 if escalated else 0,
                    escalated_at,
                    now,
                    None if escalated is None else (1 if escalated else 0),
                    None if escalated is None else (1 if escalated else 0),
                    escalated_at,
                ),
            )
            self._conn.commit()

    def get_card_escalation(self, owner_id: str, card_id: str) -> dict[str, Any] | None:
        """The takeover QUEUED for this card, or ``None`` when none is pending."""
        card_id = str(card_id or "").strip()
        if not card_id:
            return None
        with _LOCK:
            row = self._conn.execute(
                "SELECT owner_id, card_id, exec_id, created_at "
                "FROM hal_card_escalation WHERE owner_id=? AND card_id=?",
                (owner_id, card_id),
            ).fetchone()
        return dict(row) if row is not None else None

    def mark_card_escalation_pending(
        self, *, owner_id: str, card_id: str, exec_id: str
    ) -> None:
        """Queue ONE takeover for this card.

        This writes only the queue row: the rework baseline and the
        ``escalated`` flag are untouched, so a takeover that is never accepted
        spends nothing and reopens nothing.
        """
        card_id = str(card_id or "").strip()
        exec_id = str(exec_id or "").strip()
        if not card_id or not exec_id:
            return
        now = _now()
        with _LOCK:
            self._conn.execute(
                "INSERT INTO hal_card_escalation "
                "(owner_id, card_id, exec_id, created_at) "
                "VALUES (?,?,?,?) "
                "ON CONFLICT(owner_id, card_id) DO UPDATE SET "
                "exec_id=excluded.exec_id, created_at=excluded.created_at",
                (owner_id, card_id, exec_id, now),
            )
            self._conn.commit()

    def clear_card_escalation(self, owner_id: str, card_id: str) -> int:
        """Drop the queue row (accepted, or the attempt died)."""
        card_id = str(card_id or "").strip()
        if not card_id:
            return 0
        with _LOCK:
            cursor = self._conn.execute(
                "DELETE FROM hal_card_escalation WHERE owner_id=? AND card_id=?",
                (owner_id, card_id),
            )
            self._conn.commit()
            return int(cursor.rowcount or 0)

    def commit_card_escalation(
        self, *, owner_id: str, card_id: str, exec_id: str, fallback_round: int | None = None,
    ) -> str:
        """The takeover was ACCEPTED: open its batch and spend the one shot.

        Use the round from the Run that actually accepted the prompt. A retry
        may return that same Run after the board round has moved on. Older
        receipts without a round can use the frozen trigger round.

        Both writes happen in ONE transaction, so a crash can never leave the
        card with a reopened budget and an unspent takeover (or the reverse).

        Returns ``committed``, ``not_queued`` (nothing to commit), ``stale``
        (the queue row belongs to another execution) or ``unbound`` (no
        dispatched receipt or usable round).
        """
        card_id = str(card_id or "").strip()
        exec_id = str(exec_id or "").strip()
        if not card_id or not exec_id:
            return "not_queued"
        now = _now()
        with _LOCK:
            row = self._conn.execute(
                "SELECT q.exec_id, d.exec_id AS dispatched, d.accepted_round "
                "FROM hal_card_escalation AS q "
                "LEFT JOIN hal_dispatch_receipts AS d "
                "ON d.exec_id=q.exec_id AND d.stage=0 AND d.state=? "
                "WHERE q.owner_id=? AND q.card_id=?",
                (RECEIPT_DISPATCHED, owner_id, card_id),
            ).fetchone()
            if row is None:
                return "not_queued"
            if str(row["exec_id"]) != exec_id:
                return "stale"
            if row["dispatched"] is None:
                return "unbound"
            start = hal_takeover_round(row["accepted_round"])
            if start is None:
                start = hal_takeover_round(fallback_round)
            if start is None:
                return "unbound"
            self._conn.execute(
                "INSERT INTO hal_card_rework "
                "(owner_id, card_id, baseline, escalated, escalated_at, updated_at) "
                "VALUES (?,?,?,1,?,?) "
                "ON CONFLICT(owner_id, card_id) DO UPDATE SET "
                "baseline=excluded.baseline, escalated=1, "
                "escalated_at=excluded.escalated_at, updated_at=excluded.updated_at",
                (owner_id, card_id, int(start), now, now),
            )
            self._conn.execute(
                "DELETE FROM hal_card_escalation WHERE owner_id=? AND card_id=?",
                (owner_id, card_id),
            )
            self._conn.commit()
        return "committed"

    def reopen_rework_batch(
        self, *, owner_id: str, card_id: str, baseline: int
    ) -> str | None:
        """A trusted human reopened a closed budget: retire the takeover with it.

        The queue row belongs to the CLOSED fuse: it is the rescue dispatched by
        the exhaustion the human just overrode. Keeping it would let an old,
        already-scheduled execution take the card back and spend the new batch.
        All three writes are ONE transaction, so a crash can never leave a
        reopened batch beside a live rescue, nor a dropped queue row beside an
        execution that would still be delivered. Returns the exec id that was
        retired (``None`` when nothing was queued).
        """
        card_id = str(card_id or "").strip()
        if not card_id:
            return None
        now = _now()
        with _LOCK:
            row = self._conn.execute(
                "SELECT exec_id FROM hal_card_escalation WHERE owner_id=? AND card_id=?",
                (owner_id, card_id),
            ).fetchone()
            retired = str(row["exec_id"]) if row is not None else None
            self._conn.execute(
                "INSERT INTO hal_card_rework "
                "(owner_id, card_id, baseline, escalated, escalated_at, updated_at) "
                "VALUES (?,?,?,0,NULL,?) "
                "ON CONFLICT(owner_id, card_id) DO UPDATE SET "
                "baseline=excluded.baseline, escalated=0, escalated_at=NULL, "
                "updated_at=excluded.updated_at",
                (owner_id, card_id, int(baseline), now),
            )
            if retired:
                self._conn.execute(
                    "DELETE FROM hal_card_escalation WHERE owner_id=? AND card_id=?",
                    (owner_id, card_id),
                )
                self._conn.execute(
                    "UPDATE hal_workflow_execs SET state=?, detail=?, updated_at=? "
                    "WHERE exec_id=? AND owner_id=? AND state=?",
                    (
                        EXEC_FAILED,
                        "superseded: a trusted human reopened the rework budget",
                        now,
                        retired,
                        owner_id,
                        EXEC_ACTIVE,
                    ),
                )
            self._conn.commit()
        return retired

    def add_notice(
        self,
        *,
        owner_id: str,
        card_id: str | None,
        kind: str,
        detail: str,
        delivered: str | None = None,
        notice_id: str | None = None,
    ) -> bool:
        """Record one stop notice. False when the same notice already exists."""
        now = _now()
        with _LOCK:
            try:
                self._conn.execute(
                    "INSERT INTO hal_notices (notice_id, owner_id, card_id, kind, "
                    "detail, delivered, created_at) VALUES (?,?,?,?,?,?,?)",
                    (
                        notice_id or f"hn{uuid.uuid4().hex}",
                        owner_id,
                        card_id,
                        kind,
                        detail,
                        delivered,
                        now,
                    ),
                )
                self._conn.commit()
                return True
            except sqlite3.IntegrityError:
                return False

    def list_undelivered_notices(
        self, owner_id: str, limit: int = 20
    ) -> list[dict[str, Any]]:
        """Notices whose card comment never landed, oldest first.

        A notice row is the dedup record for one gap (card, revision, role), so
        a delivery that failed must stay visible here and be retried against
        the SAME row: the person is told once, not the row duplicated once per
        attempt. ``delivered IS NULL`` is a notice that had no board to post to
        at all; ``not delivered: ...`` is a comment the board refused.
        """
        with _LOCK:
            rows = self._conn.execute(
                "SELECT notice_id, card_id, kind, detail, delivered, created_at "
                "FROM hal_notices WHERE owner_id=? AND (delivered IS NULL OR "
                "delivered LIKE ?) ORDER BY created_at ASC LIMIT ?",
                (owner_id, f"{NOTICE_PENDING_PREFIX}%", max(1, min(int(limit), 200))),
            ).fetchall()
        return [dict(r) for r in rows]

    def mark_notice_delivered(self, notice_id: str | None, detail: str) -> None:
        if not notice_id:
            return
        with _LOCK:
            self._conn.execute(
                "UPDATE hal_notices SET delivered=? WHERE notice_id=?",
                (detail, notice_id),
            )
            self._conn.commit()

    def list_notices(self, owner_id: str, limit: int = 50) -> list[dict[str, Any]]:
        with _LOCK:
            rows = self._conn.execute(
                "SELECT notice_id, card_id, kind, detail, delivered, created_at "
                "FROM hal_notices WHERE owner_id=? ORDER BY created_at DESC LIMIT ?",
                (owner_id, max(1, min(int(limit), 200))),
            ).fetchall()
        return [dict(r) for r in rows]

def exec_summary(exec_row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "exec_id": exec_row["exec_id"],
        "rule_id": exec_row["rule_id"],
        "rule_name": exec_row["rule_name"],
        "rule_revision": exec_row["rule_revision"],
        "stage": exec_row["stage"],
        "state": exec_row["state"],
        "trigger_event_id": exec_row["trigger_event_id"],
        "trigger_agent": exec_row["trigger_agent"],
        "trigger_kind": exec_row["trigger_kind"],
        "detail": exec_row["detail"],
        "created_at": exec_row["created_at"],
        "updated_at": exec_row["updated_at"],
    }
# HASHI-Fingerprint: hfp_690761c2879a481191a1026339b51141
