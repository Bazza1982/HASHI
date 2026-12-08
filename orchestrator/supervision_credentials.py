"""Supervised credentials live in their own slot namespace.

A dispatched credential must never overwrite the value the user typed into
``secrets.json``: unmanaging an instance has to hand the user's own key back
untouched. Supervised values therefore live under a prefixed slot name, and the
runtime resolves them *in front of* the user's slot at the one place backends
read credentials. Dropping the prefix drops the override; the user's slot was
never touched.
"""

from __future__ import annotations

from typing import Any, Mapping

MANAGED_PREFIX = "supervision:"


def managed_slot(name: str) -> str:
    """The slot a supervised value is stored in (never a user slot)."""

    return MANAGED_PREFIX + str(name)


def is_managed_slot(name: Any) -> bool:
    return str(name or "").startswith(MANAGED_PREFIX)


def managed_value(secrets: Mapping[str, Any], name: str) -> tuple[Any, bool]:
    """The value to use for ``name`` and whether a supervised value shadows it."""

    supervised = secrets.get(managed_slot(name))
    if supervised:
        return supervised, True
    return secrets.get(name), False
