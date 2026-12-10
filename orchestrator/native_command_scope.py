"""Marker for the authenticated native (Workbench) command surface.

The native command bridge is the only caller allowed to present the placeholder
actor ``0`` on an instance without an owner. A ContextVar keeps that marker
task-local, so a concurrent Telegram command (or a background job) can never
inherit it and reach the placeholder branch.

The marker is also bound to the asyncio task that entered it: a child task
spawned while the command runs inherits a copy of the context and therefore
answers "not native" instead of keeping the privilege.

Because the marker is a task identity, it can only be established from inside a
running loop. A synchronous caller must not wrap ``asyncio.run(...)`` in it:
there is no task to bind it to, so every task inside the loop would answer
"native" and the isolation would be lost. Use :func:`run_native_command`
instead -- it establishes the scope *inside* the coroutine that actually runs
the command, and child tasks stay outside it.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from typing import TypeVar

_T = TypeVar("_T")

_NATIVE_COMMAND_DEPTH: ContextVar[int] = ContextVar(
    "hashi_native_command_depth", default=0
)
_NATIVE_COMMAND_TASK: ContextVar[object | None] = ContextVar(
    "hashi_native_command_task", default=None
)


def _current_task() -> object | None:
    try:
        return asyncio.current_task()
    except RuntimeError:  # no running event loop
        return None


@contextlib.contextmanager
def native_command_surface():
    """Mark the enclosed work as the authenticated native command surface.

    Only valid inside a running event loop: the marker binds to the executing
    task, so tasks created by the command cannot inherit it. Synchronous callers
    use :func:`run_native_command`, which enters this scope inside the
    coroutine it runs.
    """

    task = _current_task()
    if task is None:
        raise RuntimeError(
            "native_command_surface() needs a running event loop; call "
            "run_native_command() from synchronous code instead"
        )
    depth_token = _NATIVE_COMMAND_DEPTH.set(_NATIVE_COMMAND_DEPTH.get() + 1)
    task_token = _NATIVE_COMMAND_TASK.set(task)
    try:
        yield
    finally:
        _NATIVE_COMMAND_TASK.reset(task_token)
        _NATIVE_COMMAND_DEPTH.reset(depth_token)


def run_native_command(factory: Callable[[], Awaitable[_T]]) -> _T:
    """Run a command coroutine with the marker bound to that coroutine's task.

    ``factory`` is called inside the running loop so the scope is established in
    the task that executes the command; anything that command spawns is a child
    task and is not authorised.
    """

    async def _runner() -> _T:
        with native_command_surface():
            return await factory()

    return asyncio.run(_runner())


def on_native_command_surface() -> bool:
    if _NATIVE_COMMAND_DEPTH.get() <= 0:
        return False
    owner = _NATIVE_COMMAND_TASK.get()
    if owner is None:
        # No task was bound to the marker: never authorise on that basis.
        return False
    return _current_task() is owner
