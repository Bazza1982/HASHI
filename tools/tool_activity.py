"""Request-local foreground observations, independent of model commentary."""
from __future__ import annotations

import asyncio
import inspect
import logging
import math
import os
import re
import shlex
import time
import uuid
from pathlib import Path
from contextvars import ContextVar
from typing import Any

from adapters.stream_events import StreamEvent, DELIVERY_TECHNICAL
from orchestrator.ui_language import tr
from orchestrator.path_presentation import display_user_path

CURRENT_ACTIVITY: ContextVar['ToolActivity | None'] = ContextVar('tool_activity', default=None)
TERMINAL_STATES = frozenset({'completed', 'failed', 'interrupted', 'cleanup_pending'})
FUNCTION_GENERATION = Path(os.environ['HASHI_FUNCTION_GENERATION_ROOT']).name if os.environ.get('HASHI_FUNCTION_GENERATION_ROOT') else uuid.uuid4().hex


def broad_scope_advisory(roots: list[str]) -> bool:
    """Conservative annotation only. No parsing of arbitrary Shell programs."""
    return any(value.strip() == '/' or re.fullmatch(r'[A-Za-z]:[\\/]?', value.strip())
               for value in roots)


def command_search_roots(command: str) -> list[str]:
    """Recognize a few literal native forms, never infer arbitrary program scope."""
    if any(char in command for char in '|;&$`\n()'):
        return []
    try:
        tokens = shlex.split(command, posix=False)
    except ValueError:
        return []
    if not tokens:
        return []
    name = tokens[0].casefold()
    if name == 'find':
        candidates = tokens[1:2]
    elif name in {'get-childitem', 'gci'} and '-recurse' in [v.casefold() for v in tokens]:
        candidates = [tokens[i+1] for i, value in enumerate(tokens[:-1])
                      if value.casefold() in {'-path', '-literalpath'}]
    elif name in {'rg', 'grep', 'ripgrep'}:
        # Only the simple query + literal paths form; option values are unknown.
        if any(v.startswith('-') and v not in {'-r', '-R', '-n', '-l', '--files', '--hidden'} for v in tokens[1:]):
            return []
        values = [v for v in tokens[1:] if not v.startswith('-')]
        candidates = values if '--files' in tokens else values[1:]
    else:
        return []
    candidates = [value.strip('\"\'') for value in candidates]
    return [value for value in candidates if value == '/' or re.fullmatch(r'[A-Za-z]:[\\/]?', value)]


def _seconds(options: dict, key: str, default: float) -> float:
    try:
        value = float(options.get(key, default))
        return value if math.isfinite(value) and value > 0 else default
    except (ValueError, TypeError):
        return default


