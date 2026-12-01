"""PAO-owned durable questions for an active Run; answers confer no permissions."""
from __future__ import annotations
import base64
import hashlib
import hmac
import json
import logging
import os
import random
import threading
import re
import time
from datetime import datetime, timezone
from uuid import uuid4
from contextlib import contextmanager

from orchestrator.session_store import SessionNotFound
from orchestrator.frontend_database import DatabaseWorkBusy, is_sqlite_busy

logger = logging.getLogger(__name__)
_SCHEMA_LOCK = threading.RLock()
# Databases whose question tables this process has already created and
# committed. Keyed by path so a Store rebuilt per turn (or per caller) does not
# repeat the same DDL write, while a replaced file is re-checked.
_SCHEMA_READY_DATABASES: set[str] = set()

QUESTION_BUSY_TIMEOUT_MS = 200
# Schema setup is a one-time write, never interactive traffic. A request path
# gets this single bounded budget, so contention fails the question channel
# fast instead of holding a turn (or its event loop) for the Store's 30 s one.
QUESTION_SCHEMA_REQUEST_BUDGET_MS = 700
# The one-time migration may still wait for a writer, but only off the request
# path and only inside one total budget: attempts never multiply it.
QUESTION_SCHEMA_TOTAL_BUDGET_MS = 30000
# A reservation that failed to acquire the write lock has executed and committed
# nothing, so retrying it is idempotent. The budget stays short because callers
# are interactive, and it covers BEGIN IMMEDIATE only: statements executed inside
# a granted reservation are never retried or translated.
QUESTION_WRITE_RESERVATION_ATTEMPTS = 3
QUESTION_WRITE_RETRY_DELAY_SECONDS = 0.02
QUESTION_WRITE_RETRY_MAX_DELAY_SECONDS = 0.08
QUESTION_TTL_SECONDS = 300
QUESTION_CONTINUE_ID = '__hashi_continue__'
QUESTION_STOP_ID = '__hashi_stop__'
QUESTION_SYSTEM_OPTIONS = (
    {'id': QUESTION_CONTINUE_ID, 'label': 'Continue original task', 'description': '', 'system_action': 'continue'},
    {'id': QUESTION_STOP_ID, 'label': '🛑 Stop immediately', 'description': '', 'system_action': 'stop'},
)


def system_question_options(existing):
    """Give legacy model option ids precedence and reserve distinct system ids."""
    occupied = {str(item.get('id') or '') for item in existing if isinstance(item, dict)}
    result = []
    for template in QUESTION_SYSTEM_OPTIONS:
        base = template['id']
        candidate = base
        serial = 0
        while candidate in occupied:
            serial += 1
            candidate = f'{base}:{serial}'
        occupied.add(candidate)
        result.append({**template, 'id': candidate})
    return result
QUESTION_CONTINUE_INSTRUCTION = (
    'The user says this question is irrelevant. Continue the original task within '
    'the scope already given; do not add or pivot to another scope. This does '
    'not authorize additional actions.'
)
QUESTION_DISABLED_INSTRUCTION = (
    'Question cards are disabled. Stop this turn and ask the user the necessary '
    'question directly in your final plain text; do not create another card. '
    'Do not treat the absence of an answer as authorization.'
)
QUESTION_UNANSWERED_INSTRUCTION = (
    "If a question expires or delivery fails without an answer, reassess "
    "the original goal now. "
    "If the missing information is critical, stop this Run and restate the "
    "specific question in the final chat reply. If the goal is clear and a "
    "reasonable authorized approach is available, state the assumption and "
    "continue that work. Do not ask the same question again merely to restart "
    "the timer. Silence, expiry, defaults and delivery failures are not answers "
    "and never grant permission."
)


class QuestionError(ValueError):
    def __init__(self, code, status=409):
        super().__init__(code)
        self.code, self.status = code, status

class UnansweredQuestion(QuestionError):
    def __init__(self, questions, reason="expired", *, partial_answers=None):
        super().__init__(reason if reason.startswith("question_") else "question_" + reason)
        instruction = (
            QUESTION_DISABLED_INSTRUCTION if reason == 'question_cards_disabled'
            else QUESTION_CONTINUE_INSTRUCTION if reason == 'user_continue'
            else QUESTION_UNANSWERED_INSTRUCTION
        )
        self.resolution = {
            "type": "hashi.run_question.unanswered",
            "reason": reason,
            "questions": questions,
            "partial_answers": dict(partial_answers or {}),
            "instruction": instruction,
        }

    def __str__(self):
        return self.code + ": " + self.resolution['instruction']


