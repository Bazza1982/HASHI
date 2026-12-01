"""SQLite writer reservations and the question scan must never stall the store.

Two field failures motivate this file:

* ``mark_request_running`` reserved the writer with a 30 s busy timeout, so a
  single long writer parked the flex queue (and its database thread pool) and
  then threw ``database is locked`` at the caller, which the runtime reports as
  a terminal runtime exception.
* ``refresh_pending`` re-read the whole ``run_events`` log once per pending
  question (``run_events`` has no index on ``run_id``) while holding the writer,
  starving every other writer for 10-27 s and timing out ``/feed`` at 30 s.
"""
from __future__ import annotations

import sqlite3
import threading
import time

import pytest

import orchestrator.run_questions as run_questions_module
import orchestrator.session_store as session_store_module
from orchestrator.run_questions import RunQuestions
from orchestrator.session_store import SessionStore


def _store(tmp_path) -> SessionStore:
    return SessionStore(tmp_path / "state" / "sessions.sqlite3", instance_id="HASHI1")


def _queued_run(store, *, request_id="req-lock", agent="lily", owner="user:7"):
    session = store.ensure_default_session(owner_id=owner, agent_id=agent)
    return store.accept_run(
        session_id=session["session_id"],
        owner_id=owner,
        agent_id=agent,
        request_id=request_id,
        text="writer reservation test",
        source="workbench",
        idempotency_key=request_id,
    )


def _busy_error() -> sqlite3.OperationalError:
    error = sqlite3.OperationalError("database is locked")
    error.sqlite_errorcode = sqlite3.SQLITE_BUSY
    return error


class _ScriptedConnection:
    """Real connection that replays scripted failures for the given statements."""

    def __init__(
        self,
        real,
        state,
        *,
        begin_failures=0,
        begin_error=None,
        busy_on_statement=None,
    ):
        self._real = real
        self._state = state
        self.begin_failures = begin_failures
        self.begin_error = begin_error
        self.busy_on_statement = busy_on_statement

    def execute(self, sql, params=()):
        text = str(sql).strip()
        if text.upper().startswith("BEGIN IMMEDIATE"):
            self._state["begin_calls"] += 1
            if self._state["begin_calls"] <= self.begin_failures:
                raise (self.begin_error or _busy_error())
        if self.busy_on_statement and self.busy_on_statement in text:
            raise _busy_error()
        return self._real.execute(sql, params)

    def __enter__(self):
        self._real.__enter__()
        return self

    def __exit__(self, *exc_info):
        return self._real.__exit__(*exc_info)

    def __getattr__(self, name):
        return getattr(self._real, name)


def _scripted_connect(
    monkeypatch, *, begin_failures=0, begin_error=None, busy_on_statement=None
):
    """Replace the store's connection factory; return shared attempt counters."""

    state = {"begin_calls": 0, "connections": 0}
    real_connect = SessionStore._connect

    def factory(self):
        state["connections"] += 1
        return _ScriptedConnection(
            real_connect(self),
            state,
            begin_failures=begin_failures,
            begin_error=begin_error,
            busy_on_statement=busy_on_statement,
        )

    monkeypatch.setattr(SessionStore, "_connect", factory)
    return state


def test_mark_request_running_retries_a_transient_write_lock(tmp_path, monkeypatch):
    """A short lock no longer kills the queued request on the first attempt."""
    store = _store(tmp_path)
    run = _queued_run(store)
    state = _scripted_connect(monkeypatch, begin_failures=2)

    token = store.mark_request_running(run.request_id, worker_id="qa-worker")

    assert token == 1
    assert state["begin_calls"] == 3
    assert store.get_run(run.run_id)["state"] == "running"