class ToolActivity:
    def __init__(self, tool: str, call_id: str, context: dict, options: dict):
        self.tool = tool
        self.call_id = call_id or uuid.uuid4().hex
        self.context = context
        self.observer = context.get('tool_activity_observer')
        self.operation_id = uuid.uuid4().hex
        self.started = time.time()
        self.monotonic = time.monotonic()
        self.threshold = _seconds(options, 'long_threshold_seconds', 30)
        self.interval = _seconds(options, 'visible_progress_interval_seconds', 150)
        self.tick = _seconds(options, 'snapshot_interval_seconds', 5)
        self.sequence = 0
        self.last_visible = 0.0
        self.ever_visible = False
        self.snapshot: dict[str, Any] = {
            'operation_id': self.operation_id, 'tool_call_id': self.call_id, 'tool': tool,
            'operation_type': tool, 'state': 'started', 'started_at': self.started,
            'function_generation': str(context.get('function_generation') or FUNCTION_GENERATION),
            'request_id': str(context.get('request_id') or context.get('task_id') or ''),
            'agent_id': str(context.get('agent_name') or ''),
            'selected_roots': [], 'scope_provenance': 'unknown',
            'last_worker_response': None, 'last_output': None, 'last_work_progress': None,
            'seconds_since_last_output': None,
            'last_match_at': None, 'match_progress': 'unknown',
            'counters': {}, 'liveness': 'unknown', 'progress': 'unknown',
        }
        self._task = None
        self._token = None
        self._process = None
        self.failures = 0

    async def __aenter__(self):
        self._token = CURRENT_ACTIVITY.set(self)
        if callable(self.observer):
            self._task = asyncio.create_task(self._ticker())
        return self

    async def __aexit__(self, kind, error, traceback):
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        if kind is not None and self.snapshot['state'] not in TERMINAL_STATES:
            details = getattr(error, 'hashi_tool_details', {}) or {}
            cleanup = details.get('foreground_cleanup') or {}
            state = ('interrupted' if cleanup.get('process_reaped') and
                     cleanup.get('status') != 'cleanup_failed' else 'cleanup_pending')
            await self.finish(state if kind is asyncio.CancelledError else 'failed',
                              stop_reason='interrupted' if kind is asyncio.CancelledError else 'io_error',
                              cleanup=cleanup)
        if self._token is not None:
            CURRENT_ACTIVITY.reset(self._token)
        self._process = None

    def watch_process(self, process):
        self._process = process
        self.update(liveness='alive' if process.returncode is None else 'exited')

    async def record_start(self):
        writer = self.context.get('_tool_audit_start')
        if callable(writer):
            facts = {key: self.snapshot[key] for key in (
                'operation_id', 'tool_call_id', 'tool', 'operation_type',
                'function_generation', 'request_id', 'agent_id', 'selected_roots',
                'scope_provenance', 'started_at')}
            await asyncio.to_thread(writer, facts)

    def update(self, *, counters=None, worker_response=False, output=False, **facts):
        now = time.time()
        if counters is not None:
            old = self.snapshot['counters']
            # Clock ticks and output bytes are not file scanning progress.
            work_keys = ('directories_enumerated', 'files_enumerated', 'characters_read', 'bytes_read')
            if any(isinstance(counters.get(k), (int, float)) and
                   counters[k] > (old.get(k) or 0) for k in work_keys):
                self.snapshot['last_work_progress'] = now
                self.snapshot['progress'] = 'observed'
            # New matches are discovery, not just mechanical scanning.
            if isinstance(counters.get('matches'), (int, float)) and                     counters['matches'] > (old.get('matches') or 0):
                self.snapshot['last_match_at'] = now
                self.snapshot['match_progress'] = 'observed'
            self.snapshot['counters'] = dict(counters)
        if worker_response:
            self.snapshot['last_worker_response'] = now
            self.snapshot['liveness'] = 'alive'
        if output:
            self.snapshot['last_output'] = now
        self.snapshot.update(facts)

    def summary(self):
        roots = self.snapshot.get('selected_roots') or []
        scope = ', '.join(display_user_path(root) for root in roots[:8]) or tr('tool.activity.unknown_scope')
        if len(roots) > 8:
            scope += ', …'
        elapsed = max(0, int(time.monotonic() - self.monotonic))
        counters = self.snapshot['counters']
        count = counters.get('files_enumerated')
        key = 'tool.activity.scanning' if count is not None else 'tool.activity.running'
        return tr(key, tool=self.tool, scope=scope, elapsed=elapsed,
                  files=count, matches=counters.get('matches', 0),
                  state=tr('tool.activity.state.' + self.snapshot['state']))

    async def emit(self, *, visible: bool):
        if not callable(self.observer):
            return
        self.ever_visible |= visible
        self.sequence += 1
        now = time.time()
        last_output = self.snapshot.get('last_output')
        silent_for = round(max(0.0, now - (last_output or self.started)), 3)
        self.snapshot['seconds_since_last_output'] = silent_for
        metadata = {**self.snapshot, 'operation_id': self.operation_id,
                    'update_sequence': self.sequence,
                    'elapsed_ms': int((time.monotonic() - self.monotonic) * 1000),
                    'seconds_since_last_output': silent_for,
                    'visible_update': visible, 'display_summary': self.summary()}
        event = StreamEvent(kind='tool_activity', summary=metadata['display_summary'] if visible else '',
                            tool_name=self.tool, delivery_class=DELIVERY_TECHNICAL,
                            origin='pao.tools', event_id=f'{self.operation_id}:{self.call_id}:{self.sequence}',
                            metadata=metadata)
        try:
            value = self.observer(event)
            if inspect.isawaitable(value):
                await asyncio.wait_for(value, timeout=1)
        except Exception as exc:
            self.failures += 1
            logging.getLogger(__name__).warning('Tool activity observer unavailable (%s)', type(exc).__name__)

    async def _ticker(self):
        await self.emit(visible=False)
        while True:
            await asyncio.sleep(self.tick)
            if self._process is not None:
                self.update(liveness='alive' if self._process.returncode is None else 'exited')
            elapsed = time.monotonic() - self.monotonic
            visible = elapsed >= self.threshold and (
                self.last_visible == 0 or elapsed - self.last_visible >= self.interval)
            if visible:
                self.last_visible = elapsed
            await self.emit(visible=visible)

    async def finish(self, state: str, **facts):
        self.update(state=state, **facts)
        if state in TERMINAL_STATES and state != 'cleanup_pending':
            self.update(liveness='exited')
        await self.emit(visible=self.ever_visible)


