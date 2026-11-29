"""HAL v0.1 durable store.

A private SQLite file, deliberately separate from the Session database so HAL
data can never collide with production conversation state and so the whole HAL
feature can be removed by deleting one file. Single-process access is expected
(the Workbench API server owns the runtime loop and the rule endpoints); a
module-level lock keeps concurrent requests honest.
"""
from __future__ import annotations

import json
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

_LOCK = threading.Lock()
_WAL_PRAGMAS = ("PRAGMA journal_mode=WAL;", "PRAGMA synchronous=NORMAL;")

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
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_hal_rules_owner ON hal_rules(owner_id);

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
-- ``dispatch_round`` is the card round observed when the dispatch was ADMITTED.
-- It is the only start line the new batch may use: re-reading the card later
-- (late receipt) over-credits the rescuer, and reading it after a board outage
-- under-credits. Written in the same transaction as the pending receipt, so a
-- crash can never leave an admitted attempt without its evidence.
CREATE TABLE IF NOT EXISTS hal_card_escalation (
    owner_id   TEXT NOT NULL,
    card_id    TEXT NOT NULL,
    exec_id    TEXT NOT NULL,
    created_at TEXT NOT NULL,
    dispatch_round INTEGER,
    PRIMARY KEY (owner_id, card_id)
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
            self._conn.executescript(_SCHEMA)
            self._migrate_exec_dedupe_index()
            self._migrate_rule_enable_cursor()
            self._migrate_rule_migration_key()
            self._migrate_receipt_retry()
            self._migrate_whiteboard_source()
            self._migrate_escalation_dispatch_round()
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

    def _migrate_escalation_dispatch_round(self) -> None:
        """Add the dispatch-round evidence to pre-existing takeover queues.

        A queue row written by an older version has no recorded round. Such a
        row can still be committed the old way only by guessing a start line,
        so it is left ``NULL``: the commit refuses it and the card waits for a
        human instead of being handed a batch nobody can date.

        Caller must already hold ``_LOCK`` (this runs inside ``__init__``).
        """
        cols = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(hal_card_escalation)")
        }
        if "dispatch_round" not in cols:
            self._conn.execute(
                "ALTER TABLE hal_card_escalation ADD COLUMN dispatch_round INTEGER"
            )

    def _migrate_receipt_retry(self) -> None:
        """Add bounded-retry bookkeeping to pre-existing receipt stores."""
        cols = {row["name"] for row in self._conn.execute("PRAGMA table_info(hal_dispatch_receipts)")}
        if "attempts" not in cols:
            self._conn.execute(
                "ALTER TABLE hal_dispatch_receipts ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0"
            )
        if "next_retry_at" not in cols:
            self._conn.execute(
                "ALTER TABLE hal_dispatch_receipts ADD COLUMN next_retry_at REAL"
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
    ) -> tuple[dict[str, Any], bool]:
        name = (name or "").strip()
        if not name:
            raise HalStoreError("rule name is required")
        if not (script or "").strip():
            raise HalStoreError("rule script is required")
        now = _now()
        with _LOCK:
            created = False
            if rule_id is None:
                rule_id = f"hl{uuid.uuid4().hex}"
                created = True
                self._conn.execute(
                    "INSERT INTO hal_rules (rule_id, owner_id, name, script, revision, "
                    "enabled, migration_key, created_at, updated_at) "
                    "VALUES (?,?,?,?,1,0,?,?,?)",
                    (rule_id, owner_id, name, script, migration_key, now, now),
                )
            else:
                row = self._conn.execute(
                    "SELECT revision FROM hal_rules WHERE rule_id=? AND owner_id=?",
                    (rule_id, owner_id),
                ).fetchone()
                if row is None:
                    created = True
                    self._conn.execute(
                        "INSERT INTO hal_rules (rule_id, owner_id, name, script, revision, "
                        "enabled, migration_key, created_at, updated_at) "
                        "VALUES (?,?,?,?,1,0,?,?,?)",
                        (rule_id, owner_id, name, script, migration_key, now, now),
                    )
                else:
                    if expected_revision is not None and int(row["revision"]) != expected_revision:
                        raise HalStoreError("rule revision conflict; refresh before saving")
                    # v0.1 draft semantics: any save to an existing rule returns
                    # it to draft (disabled); the client re-enables explicitly.
                    self._conn.execute(
                        "UPDATE hal_rules SET name=?, script=?, revision=revision+1, "
                        "enabled=0, updated_at=? WHERE rule_id=? AND owner_id=?",
                        (name, script, now, rule_id, owner_id),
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
    ) -> dict[str, Any] | None:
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
                "UPDATE hal_rules SET enabled=?, updated_at=? WHERE rule_id=? AND owner_id=?",
                (1 if enabled else 0, _now(), rule_id, owner_id),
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
    ) -> None:
        """Persist a dispatch receipt.

        ``attempts`` and ``next_retry_at`` are only written when explicitly
        supplied; omitted values leave the existing bookkeeping untouched so a
        pre-dispatch state write can never reset a retry counter.
        """
        now = _now()
        attempts_val = 0 if attempts is None else int(attempts)
        next_retry_val = None if next_retry_at is None else float(next_retry_at)
        update_extra = []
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
                "created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?) "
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
        escalation_evidence: tuple[str, int] | None = None,
    ) -> str:
        """Atomically admit one stage dispatch.

        In a single lock acquisition + commit: verify the rule is still enabled
        and the execution is still active, then write the pre-dispatch receipt.
        This closes the window where a concurrent disable lands between the
        state check and the receipt write.

        ``escalation_evidence`` is ``(card_id, round)`` when this dispatch IS
        the queued automatic takeover. The round is written into the queue row
        inside the SAME transaction as the receipt: an admitted attempt and the
        round it starts at are then one fact, so no crash can leave a takeover
        whose start line has to be guessed later.

        Returns one of ``admitted``, ``rule_disabled``, ``exec_not_active`` or
        ``already_terminal``. A terminal (dispatched/failed) receipt is never
        overwritten; the pre-state write never resets retry bookkeeping.
        """
        now = _now()
        with _LOCK:
            rule_row = self._conn.execute(
                "SELECT enabled FROM hal_rules WHERE rule_id=? AND owner_id=?",
                (rule_id, owner_id),
            ).fetchone()
            if rule_row is None or not int(rule_row["enabled"]):
                return "rule_disabled"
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
            if escalation_evidence is not None:
                esc_card, esc_round = escalation_evidence
                self._conn.execute(
                    "UPDATE hal_card_escalation SET dispatch_round=? "
                    "WHERE owner_id=? AND card_id=? AND exec_id=?",
                    (int(esc_round), owner_id, str(esc_card), exec_id),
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
                "SELECT owner_id, card_id, exec_id, created_at, dispatch_round "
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
                "(owner_id, card_id, exec_id, created_at, dispatch_round) "
                "VALUES (?,?,?,?,NULL) "
                "ON CONFLICT(owner_id, card_id) DO UPDATE SET "
                "exec_id=excluded.exec_id, created_at=excluded.created_at, "
                "dispatch_round=NULL",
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
        self, *, owner_id: str, card_id: str, exec_id: str
    ) -> str:
        """The takeover was ACCEPTED: open its batch and spend the one shot.

        The start line is the round recorded when that very dispatch was
        admitted, read from the queue row in the same transaction that opens
        the batch. It is deliberately NOT re-read from the board here: a late
        receipt would find the card further along and hand the rescuer rounds
        it never lived through, and a board outage at commit time would pin the
        batch back to the round it was queued at.

        Both writes happen in ONE transaction, so a crash can never leave the
        card with a reopened budget and an unspent takeover (or the reverse).

        Returns ``committed``, ``not_queued`` (nothing to commit), ``stale``
        (the queue row belongs to another execution) or ``unbound`` (accepted
        without recorded evidence — the batch stays closed for a human).
        """
        card_id = str(card_id or "").strip()
        exec_id = str(exec_id or "").strip()
        if not card_id or not exec_id:
            return "not_queued"
        now = _now()
        with _LOCK:
            row = self._conn.execute(
                "SELECT exec_id, dispatch_round FROM hal_card_escalation "
                "WHERE owner_id=? AND card_id=?",
                (owner_id, card_id),
            ).fetchone()
            if row is None:
                return "not_queued"
            if str(row["exec_id"]) != exec_id:
                return "stale"
            start = row["dispatch_round"]
            if start is None or isinstance(start, bool) or not isinstance(start, int):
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