def test_mark_request_running_gives_up_inside_the_bounded_budget(tmp_path, monkeypatch):
    """Exhaustion is bounded, claims nothing, and tells the caller to keep it.

    The short budget must not turn a request that is still serviceable into a
    terminal failure: the raised error says nothing was written, so the queue
    entry defers the item instead of committing a failure.
    """

    store = _store(tmp_path)
    run = _queued_run(store)
    state = _scripted_connect(monkeypatch, begin_failures=10_000)

    started = time.monotonic()
    with pytest.raises(
        session_store_module.WriteReservationBusy, match="database is locked"
    ) as raised:
        store.mark_request_running(run.request_id, worker_id="qa-worker")
    elapsed = time.monotonic() - started

    # Still an OperationalError for callers that only know that contract.
    assert isinstance(raised.value, sqlite3.OperationalError)
    assert state["begin_calls"] == session_store_module.WRITE_RESERVATION_ATTEMPTS
    assert elapsed < 2.5
    assert store.get_run(run.run_id)["state"] == "queued"


def test_mark_request_running_does_not_retry_a_non_busy_error(tmp_path, monkeypatch):
    """Only lock contention is replayable; other failures surface immediately."""
    store = _store(tmp_path)
    run = _queued_run(store)
    error = sqlite3.OperationalError("no such table: runs")
    error.sqlite_errorcode = sqlite3.SQLITE_ERROR
    state = _scripted_connect(monkeypatch, begin_failures=10_000, begin_error=error)

    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        store.mark_request_running(run.request_id, worker_id="qa-worker")

    assert state["begin_calls"] == 1
    assert store.get_run(run.run_id)["state"] == "queued"


def test_granted_reservation_is_never_replayed(tmp_path, monkeypatch):
    """Work executed inside the reservation must not rerun on a busy error."""
    store = _store(tmp_path)
    run = _queued_run(store)
    state = _scripted_connect(
        monkeypatch, busy_on_statement="UPDATE runs SET state = 'running'"
    )

    with pytest.raises(sqlite3.OperationalError, match="database is locked") as raised:
        store.mark_request_running(run.request_id, worker_id="qa-worker")

    # A granted reservation is never replayed and never reported as deferrable.
    assert not isinstance(raised.value, session_store_module.WriteReservationBusy)
    assert state["begin_calls"] == 1
    assert store.get_run(run.run_id)["state"] == "queued"


def test_real_short_writer_outlasts_the_first_attempt(tmp_path):
    """A 350 ms writer is transient: the reservation waits it out, bounded."""
    store = _store(tmp_path)
    run = _queued_run(store)
    ready = threading.Event()
    release = threading.Event()

    def hold():
        with sqlite3.connect(store.db_path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            ready.set()
            release.wait(5)
            connection.rollback()

    thread = threading.Thread(target=hold)
    thread.start()
    assert ready.wait(5)
    threading.Timer(0.35, release.set).start()
    try:
        started = time.monotonic()
        token = store.mark_request_running(run.request_id, worker_id="qa-worker")
        elapsed = time.monotonic() - started
    finally:
        release.set()
        thread.join(5)

    assert not thread.is_alive()
    assert token == 1
    assert 0.2 < elapsed < 5


def _open_question(service: RunQuestions, store):
    session = store.ensure_default_session(owner_id="user:7", agent_id="lily")
    run = store.accept_run(
        session_id=session["session_id"],
        owner_id="user:7",
        agent_id="lily",
        request_id="req-scan",
        text="scan scope",
        source="workbench",
        idempotency_key="req-scan",
    )
    store.mark_request_running(run.request_id, worker_id="qa-worker")
    question = service.create(
        request_id=run.request_id,
        agent_id="lily",
        payload={
            "question": "Pick",
            "options": [{"id": "a", "label": "A"}],
            "idempotency_key": "scan-question",
        },
    )
    return session, run, question


def _set_delivery_state(connection, run_id: str, state: str) -> None:
    connection.execute(
        "UPDATE connector_delivery_tasks SET state=? WHERE event_id IN "
        "(SELECT event_id FROM run_events WHERE run_id=? AND kind='run.question.created')",
        (state, run_id),
    )


def _decoy_failed_delivery_in_other_session(store, *, run, question) -> str:
    """An identically keyed event in a *different* session with a failed task."""
    other = store.ensure_default_session(owner_id="user:8", agent_id="other")
    with store._connection() as connection:
        sequence = connection.execute(
            "SELECT COALESCE(MAX(sequence), 0) + 1 FROM run_events WHERE session_id=?",
            (other["session_id"],),
        ).fetchone()[0]
        connection.execute(
            "INSERT INTO run_events(event_id, session_id, run_id, sequence, kind, status, "
            "phase, summary, detail_json, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                "evt-decoy",
                other["session_id"],
                run.run_id,
                sequence,
                "run.question.created",
                "pending",
                "presentation",
                "",
                '{"question_id": "' + question["question_id"] + '"}',
                "2026-01-01T00:00:00+00:00",
            ),
        )
        connection.execute(
            "INSERT INTO connector_delivery_tasks(task_id, session_id, run_id, event_id, "
            "connector_id, endpoint_id, role, state, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (
                "task-decoy",
                other["session_id"],
                run.run_id,
                "evt-decoy",
                "telegram",
                "endpoint-decoy",
                "primary",
                "failed",
                "2026-01-01T00:00:00+00:00",
            ),
        )
    return other["session_id"]


