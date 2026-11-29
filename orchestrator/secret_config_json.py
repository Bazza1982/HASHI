"""PAO publication policy for instance credentials (``secrets.json``).

``secrets.json`` holds the shared token the Remote runtime authenticates with,
and Remote runs under its own Windows task account. A publisher running as
SYSTEM — or as the service account — that rewrites the file without carrying
that account leaves Remote unable to read the very credential it needs, even
though every Provider setting is valid.

Two constraints shape this module, and they pull in opposite directions:

* every publication carries the registered Remote principals as *readers*;
  a credential consumer never needs write access to the file;
* resolution runs a Task Scheduler query, so it happens at publication time and
  never when a service object is constructed. Read-only surfaces (list the
  Providers, test an address) publish nothing and must not wait on, or fail
  because of, that query.

The Remote principal is resolved from the *instance* the credentials serve,
named explicitly by the publisher. It is never inferred from the location of
``secrets.json``: the supported legacy layout keeps the credential file outside
the instance directory (``orchestrator.pathing.resolve_home_file`` falls back to
the code root), so resolving Remote from the file's own directory named a task
that does not exist, and the file was published without the running account.
"""
from __future__ import annotations

import os
from pathlib import Path

from orchestrator.config_json import ConfigList, write_config_json


def _merge_sids(*groups) -> tuple[str, ...]:
    merged: list[str] = []
    for group in groups:
        for candidate in group or ():
            if candidate is None:
                continue
            normalized = str(candidate).strip()
            if normalized and normalized not in merged:
                merged.append(normalized)
    return tuple(merged)


def _instance_root(instance_root: str | Path | None) -> Path:
    """Return the instance directory these credentials belong to.

    Publication without it is refused rather than guessed: a guess publishes
    the file without the Remote reader, which is silent and only shows up as
    ``AccessDenied`` in Remote much later.
    """

    text = str(instance_root or "").strip()
    if not text:
        raise ValueError(
            "secrets.json publication requires the instance root; "
            "the credential file's own directory is not authoritative"
        )
    return Path(text).expanduser().resolve()


def secret_read_sids(
    *,
    instance_root: str | Path,
    instance_id: str | None = None,
    extra_read_sids=(),
) -> tuple[str, ...]:
    """Return every principal that must keep read access to ``secrets.json``.

    Called by writers, never by constructors: the Remote principal is resolved
    from the registered task at the moment the file is actually published.
    ``instance_id`` pins the task name for layouts whose instance directory
    holds no ``agents.json`` to read the identity from. ``extra_read_sids`` are
    merged, never replaced.
    """
    if isinstance(extra_read_sids, (str, bytes)):
        raise TypeError("private_read_sids must be an iterable of SIDs")
    root = _instance_root(instance_root)
    if os.name != "nt":
        return _merge_sids(extra_read_sids)

    from orchestrator.workbench_auth import resolve_remote_runtime_sids

    # A deliberately disabled Remote connector, or an instance whose
    # HashiRemote task was never registered, resolves to no readers. Resolution
    # failures propagate: publishing credentials without the reader is the
    # defect this module exists to prevent.
    remote_readers = resolve_remote_runtime_sids(
        root,
        instance_id=str(instance_id).strip() if instance_id else None,
    )
    return _merge_sids(remote_readers, extra_read_sids)


def write_secrets_json(
    path: str | Path,
    document: dict | ConfigList,
    *,
    instance_root: str | Path,
    instance_id: str | None = None,
    **publication,
):
    """Publish ``secrets.json`` with the Remote runtime kept as a reader."""

    explicit_readers = publication.pop("private_read_sids", ())
    readers = secret_read_sids(
        instance_root=instance_root,
        instance_id=instance_id,
        extra_read_sids=explicit_readers,
    )
    if readers:
        return write_config_json(
            path, document, private_read_sids=readers, **publication
        )
    return write_config_json(path, document, **publication)
# HASHI-Fingerprint: hfp_6fdbe2bd45e14da9a4559eaf94761718
