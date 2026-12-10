"""Marker for the authenticated native (Workbench) command surface.

The native command bridge is the only caller allowed to present the placeholder
actor ``0`` on an instance without an owner. A ContextVar keeps that marker
task-local, so a concurrent Telegram command (or a background job) can never
inherit it and reach the placeholder branch.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from contextvars import ContextVar

_NATIVE_COMMAND_DEPTH: ContextVar[int] = ContextVar(
    "hashi_native_command_depth", default=0
)


@contextlib.contextmanager
def native_command_surface() -> Iterator[None]:
    """Mark the enclosed work as an authenticated native command invocation."""

    token = _NATIVE_COMMAND_DEPTH.set(_NATIVE_COMMAND_DEPTH.get() + 1)
    try:
        yield
    finally:
        _NATIVE_COMMAND_DEPTH.reset(token)


def on_native_command_surface() -> bool:
    return _NATIVE_COMMAND_DEPTH.get() > 0