def _deadline(row):
    created = datetime.fromisoformat(row["created_at"].replace("Z", "+00:00")).timestamp()
    return min(row["expires_epoch"], created + QUESTION_TTL_SECONDS)


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))

def _stamp(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat().replace('+00:00', 'Z')

def issue_tool_token(secret, *, instance_id, agent_id, request_id, now=None):
    if not secret or not instance_id or not agent_id or not request_id:
        raise QuestionError('question_tool_scope_unavailable', 503)
    claims = {'v': 1, 'instance_id': instance_id, 'agent_id': agent_id,
              'request_id': request_id, 'expires': int((time.time() if now is None else now) + 3600)}
    body = base64.urlsafe_b64encode(_json(claims).encode()).decode().rstrip('=')
    sig = hmac.new(secret.encode(), body.encode(), hashlib.sha256).hexdigest()
    return body + '.' + sig

def verify_tool_token(secret, token, *, instance_id, now=None):
    try:
        body, supplied = token.split('.', 1)
        if not secret or len(token) > 4096:
            raise ValueError()
        expected = hmac.new(secret.encode(), body.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(supplied, expected):
            raise ValueError()
        claims = json.loads(base64.urlsafe_b64decode(body + '=' * (-len(body) % 4)))
        if (claims.get('v') != 1 or claims.get('instance_id') != instance_id
            or claims.get('expires', 0) <= (time.time() if now is None else now)
            or not claims.get('agent_id') or not claims.get('request_id')):
            raise ValueError()
        return claims
    except (ValueError, TypeError, KeyError, AttributeError):
        raise QuestionError('question_tool_not_authenticated', 401) from None


@contextmanager
def question_schema_lock(lock):
    """Schema setup cannot leave an interactive caller waiting on a Python lock."""
    if not lock.acquire(timeout=QUESTION_BUSY_TIMEOUT_MS / 1000):
        raise DatabaseWorkBusy("question schema initialization busy")
    try:
        yield
    finally:
        lock.release()


def _reservation_retry_delay(attempt):
    """Jittered, capped backoff so parallel Agents do not retry in step."""
    delay = min(QUESTION_WRITE_RETRY_DELAY_SECONDS * (2 ** (attempt - 1)),
                QUESTION_WRITE_RETRY_MAX_DELAY_SECONDS)
    return delay * (0.5 + random.random() / 2)


@contextmanager
def question_connection(store, *, write=False, busy_timeout_ms=None, reservation_attempts=None):
    """Question-only connection policy; SessionStore defaults stay untouched.

    A busy `BEGIN IMMEDIATE` has executed and committed nothing, so it may be
    retried a bounded number of times before the caller sees DatabaseWorkBusy.
    """
    timeout = QUESTION_BUSY_TIMEOUT_MS if busy_timeout_ms is None else int(busy_timeout_ms)
    attempts = (QUESTION_WRITE_RESERVATION_ATTEMPTS if write else 1) if reservation_attempts is None \
        else max(1, int(reservation_attempts))
    busy = None
    for attempt in range(1, attempts + 1):
        if attempt > 1:
            time.sleep(_reservation_retry_delay(attempt - 1))
        with store._connection() as connection:
            connection.execute("PRAGMA busy_timeout=" + str(timeout))
            if write:
                try:
                    connection.execute("BEGIN IMMEDIATE")
                except Exception as error:
                    if not is_sqlite_busy(error):
                        raise
                    # This reservation has not executed or committed a write.
                    busy = error
                    continue
            # Do not translate or retry errors from yield/commit: an already
            # committed effect with a missing receipt is unconfirmed and must
            # use its original key.
            yield connection
            return
    raise DatabaseWorkBusy("question write reservation busy") from busy


def _schema_key(store) -> str:
    return str(getattr(store, 'db_path', '') or '')


def _question_tables_present(store) -> bool:
    """Cheap read that proves the schema exists without reserving a writer."""
    try:
        with store._connection() as connection:
            names = {
                row[0] for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name IN "
                    "('run_questions','run_question_preferences')"
                )
            }
    except Exception:  # noqa: BLE001 - an unreadable database redoes setup
        return False
    return names == {'run_questions', 'run_question_preferences'}


def schema_is_ready(store) -> bool:
    """Report whether this process already created the schema for this file.

    The answer is re-validated with a read, so a database replaced under a
    reused path is set up again instead of being trusted.
    """
    key = _schema_key(store)
    if not key or key not in _SCHEMA_READY_DATABASES:
        return False
    if _question_tables_present(store):
        return True
    _SCHEMA_READY_DATABASES.discard(key)
    return False


def _mark_schema_ready(store) -> None:
    """Publish readiness only after a committed setup."""
    store._run_questions_schema_ready = True
    key = _schema_key(store)
    if key:
        _SCHEMA_READY_DATABASES.add(key)


_SCHEMA_STATEMENTS = (
    '''CREATE TABLE IF NOT EXISTS run_questions (
        question_id TEXT PRIMARY KEY, instance_id TEXT NOT NULL,
        owner_id TEXT NOT NULL, agent_id TEXT NOT NULL, session_id TEXT NOT NULL,
        run_id TEXT NOT NULL, request_id TEXT NOT NULL, context_generation INTEGER NOT NULL,
        create_key TEXT NOT NULL, create_digest TEXT NOT NULL, question_json TEXT NOT NULL,
        state TEXT NOT NULL, answer_json TEXT, answer_key TEXT,
        created_at TEXT NOT NULL, expires_epoch REAL NOT NULL, updated_at TEXT NOT NULL,
        UNIQUE(run_id,create_key), FOREIGN KEY(run_id) REFERENCES runs(run_id))''',
    'CREATE INDEX IF NOT EXISTS run_questions_session ON run_questions'
    '(session_id,context_generation,created_at)',
    "CREATE INDEX IF NOT EXISTS run_questions_active_by_agent ON run_questions"
    "(instance_id,agent_id,created_at) WHERE state IN ('pending','answered')",
    '''CREATE TABLE IF NOT EXISTS run_question_preferences (
        instance_id TEXT NOT NULL, scope_key TEXT NOT NULL, enabled INTEGER NOT NULL,
        PRIMARY KEY(instance_id,scope_key), CHECK(enabled IN (0,1)))''',
)


def ensure_schema(store, *, budget_seconds=None) -> None:
    """Create the question schema once, inside one total budget.

    Setup is a single committed write per database. Request paths pass the
    short budget so a writer holding the lock costs the question channel its
    turn quickly instead of stalling it. The off-path initializer passes the
    long total budget, so contention delays setup rather than failing it.

    Only a busy reservation is retried: a granted reservation that fails keeps
    its own error, because a partially executed effect is not idempotent.
    """
    if schema_is_ready(store):
        return
    budget = (QUESTION_SCHEMA_TOTAL_BUDGET_MS / 1000.0
              if budget_seconds is None else max(0.0, float(budget_seconds)))
    deadline = time.monotonic() + budget
    if not _SCHEMA_LOCK.acquire(timeout=max(0.0, deadline - time.monotonic())):
        raise DatabaseWorkBusy("question schema initialization busy")
    try:
        if schema_is_ready(store):
            return
        busy = None
        attempt = 0
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            attempt += 1
            try:
                with question_connection(
                    store, write=True, reservation_attempts=1,
                    busy_timeout_ms=max(1, int(remaining * 1000)),
                ) as c:
                    for statement in _SCHEMA_STATEMENTS:
                        c.execute(statement)
            except DatabaseWorkBusy as error:
                busy = error
                pause = min(_reservation_retry_delay(attempt),
                            max(0.0, deadline - time.monotonic()))
                if pause > 0:
                    time.sleep(pause)
                continue
            _mark_schema_ready(store)
            return
        raise DatabaseWorkBusy("question schema initialization busy") from busy
    finally:
        _SCHEMA_LOCK.release()


_SCHEMA_PREPARE_LOCK = threading.Lock()
_SCHEMA_PREPARE_INFLIGHT: set[str] = set()


def prepare_schema_in_background(store, *, log=None) -> bool:
    """Run the one-time migration with the total budget, off the request path.

    A turn that lost the question channel to contention schedules this so the
    next turn can ask again; the request that noticed never waits for it.
    """
    if schema_is_ready(store):
        return False
    key = _schema_key(store)
    if not key:
        return False
    with _SCHEMA_PREPARE_LOCK:
        if key in _SCHEMA_PREPARE_INFLIGHT:
            return False
        _SCHEMA_PREPARE_INFLIGHT.add(key)

    def run():  # pragma: no cover - observed through its storage effect
        try:
            ensure_schema(store, budget_seconds=QUESTION_SCHEMA_TOTAL_BUDGET_MS / 1000.0)
        except Exception as error:  # noqa: BLE001 - next turn retries the setup
            (log or logger).warning(
                "Question schema setup deferred: %s: %s", type(error).__name__, error)
        finally:
            with _SCHEMA_PREPARE_LOCK:
                _SCHEMA_PREPARE_INFLIGHT.discard(key)

    threading.Thread(target=run, name="question-schema-setup", daemon=True).start()
    return True


class RunQuestions:
    def __init__(self, store, *, clock=None, setup_budget_ms=None):
        self.store, self.clock = store, time.time if clock is None else clock
        # The one-time migration keeps its Store budget only off the request
        # path; a caller here pays a bounded, interactive-sized wait.
        budget_ms = (QUESTION_SCHEMA_REQUEST_BUDGET_MS
                     if setup_budget_ms is None else int(setup_budget_ms))
        ensure_schema(store, budget_seconds=budget_ms / 1000.0)

    def _policy(self, c, agent_id):
        agent = str(agent_id or '').strip().lower()
        if not agent:
            raise QuestionError('question_agent_invalid', 400)
        rows = c.execute(
            'SELECT scope_key,enabled FROM run_question_preferences WHERE instance_id=? '
            'AND scope_key IN (?,?)',
            (self.store.instance_id, 'instance', 'agent:' + agent),
        ).fetchall()
        values = {row['scope_key']: bool(row['enabled']) for row in rows}
        instance_enabled = values.get('instance', True)
        agent_enabled = values.get('agent:' + agent, True)
        return {'instance_enabled': instance_enabled, 'agent_enabled': agent_enabled,
                'enabled': instance_enabled and agent_enabled}

    def question_policy(self, agent_id):
        with self._read() as c:
            return self._policy(c, agent_id)

    def set_question_policy(self, *, scope, agent_id, enabled):
        agent = str(agent_id or '').strip().lower()
        if scope not in {'instance', 'agent'} or not agent or type(enabled) is not bool:
            raise QuestionError('question_policy_invalid', 400)
        key = 'instance' if scope == 'instance' else 'agent:' + agent
        with self._transaction(operation='set_question_policy', correlation=agent_id) as c:
            c.execute(
                'INSERT INTO run_question_preferences(instance_id,scope_key,enabled) VALUES(?,?,?) '
                'ON CONFLICT(instance_id,scope_key) DO UPDATE SET enabled=excluded.enabled',
                (self.store.instance_id, key, int(enabled)),
            )
            if not enabled:
                sql = "SELECT * FROM run_questions WHERE instance_id=? AND state='pending'"
                params = [self.store.instance_id]
                if scope == 'agent':
                    sql += ' AND agent_id=?'
                    params.append(agent)
                for row in c.execute(sql, params).fetchall():
                    data = json.loads(row['question_json'])
                    data['resolution_reason'] = 'question_cards_disabled'
                    c.execute('UPDATE run_questions SET state=?,updated_at=?,question_json=? WHERE question_id=?',
                              ('cancelled', _stamp(self.clock()), _json(data), row['question_id']))
                    updated = c.execute('SELECT * FROM run_questions WHERE question_id=?',
                                        (row['question_id'],)).fetchone()
                    self._event(c, updated, 'cancelled')
            return self._policy(c, agent)

    @contextmanager
    def _read(self):
        # A deferred snapshot never reserves a writer. Close it before upgrading.
        try:
            with question_connection(self.store) as c:
                c.execute('BEGIN')
                yield c
        except Exception as error:
            if is_sqlite_busy(error):
                raise DatabaseWorkBusy('question read busy') from error
            raise

    @contextmanager
    def _transaction(self, *, operation='write', busy_timeout_ms=None, correlation=''):
        # SQLite is the cross-process fence. Never hold SessionStore's Python
        # mutex while waiting for its writer: independent WAL readers must run.
        # Every mutation reserves the writer BEFORE re-reading scope.
        started = time.monotonic()
        acquired = None
        try:
            with question_connection(self.store, write=True, busy_timeout_ms=busy_timeout_ms) as c:
                acquired = time.monotonic()
                try:
                    yield c
                except QuestionError:
                    # Refusals can legitimately persist expiry/cancellation.
                    c.commit()
                    raise
        finally:
            finished = time.monotonic()
            if finished - started >= 0.1:
                logger.info(
                    'run_questions.database operation=%s instance=%s pid=%s role=%s '
                    'correlation=%s lock_wait_ms=%.1f transaction_ms=%.1f acquired=%s',
                    operation, self.store.instance_id, os.getpid(),
                    threading.current_thread().name,
                    hashlib.sha256(str(correlation).encode()).hexdigest()[:16],
                    ((acquired or finished) - started) * 1000,
                    (finished - acquired) * 1000 if acquired else 0, acquired is not None)

    def _read_refreshed(self, read, *, operation, busy_timeout_ms=None, correlation=''):
        with self._read() as c:
            rows = read(c)
            if not any(self._refresh_change(c, row)[0] for row in rows):
                return rows
        # The read snapshot is gone. Another process may answer/cancel/reset
        # meanwhile, so repeat the ENTIRE scoped query under the writer.
        with self._transaction(operation=operation, busy_timeout_ms=busy_timeout_ms, correlation=correlation) as c:
            return [{**dict(row), **dict(self._refresh(c, row))} for row in read(c)]

    def _session(self, c, session_id, *, owner_id=None):
        clauses=['session_id=?', 'instance_id=?', "status!='deleted'"]
        args=[session_id,self.store.instance_id]
        if owner_id is not None:
            clauses.append('owner_id=?')
            args.append(owner_id)
        row=c.execute('SELECT * FROM sessions WHERE '+' AND '.join(clauses),args).fetchone()
        if row is None:
            raise SessionNotFound(str(session_id))
        return row

    def _run(self, c, request_id, agent_id):
        row=c.execute('''SELECT r.* FROM runs r JOIN sessions s ON s.session_id=r.session_id
            WHERE r.request_id=? AND r.agent_id=? AND s.instance_id=?''',
            (request_id,str(agent_id).lower(),self.store.instance_id)).fetchone()
        if row is None:
            raise SessionNotFound(str(request_id))
        return row

    @staticmethod
    def _text(value, limit, code):
        if not isinstance(value, str) or not value.strip() or len(value) > limit:
            raise QuestionError(code, 400)
        return value.strip()

    def _public(self, row):
        q = json.loads(row['question_json'])
        options = list(q.get('options') or [])
        q['options'] = options + system_question_options(options)
        return {**q, **{k:row[k] for k in ('question_id','instance_id','agent_id','session_id',
                'run_id','request_id','context_generation','state','created_at','updated_at')},
                'expires_at':_stamp(_deadline(row)),
                'answer':json.loads(row['answer_json']) if row['answer_json'] else None}

    def _event(self, c, row, kind):
        self.store._append_event(c, session_id=row['session_id'], run_id=row['run_id'],
            kind='run.question.' + kind, status=row['state'], summary='', detail=self._public(row),
            outbox=kind == 'created')

    def cancel(self, *, request_id, agent_id, question_id):
        """Withdraw a native request resolved/interrupted by its owning Engine."""
        with self._transaction(operation='cancel', correlation=question_id) as c:
            run = self._run(c, request_id, agent_id)
            row = c.execute('SELECT * FROM run_questions WHERE question_id=? AND run_id=?',
                            (question_id, run['run_id'])).fetchone()
            if row is None:
                raise QuestionError('question_not_found', 404)
            if row['state'] in ('pending', 'answered'):
                c.execute("UPDATE run_questions SET state='cancelled',updated_at=? WHERE question_id=?",
                          (_stamp(self.clock()), question_id))
                row = c.execute('SELECT * FROM run_questions WHERE question_id=?', (question_id,)).fetchone()
                self._event(c, row, 'cancelled')
            return self._public(row)

    def telegram_question(self, *, question_id, owner_id, agent_id, chat_id):
        """Bind an authenticated Telegram reply to the original frozen Run route."""
        from orchestrator.frontend_delivery import route_destination
        with self._transaction(operation='telegram_question', correlation=question_id) as c:
            row = c.execute('SELECT * FROM run_questions WHERE question_id=? AND owner_id=? AND agent_id=? AND instance_id=?',
                            (question_id, owner_id, str(agent_id).lower(), self.store.instance_id)).fetchone()
            if row is None:
                raise QuestionError('question_not_found', 404)
            row = self._scoped(c, question_id, session_id=row['session_id'], owner_id=owner_id)
            run = self._run(c, row['request_id'], agent_id)
            destination = route_destination(json.loads(run['delivery_route_json']), 'telegram')
            if destination is None or str(destination['channel_key']) != str(chat_id):
                raise QuestionError('question_not_found', 404)
            return self._public(row)

    def refresh_pending(self, *, agent_id, limit=100, busy_timeout_ms=None):
        """Refresh real changes; an idle sweep takes no SQLite writer lock."""
        def read(c):
            return c.execute(
                "SELECT * FROM run_questions WHERE instance_id=? AND agent_id=? "
                "AND state IN ('pending','answered') ORDER BY created_at LIMIT ?",
                (self.store.instance_id, str(agent_id).lower(), max(1, min(500, limit))),
            ).fetchall()
        return [self._public(row) for row in self._read_refreshed(
            read, operation='refresh_pending', busy_timeout_ms=busy_timeout_ms, correlation=agent_id)]

    def pending_telegram_deliveries(self, *, agent_id, limit=20, busy_timeout_ms=None):
        """Derived outbox view; unknown outcomes never become retry candidates."""
        def read(c):
            # CROSS JOIN preserves join order so SQLite starts from the compact
            # run_questions_active_by_agent partial index instead of full-scanning
            # connector_delivery_tasks (SCAN d + TEMP B-TREE).
            return c.execute('''SELECT q.*, e.event_id FROM run_questions AS q
                CROSS JOIN run_events AS e ON e.run_id=q.run_id AND e.session_id=q.session_id
                    AND e.kind='run.question.created'
                    AND json_extract(e.detail_json,'$.question_id')=q.question_id
                CROSS JOIN connector_delivery_tasks AS d ON d.event_id=e.event_id
                WHERE q.instance_id=? AND q.agent_id=?
                    AND q.state IN ('pending','answered') AND q.state='pending'
                    AND d.connector_id='telegram' AND (d.state IN ('pending','retry')
                        OR (d.state='claimed' AND d.lease_expires_at<=?))
                ORDER BY q.created_at LIMIT ?''', (self.store.instance_id, str(agent_id).lower(),
                    datetime.now(timezone.utc).isoformat(), max(1, min(100, limit)))).fetchall()
        return [{**self._public(row), 'owner_id': row['owner_id'], 'event_id': row['event_id']}
                for row in self._read_refreshed(
                    read, operation='pending_telegram_deliveries', busy_timeout_ms=busy_timeout_ms, correlation=agent_id)
                if row['state'] == 'pending']

    def _delivery_failure(self, c, row):
        # Scope by session_id as well as run_id: run_events has no index on
        # run_id, so the session predicate is what turns a full scan of the
        # event log (one per pending question, 10-27s under the writer) into an
        # index lookup. A run lives in exactly one session.
        rows = c.execute(
            "SELECT d.state FROM connector_delivery_tasks d "
            "JOIN run_events e ON e.event_id=d.event_id "
            "WHERE e.session_id=? AND e.run_id=? AND e.kind='run.question.created' "
            "AND json_extract(e.detail_json,'$.question_id')=?",
            (row["session_id"], row["run_id"], row["question_id"])).fetchall()
        # ``unknown`` is an indeterminate post-send outcome. It is intentionally
        # neither retried nor interpreted as confirmed non-delivery; only an
        # explicit reconciliation may move that task again. Cancelling the
        # question here would discard a reply to a card that may be visible.
        failed = {"failed", "suppressed"}
        if rows and all(item["state"] in failed for item in rows):
            return "delivery_failed"
        return None

    def _refresh_change(self, c, row):
        if row['state'] not in ('pending', 'answered'):
            return None, None
        run = c.execute('''SELECT r.state,s.context_generation AS current_generation,s.status AS session_status
            FROM runs r JOIN sessions s ON s.session_id=r.session_id WHERE r.run_id=?''',
            (row['run_id'],)).fetchone()
        invalid = (not run or run['state'] != 'running' or run['session_status'] != 'active'
                   or run['current_generation'] != row['context_generation'])
        new_state = 'cancelled' if invalid else (
            'expired' if row['state'] == 'pending' and self.clock() >= _deadline(row) else None)
        delivery_failure = None
        if not new_state and row["state"] == "pending":
            delivery_failure = self._delivery_failure(c, row)
            if delivery_failure:
                new_state = "cancelled"
        return new_state, delivery_failure

    def _refresh(self, c, row):
        new_state, delivery_failure = self._refresh_change(c, row)
        if new_state:
            data = json.loads(row["question_json"])
            if delivery_failure:
                data["resolution_reason"] = delivery_failure
            c.execute('UPDATE run_questions SET state=?,updated_at=?,question_json=? WHERE question_id=?',
                      (new_state,_stamp(self.clock()),_json(data),row['question_id']))
            row = c.execute('SELECT * FROM run_questions WHERE question_id=?',(row['question_id'],)).fetchone()
            self._event(c,row,new_state)
        return row

    def create(self, *, request_id, agent_id, payload):
        question = self._text(payload.get('question'),2000,'question_text_invalid')
        key = self._text(payload.get('idempotency_key'),160,'question_idempotency_required')
        purpose = payload.get('purpose','clarification')
        if purpose not in ('clarification','preference'):
            raise QuestionError('question_purpose_invalid',400)
        free = payload.get('allow_free_text',True)
        options = payload.get('options',[])
        if not isinstance(free,bool) or not isinstance(options,list) or len(options)>8:
            raise QuestionError('question_options_invalid',400)
        seen, cleaned = set(), []
        for option in options:
            if not isinstance(option,dict) or set(option)-{'id','label','description'}:
                raise QuestionError('question_options_invalid',400)
            oid = self._text(option.get('id'),80,'question_option_invalid')
            if not re.fullmatch(r'[A-Za-z0-9_.:-]+',oid) or oid in seen or oid in {QUESTION_CONTINUE_ID, QUESTION_STOP_ID}:
                raise QuestionError('question_option_invalid',400)
            seen.add(oid)
            label=self._text(option.get('label'),160,'question_option_invalid')
            desc=option.get('description','')
            if not isinstance(desc,str) or len(desc)>400:
                raise QuestionError('question_option_invalid',400)
            cleaned.append({'id':oid,'label':label,'description':desc})
        if not cleaned and not free:
            raise QuestionError('question_options_invalid',400)
        ttl=payload.get('expires_seconds',QUESTION_TTL_SECONDS)
        if isinstance(ttl,bool) or not isinstance(ttl,int) or not 30<=ttl<=3600:
            raise QuestionError('question_expiry_invalid',400)
        # Older callers may request the former hour, but cannot extend PAO's cap.
        ttl=min(ttl,QUESTION_TTL_SECONDS)
        data={'question':question,'options':cleaned,'allow_free_text':free,'purpose':purpose}
        digest=hashlib.sha256(_json({**data,'expires_seconds':ttl}).encode()).hexdigest()
        with self._transaction(operation='create', correlation=request_id) as c:
            run=self._run(c,request_id,agent_id)
            session=self._session(c,run['session_id'])
            if not self._policy(c, agent_id)['enabled']:
                raise QuestionError('question_cards_disabled')
            prior=c.execute('SELECT * FROM run_questions WHERE run_id=? AND create_key=?',
                            (run['run_id'],key)).fetchone()
            if prior:
                if prior['create_digest']!=digest:
                    raise QuestionError('question_idempotency_conflict')
                return self._public(self._refresh(c,prior))
            generation=session['context_generation']
            if run['state']!='running' or run['context_generation']!=generation or session['status']!='active':
                raise QuestionError('question_run_not_active')
            for old in c.execute("SELECT * FROM run_questions WHERE run_id=? AND state IN ('pending','answered')",(run['run_id'],)).fetchall():
                self._refresh(c,old)
            if c.execute("SELECT COUNT(*) FROM run_questions WHERE run_id=? AND state IN ('pending','answered')",(run['run_id'],)).fetchone()[0]>=8:
                raise QuestionError('question_limit_reached',429)
            now=self.clock()
            qid='que_'+uuid4().hex
            c.execute('''INSERT INTO run_questions VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                      (qid,self.store.instance_id,session['owner_id'],run['agent_id'],run['session_id'],run['run_id'],
                       request_id,generation,key,digest,_json(data),'pending',None,None,
                       _stamp(now),now+ttl,_stamp(now)))
            row=c.execute('SELECT * FROM run_questions WHERE question_id=?',(qid,)).fetchone()
            self._event(c,row,'created')
            return self._public(row)

    def _scoped(self,c,question_id,*,session_id,owner_id):
        session=self._session(c,session_id,owner_id=owner_id)
        row=c.execute('SELECT * FROM run_questions WHERE question_id=? AND session_id=? AND owner_id=? AND instance_id=?',
                      (question_id,session_id,owner_id,self.store.instance_id)).fetchone()
        if not row or row['agent_id']!=session['agent_id']:
            raise QuestionError('question_not_found',404)
        row=self._refresh(c,row)
        if row['context_generation']!=session['context_generation']:
            raise QuestionError('question_not_found',404)
        return row

    def list(self,*,session_id,owner_id):
        def read(c):
            session=self._session(c,session_id,owner_id=owner_id)
            return c.execute('''SELECT * FROM run_questions WHERE session_id=? AND owner_id=? AND instance_id=?
                AND context_generation=? ORDER BY created_at DESC LIMIT 50''',
                (session_id,owner_id,self.store.instance_id,session['context_generation'])).fetchall()
        return [self._public(row) for row in reversed(self._read_refreshed(read, operation='list', correlation=session_id))]

    def answer(self,*,session_id,owner_id,question_id,payload):
        key=self._text(payload.get('idempotency_key'),160,'question_idempotency_required')
        with self._transaction(operation='answer', correlation=question_id) as c:
            row=self._scoped(c,question_id,session_id=session_id,owner_id=owner_id)
            spec=json.loads(row['question_json'])
            option=payload.get('option_id')
            text=payload.get('text','')
            system_actions = {item['id']: item['system_action'] for item in system_question_options(spec['options'])}
            if option is not None and (not isinstance(option,str) or option not in {o['id'] for o in spec['options']} | set(system_actions)):
                raise QuestionError('question_answer_invalid',400)
            system_action = system_actions.get(option)
            if not isinstance(text,str) or len(text)>4000 or (text and not spec['allow_free_text']):
                raise QuestionError('question_answer_invalid',400)
            text=text.strip()
            if system_action and text:
                raise QuestionError('question_answer_invalid', 400)
            if option is None and not text:
                raise QuestionError('question_answer_required',400)
            answer={'option_id':option,'text':text,'author': 'authenticated_user','grants_permissions':False}
            if system_action == 'continue':
                answer['text'] = QUESTION_CONTINUE_INSTRUCTION
                answer['system_action'] = 'continue'
            elif system_action == 'stop':
                answer['system_action'] = 'stop'
            if row['state'] in ('answered','consumed'):
                prior = json.loads(row['answer_json'])
                if prior == answer and (row['answer_key'] == key or
                                        (row['state'] == 'answered' and system_action == 'stop')):
                    return self._public(row)
                raise QuestionError('question_already_answered')
            if row['state']!='pending':
                raise QuestionError('question_'+row['state'])
            c.execute("UPDATE run_questions SET state='answered',answer_json=?,answer_key=?,updated_at=? WHERE question_id=?",
                      (_json(answer),key,_stamp(self.clock()),question_id))
            row=c.execute('SELECT * FROM run_questions WHERE question_id=?',(question_id,)).fetchone()
            self._event(c,row,'answered')
            if system_action == 'continue':
                others = c.execute(
                    "SELECT * FROM run_questions WHERE run_id=? AND question_id!=? AND state='pending'",
                    (row['run_id'], question_id),
                ).fetchall()
                for other in others:
                    data = json.loads(other['question_json'])
                    data['resolution_reason'] = 'user_continue'
                    c.execute('UPDATE run_questions SET state=?,updated_at=?,question_json=? WHERE question_id=?',
                              ('cancelled', _stamp(self.clock()), _json(data), other['question_id']))
                    updated = c.execute('SELECT * FROM run_questions WHERE question_id=?',
                                        (other['question_id'],)).fetchone()
                    self._event(c, updated, 'cancelled')
            return self._public(row)

    def stop_claim(self, *, question_id, agent_id):
        with self._transaction(operation='stop_claim', correlation=question_id) as c:
            row = c.execute(
                'SELECT * FROM run_questions WHERE question_id=? AND instance_id=? AND agent_id=?',
                (question_id, self.store.instance_id, str(agent_id).strip().lower()),
            ).fetchone()
            if row is None:
                raise QuestionError('question_not_found', 404)
            row = self._scoped(c, question_id, session_id=row['session_id'], owner_id=row['owner_id'])
            answer = json.loads(row['answer_json']) if row['answer_json'] else {}
            if row['state'] != 'answered' or answer.get('system_action') != 'stop':
                raise QuestionError('question_stop_not_active')
            return self._public(row)

    def get_answer(self,*,request_id,agent_id,question_id):
        with self._transaction(operation='get_answer', correlation=question_id) as c:
            run=self._run(c,request_id,agent_id)
            session=self._session(c,run['session_id'])
            row=self._scoped(c,question_id,session_id=run['session_id'],owner_id=session['owner_id'])
            if row['run_id']!=run['run_id']:
                raise QuestionError('question_not_found',404)
            if run['state']!='running' or session['status']!='active' or run['context_generation']!=session['context_generation']:
                raise QuestionError('question_run_not_active')
            if row['state']=='answered':
                answer = json.loads(row['answer_json']) if row['answer_json'] else {}
                if answer.get('system_action') == 'stop':
                    return {**self._public(row), 'state': 'stopping', 'answer': None}
                c.execute("UPDATE run_questions SET state='consumed',updated_at=? WHERE question_id=?",(_stamp(self.clock()),question_id))
                row=c.execute('SELECT * FROM run_questions WHERE question_id=?',(question_id,)).fetchone()
                self._event(c,row,'consumed')
            return self._public(row)
# HASHI-Fingerprint: hfp_bba118626d64487ebaa358e3b27f228e