def test_delivery_failure_ignores_another_sessions_event(tmp_path):
    """The per-question lookup is scoped to the question's own Session.

    Its own Telegram task is gone, so only an identically keyed event that lives
    in another Session still carries a ``failed`` task. Blaming this question
    for that failure would cancel a card the user can still answer.
    """
    store = _store(tmp_path)
    service = RunQuestions(store)
    session, run, question = _open_question(service, store)
    assert (
        _decoy_failed_delivery_in_other_session(store, run=run, question=question)
        != session["session_id"]
    )
    with store._connection() as connection:
        connection.execute(
            "DELETE FROM connector_delivery_tasks WHERE event_id IN "
            "(SELECT event_id FROM run_events WHERE run_id=? "
            "AND kind='run.question.created' AND session_id=?)",
            (run.run_id, session["session_id"]),
        )

    refreshed = service.refresh_pending(agent_id="lily")

    assert [row["state"] for row in refreshed] == ["pending"]


def test_delivery_failure_still_resolves_its_own_failed_task(tmp_path):
    """Scoping must not blind the sweep to this question's own failure."""
    store = _store(tmp_path)
    service = RunQuestions(store)
    _session, run, _question = _open_question(service, store)
    with store._connection() as connection:
        _set_delivery_state(connection, run.run_id, "failed")

    refreshed = service.refresh_pending(agent_id="lily")

    assert [row["state"] for row in refreshed] == ["cancelled"]
    assert refreshed[0]["resolution_reason"] == "delivery_failed"


def test_question_scan_never_full_scans_the_event_log(tmp_path, monkeypatch):
    """Both scan queries must reach run_events through an index."""
    store = _store(tmp_path)
    service = RunQuestions(store)
    _open_question(service, store)
    captured: list[str] = []
    real_connection = run_questions_module.question_connection

    def traced(*args, **kwargs):
        manager = real_connection(*args, **kwargs)

        class _Traced:
            def __enter__(self):
                connection = manager.__enter__()
                connection.set_trace_callback(captured.append)
                return connection

            def __exit__(self, *exc_info):
                return manager.__exit__(*exc_info)

        return _Traced()

    monkeypatch.setattr(run_questions_module, "question_connection", traced)
    service.refresh_pending(agent_id="lily")
    service.pending_telegram_deliveries(agent_id="lily")
    monkeypatch.setattr(run_questions_module, "question_connection", real_connection)

    joins = [sql for sql in captured if "run.question.created" in sql]
    assert joins, "the scan queries must have run"
    with store._connection() as connection:
        for sql in joins:
            plan = [tuple(row) for row in connection.execute("EXPLAIN QUERY PLAN " + sql)]
            assert not [row for row in plan if row[-1].startswith("SCAN e")], (sql, plan)
# HASHI-Fingerprint: hfp_95cb0c2cfe924599a9ce7221713956db
