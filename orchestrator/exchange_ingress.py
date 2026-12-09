"""Authenticated Exchange delivery acceptance and PAO scheduling bridge."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import sqlite3
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from datetime import datetime, timedelta, timezone

from orchestrator.exchange_config import ExchangeConfig, load_exchange_config
from orchestrator.exchange_shadow import (
    ShadowInboxOffline,
    deliver_shadow_inbox,
    shadow_inbox_dir,
)
from orchestrator.message_context import (
    CONNECTOR_EVIDENCE_METADATA_KEY,
    seal_connector_evidence,
    verify_connector_evidence,
)
from orchestrator.session_store import SessionNotFound
from remote.exchange_protocol import (
    canonical_json,
    delivery_identity_key,
    delivery_payload_digest,
    send_frame,
    validate_delivery_deadline,
    validate_delivery_frame,
)
from remote.exchange_outbox import ExchangeOutbox
from remote.internet_address import ExchangeAddress, PublicAddress


EXCHANGE_INGRESS_CLAIMS_TYPE = "hashi.exchange-ingress-claims"
EXCHANGE_INGRESS_CLAIMS_VERSION = 1
EXCHANGE_SOURCE = "hchat-exchange"
SCHEDULING_LEASE_SECONDS = 30.0
INBOX_DEDUP_RETENTION_SECONDS = 30 * 24 * 60 * 60
_NEXT_INBOX_ORDER = """
    MAX(
        COALESCE((SELECT MAX(acceptance_order) FROM exchange_inbox), 0),
        COALESCE((SELECT MAX(retry_order) FROM exchange_inbox), 0)
    ) + 1
