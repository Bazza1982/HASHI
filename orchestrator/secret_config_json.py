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


def secret_read_sids(
    path: str | Path,
    extra_read_sids=(),
) -> tuple[str, ...]:
    """Return every principal that must keep read access to ``secrets.json``.

    Called by writers, never by constructors: the Remote principal is resolved
    from the registered task at the moment the file is actually published.
    ``extra_read_sids`` are merged, never replaced.
    """
    if isinstance(extra_read_sids, (str, bytes)):
        raise TypeError("private_read_sids must be an iterable of SIDs")
    if os.name != "nt":
        return _merge_sids(extra_read_sids)

    from orchestrator.workbench_auth import resolve_remote_runtime_sids

    # A deliberately disabled Remote connector, or an instance whose
    # HashiRemote task was never registered, resolves to no readers. Resolution
    # failures propagate: publishing credentials without the reader is the
    # defect this module exists to prevent.
    remote_readers = resolve_remote_runtime_sids(
        Path(path).expanduser().resolve().parent
    )
    return _merge_sids(remote_readers, extra_read_sids)


def write_secrets_json(
    path: str | Path,
    document: dict | ConfigList,
    **publication,
):
    """Publish ``secrets.json`` with the Remote runtime kept as a reader."""

    explicit_readers = publication.pop("private_read_sids", ())
    readers = secret_read_sids(path, explicit_readers)
    if readers:
        return write_config_json(
            path, document, private_read_sids=readers, **publication
        )
    return write_config_json(path, document, **publication)
# HASHI-Fingerprint: hfp_6fdbe2bd45e14da9a4559eaf94761718
