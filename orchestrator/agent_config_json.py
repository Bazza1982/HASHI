"""PAO publication policy for the root Agent declaration.

The JSON primitive owns revisions/publication; this owner supplies the
Windows principals that must survive every rewrite of ``agents.json``. Each
publisher receives the same explicit reader set, and nothing is inferred from
the ACL that happens to be on disk:

* the read-only service identity pinned in the installed service descriptor;
* the registered Remote runtime principals, which consume the Agent directory.

Remote runs under its own Windows task account. A Core process running as
SYSTEM that publishes ``agents.json`` without carrying that account therefore
strips Remote's access, and the cross-instance Agent directory fails with
``AccessDenied`` for every caller. Readers receive file read access only: the
Remote principal never gains write access to ``agents.json``, and this module
never applies the read-only SID to ``secrets.json``.
"""
from __future__ import annotations

import os
from pathlib import Path
import re

from orchestrator.config_json import ConfigList, write_config_json

_ACCOUNT_SID = re.compile(r"S-1-5-(?:21-(?:[0-9]+-){3}[0-9]+|80-(?:[0-9]+-){4}[0-9]+)\Z")


def _global_section(document: dict | ConfigList) -> dict:
    if not isinstance(document, dict):
        return {}
    global_settings = document.get("global")
    return global_settings if isinstance(global_settings, dict) else {}


def configured_instance_id(document: dict | ConfigList) -> str | None:
    """Return the instance identity declared by the document being published.

    First publication of ``agents.json`` happens before the file exists, so the
    instance identity cannot be read back from disk and must come from the
    document itself.
    """
    value = _global_section(document).get("instance_id")
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value or None


def _permission_service_sid(document: dict | ConfigList) -> str | None:
    descriptor = _global_section(document).get("permission_service")
    if not isinstance(descriptor, dict) or descriptor.get("service_sid") is None:
        return None
    sid = descriptor["service_sid"]
    if not isinstance(sid, str) or _ACCOUNT_SID.fullmatch(sid) is None:
        raise ValueError("permission service requires an explicit private account SID")
    return sid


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


def agent_config_read_sids(
    path: str | Path,
    document: dict | ConfigList,
    extra_read_sids=(),
) -> tuple[str, ...]:
    """Return every principal that must keep read access to ``agents.json``.

    ``extra_read_sids`` are merged, never replaced, so a caller that already
    names its own readers cannot drop the Remote runtime by accident.
    """
    if isinstance(extra_read_sids, (str, bytes)):
        raise TypeError("private_read_sids must be an iterable of SIDs")
    if os.name != "nt":
        return _merge_sids(extra_read_sids)

    from orchestrator.workbench_auth import resolve_remote_runtime_sids

    # A deliberately disabled Remote connector, or an instance whose
    # HashiRemote task was never registered, resolves to no readers. Resolution
    # failures propagate: publishing without the reader is the defect this
    # module exists to prevent.
    remote_readers = resolve_remote_runtime_sids(
        Path(path).expanduser().resolve().parent,
        instance_id=configured_instance_id(document),
    )
    return _merge_sids(
        (_permission_service_sid(document),),
        remote_readers,
        extra_read_sids,
    )


def write_agent_config_json(
    path: str | Path,
    document: dict | ConfigList,
    **publication,
):
    explicit_readers = publication.pop("private_read_sids", ())
    readers = agent_config_read_sids(path, document, explicit_readers)
    if readers:
        return write_config_json(
            path, document, private_read_sids=readers, **publication
        )
    return write_config_json(path, document, **publication)
# HASHI-Fingerprint: hfp_a1381c454a154a29bf2d2e357acf6ac3