async def _await_process_exit(proc, poll_interval: float = 0.05) -> None:
    """Wait for the child's own exit without waiting for its pipes to close.

    ``Process.wait()`` on Windows only settles once the pipe transports finish,
    and a grandchild that inherited the pipe handles keeps them open long after
    the direct child exited. Polling the recorded return code observes the real
    exit; the caller's own deadline still bounds a child that never exits.
    """
    while proc.returncode is None:
        await asyncio.sleep(poll_interval)


def _close_pipe_reader(reader) -> None:
    """Close one local pipe read transport, never raising into the caller."""

    transport = getattr(reader, '_transport', None)
    if transport is None:
        return
    try:
        transport.close()
    except Exception:  # noqa: BLE001 - cleanup must not mask the real outcome
        logging.getLogger(__name__).debug('pipe reader transport close failed',
                                         exc_info=True)


_DRAIN_STREAM_KEYS = ('stdout_bytes', 'stderr_bytes')


def _drain_read_errors(drain_tasks) -> list[dict[str, str]]:
    """Report read tasks that ended without reaching EOF.

    A finished task is not proof of a finished stream.  ``return_exceptions``
    below exists so teardown cannot crash, but using it as the only evidence
    let a broken read pass for a completed drain, so every task is inspected
    here instead.
    """

    errors: list[dict[str, str]] = []
    for key, task in zip(_DRAIN_STREAM_KEYS, drain_tasks):
        if task.cancelled():
            errors.append({'stream': key, 'error': 'cancelled'})
            continue
        error = task.exception()
        if error is not None:
            errors.append({'stream': key, 'error': f'{type(error).__name__}: {error}'})
    return errors


async def _reclaim_pipe_readers(drain_tasks, proc) -> None:
    """Cancel leftover drain tasks and close the local read transports.

    A read task that is merely cancelled leaves its transport attached, so the
    pipe handle outlives the call. Closing the readers here makes the teardown
    complete whether the wait ended normally, ran out of drain grace, or was
    cancelled by the caller mid-grace.
    """

    for task in drain_tasks:
        if not task.done():
            task.cancel()
    try:
        await asyncio.gather(*drain_tasks, return_exceptions=True)
    finally:
        _close_pipe_reader(getattr(proc, 'stdout', None))
        _close_pipe_reader(getattr(proc, 'stderr', None))


