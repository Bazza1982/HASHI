"""Marker for the authenticated native (Workbench) command surface.

The native command bridge is the only caller allowed to present the placeholder
actor ``0`` on an instance without an owner. A ContextVar keeps that marker
task-local, so a concurrent Telegram command (or a background job) can never
inherit it and reach the placeholder branch.

The marker is also bound to the asyncio task that entered it: a child task
spawned while the command runs inherits a *copy* of the context, so a bare depth
counter would keep admitting the placeholder actor long after the command
returned. ``on_native_command_surface()`` therefore answers ``True`` only for
the task that entered the marker (and, when the marker was entered outside a
running loop, for code that runs while that synchronous entry is still on the
stack).
"""

from __future__ import annotations

import asyncio
import contextlib
from contextvars import ContextVar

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
    task = _current_task()
    depth_token = _NATIVE_COMMAND_DEPTH.set(_NATIVE_COMMAND_DEPTH.get() + 1)
    task_token = _NATIVE_COMMAND_TASK.set(task)
    try:
        yield
    finally:
        _NATIVE_COMMAND_TASK.reset(task_token)
        _NATIVE_COMMAND_DEPTH.reset(depth_token)


def on_native_command_surface() -> bool:
    if _NATIVE_COMMAND_DEPTH.get() <= 0:
        return False
    owner = _NATIVE_COMMAND_TASK.get()
    if owner is None:
        # Entered outside a running loop; there is no task to bind the marker to,
        # so the synchronous entry keeps it for as long as it is on the stack.
        return True
    return _current_task() is owner