"""


logger = logging.getLogger(__name__)


class ExchangeIngressError(ValueError):
    code = "INVALID_MESSAGE"
    status = 400


class ExchangeIngressAuthenticationError(ExchangeIngressError):
    code = "AUTH_FAILED"
    status = 401


class ExchangeIngressPermissionError(ExchangeIngressError):
    code = "PERMISSION_DENIED"
    status = 403


class ExchangeIngressConflict(ExchangeIngressError):
    code = "IDEMPOTENCY_CONFLICT"
    status = 409


class ExchangeIngressUnavailable(ExchangeIngressError):
    code = "RECIPIENT_UNAVAILABLE"
    status = 503


@dataclass(frozen=True, slots=True, init=False)
class VerifiedRemotePrincipal:
    """Identity facts constructible only after connector-evidence verification."""

    authority_id: str
    actor_id: str
    registered_instance_id: str
    instance_alias: str
    username: str
    agent_id: str
    address: str
    connection_epoch: str
    delivery_id: str
    grant_revision: int

    @classmethod
    def _verified(
        cls,
        *,
        sender: ExchangeAddress,
        connection_epoch: str,
        delivery_id: str,
        grant_revision: int,
    ) -> "VerifiedRemotePrincipal":
        value = object.__new__(cls)
        for field, item in (
            ("authority_id", sender.authority_id),
            ("actor_id", sender.actor_id),
            ("registered_instance_id", sender.registered_instance_id),
            ("instance_alias", sender.public_address.instance_alias),
            ("username", sender.public_address.username),
            ("agent_id", sender.agent_id),
            ("address", sender.address),
            ("connection_epoch", connection_epoch),
            ("delivery_id", delivery_id),
            ("grant_revision", int(grant_revision)),
        ):
            object.__setattr__(value, field, item)
        return value

    def public_snapshot(self) -> dict[str, Any]:
        return {
            "authority_id": self.authority_id,
            "actor_id": self.actor_id,
            "registered_instance_id": self.registered_instance_id,
            "instance_alias": self.instance_alias,
            "username": self.username,
            "agent_id": self.agent_id,
            "address": self.address,
            "connection_epoch": self.connection_epoch,
            "delivery_id": self.delivery_id,
            "grant_revision": self.grant_revision,
            "assurance": "exchange_verified",
        }


def render_exchange_hchat_prompt(delivery: Mapping[str, Any]) -> str:
    """Build the legacy-compatible display envelope from typed identity."""

    normalized = validate_delivery_frame(dict(delivery))
    sender = ExchangeAddress.from_mapping(normalized["sender"])
    text = str(normalized["content"]["text"])
    from tools.hchat_send import (
        format_hchat_message,
        format_hchat_terminal_reply,
    )

    if normalized["message_type"] == "agent_reply":
        if not text.lstrip().casefold().startswith("[hchat reply from "):
            text = format_hchat_terminal_reply(sender.agent_id, text)
        return format_hchat_message(
            sender.agent_id,
            sender.public_address.instance_address,
            text,
            include_autoreply_instruction=False,
        )
    return format_hchat_message(
        sender.agent_id,
        sender.public_address.instance_address,
        text,
    )


def build_exchange_ingress_claims(
    *,
    delivery: Mapping[str, Any],
    welcome: Mapping[str, Any],
) -> dict[str, Any]:
    normalized = validate_delivery_frame(dict(delivery))
    return {
        "type": EXCHANGE_INGRESS_CLAIMS_TYPE,
        "version": EXCHANGE_INGRESS_CLAIMS_VERSION,
        "connection_epoch": str(welcome.get("epoch") or ""),
        "local_actor_id": str(welcome.get("actor_id") or ""),
        "local_instance_address": str(welcome.get("instance_address") or ""),
        "delivery": normalized,
    }


def _principal_from_claims(
    config: ExchangeConfig,
    claims: Mapping[str, Any],
    *,
    prompt: str,
    now: float,
    require_published: bool = True,
    require_deadline: bool = True,
) -> tuple[VerifiedRemotePrincipal, dict[str, Any]]:
    if (
        claims.get("type") != EXCHANGE_INGRESS_CLAIMS_TYPE
        or claims.get("version") != EXCHANGE_INGRESS_CLAIMS_VERSION
    ):
        raise ExchangeIngressAuthenticationError("invalid Exchange ingress claims")
    if not config.enabled:
        raise ExchangeIngressPermissionError("Exchange is disabled")
    try:
        delivery = validate_delivery_frame(dict(claims.get("delivery") or {}))
        sender = ExchangeAddress.from_mapping(delivery["sender"])
        recipient = ExchangeAddress.from_mapping(delivery["recipient"])
        local_instance = PublicAddress.parse(
            f"x@{str(claims.get('local_instance_address') or '')}"
        )
    except (TypeError, ValueError) as exc:
        raise ExchangeIngressError("invalid Exchange delivery") from exc
    connection_epoch = str(claims.get("connection_epoch") or "")
    local_actor_id = str(claims.get("local_actor_id") or "")
    if (
        not connection_epoch
        or delivery["recipient_epoch"] != connection_epoch
        or sender.authority_id != config.authority_id
        or recipient.authority_id != config.authority_id
        or recipient.registered_instance_id != config.registered_instance_id
        or recipient.actor_id != local_actor_id
        or local_instance.instance_alias != config.instance_alias
        or recipient.public_address.instance_address
        != local_instance.instance_address
    ):
        raise ExchangeIngressPermissionError(
            "Exchange recipient identity binding mismatch"
        )
    if require_published and recipient.agent_id not in config.published_agents:
        raise ExchangeIngressPermissionError("recipient is not published")
    if require_deadline:
        try:
            validate_delivery_deadline(delivery, now=now)
        except ValueError as exc:
            raise ExchangeIngressError("Exchange delivery expired") from exc
    rendered = render_exchange_hchat_prompt(delivery)
    if rendered != str(prompt):
        raise ExchangeIngressAuthenticationError(
            "Exchange prompt/evidence binding mismatch"
        )
    principal = VerifiedRemotePrincipal._verified(
        sender=sender,
        connection_epoch=connection_epoch,
        delivery_id=delivery["delivery_id"],
        grant_revision=delivery["grant_revision"],
    )
    return principal, delivery


@dataclass(frozen=True, slots=True)
class InboxRecord:
    inbox_key: str
    idempotency_key: str
    payload_digest: str
    delivery: dict[str, Any]
    state: str
    request_id: str | None
    run_id: str | None
    session_id: str | None
    message_id: str | None
    confirmation_id: str | None
    confirmation_owner_id: str | None
    accepted_at: float
    updated_at: float
    replayed: bool = False


class ExchangeInbox:
    """Minimal PAO-owned acceptance ledger; not a second conversation history."""

    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        try:
            self.path.parent.chmod(0o700)
        except OSError:
            pass
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS exchange_inbox (
                    inbox_key TEXT PRIMARY KEY,
                    idempotency_key TEXT NOT NULL UNIQUE,
                    payload_digest TEXT NOT NULL,
                    delivery_json TEXT NOT NULL,
                    target_agent TEXT NOT NULL,
                    state TEXT NOT NULL,
                    request_id TEXT,
                    run_id TEXT,
                    session_id TEXT,
                    message_id TEXT,
                    confirmation_id TEXT,
                    confirmation_owner_id TEXT,
                    accepted_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )
            columns = {
                str(row[1])
                for row in connection.execute("PRAGMA table_info(exchange_inbox)")
            }
            for column_name in ("confirmation_id", "confirmation_owner_id"):
                if column_name not in columns:
                    connection.execute(
                        f"ALTER TABLE exchange_inbox ADD COLUMN {column_name} TEXT"
                    )
            if "acceptance_order" not in columns:
                connection.execute(
                    "ALTER TABLE exchange_inbox ADD COLUMN acceptance_order INTEGER"
                )
            if "retry_order" not in columns:
                connection.execute("ALTER TABLE exchange_inbox ADD COLUMN retry_order INTEGER")
                connection.execute("DROP TRIGGER IF EXISTS exchange_inbox_assign_acceptance_order")
            connection.execute(
                "CREATE INDEX IF NOT EXISTS exchange_inbox_retry_order ON exchange_inbox(retry_order)"
            )
            # Keep the legacy committed insertion order; wall time can tie or regress.
            last_order = int(connection.execute(
                f"SELECT ({_NEXT_INBOX_ORDER}) - 1"
            ).fetchone()[0])
            legacy = connection.execute(
                "SELECT inbox_key FROM exchange_inbox WHERE acceptance_order IS NULL ORDER BY rowid"
            ).fetchall()
            connection.executemany(
                "UPDATE exchange_inbox SET acceptance_order=? WHERE inbox_key=?",
                ((last_order + offset, row["inbox_key"]) for offset, row in enumerate(legacy, 1)),
            )
            connection.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS exchange_inbox_acceptance_order "
                "ON exchange_inbox(acceptance_order)"
            )
            # Assign in the INSERT transaction, including in-flight legacy writers.
            connection.execute(
                f"""
                CREATE TRIGGER IF NOT EXISTS exchange_inbox_assign_acceptance_order
                AFTER INSERT ON exchange_inbox WHEN NEW.acceptance_order IS NULL
                BEGIN
                    UPDATE exchange_inbox
                    SET acceptance_order=({_NEXT_INBOX_ORDER})
                    WHERE inbox_key=NEW.inbox_key;
                END
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS exchange_inbox_pending
                ON exchange_inbox(state, updated_at)
                """
            )
        try:
            self.path.chmod(0o600)
        except OSError:
            pass

    @contextmanager
    def _connection(self):
        # The inbox shares state/sessions.sqlite3 with every Function Worker and
        # the Core, so a 200ms busy timeout lost normal write races (observed
        # 547-1391ms) and surfaced SQLITE_BUSY as "inbox recovery failed". Wait
        # a bounded 5s; the recovery loop still retries any genuine failure.
        connection = sqlite3.connect(str(self.path), timeout=5.0)
        try:
            connection.execute("PRAGMA busy_timeout = 5000")
            connection.row_factory = sqlite3.Row
            with connection:
                yield connection
        finally:
            connection.close()

    @staticmethod
    def _record(row: sqlite3.Row, *, replayed: bool = False) -> InboxRecord:
        return InboxRecord(
            inbox_key=str(row["inbox_key"]),
            idempotency_key=str(row["idempotency_key"]),
            payload_digest=str(row["payload_digest"]),
            delivery=json.loads(str(row["delivery_json"])),
            state=str(row["state"]),
            request_id=(
                str(row["request_id"]) if row["request_id"] is not None else None
            ),
            run_id=str(row["run_id"]) if row["run_id"] is not None else None,
            session_id=(
                str(row["session_id"]) if row["session_id"] is not None else None
            ),
            message_id=(
                str(row["message_id"]) if row["message_id"] is not None else None
            ),
            confirmation_id=(
                str(row["confirmation_id"])
                if row["confirmation_id"] is not None
                else None
            ),
            confirmation_owner_id=(
                str(row["confirmation_owner_id"])
                if row["confirmation_owner_id"] is not None
                else None
            ),
            accepted_at=float(row["accepted_at"]),
            updated_at=float(row["updated_at"]),
            replayed=replayed,
        )

    def accept(self, delivery: Mapping[str, Any]) -> InboxRecord:
        normalized = validate_delivery_frame(dict(delivery))
        identity = delivery_identity_key(normalized)
        inbox_key = hashlib.sha256(identity.encode("utf-8")).hexdigest()
        idempotency_key = f"exchange-{inbox_key}"
        digest = delivery_payload_digest(normalized)
        recipient = ExchangeAddress.from_mapping(normalized["recipient"])
        rendered = canonical_json(normalized).decode("ascii")
        now = time.time()
        with self._lock, self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM exchange_inbox WHERE inbox_key=?",
                (inbox_key,),
            ).fetchone()
            if row is not None:
                if str(row["payload_digest"]) != digest:
                    raise ExchangeIngressConflict(
                        "Exchange message ID conflicts with accepted payload"
                    )
                return self._record(row, replayed=True)
            connection.execute(
                """
                INSERT INTO exchange_inbox(
                    inbox_key, idempotency_key, payload_digest, delivery_json,
                    target_agent, state, accepted_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'accepted', ?, ?)
                """,
                (
                    inbox_key,
                    idempotency_key,
                    digest,
                    rendered,
                    recipient.agent_id,
                    now,
                    now,
                ),
            )
            row = connection.execute(
                "SELECT * FROM exchange_inbox WHERE inbox_key=?",
                (inbox_key,),
            ).fetchone()
        return self._record(row)

    def get(self, inbox_key: str) -> InboxRecord | None:
        with self._lock, self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM exchange_inbox WHERE inbox_key=?",
                (str(inbox_key),),
            ).fetchone()
        return self._record(row) if row is not None else None

    def claim(
        self,
        inbox_key: str,
        *,
        now: float | None = None,
        recover_scheduled: bool = False,
        recover_leased: bool = False,
    ) -> InboxRecord | None:
        timestamp = time.time() if now is None else float(now)
        stale_before = timestamp - SCHEDULING_LEASE_SECONDS
        with self._lock, self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM exchange_inbox WHERE inbox_key=?",
                (str(inbox_key),),
            ).fetchone()
            if row is None:
                return None
            current_state = str(row["state"])
            if current_state not in {"accepted", "scheduling", "scheduled"}:
                return None
            if current_state == "scheduled" and not recover_scheduled:
                return None
            if (
                current_state == "scheduling"
                and float(row["updated_at"]) > stale_before
                and not recover_leased
            ):
                return None
            connection.execute(
                """
                UPDATE exchange_inbox
                SET state='scheduling', updated_at=?
                WHERE inbox_key=?
                """,
                (timestamp, str(inbox_key)),
            )
            row = connection.execute(
                "SELECT * FROM exchange_inbox WHERE inbox_key=?",
                (str(inbox_key),),
            ).fetchone()
        return self._record(row)

    def release(self, inbox_key: str, *, claimed_at: float | None = None) -> None:
        """Release this claim to the tail of the durable recovery order."""
        now = time.time()
        with self._lock, self._connection() as connection:
            connection.execute(
                f"""
                UPDATE exchange_inbox
                SET state='accepted', updated_at=?, retry_order=({_NEXT_INBOX_ORDER})
                WHERE inbox_key=? AND state='scheduling'
                    AND (? IS NULL OR updated_at=?)
                """,
                (now, str(inbox_key), claimed_at, claimed_at),
            )

    def mark_pending_confirmation(
        self,
        inbox_key: str,
        *,
        confirmation_id: str,
        owner_id: str,
    ) -> InboxRecord:
        now = time.time()
        with self._lock, self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                UPDATE exchange_inbox
                SET state='pending_confirmation', confirmation_id=?,
                    confirmation_owner_id=?, updated_at=?
                WHERE inbox_key=? AND state IN ('accepted', 'pending_confirmation')
                """,
                (
                    str(confirmation_id),
                    str(owner_id),
                    now,
                    str(inbox_key),
                ),
            )
            row = connection.execute(
                "SELECT * FROM exchange_inbox WHERE inbox_key=?",
                (str(inbox_key),),
            ).fetchone()
        if row is None:
            raise ExchangeIngressError("Exchange inbox record disappeared")
        record = self._record(row)
        if record.confirmation_id != str(confirmation_id):
            raise ExchangeIngressConflict("Exchange confirmation identity conflict")
        return record

    def release_confirmation(
        self,
        inbox_key: str,
        *,
        confirmation_id: str,
    ) -> InboxRecord:
        now = time.time()
        with self._lock, self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            changed = connection.execute(
                """
                UPDATE exchange_inbox
                SET state='accepted', updated_at=?
                WHERE inbox_key=? AND state='pending_confirmation'
                  AND confirmation_id=?
                """,
                (now, str(inbox_key), str(confirmation_id)),
            ).rowcount
            row = connection.execute(
                "SELECT * FROM exchange_inbox WHERE inbox_key=?",
                (str(inbox_key),),
            ).fetchone()
        if row is None:
            raise ExchangeIngressError("Exchange inbox record disappeared")
        record = self._record(row)
        if changed != 1 and record.state not in {"accepted", "scheduling", "scheduled", "displayed"}:
            raise ExchangeIngressConflict("Exchange confirmation is no longer releasable")
        return record

    def restore_pending_confirmation(self, inbox_key: str) -> None:
        now = time.time()
        with self._lock, self._connection() as connection:
            connection.execute(
                """
                UPDATE exchange_inbox
                SET state='pending_confirmation', updated_at=?
                WHERE inbox_key=? AND state IN ('accepted', 'scheduling')
                  AND confirmation_id IS NOT NULL
                """,
                (now, str(inbox_key)),
            )

    def mark_confirmation_terminal(
        self,
        inbox_key: str,
        *,
        state: str,
    ) -> InboxRecord:
        normalized = str(state).strip().casefold()
        if normalized not in {
            "discarded",
            "confirmation_expired",
            "confirmation_superseded",
        }:
            raise ValueError("invalid Exchange confirmation terminal state")
        now = time.time()
        with self._lock, self._connection() as connection:
            connection.execute(
                """
                UPDATE exchange_inbox SET state=?, updated_at=?
                WHERE inbox_key=? AND state='pending_confirmation'
                """,
                (normalized, now, str(inbox_key)),
            )
            row = connection.execute(
                "SELECT * FROM exchange_inbox WHERE inbox_key=?",
                (str(inbox_key),),
            ).fetchone()
        if row is None:
            raise ExchangeIngressError("Exchange inbox record disappeared")
        return self._record(row)

    def mark_displayed(
        self,
        inbox_key: str,
        *,
        session_id: str,
        message_id: str,
    ) -> InboxRecord:
        now = time.time()
        with self._lock, self._connection() as connection:
            connection.execute(
                """
                UPDATE exchange_inbox
                SET state='displayed', session_id=?, message_id=?, updated_at=?
                WHERE inbox_key=?
                """,
                (str(session_id), str(message_id), now, str(inbox_key)),
            )
            row = connection.execute(
                "SELECT * FROM exchange_inbox WHERE inbox_key=?",
                (str(inbox_key),),
            ).fetchone()
        if row is None:
            raise ExchangeIngressError("Exchange inbox record disappeared")
        return self._record(row)

    def mark_scheduled(
        self,
        inbox_key: str,
        *,
        request_id: str,
        run_id: str | None,
        session_id: str | None,
        message_id: str | None,
        redact_delivery: bool = False,
    ) -> InboxRecord:
        now = time.time()
        with self._lock, self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                UPDATE exchange_inbox
                SET state='scheduled', request_id=?, run_id=?, session_id=?,
                    message_id=?, updated_at=?,
                    delivery_json=CASE WHEN ? THEN '{}' ELSE delivery_json END
                WHERE inbox_key=?
                """,
                (
                    str(request_id),
                    str(run_id) if run_id else None,
                    str(session_id) if session_id else None,
                    str(message_id) if message_id else None,
                    now,
                    redact_delivery,
                    str(inbox_key),
                ),
            )
            row = connection.execute(
                "SELECT * FROM exchange_inbox WHERE inbox_key=?",
                (str(inbox_key),),
            ).fetchone()
        if row is None:
            raise ExchangeIngressError("Exchange inbox record disappeared")
        return self._record(row)

    def redact_scheduled(self, inbox_key: str) -> None:
        """Drop the duplicate body after PAO no longer needs queue recovery."""

        with self._lock, self._connection() as connection:
            connection.execute(
                """
                UPDATE exchange_inbox
                SET delivery_json='{}'
                WHERE inbox_key=? AND state='scheduled'
                """,
                (str(inbox_key),),
            )

    def purge(
        self,
        *,
        now: float | None = None,
        retention_seconds: float = INBOX_DEDUP_RETENTION_SECONDS,
    ) -> int:
        """Compact completed Shadow receipts and remove expired scheduled markers."""

        timestamp = time.time() if now is None else float(now)
        cutoff = timestamp - max(0.0, float(retention_seconds))
        with self._lock, self._connection() as connection:
            # Older Shadow writes committed the same filename as both receipt
            # IDs after the file moved into the inbox. A queued Run uses local
            # Run, Session and Message IDs instead. Keep the original receipt
            # timestamp so the same retention window applies to the marker.
            connection.execute(
                """
                UPDATE exchange_inbox SET delivery_json='{}'
                WHERE state='scheduled' AND delivery_json!='{}'
                  AND run_id IS NULL AND session_id IS NULL
                  AND request_id=message_id
                  AND request_id GLOB 'message_????????_??????_??????_*.md'
                """
            )
            cursor = connection.execute(
                """
                DELETE FROM exchange_inbox
                WHERE state='scheduled' AND delivery_json='{}'
                  AND updated_at<=?
                """,
                (cutoff,),
            )
            return int(cursor.rowcount)

    def pending(
        self,
        *,
        limit: int = 100,
        include_leased: bool = False,
    ) -> list[InboxRecord]:
        cutoff = time.time() - SCHEDULING_LEASE_SECONDS
        with self._lock, self._connection() as connection:
            rows = connection.execute(
                """
                SELECT * FROM exchange_inbox
                WHERE state='accepted'
                   OR (state='scheduling' AND (? OR updated_at <= ?))
                ORDER BY COALESCE(retry_order, acceptance_order), acceptance_order
                LIMIT ?
                """,
                (
                    1 if include_leased else 0,
                    cutoff,
                    max(1, min(int(limit), 100)),
                ),
            ).fetchall()
        return [self._record(row) for row in rows]

    def scheduled(self, *, limit: int = 100) -> list[InboxRecord]:
        with self._lock, self._connection() as connection:
            rows = connection.execute(
                """
                SELECT * FROM exchange_inbox
                WHERE state='scheduled' AND delivery_json!='{}'
                ORDER BY acceptance_order
                LIMIT ?
                """,
                (max(1, min(int(limit), 100)),),
            ).fetchall()
        return [self._record(row) for row in rows]

    def pending_confirmations(self, *, limit: int = 100) -> list[InboxRecord]:
        with self._lock, self._connection() as connection:
            rows = connection.execute(
                """
                SELECT * FROM exchange_inbox
                WHERE state='pending_confirmation'
                ORDER BY acceptance_order
                LIMIT ?
                """,
                (max(1, min(int(limit), 100)),),
            ).fetchall()
        return [self._record(row) for row in rows]


class ExchangeIngressService:
    def __init__(
        self,
        *,
        hashi_root: Path | str,
        runtime_map: Callable[[], Mapping[str, Any]],
        session_store: Any,
    ):
        self._storage_lock = asyncio.Lock()
        self._recovery_lock = asyncio.Lock()
        self.hashi_root = Path(hashi_root)
        self._runtime_map = runtime_map
        self.session_store = session_store
        authoritative_db = getattr(
            session_store,
            "db_path",
            self.hashi_root / "state" / "sessions.sqlite3",
        )
        self.inbox = ExchangeInbox(
            authoritative_db
        )
        self.outbox = ExchangeOutbox(
            self.hashi_root / "state" / "exchange_outbox.sqlite3"
        )

    async def _storage_call(self, call, /, *args, **kwargs):
        # Whole synchronous transactions (including lock wait/commit/close) stay
        # on one worker. Cancellation drains that worker before releasing ownership.
        async with self._storage_lock:
            task = asyncio.create_task(asyncio.to_thread(call, *args, **kwargs))
            cancelled = False
            while True:
                try:
                    result = await asyncio.shield(task)
                    break
                except asyncio.CancelledError:
                    cancelled = True
                    if task.cancelled():
                        raise
                except Exception as exc:
                    logger.warning(
                        "Exchange storage operation failed stage=%s sqlite_code=%s sqlite_name=%s",
                        getattr(call, "__name__", "storage"),
                        getattr(exc, "sqlite_errorcode", None),
                        getattr(exc, "sqlite_errorname", None),
                    )
                    if cancelled:
                        raise asyncio.CancelledError() from None
                    raise
            if cancelled:
                raise asyncio.CancelledError()
            return result

    @staticmethod
    def _delivery_status_notice(
        delivery: Mapping[str, Any],
    ) -> dict[str, str] | None:
        from orchestrator.hchat_delivery_status import decode_delivery_status

        content = delivery.get("content")
        if not isinstance(content, Mapping):
            return None
        return decode_delivery_status(str(content.get("text") or ""))

    def _queue_sender_status(
        self,
        record: InboxRecord,
        *,
        state: str,
        reason: str | None = None,
    ) -> None:
        """Persist one reverse Exchange status using the original identity tuple."""

        from orchestrator.hchat_delivery_status import (
            delivery_status_message_id,
            encode_delivery_status,
        )

        delivery = record.delivery
        sender = ExchangeAddress.from_mapping(delivery["sender"])
        recipient = ExchangeAddress.from_mapping(delivery["recipient"])
        original_message_id = str(delivery["message_id"])
        message_id = delivery_status_message_id(original_message_id, state)
        created = (
            datetime.now(timezone.utc)
            if state == "executed"
            else datetime.fromtimestamp(
                float(record.updated_at), timezone.utc
            ).astimezone(timezone.utc)
        )
        created_at = created.isoformat().replace("+00:00", "Z")
        expires_at = (created + timedelta(minutes=10)).isoformat().replace(
            "+00:00", "Z"
        )
        frame = send_frame(
            message_id=message_id,
            conversation_id=str(delivery["conversation_id"]),
            from_agent=recipient.agent_id,
            to=sender.to_mapping(),
            created_at=created_at,
            expires_at=expires_at,
            message_type="agent_reply",
            in_reply_to=original_message_id,
            text=encode_delivery_status(
                original_message_id=original_message_id,
                state=state,
                reason=reason,
            ),
        )
        self.outbox.put(frame)

    def _verified(
        self,
        *,
        evidence: Any,
        prompt: str,
        require_published: bool = True,
        require_deadline: bool = True,
    ) -> tuple[VerifiedRemotePrincipal, dict[str, Any]]:
        claims = verify_connector_evidence(
            self.hashi_root,
            evidence=evidence,
            prompt=prompt,
        )
        if not isinstance(claims, Mapping):
            raise ExchangeIngressAuthenticationError(
                "Exchange connector evidence is missing or invalid"
            )
        try:
            config = load_exchange_config(self.hashi_root)
        except (OSError, ValueError) as exc:
            raise ExchangeIngressUnavailable(
                "Exchange configuration is unavailable"
            ) from exc
        return _principal_from_claims(
            config,
            claims,
            prompt=prompt,
            now=time.time(),
            require_published=require_published,
            require_deadline=require_deadline,
        )

    def accept(self, *, evidence: Any, prompt: str) -> InboxRecord:
        _principal, delivery = self._verified(
            evidence=evidence,
            prompt=prompt,
        )
        self._verify_reply_correlation(delivery)
        recipient = ExchangeAddress.from_mapping(delivery["recipient"])
        runtime = self._runtime_map().get(recipient.agent_id)
        if runtime is None or getattr(runtime, "startup_success", True) is False:
            # A Shadow agent runs no Worker: its inbox is the durable
            # destination.  Resolve it with the same helper scheduling uses so
            # acceptance and scheduling cannot disagree about who is a Shadow
            # recipient.  Every other recipient keeps the rejection.
            if shadow_inbox_dir(self.hashi_root, recipient.agent_id) is None:
                raise ExchangeIngressPermissionError(
                    "Exchange recipient runtime is unavailable"
                )
        return self.inbox.accept(delivery)

    async def accept_async(self, *, evidence: Any, prompt: str) -> InboxRecord:
        return await self._storage_call(self.accept, evidence=evidence, prompt=prompt)

    def _verify_reply_correlation(
        self,
        delivery: Mapping[str, Any],
    ) -> None:
        """Require an inbound reply to match the original local outbound tuple."""

        if delivery.get("message_type") != "agent_reply":
            return
        try:
            status_notice = self._delivery_status_notice(delivery)
        except ValueError as exc:
            raise ExchangeIngressPermissionError(
                "Exchange delivery status envelope is invalid"
            ) from exc
        correlation = self.outbox.get_correlation(
            str(delivery.get("in_reply_to") or "")
        )
        sender = ExchangeAddress.from_mapping(delivery["sender"])
        recipient = ExchangeAddress.from_mapping(delivery["recipient"])
        if (
            correlation is None
            or (
                correlation.message_type != "agent_message"
                and not (
                    status_notice is not None
                    and correlation.message_type == "agent_reply"
                )
            )
            or correlation.accepted_at is None
            or correlation.delivery_state in {"rejected", "expired"}
            or correlation.from_agent != recipient.agent_id
            or correlation.conversation_id != delivery["conversation_id"]
            or correlation.recipient != sender.to_mapping()
        ):
            raise ExchangeIngressPermissionError(
                "Exchange reply does not match a local outbound request"
            )
        if (
            status_notice is not None
            and status_notice["original_message_id"]
            != str(delivery.get("in_reply_to") or "")
        ):
            raise ExchangeIngressPermissionError(
                "Exchange delivery status does not match its correlation"
            )
        if status_notice is not None:
            from orchestrator.hchat_delivery_status import (
                delivery_status_message_id,
            )

            if str(delivery.get("message_id") or "") != delivery_status_message_id(
                status_notice["original_message_id"], status_notice["state"]
            ):
                raise ExchangeIngressPermissionError(
                    "Exchange delivery status identity is invalid"
                )

    async def schedule(
        self,
        *,
        evidence: Any,
        prompt: str,
    ) -> InboxRecord:
        principal, delivery = self._verified(
            evidence=evidence,
            prompt=prompt,
            # Durable acceptance already enforced the 10-minute transport
            # deadline.  Scheduling and a later 15-minute confirmation must
            # not retroactively expire an item that arrived in time.
            require_deadline=False,
        )
        identity = delivery_identity_key(delivery)
        inbox_key = hashlib.sha256(identity.encode("utf-8")).hexdigest()
        current = await self._storage_call(self.inbox.get, inbox_key)
        if current is None:
            raise ExchangeIngressError("Exchange delivery was not durably accepted")
        if current.state == "pending_confirmation":
            await self._storage_call(self._queue_sender_status,
                current,
                state="awaiting_confirmation",
            )
            return current
        terminal_status = {
            "discarded": "discarded",
            "confirmation_expired": "confirmation_expired",
            "confirmation_superseded": "confirmation_superseded",
        }.get(current.state)
        if terminal_status is not None:
            await self._storage_call(self._queue_sender_status,
                current,
                state=terminal_status,
                reason=(
                    "confirmation_timeout_15m"
                    if terminal_status == "confirmation_expired"
                    else "session_context_advanced"
                    if terminal_status == "confirmation_superseded"
                    else None
                ),
            )
            return current
        if current.state in {"displayed", "scheduled"}:
            return current
        recipient = ExchangeAddress.from_mapping(delivery["recipient"])
        sender = ExchangeAddress.from_mapping(delivery["sender"])
        status_notice = self._delivery_status_notice(delivery)
        if status_notice is not None:
            return await self._schedule_key(inbox_key)
        from orchestrator.hchat_freshness_gate import (
            check_hchat_freshness_and_register,
        )

        is_reply = delivery["message_type"] == "agent_reply"
        observed_owners = await self._storage_call(self.session_store.conversation_owner_ids,
            agent_id=recipient.agent_id
        )
        user_owners = [
            owner for owner in observed_owners if not str(owner).startswith("exchange:")
        ]
        confirmation_owner = (
            user_owners[0]
            if len(user_owners) == 1
            else f"exchange:{principal.authority_id}:{principal.actor_id}"
        )
        is_fresh, confirmation = await self._storage_call(check_hchat_freshness_and_register,
            store=self.session_store,
            originated_at=delivery.get("created_at"),
            received_at=datetime.fromtimestamp(current.accepted_at, timezone.utc),
            is_remote=True,
            to_agent=recipient.agent_id,
            from_agent=sender.agent_id,
            from_instance=principal.registered_instance_id,
            message_id=str(delivery["message_id"]),
            text=str(delivery["content"]["text"]),
            is_reply=is_reply,
            transport="exchange",
            connector_id="hchat_exchange",
            owner_id=confirmation_owner,
            idempotency_key=f"hchat:{delivery['message_id']}",
            canonical_text=str(delivery["content"]["text"]),
            payload_to_execute={
                "execution_kind": "exchange_inbox",
                "inbox_key": inbox_key,
                "originated_at": delivery.get("created_at"),
            },
        )
        if not is_fresh and confirmation is not None:
            pending = await self._storage_call(self.inbox.mark_pending_confirmation,
                inbox_key,
                confirmation_id=confirmation["confirmation_id"],
                owner_id=confirmation["owner_id"],
            )
            await self._storage_call(self._queue_sender_status,
                pending,
                state="awaiting_confirmation",
            )
            return pending
        return await self._schedule_key(inbox_key)

    async def confirm_pending(
        self,
        inbox_key: str,
        *,
        confirmation_id: str,
    ) -> InboxRecord:
        """Release exactly one Exchange inbox item after its bound decision."""

        record = await self._storage_call(self.inbox.get, inbox_key)
        if record is None:
            raise ExchangeIngressError("Exchange inbox record not found")
        if record.state in {"scheduled", "displayed"}:
            return record
        if record.confirmation_id != str(confirmation_id):
            raise ExchangeIngressConflict("Exchange confirmation identity mismatch")
        await self._storage_call(self.inbox.release_confirmation,
            inbox_key,
            confirmation_id=confirmation_id,
        )
        try:
            return await self._schedule_key(inbox_key)
        except Exception:
            await self._storage_call(self.inbox.restore_pending_confirmation, inbox_key)
            raise

    @staticmethod
    def _runtime_claims(
        principal: VerifiedRemotePrincipal,
        delivery: Mapping[str, Any],
    ) -> dict[str, Any]:
        from orchestrator.hchat_freshness_gate import hchat_payload_digest

        recipient = ExchangeAddress.from_mapping(delivery["recipient"])
        message_id = str(delivery["message_id"])
        logical_digest = hchat_payload_digest(
            message_id=message_id,
            originated_at=delivery.get("created_at"),
            from_agent=principal.agent_id,
            from_instance=principal.registered_instance_id,
            to_agent=recipient.agent_id,
            is_reply=delivery.get("message_type") == "agent_reply",
            text=str(delivery["content"]["text"]),
        )
        return {
            "_message_source_reserved": "hchat",
            "_hchat_context": {
                "from_agent": principal.agent_id,
                "from_instance": principal.registered_instance_id,
                "from_address": principal.address,
                "to_agent": recipient.agent_id,
                "to_instance": recipient.registered_instance_id,
                "to_address": recipient.address,
                "sender_assurance": "exchange_verified",
                "network_authentication": "exchange_wss",
                "authenticated_peer": principal.registered_instance_id,
                "relay_chain": [principal.address],
                "message_id": message_id,
                "originated_at": delivery.get("created_at"),
                "message_type": delivery.get("message_type"),
                "idempotency_key": f"hchat:{message_id}",
                "payload_digest": logical_digest,
                "origin_instance": {
                    "id": principal.registered_instance_id,
                    "assurance": "exchange_verified",
                },
                "remote_principal": principal.public_snapshot(),
                "exchange_message": {
                    "message_id": message_id,
                    "conversation_id": delivery["conversation_id"],
                    "message_type": delivery["message_type"],
                    "in_reply_to": delivery["in_reply_to"],
                    "expires_at": delivery["expires_at"],
                    "authorization_expires_at": delivery[
                        "authorization_expires_at"
                    ],
                },
            },
        }

    async def _schedule_key(
        self,
        inbox_key: str,
        *,
        recover_scheduled: bool = False,
        recover_leased: bool = False,
    ) -> InboxRecord:
        current = await self._storage_call(self.inbox.get, inbox_key)
        if current is None:
            raise ExchangeIngressError("Exchange inbox record not found")
        if current.state == "scheduled" and not recover_scheduled:
            return current
        record = None

        def claim_for_schedule():
            # _storage_call drains the worker before propagating cancellation.
            # Retain its actual result even when that await cannot return it.
            nonlocal record
            record = self.inbox.claim(
                inbox_key,
                recover_scheduled=recover_scheduled,
                recover_leased=recover_leased,
            )
            return record

        try:
            await self._storage_call(claim_for_schedule)
            if record is None:
                current = await self._storage_call(self.inbox.get, inbox_key)
                if current is not None:
                    return current
                raise ExchangeIngressError("Exchange inbox record not found")
            config = await self._storage_call(load_exchange_config, self.hashi_root)
            prompt = render_exchange_hchat_prompt(record.delivery)
            # A Shadow agent has no runtime: its durable destination is its own
            # inbox, so commit the delivery there instead of demanding a Worker.
            try:
                shadow_message = await self._storage_call(
                    deliver_shadow_inbox,
                    self.hashi_root,
                    record.delivery,
                    prompt,
                    identity=record.inbox_key,
                )
            except ShadowInboxOffline as exc:
                # The watcher is not running.  Raise the retryable ingress
                # error so the record is released back to ``accepted`` and the
                # recovery loop retries it; scheduling it as if a Worker had
                # taken it would report ``scheduled`` with no inbox file.
                raise ExchangeIngressUnavailable(
                    "Shadow inbox watcher is offline: " + str(exc.reason)
                ) from exc
            if shadow_message is not None:
                return await self._storage_call(
                    self.inbox.mark_scheduled,
                    inbox_key,
                    request_id=shadow_message,
                    run_id=None,
                    session_id=None,
                    message_id=shadow_message,
                    redact_delivery=True,
                )
            # The message was already accepted under a live publish decision.
            # A later unpublish blocks new acceptance but does not discard this
            # committed message.
            claims = build_exchange_ingress_claims(
                delivery=record.delivery,
                welcome={
                    "epoch": record.delivery["recipient_epoch"],
                    "actor_id": record.delivery["recipient"]["actor_id"],
                    "instance_address": PublicAddress.parse(
                        record.delivery["recipient"]["address"]
                    ).instance_address,
                },
            )
            principal, delivery = _principal_from_claims(
                config,
                claims,
                prompt=prompt,
                now=time.time(),
                require_published=False,
                require_deadline=False,
            )
            recipient = ExchangeAddress.from_mapping(delivery["recipient"])
            fallback_exchange_owner_id = (
                f"exchange:{principal.authority_id}:{principal.actor_id}"
            )
            observed_owners = await self._storage_call(self.session_store.conversation_owner_ids,
                agent_id=recipient.agent_id
            )
            user_owners = [
                owner
                for owner in observed_owners
                if not str(owner).startswith("exchange:")
            ]
            target_owner_id = str(
                record.confirmation_owner_id
                or (
                    user_owners[0]
                    if len(user_owners) == 1
                    else fallback_exchange_owner_id
                )
            )
            target_session = await self._storage_call(self.session_store.resolve_primary_session,
                owner_id=target_owner_id,
                agent_id=recipient.agent_id,
                establish=True,
            )
            from orchestrator.hchat_reply_policy import (
                REPLY_POLICY_RECEIPT,
                normalize_reply_policy,
                wire_reply_policy,
            )

            # A message's sender may say what should happen to our answer, but
            # a *reply* answers a message we sent: only our own record decides
            # whether it starts a turn.  Exchange v1 send frames cannot carry
            # the field and the sender refuses the explicit modes on this
            # route, so a reply here is always the documented default receipt.
            # A policy claimed by the answer itself never starts a turn.
            delivery_is_reply = delivery["message_type"] == "agent_reply"
            reply_policy = (
                REPLY_POLICY_RECEIPT
                if delivery_is_reply
                else normalize_reply_policy(delivery.get("reply_policy"))
            )
            if delivery_is_reply:
                from orchestrator.hchat_delivery_status import (
                    delivery_status_display_text,
                )

                status_notice = self._delivery_status_notice(delivery)
                visible_text = (
                    delivery_status_display_text(status_notice)
                    if status_notice is not None
                    else str(delivery["content"]["text"])
                )
                presentation_kind = (
                    "status" if status_notice is not None else "reply"
                )
                displayed = await self._storage_call(self.session_store.append_presentation_message,
                    session_id=target_session["session_id"],
                    owner_id=target_owner_id,
                    agent_id=recipient.agent_id,
                    role="assistant",
                    text=visible_text,
                    source=f"hchat-exchange-{presentation_kind}",
                    idempotency_key=(
                        f"hchat-status:{delivery['message_id']}"
                        if status_notice is not None
                        else f"hchat-display:{delivery['message_id']}"
                    ),
                    presentation_channel=f"hchat-{presentation_kind}",
                    history_eligible=presentation_kind == "reply",
                    message_context={
                        "system_exchange": True,
                        "system_exchange_kind": presentation_kind,
                        "system_exchange_terminal": True,
                        "hchat_reply_archived": presentation_kind == "reply",
                        "hchat_message_id": delivery["message_id"],
                        "hchat_from_agent": principal.agent_id,
                        "hchat_from_instance": principal.registered_instance_id,
                        "exchange_inbox_key": inbox_key,
                        **(
                            {
                                "hchat_original_message_id": status_notice[
                                    "original_message_id"
                                ],
                                "hchat_delivery_status": status_notice["state"],
                            }
                            if status_notice is not None
                            else {}
                        ),
                    },
                )
                displayed_record = await self._storage_call(self.inbox.mark_displayed,
                    inbox_key,
                    session_id=target_session["session_id"],
                    message_id=str(displayed["message_id"]),
                )
                if record.confirmation_id and status_notice is None:
                    await self._storage_call(self._queue_sender_status,
                        displayed_record,
                        state="displayed",
                    )
                return displayed_record
            runtime = self._runtime_map().get(recipient.agent_id)
            if runtime is None or getattr(runtime, "startup_success", True) is False:
                raise ExchangeIngressUnavailable(
                    "Exchange recipient runtime is unavailable"
                )
            connector_evidence = seal_connector_evidence(
                self.hashi_root,
                claims=self._runtime_claims(principal, delivery),
                prompt=prompt,
            )
            if connector_evidence is None:
                raise ExchangeIngressUnavailable(
                    "local Exchange ingress authentication is unavailable"
                )
            metadata = {
                CONNECTOR_EVIDENCE_METADATA_KEY: connector_evidence,
                "owner_id": target_owner_id,
                "session_id": target_session["session_id"],
                "connector_id": "exchange",
                "ingress_transport": "exchange.wss",
                "session_surface": "workbench",
                "session_channel_key": "default",
                **(
                    {
                        "_hchat_context": {
                            "from_agent": principal.agent_id,
                            "from_instance": principal.registered_instance_id,
                            "message_type": delivery["message_type"],
                            "message_id": delivery["message_id"],
                            "reply_policy": wire_reply_policy(reply_policy),
                        }
                    }
                    if wire_reply_policy(reply_policy)
                    else {}
                ),
            }
            from orchestrator import runtime_debug_reporting

            # A debug report arriving through Exchange must not report its own
            # failure, so the received body decides here.
            runtime_debug_reporting.record_automatic_report_metadata(
                metadata, prompt
            )
            request_id = await runtime.enqueue_api_text(
                prompt,
                source=EXCHANGE_SOURCE,
                deliver_to_telegram=True,
                request_metadata=metadata,
                idempotency_key=f"hchat:{delivery['message_id']}",
            )
            if not request_id:
                raise ExchangeIngressUnavailable(
                    "PAO did not accept the Exchange message"
                )
            run_id = session_id = message_id = None
            try:
                run = await self._storage_call(self.session_store.get_run_by_request, str(request_id))
                run_id = str(run.get("run_id") or "") or None
                session_id = str(run.get("session_id") or "") or None
                message_id = str(run.get("user_message_id") or "") or None
            except SessionNotFound:
                pass
            return await self._storage_call(self.inbox.mark_scheduled,
                inbox_key,
                request_id=str(request_id),
                run_id=run_id,
                session_id=session_id,
                message_id=message_id,
            )
        except asyncio.CancelledError:
            if record is not None:
                # Only release this invocation's successful claim. Finish the
                # cleanup despite repeated cancellation; never replay enqueue.
                # A committed scheduled record is preserved by release's CAS.
                cleanup = asyncio.create_task(
                    self._storage_call(self.inbox.release, inbox_key, claimed_at=record.updated_at)
                )
                while True:
                    try:
                        await asyncio.shield(cleanup)
                        break
                    except asyncio.CancelledError:
                        if cleanup.cancelled():
                            raise
            raise
        except Exception:
            if record is not None:
                await self._storage_call(self.inbox.release, inbox_key, claimed_at=record.updated_at)
            raise

    def _run_state(self, record: InboxRecord) -> str | None:
        if not record.request_id:
            return None
        try:
            run = self.session_store.get_run_by_request(record.request_id)
        except SessionNotFound:
            return None
        return str(run.get("state") or "") or None

    async def recover_pending(self, *, limit: int = 100, recover_scheduled: bool = False) -> list[InboxRecord]:
        async with self._recovery_lock:
            return await self._recover_pending(limit=limit, recover_scheduled=recover_scheduled)

    async def _recover_pending(
        self,
        *,
        limit: int = 100,
        recover_scheduled: bool = False,
    ) -> list[InboxRecord]:
        recovered: list[InboxRecord] = []
        await self._storage_call(self.inbox.purge)
        scheduled = await self._storage_call(self.inbox.scheduled, limit=limit)
        scheduled_states = {
            record.inbox_key: await self._storage_call(self._run_state, record)
            for record in scheduled
        }
        for record in scheduled:
            state = scheduled_states[record.inbox_key]
            if state is not None and state != "queued":
                if record.confirmation_id:
                    await self._storage_call(self._queue_sender_status,
                        record,
                        state="executed",
                    )
                await self._storage_call(self.inbox.redact_scheduled, record.inbox_key)
        try:
            config = await self._storage_call(load_exchange_config, self.hashi_root)
        except (OSError, ValueError):
            return recovered
        if not config.enabled:
            return recovered
        from orchestrator.ingress_confirmation import (
            ConfirmationNotFoundError,
            IngressConfirmationService,
        )

        confirmation_service = IngressConfirmationService(self.session_store)
        for record in await self._storage_call(self.inbox.pending_confirmations, limit=limit):
            if not record.confirmation_id or not record.confirmation_owner_id:
                continue
            try:
                confirmation = await self._storage_call(confirmation_service.get,
                    record.confirmation_id,
                    owner_id=record.confirmation_owner_id,
                )
            except ConfirmationNotFoundError:
                continue
            state = str(confirmation.get("state") or "")
            if state == "discarded":
                terminal = await self._storage_call(self.inbox.mark_confirmation_terminal,
                    record.inbox_key,
                    state="discarded",
                )
                await self._storage_call(self._queue_sender_status, terminal, state="discarded")
                recovered.append(terminal)
            elif state == "expired":
                terminal = await self._storage_call(self.inbox.mark_confirmation_terminal,
                    record.inbox_key,
                    state="confirmation_expired",
                )
                await self._storage_call(self._queue_sender_status,
                    terminal,
                    state="confirmation_expired",
                    reason="confirmation_timeout_15m",
                )
                recovered.append(terminal)
            elif state == "superseded":
                terminal = await self._storage_call(self.inbox.mark_confirmation_terminal,
                    record.inbox_key,
                    state="confirmation_superseded",
                )
                await self._storage_call(self._queue_sender_status,
                    terminal,
                    state="confirmation_superseded",
                    reason="session_context_advanced",
                )
                recovered.append(terminal)
            elif state == "confirmed":
                try:
                    recovered.append(
                        await self.confirm_pending(
                            record.inbox_key,
                            confirmation_id=record.confirmation_id,
                        )
                    )
                except Exception as exc:
                    logger.warning(
                        "Exchange confirmed inbox recovery deferred (%s)",
                        type(exc).__name__,
                    )
        for record in scheduled:
            state = scheduled_states[record.inbox_key]
            if recover_scheduled and state == "queued":
                try:
                    recovered.append(
                        await self._schedule_key(
                            record.inbox_key,
                            recover_scheduled=True,
                            recover_leased=True,
                        )
                    )
                except Exception as exc:
                    logger.warning(
                        "Exchange scheduled Run recovery deferred (%s)",
                        type(exc).__name__,
                    )
                continue
        for record in await self._storage_call(self.inbox.pending,
            limit=limit,
            include_leased=recover_scheduled,
        ):
            try:
                recovered.append(
                    await self._schedule_key(
                        record.inbox_key,
                        recover_leased=recover_scheduled,
                    )
                )
            except Exception as exc:
                logger.warning(
                    "Exchange inbox item recovery deferred (%s: %s)",
                    type(exc).__name__,
                    str(exc)[:160],
                )
                continue
        return recovered


__all__ = [
    "EXCHANGE_INGRESS_CLAIMS_TYPE",
    "EXCHANGE_SOURCE",
    "INBOX_DEDUP_RETENTION_SECONDS",
    "ExchangeInbox",
    "ExchangeIngressAuthenticationError",
    "ExchangeIngressConflict",
    "ExchangeIngressError",
    "ExchangeIngressPermissionError",
    "ExchangeIngressService",
    "ExchangeIngressUnavailable",
    "InboxRecord",
    "VerifiedRemotePrincipal",
    "build_exchange_ingress_claims",
    "render_exchange_hchat_prompt",
]