async def bounded_communicate(proc, *, activity: ToolActivity | None = None,
                              limit: int = 65536,
                              partial: dict | None = None,
                              drain_grace_seconds: float = 2.0,
                              diagnostics: dict | None = None,
                              counters: dict | None = None) -> tuple[bytes, bytes]:
    """Drain both pipes concurrently; retain bounded head/tail without spooling.

    If *partial* is a mutable mapping, it is kept updated with the running
    bounded head/tail for each stream so a caller can recover the last
    available output even after this task is cancelled (e.g. shell timeout).

    *counters* receives the exact byte totals per stream, and *diagnostics*
    records ``pipe_drain_timed_out`` when the pipes never reach EOF.

    Waiting for EOF before the process exit is what used to hang a Run forever:
    on Windows a grandchild inherits the pipe write handle, so EOF never arrives
    even though the direct child already exited. The process exit is therefore
    awaited first and the drains only get a short grace period afterwards.
    """
    state: dict[str, dict[str, object]] = {}

    async def drain(stream, key):
        head, tail = bytearray(), bytearray()
        total = 0
        try:
            while chunk := await stream.read(32768):
                total += len(chunk)
                need = max(0, limit // 2 - len(head))
                head.extend(chunk[:need])
                tail.extend(chunk[need:])
                if len(tail) > limit // 2:
                    del tail[:-limit // 2]
                _publish(key, bytes(head), bytes(tail), total)
        finally:
            _publish(key, bytes(head), bytes(tail), total)

    def _publish(key: str, head: bytes, tail: bytes, total: int) -> None:
        state[key] = {'head': head, 'tail': tail, 'total': total}
        if partial is not None:
            partial[key] = head + tail
        if counters is not None:
            counters[key] = total
        if activity:
            activity.update(
                counters={**activity.snapshot['counters'], key: total},
                output=True, worker_response=True)

    drain_tasks = [
        asyncio.create_task(drain(proc.stdout, 'stdout_bytes')),
        asyncio.create_task(drain(proc.stderr, 'stderr_bytes')),
    ]
    try:
        await _await_process_exit(proc)
        grace = max(0.0, float(drain_grace_seconds))
        if grace > 0:
            _done, pending = await asyncio.wait(drain_tasks, timeout=grace)
        else:
            pending = {task for task in drain_tasks if not task.done()}
        for task in pending:
            task.cancel()
        await asyncio.gather(*drain_tasks, return_exceptions=True)

        # An empty pending set only means every read task ended.  Only a task
        # that finished without raising reads the stream to EOF; a read error,
        # or a task cancelled because the grace ran out, leaves the output
        # incomplete.  Reporting those as a finished drain is what let a
        # truncated capture pass for a complete one.
        read_errors = _drain_read_errors(drain_tasks)
        if diagnostics is not None:
            if pending:
                diagnostics['pipe_drain_timed_out'] = True
                diagnostics['pipe_drain_grace_s'] = grace
            if read_errors:
                diagnostics['pipe_read_errors'] = read_errors
            if pending or read_errors:
                diagnostics['pipe_drain_incomplete'] = True
            else:
                # Positive evidence that both pipes really reached EOF: a
                # caller whose own deadline expired can then tell a finished
                # drain from a truncated one instead of guessing.
                diagnostics['drains_complete'] = True

        # Let asyncio settle the transport when the pipes really reached EOF.
        # When a grandchild still holds them the transport cannot settle;
        # skipping the call keeps this path bounded instead of waiting on a
        # pipe nobody will close.
        if proc.returncode is not None and not (diagnostics or {}).get('pipe_drain_timed_out'):
            try:
                await asyncio.wait_for(proc.wait(), timeout=0.5)
            except (asyncio.TimeoutError, TimeoutError):
                pass
    finally:
        # Every way out of the wait - normal exit, drain grace exhausted, or the
        # caller cancelling mid-grace - must reclaim the local read tasks and
        # their pipe transports. Cancelling only the tasks left the transports
        # attached to the loop, which kept a finished call's pipes alive; output
        # already read stays in *partial*.
        await _reclaim_pipe_readers(drain_tasks, proc)

    def assembled(key: str) -> bytes:
        snapshot = state.get(key) or {}
        head = snapshot.get('head') or b''
        tail = snapshot.get('tail') or b''
        if int(snapshot.get('total') or 0) > limit:
            return head + b'\n...[output omitted; bounded head/tail]\n' + tail
        return head + tail

    return assembled('stdout_bytes'), assembled('stderr_bytes')
