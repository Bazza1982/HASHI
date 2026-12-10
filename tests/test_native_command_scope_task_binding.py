"""The native command marker belongs to the task that entered it.

A child asyncio task created while the authenticated command runs inherits a
copy of the context. A plain depth flag therefore kept answering "native
surface" inside those children even after the command returned, which let a
detached task present the placeholder actor ``0`` on an ownerless instance.
"""

from __future__ import annotations

import asyncio

from orchestrator.native_command_scope import (
    native_command_surface,
    on_native_command_surface,
)


def test_a_child_task_created_during_the_action_does_not_inherit_the_marker() -> None:
    seen: dict[str, bool] = {}

    async def child() -> None:
        seen["child"] = on_native_command_surface()

    async def action() -> None:
        seen["inside"] = on_native_command_surface()
        await asyncio.create_task(child())

    async def main() -> None:
        with native_command_surface():
            await action()
        seen["after"] = on_native_command_surface()

    asyncio.run(main())

    assert seen["inside"] is True, "the executing task must see the marker"
    assert seen["child"] is False, (
        "a child task created during the action must not inherit the marker"
    )
    assert seen["after"] is False, "the marker ends with the action"


def test_a_task_that_outlives_the_action_loses_the_marker() -> None:
    """A long-lived task created inside the action stops seeing the marker."""

    seen: dict[str, bool] = {}
    release = asyncio.Event()

    async def worker() -> None:
        await release.wait()
        seen["worker_after_return"] = on_native_command_surface()

    async def main() -> None:
        with native_command_surface():
            task = asyncio.create_task(worker())
            seen["worker_inside"] = on_native_command_surface()
        release.set()
        await task

    asyncio.run(main())

    assert seen["worker_inside"] is True
    assert seen["worker_after_return"] is False


def test_a_marker_entered_outside_a_loop_still_covers_the_synchronous_entry() -> None:
    """``asyncio.run`` inside a synchronous entry keeps the marker for that run."""

    seen: dict[str, bool] = {}

    async def body() -> None:
        seen["inside"] = on_native_command_surface()

    with native_command_surface():
        asyncio.run(body())

    assert seen["inside"] is True
    assert on_native_command_surface() is False
