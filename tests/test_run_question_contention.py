"""Real SQLite contention regressions: API/Worker loops and durable questions."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import sqlite3
import threading
import time
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiohttp.test_utils import TestClient, TestServer

from orchestrator.run_questions import RunQuestions, issue_tool_token
from orchestrator.session_store import SessionStore
from orchestrator.workbench_api import WorkbenchApiServer
from tests.test_run_questions import SECRET, active, spec


@contextmanager
def writer_lock(store, seconds=0.9):
    """An independent connection releases without needing the tested loop."""
    ready = threading.Event()
    release = threading.Event()

    def hold():
        with sqlite3.connect(store.db_path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            ready.set()
            release.wait(seconds)
            connection.rollback()

    thread = threading.Thread(target=hold)
    thread.start()
    assert ready.wait(2)
    try:
        yield
    finally:
        release.set()
        thread.join(3)
        assert not thread.is_alive()


def make_server(tmp_path):
    cfg = SimpleNamespace(bridge_home=tmp_path, project_root=tmp_path,
                          instance_id="HASHI1", authorized_id=7,
                          workbench_port=18800, api_gateway_port=18801,
                          deployment_profile="personal", persistent_session_v1=True)
    path = tmp_path / "agents.json"
    path.write_text(json.dumps({"global": {}, "agents": [{"name": "lily"}]}))
    return WorkbenchApiServer(path, cfg, secrets={"workbench_admin_token": SECRET},
                              reconcile_session_runs=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["initialize", "list", "create", "get", "answer"])
async def test_locked_question_routes_keep_real_health_and_read_api_responsive(tmp_path, operation):
    server = make_server(tmp_path)
    session, run = active(server.session_store)
    service = None
    question = None
    if operation != "initialize":
        service = server._questions()
        question = service.create(request_id=run.request_id, agent_id="lily", payload=spec())
    if operation == "list":
        service.clock = lambda: time.time() + 400  # A real expiry must still commit.
    token = issue_tool_token(SECRET, instance_id="HASHI1", agent_id="lily", request_id=run.request_id)
    client = TestClient(TestServer(server.app))
    await client.start_server()
    headers = {"X-Workbench-Token": SECRET}
    session_url = "/api/v1/sessions/" + session["session_id"] + "/questions"

    def probe():
        time.sleep(0.12)  # Run independently while the question route waits.
        def read(path):
            started = time.monotonic()
            req = urllib.request.Request(str(client.make_url(path)), headers=headers)
            with urllib.request.urlopen(req, timeout=5) as response:
                assert response.status == 200
                response.read()
            return path, round((time.monotonic() - started) * 1000, 1)
        paths = ("/api/health", "/api/v1/capabilities",
                 "/api/v1/sessions/" + session["session_id"])
        with ThreadPoolExecutor(max_workers=len(paths)) as workers:
            readings = dict(workers.map(read, paths))

        return readings

    async def request():
        if operation == "list":
            return await client.get(session_url, headers=headers)
        elif operation == "answer":
            return await client.post(session_url + "/" + question["question_id"] + "/answer",
                headers=headers, json={"idempotency_key": "answer", "option_id": "blue"})
        else:
            payload = {"operation": "create" if operation == "initialize" else operation,
                       **(spec("second") if operation in {"create", "initialize"}
                        else {"question_id": question["question_id"]})}
            return await client.post("/api/v1/run-questions/tool",
                headers={"X-Hashi-Run-Question-Token": token}, json=payload)

    try:
        baseline = await asyncio.to_thread(probe)
        # The lock must outlast question_connection's bounded reservation retry,
        # so a 503 still proves the caller waited only inside its own budget.
        with writer_lock(server.session_store, seconds=2.5):
            probes = asyncio.create_task(asyncio.to_thread(probe))
            response = await request()
            assert response.status == 503, await response.text()
            assert (await response.json())["error_code"] == "question_storage_busy"
            readings = await probes
        response = await request()
        assert response.status == 200, await response.text()
        print(json.dumps({"operation": operation, "baseline_ms": baseline, "locked_ms": readings}))
        assert max(readings.values()) < 300, readings
        if operation == "list":
            with server.session_store._connection() as c:
                assert c.execute("SELECT state FROM run_questions").fetchone()[0] == "expired"
        if operation == "answer":
            saved = service.get_answer(request_id=run.request_id, agent_id="lily",
                                       question_id=question["question_id"])
            assert saved["answer"]["option_id"] == "blue"
            assert saved["answer"]["grants_permissions"] is False
    finally:
        await client.close()


@pytest.mark.parametrize("operation", ["refresh", "pending", "list", "construct"])
def test_idle_question_reads_do_not_reserve_a_writer(tmp_path, operation):
    store = SessionStore(tmp_path / "sessions.sqlite3", instance_id="HASHI1")
    session, _ = active(store)
    service = RunQuestions(store)
    connect = store._connect

    def impatient():
        connection = connect()
        connection.execute("PRAGMA busy_timeout=0")
        return connection

    store._connect = impatient
    with writer_lock(store):
        if operation == "refresh":
            assert service.refresh_pending(agent_id="lily") == []
        elif operation == "pending":
            assert service.pending_telegram_deliveries(agent_id="lily") == []
        elif operation == "list":
            assert service.list(session_id=session["session_id"], owner_id="user:7") == []
        else:
            # Repeated construction must reuse the completed schema for this store.
            observed = []
            def trace_connect():
                c = impatient()
                c.set_trace_callback(observed.append)
                return c
            store._connect = trace_connect
            RunQuestions(store)
            assert not any("CREATE " in sql.upper() for sql in observed), observed
# HASHI-Fingerprint: hfp_f14c0a317d394d8582c516ec62b58c75


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["scan", "claim", "rendition"])
async def test_telegram_database_wait_keeps_serialized_worker_topology_responsive(tmp_path, phase):
    import multiprocessing
    from orchestrator.frontend_database import DatabaseWorkBusy
    from orchestrator.frontend_incremental_delivery import dispatch_pending_telegram_deliverables
    from orchestrator.function_worker_host import FunctionWorkerHost
    from orchestrator.function_worker_protocol import JsonConnectionPeer
    from tests.test_frontend_attachment_tool import _ToolRuntime
    from tests.test_run_question_connectors import running

    service, session, run, question = running(tmp_path)
    runtime = _ToolRuntime(tmp_path, service.store)
    runtime.name = "zelda"
    host = FunctionWorkerHost.__new__(FunctionWorkerHost)
    host.facade = None
    host.phase = "ACTIVE"
    # Isolate metadata construction; the real request handler and JSON pipe run.
    host.metadata = lambda: {"agent_name": runtime.name, "worker_phase": "ACTIVE"}
    left, right = multiprocessing.Pipe()
    caller = JsonConnectionPeer(left, label="test-core")
    worker = JsonConnectionPeer(right, label="test-worker", request_handler=host.handle_request)
    caller.start()
    worker.start()
    loop = asyncio.get_running_loop()
    probe_started = threading.Event()
    database_locked = threading.Event()

    def probe():
        probe_started.set()
        assert database_locked.wait(3)
        time.sleep(0.04)
        started = time.monotonic()
        response = asyncio.run_coroutine_threadsafe(
            caller.request("worker.topology", {}), loop).result(timeout=4)
        assert response["agent_name"] == "zelda"
        ping = asyncio.run_coroutine_threadsafe(
            caller.request("worker.ping", {}), loop).result(timeout=4)
        assert ping["phase"] == "ACTIVE"
        return round((time.monotonic() - started) * 1000, 1)

    if phase == "scan":
        with service.store._connection() as c:
            c.execute("UPDATE run_questions SET expires_epoch=0")
    held = None
    if phase == "rendition":
        original_send = runtime.app.bot.send_message
        async def send(**kwargs):
            nonlocal held
            result = await original_send(**kwargs)
            held = writer_lock(service.store)
            held.__enter__()  # SQLite blocks only persistence AFTER network acceptance.
            database_locked.set()
            return result
        runtime.app.bot.send_message = send
    try:
        probes = asyncio.create_task(asyncio.to_thread(probe))
        for _ in range(200):
            if probe_started.is_set():
                break
            await asyncio.sleep(0.001)
        assert probe_started.is_set()
        if phase != "rendition":
            with writer_lock(service.store):
                database_locked.set()
                try:
                    dispatched = await dispatch_pending_telegram_deliverables(runtime)
                except DatabaseWorkBusy:
                    assert phase == "scan"
                    dispatched = 0
        else:
            dispatched = await dispatch_pending_telegram_deliverables(runtime)
        elapsed = await probes
        print(json.dumps({"worker_phase": phase, "topology_ms": elapsed}))
        assert elapsed < 300
        assert service.list(session_id=session["session_id"], owner_id="user:7")[0]["state"] == (
            "expired" if phase == "scan" else "pending")
        await dispatch_pending_telegram_deliverables(runtime)
        assert len(runtime.app.bot.messages) == (0 if phase == "scan" else 1)
        if phase != "scan":
            assert dispatched == 1
    finally:
        if held is not None:
            held.__exit__(None, None, None)
        await asyncio.gather(caller.close(), worker.close())


@pytest.mark.asyncio
async def test_database_admission_and_cancellation_hold_capacity_until_settlement():
    from orchestrator.frontend_database import DatabaseWorkBusy, run_database_work

    release = threading.Event()
    active_count = 0
    maximum = 0
    calls = []
    lock = threading.Lock()

    def write(index):
        nonlocal active_count, maximum
        with lock:
            calls.append(index)
            active_count += 1
            maximum = max(maximum, active_count)
        assert release.wait(3)
        with lock:
            active_count -= 1
        return index

    tasks = [asyncio.create_task(run_database_work(write, index)) for index in range(8)]
    timer = threading.Timer(2, release.set)
    timer.start()
    try:
        for _ in range(100):
            if len(calls) == 2:
                break
            await asyncio.sleep(0.005)
        assert len(calls) == 2
        with pytest.raises(DatabaseWorkBusy):
            await run_database_work(lambda: "ninth must not enqueue")
        tasks[0].cancel()
        await asyncio.sleep(0.02)
        assert not tasks[0].done()  # Its write is still live; no released admission slot.
        with pytest.raises(DatabaseWorkBusy):
            await run_database_work(lambda: "cancelled write still owns its slot")
    finally:
        release.set()
        timer.cancel()
        results = await asyncio.gather(*tasks, return_exceptions=True)
    assert isinstance(results[0], asyncio.CancelledError)
    assert results[1:] == list(range(1, 8))
    assert maximum == 2 and sorted(calls) == list(range(8))
    assert await run_database_work(lambda: "capacity recovered") == "capacity recovered"


def test_refresh_upgrade_rechecks_a_timely_answer_and_changed_generation(tmp_path, monkeypatch):
    from orchestrator.run_questions import QuestionError
    store = SessionStore(tmp_path / "sessions.sqlite3", instance_id="HASHI1")
    first = RunQuestions(store, clock=lambda: 1000)
    session, run = active(store)
    question = first.create(request_id=run.request_id, agent_id="lily",
                            payload={**spec(), "expires_seconds": 30})
    second = RunQuestions(SessionStore(store.db_path, instance_id="HASHI1"), clock=lambda: 1001)
    first.clock = lambda: 1040
    transaction = first._transaction

    @contextmanager
    def answer_between_read_and_write(**kwargs):
        second.answer(session_id=session["session_id"], owner_id="user:7",
                      question_id=question["question_id"],
                      payload={"idempotency_key": "on-time", "option_id": "blue"})
        with transaction(**kwargs) as connection:
            yield connection

    monkeypatch.setattr(first, "_transaction", answer_between_read_and_write)
    listed = first.list(session_id=session["session_id"], owner_id="user:7")
    assert listed[0]["state"] == "answered"
    assert listed[0]["answer"]["option_id"] == "blue"
    with store._connection() as c:
        assert c.execute("SELECT COUNT(*) FROM run_events WHERE kind='run.question.expired'").fetchone()[0] == 0
    # Existing owner/Run/generation fences still reject late writes after reset.
    with store._connection() as c:
        c.execute("UPDATE sessions SET context_generation=context_generation+1 WHERE session_id=?",
                  (session["session_id"],))
    with pytest.raises(QuestionError):
        second.answer(session_id=session["session_id"], owner_id="user:7",
                      question_id=question["question_id"],
                      payload={"idempotency_key": "late", "option_id": "red"})


def test_question_schema_initialization_retries_failure_and_is_shared_per_store(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from orchestrator.frontend_run_questions import QuestionRenditions

    store = SessionStore(tmp_path / "sessions.sqlite3", instance_id="HASHI1")
    original = store._connection
    attempts = []

    @contextmanager
    def fail_once():
        if not attempts:
            attempts.append("failed")
            raise sqlite3.OperationalError("synthetic schema failure")
        with original() as connection:
            yield connection

    monkeypatch.setattr(store, "_connection", fail_once)
    with pytest.raises(sqlite3.OperationalError):
        RunQuestions(store)
    assert not getattr(store, "_run_questions_schema_ready", False)
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert len(list(pool.map(lambda _: RunQuestions(store), range(4)))) == 4
    QuestionRenditions(store)
    observed = []
    connect = store._connect

    def traced():
        connection = connect()
        connection.set_trace_callback(observed.append)
        return connection

    monkeypatch.setattr(store, "_connect", traced)
    RunQuestions(store)
    QuestionRenditions(store)
    assert not any("CREATE " in sql.upper() for sql in observed)


@pytest.mark.asyncio
async def test_busy_scan_backs_off_without_treating_busy_as_a_transport_retry(tmp_path, monkeypatch):
    import logging
    from orchestrator import frontend_incremental_delivery as delivery
    store = SessionStore(tmp_path / "sessions.sqlite3", instance_id="TEST")
    with writer_lock(store):
        with store._connection() as c:
            c.execute("PRAGMA busy_timeout=0")
            with pytest.raises(sqlite3.OperationalError) as raised:
                c.execute("BEGIN IMMEDIATE")
    runtime = SimpleNamespace(is_shutting_down=False,
                              telegram_connected=True,
                              app=SimpleNamespace(bot=object()),
                              global_config=SimpleNamespace(instance_id="TEST"),
                              logger=logging.getLogger("test.busy-scan"))
    attempts, delays = [], []

    async def busy(_runtime):
        attempts.append("discovery")
        raise raised.value

    async def pause(delay):
        delays.append(delay)
        if len(delays) == 3:
            runtime.is_shutting_down = True

    monkeypatch.setattr(delivery, "dispatch_pending_telegram_deliverables", busy)
    monkeypatch.setattr(delivery.random, "uniform", lambda low, high: high)
    monkeypatch.setattr(delivery.asyncio, "sleep", pause)
    await delivery.incremental_telegram_delivery_loop(runtime)
    assert attempts == ["discovery"] * 3
    assert 2 <= delays[0] < delays[1] < delays[2] <= 30


def test_slow_question_transactions_log_safe_correlation_and_wait(tmp_path, caplog):
    import logging
    from orchestrator.frontend_database import DatabaseWorkBusy
    from tests.test_run_question_connectors import running
    service, _, _, question = running(tmp_path)
    with service.store._connection() as c:
        c.execute("UPDATE run_questions SET expires_epoch=0")
    with caplog.at_level(logging.INFO):
        with writer_lock(service.store):
            with pytest.raises(DatabaseWorkBusy):
                service.refresh_pending(agent_id="zelda", busy_timeout_ms=120)
    message = next(r.message for r in caplog.records if "run_questions.database" in r.message)
    assert all(field in message for field in ("operation=refresh_pending", "instance=TEST",
               "pid=", "role=", "correlation=", "lock_wait_ms=", "transaction_ms=", "acquired=False"))
    assert question["question"] not in message and "user:7" not in message


@pytest.mark.asyncio
async def test_multiple_question_polls_bound_admission_and_do_not_duplicate_expiry(tmp_path):
    server = make_server(tmp_path)
    session, run = active(server.session_store)
    service = server._questions()
    service.create(request_id=run.request_id, agent_id="lily", payload=spec())
    service.clock = lambda: time.time() + 400
    client = TestClient(TestServer(server.app))
    await client.start_server()
    headers = {"X-Workbench-Token": SECRET}
    url = "/api/v1/sessions/" + session["session_id"] + "/questions"
    responses = []
    try:
        # Outlast every queued poll's bounded reservation retry (8 admitted calls
        # run two at a time) so each poll still observes the 503 contract.
        with writer_lock(server.session_store, seconds=8.0):
            tasks = [asyncio.create_task(client.get(url, headers=headers)) for _ in range(12)]
            await asyncio.sleep(0.1)
            started = time.monotonic()
            health = await client.get("/api/health", headers=headers)
            assert health.status == 200
            assert time.monotonic() - started < 0.3
            responses = await asyncio.gather(*tasks)
        statuses = [response.status for response in responses]
        assert set(statuses) == {503}
        for response in responses:
            assert (await response.json())["error_code"] == "question_storage_busy"
        for _ in range(2):
            response = await client.get(url, headers=headers)
            assert response.status == 200
            assert (await response.json())["questions"][0]["state"] == "expired"
        with service.store._connection() as c:
            assert c.execute("SELECT COUNT(*) FROM run_events WHERE kind='run.question.expired'").fetchone()[0] == 1
    finally:
        for response in responses:
            response.release()
        await client.close()


def test_live_pending_question_reads_do_not_reserve_a_writer(tmp_path):
    from tests.test_run_question_connectors import running
    service, session, _, question = running(tmp_path)
    connect = service.store._connect
    def impatient():
        connection = connect()
        connection.execute("PRAGMA busy_timeout=0")
        return connection
    service.store._connect = impatient
    with writer_lock(service.store):
        assert service.refresh_pending(agent_id="zelda")[0]["state"] == "pending"
        assert service.pending_telegram_deliveries(agent_id="zelda")[0]["question_id"] == question["question_id"]
        assert service.list(session_id=session["session_id"], owner_id="user:7")[0]["state"] == "pending"


def _trace_reservations(store):
    """Record every statement each question connection executes."""
    observed = []
    connect = store._connect

    def traced():
        connection = connect()
        connection.set_trace_callback(observed.append)
        return connection

    store._connect = traced
    return observed


def test_transient_writer_lock_is_absorbed_by_the_bounded_retry(tmp_path):
    from orchestrator.run_questions import question_connection
    store = SessionStore(tmp_path / "sessions.sqlite3", instance_id="HASHI1")
    started = time.monotonic()
    with writer_lock(store, seconds=0.4):
        # Longer than one 200 ms busy timeout, shorter than the retry budget.
        with question_connection(store, write=True) as connection:
            assert connection.execute("SELECT 1").fetchone()[0] == 1
    elapsed = time.monotonic() - started
    assert 0.35 <= elapsed < 1.5, elapsed


def test_persistent_writer_lock_fails_inside_the_retry_budget(tmp_path):
    from orchestrator.frontend_database import DatabaseWorkBusy
    from orchestrator.run_questions import (QUESTION_WRITE_RESERVATION_ATTEMPTS,
                                           question_connection)
    store = SessionStore(tmp_path / "sessions.sqlite3", instance_id="HASHI1")
    observed = _trace_reservations(store)
    with writer_lock(store, seconds=3):
        started = time.monotonic()
        with pytest.raises(DatabaseWorkBusy, match="question write reservation busy"):
            with question_connection(store, write=True, busy_timeout_ms=100):
                pytest.fail("a held writer must never grant the reservation")
        elapsed = time.monotonic() - started
    assert elapsed < 1.5, elapsed
    assert sum("BEGIN IMMEDIATE" in sql for sql in observed) == QUESTION_WRITE_RESERVATION_ATTEMPTS


def test_question_write_surfaces_body_errors_without_retry_or_translation(tmp_path):
    from orchestrator.run_questions import question_connection
    store = SessionStore(tmp_path / "sessions.sqlite3", instance_id="HASHI1")
    observed = _trace_reservations(store)
    with pytest.raises(RuntimeError, match="body failed"):
        with question_connection(store, write=True) as connection:
            connection.execute("CREATE TABLE question_retry_probe (id INTEGER)")
            raise RuntimeError("body failed")
    assert sum("BEGIN IMMEDIATE" in sql for sql in observed) == 1
    with store._connection() as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE name='question_retry_probe'").fetchone()[0] == 0


def test_question_write_does_not_retry_a_non_busy_operational_error(tmp_path, monkeypatch):
    from orchestrator import run_questions
    store = SessionStore(tmp_path / "sessions.sqlite3", instance_id="HASHI1")
    observed = _trace_reservations(store)
    monkeypatch.setattr(run_questions, "is_sqlite_busy", lambda error: False)
    with writer_lock(store, seconds=1):
        with pytest.raises(sqlite3.OperationalError):
            with run_questions.question_connection(store, write=True, busy_timeout_ms=100):
                pytest.fail("the reservation must never be granted")
    assert sum("BEGIN IMMEDIATE" in sql for sql in observed) == 1


def _codex_question_turn_entry(tmp_path, agent="zelda"):
    """Bind the real Codex question entry to a real temp SessionStore."""
    import logging
    from adapters.codex_cli import CodexCLIAdapter
    from orchestrator.frontend_delivery import freeze_run_delivery_route

    db_path = tmp_path / "state" / "sessions.sqlite3"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    store = SessionStore(db_path, instance_id="TEST")
    session = store.ensure_default_session(owner_id="user:7", agent_id=agent)
    route = freeze_run_delivery_route(message_source_id="workbench", session_surface="workbench",
        session_channel_key="test", chat_id="7", telegram_requested=True)
    run = store.accept_run(session_id=session["session_id"], owner_id="user:7", agent_id=agent,
        request_id="req-busy-entry", text="test", source="workbench",
        idempotency_key="busy-entry", delivery_route=route)
    store.mark_request_running(run.request_id, worker_id="test")
    backend = object.__new__(CodexCLIAdapter)
    backend._hashi_mcp_enabled = True
    backend.global_config = SimpleNamespace(bridge_home=tmp_path, instance_id="TEST")
    backend.config = SimpleNamespace(name=agent)
    backend.logger = logging.getLogger("test.codex-question-busy")
    return store, run, backend


def test_codex_turn_recovers_when_the_question_write_lock_is_released(tmp_path):
    store, run, backend = _codex_question_turn_entry(tmp_path)
    with writer_lock(store, seconds=0.4):
        # Longer than one 200 ms attempt, shorter than the retry budget.
        service, degradation = backend._question_service_for_turn(run.request_id)
    assert degradation is None
    assert service is not None
    assert service.store.get_run(run.run_id)["state"] == "running"


def test_codex_turn_degrades_instead_of_dying_when_the_question_lock_stays_held(
    tmp_path, monkeypatch
):
    """A schema setup that cannot win the lock degrades the turn, never kills it."""
    from orchestrator import run_questions

    store, run, backend = _codex_question_turn_entry(tmp_path)
    # Stand in for a request-path budget that a persistent writer outlasts; the
    # real one is short by construction, never the Store's 30 s policy.
    monkeypatch.setattr(run_questions, "QUESTION_SCHEMA_REQUEST_BUDGET_MS", 100)
    started = time.perf_counter()
    with writer_lock(store, seconds=3.0):
        service, degradation = backend._question_service_for_turn(run.request_id)
    elapsed = time.perf_counter() - started
    # A busy question database costs the turn its question channel, nothing else.
    assert service is None
    assert degradation == {
        "reason": "question_storage_busy",
        "detail": "question schema initialization busy",
    }
    # Bounded: the reservation budget never becomes an open-ended wait.
    assert elapsed < 2.5, elapsed
    assert store.get_run(run.run_id)["state"] == "running"


def test_codex_question_store_is_the_runtime_bound_store(tmp_path):
    """The turn must not rebuild a Store that loses the schema-ready marker."""
    from orchestrator import runtime_session

    store, run, backend = _codex_question_turn_entry(tmp_path)
    runtime = SimpleNamespace(session_store=store, global_config=backend.global_config)
    backend.config = SimpleNamespace(name="zelda", _hashi_runtime=runtime)
    assert runtime_session.ensure_store(runtime) is store
    assert backend._question_store() is store
    # A second reservation reuses the same Store and its published marker.
    assert backend._question_service_for_turn(run.request_id)[0] is not None


def test_question_schema_setup_runs_once_per_database(tmp_path):
    """Steady state must not replay the DDL transaction on every turn."""
    db_path = tmp_path / "state" / "sessions.sqlite3"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    first_store = SessionStore(db_path, instance_id="TEST")
    first_observed = _trace_reservations(first_store)
    RunQuestions(first_store)
    assert sum("BEGIN IMMEDIATE" in sql for sql in first_observed) == 1
    assert any("CREATE TABLE IF NOT EXISTS run_questions" in sql for sql in first_observed)

    second_store = SessionStore(db_path, instance_id="TEST")
    second_observed = _trace_reservations(second_store)
    RunQuestions(second_store)
    RunQuestions(second_store)
    assert not any("BEGIN IMMEDIATE" in sql for sql in second_observed), second_observed
    assert not any("CREATE TABLE" in sql for sql in second_observed), second_observed


def test_question_schema_setup_never_holds_a_request_for_the_store_budget(tmp_path):
    """Contention costs a caller its question channel, never a 30 s stall.

    The long budget still exists, but only for the off-path migration; a request
    path (turn or interactive route) pays one short, bounded wait.
    """
    from orchestrator.frontend_database import DatabaseWorkBusy
    from orchestrator.run_questions import ensure_schema

    db_path = tmp_path / "state" / "sessions.sqlite3"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    store = SessionStore(db_path, instance_id="TEST")
    started = time.monotonic()
    with writer_lock(store, seconds=3.0):
        with pytest.raises(DatabaseWorkBusy):
            RunQuestions(store)
    elapsed = time.monotonic() - started
    # Far below the 3 s writer and nowhere near the Store's 30 s policy.
    assert elapsed < 2.5, elapsed
    with store._connection() as connection:
        names = {row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
    assert not {"run_questions", "run_question_preferences"} & names

    # The one-time migration waits the writer out, off the request path.
    completed = []

    def migrate():
        try:
            ensure_schema(store, budget_seconds=10.0)
            completed.append("created")
        except Exception as error:  # noqa: BLE001 - surfaced by the assertion
            completed.append(error)

    with writer_lock(store, seconds=1.5):
        migration = threading.Thread(target=migrate)
        migration.start()
        time.sleep(0.3)
        assert migration.is_alive(), "the migration must wait, not fail"
    migration.join(15)
    assert completed == ["created"], completed
    with store._connection() as connection:
        names = {row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"run_questions", "run_question_preferences"} <= names


def test_codex_turn_completes_while_the_question_database_is_locked(tmp_path, monkeypatch):
    """A real turn under a real held write lock must finish and say so."""
    from adapters.codex_cli import CODEX_QUESTION_DEGRADED_NOTE
    from tests.test_codex_cli import _HangingProc, _build_adapter

    store, run, _ = _codex_question_turn_entry(tmp_path)
    adapter = _build_adapter(tmp_path)
    adapter.config._hashi_runtime = SimpleNamespace(
        session_store=store, global_config=adapter.global_config
    )
    adapter._hashi_mcp_enabled = True
    agent = adapter.config.name
    session = store.ensure_default_session(owner_id="user:7", agent_id=agent)
    request_id = "req-turn-under-lock"
    store.accept_run(
        session_id=session["session_id"], owner_id="user:7", agent_id=agent,
        request_id=request_id, text="locked turn", source="workbench",
        idempotency_key="locked-turn",
    )
    store.mark_request_running(request_id, worker_id="test")

    lines = [
        json.dumps({"type": "thread.started", "thread_id": "thread-locked"}),
        json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "work done"}}),
        json.dumps({"type": "turn.completed", "usage": {"input_tokens": 5, "output_tokens": 2}}),
    ]

    async def _no_external_mcp_servers():
        return ()

    monkeypatch.setattr(adapter, "_discover_mcp_servers", _no_external_mcp_servers)
    monkeypatch.setattr(
        "adapters.codex_cli.current_hashi_mcp_invocation",
        lambda _adapter: {"name": "hashi_tools", "command": "owned-gateway",
                          "args": [], "cwd": str(tmp_path)},
    )
    from orchestrator import run_questions
    # Long enough that a wait on the event loop would be visible to the probe.
    monkeypatch.setattr(run_questions, "QUESTION_SCHEMA_REQUEST_BUDGET_MS", 400)
    launched = []

    async def _counting_subprocess_exec(*args, **kwargs):
        launched.append(args)
        proc = _HangingProc(lines)
        proc.finish(0)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _counting_subprocess_exec)

    async def turn():
        loop = asyncio.get_running_loop()
        started_at = time.monotonic()
        delays = []
        loop.call_later(0.04, lambda: delays.append(
            round(time.monotonic() - started_at - 0.04, 3)))
        response = await adapter.generate_response("hello", request_id)
        return response, delays

    with writer_lock(store, seconds=1.2):
        response, delays = asyncio.run(turn())

    assert delays, "the event loop never got to run while the probe waited"
    # The question probe waits in a worker thread, never on the turn's loop.
    assert max(delays) < 0.25, delays
    assert response.is_success is True
    assert "work done" in response.text
    assert CODEX_QUESTION_DEGRADED_NOTE in response.text
    assert response.stream_metadata["question_service_degraded"]["reason"] == "question_storage_busy"
    # One turn, one provider launch: a busy question store never re-runs work.
    assert len(launched) == 1, launched
    assert store.get_run(run.run_id)["state"] == "running"
    assert store.get_run_by_request(request_id)["state"] == "running"


def test_codex_turn_keeps_a_scope_failure_as_an_error(tmp_path):
    store, run, backend = _codex_question_turn_entry(tmp_path)
    backend.config = SimpleNamespace(name="lily")
    with pytest.raises(ValueError, match="scope is not active"):
        backend._question_service_for_turn(run.request_id)


@pytest.mark.asyncio
async def test_degraded_turn_is_never_offered_the_question_tools(tmp_path):
    """A turn that lost its question channel cannot ask once the lock frees."""
    from tools.gateway.context import GatewayContext
    from tools.registry import ToolRegistry

    store, run, backend = _codex_question_turn_entry(tmp_path)
    with writer_lock(store, seconds=2.0):
        decision = backend.reserve_question_channel(run.request_id)
    assert decision["degradation"]["reason"] == "question_storage_busy"

    cfg = SimpleNamespace(bridge_home=tmp_path, project_root=tmp_path, instance_id="TEST")
    audit = {"agent_name": "zelda", "request_id": run.request_id,
             "instance_id": "TEST", "global_config": cfg}
    registry = ToolRegistry(
        allowed_tools=["ask_user", "get_user_answer", "file_list"],
        workspace_dir=tmp_path, access_root=tmp_path,
        secrets={"workbench_admin_token": SECRET}, audit_context=audit,
    )
    excluded = {"ask_user", "get_user_answer"}
    # Positive control: this exact registry does hand out the question tools.
    full = GatewayContext.from_registry(registry, backend="codex-cli")
    assert excluded <= set(full.allowed_tools)
    assert "run_question_token" in full.secrets

    gateway = GatewayContext.from_registry(
        registry, backend="codex-cli", excluded_tools=excluded
    )
    # Tool list and authority both disappear for this request only.
    assert not excluded & set(gateway.allowed_tools)
    assert "file_list" in gateway.allowed_tools
    assert "run_question_token" not in gateway.secrets
    assert "workbench_admin_token" not in gateway.secrets
    child = gateway.build_registry()
    assert not child.is_allowed("ask_user")
    assert not child.is_allowed("get_user_answer")
    refused = await child.execute("ask_user", spec(), "call-degraded")
    assert refused.is_error
    # The call entry refuses by itself; nothing reaches the question API.
    assert "not in your allowed tools list" in str(refused.output)
    with store._connection() as connection:
        tables = {row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        if "run_questions" in tables:
            assert connection.execute("SELECT COUNT(*) FROM run_questions").fetchone()[0] == 0
    await asyncio.sleep(0.05)


@pytest.mark.asyncio
async def test_manager_strips_question_tools_when_the_question_store_is_busy(tmp_path):
    """The exclusion is decided on a real held lock, before the Gateway exists."""
    from orchestrator.flexible_backend_manager import FlexibleBackendManager

    store, run, backend = _codex_question_turn_entry(tmp_path)
    manager = FlexibleBackendManager.__new__(FlexibleBackendManager)
    manager.current_backend = backend
    with writer_lock(store, seconds=2.0):
        assert await manager._question_tool_exclusion(run.request_id) == {
            "ask_user", "get_user_answer"}
    backend._question_channels.clear()
    assert await manager._question_tool_exclusion(run.request_id) is None


@pytest.mark.asyncio
async def test_degraded_request_is_refused_at_the_production_execution_end(tmp_path):
    """A degraded turn loses the capability where the tool actually runs.

    The owner ToolRegistry adjudicates a dispatched call against the request's
    allowlist, so hiding the tools from the client snapshot is not enough: the
    execution end has to refuse them while unrelated tools keep working.
    """
    from adapters.hashi_mcp import prepare_hashi_mcp
    from tests.test_browser_gateway_proxy import _Facade, _pao_audit
    from tools.gateway.context import load_gateway_context
    from tools.gateway.owner_proxy import execute_via_owner
    from tools.registry import ToolRegistry

    project_root = Path(__file__).resolve().parents[1]
    config = SimpleNamespace(
        instance_id="HASHI4", project_root=project_root, bridge_home=tmp_path,
        secrets_path=tmp_path / "secrets.json",
    )
    audit = {
        **_pao_audit(tmp_path, _Facade(), agent="zelda", request_id="req-degraded-end"),
        "global_config": config,
    }
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    note = workspace / "note.txt"
    note.write_text("unrelated tool still runs", encoding="utf-8")
    registry = ToolRegistry(
        ["ask_user", "get_user_answer", "file_read"],
        access_root=workspace, workspace_dir=workspace,
        secrets={"workbench_admin_token": SECRET}, audit_context=audit,
    )
    adapter = SimpleNamespace(
        tool_registry=registry,
        config=SimpleNamespace(workspace_dir=workspace),
        global_config=config,
    )
    excluded = {"ask_user", "get_user_answer"}
    invocation = prepare_hashi_mcp(adapter, backend="codex-cli", excluded_tools=excluded)
    try:
        context = load_gateway_context(Path(invocation["context_path"]))
        descriptor = dict(context.audit["tool_gateway_proxy"])
        assert not excluded & set(context.allowed_tools)

        # Unrelated tools keep working through the same owner proxy.
        allowed = await execute_via_owner(
            descriptor, "file_read", {"path": str(note)}, "read-after-degradation"
        )
        assert allowed.is_error is False
        assert "unrelated tool still runs" in str(allowed.output)

        # A degraded request is refused where the tool actually executes, even
        # though the owner registry still registers the question tools.
        assert registry.is_allowed("ask_user")
        for tool_name in sorted(excluded):
            refused = await execute_via_owner(
                descriptor, tool_name, spec(), f"blocked-after-degradation-{tool_name}"
            )
            assert refused.is_error is True
            assert refused.details["control_disposition"] == "denied"
            assert "outside the current request's HASHI capability scope" in str(
                refused.output
            )

        # Client snapshot and execution end carry one narrowed range.
        allowlist = set(context.audit.get("request_tool_allowlist") or [])
        assert excluded.isdisjoint(allowlist)
        assert "file_read" in allowlist
    finally:
        invocation.close()
        proxy = getattr(adapter, "_browser_gateway_proxy", None)
        if proxy is not None:
            await asyncio.to_thread(proxy.close)
