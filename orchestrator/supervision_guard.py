"""Who may write the Supervision documents: the OS boundary, not tool names.

The M2 control policy lives in two documents (the state and the private
credential). Matching tool names and arguments for write attempts cannot cover
every way an Agent can touch a file, so the boundary is the operating system's:

* every publication re-applies an owner-only protection -- files ``0600`` and
  the directory ``0700`` on POSIX, one protected DACL granting only the owner,
  SYSTEM and the built-in Administrators group on Windows;
* :func:`permissions` reads that boundary back, and a managed instance reports
  it with every heartbeat so an administrator can see a machine whose boundary
  was weakened;
* :func:`owner_authorised` is what the local escape hatch consults: releasing a
  lock from this machine is authorised by the boundary, not by a flag.

Same-principal boundary (documented, not hidden): where the trusted service and
the Agent runtime run under one OS principal -- a SYSTEM service spawning SYSTEM
children -- an ACL cannot separate them, so two further facts carry the split:

* :func:`interactive_owner_session` reads the *session* the caller runs in. An
  Agent lives inside the service (Windows session 0, or a POSIX child with no
  controlling terminal); the device owner's console does not. That is a kernel
  property a prompt-injected Agent cannot forge, so identity -- not the file
  permissions alone -- is what authorises a local release.
* a same-principal edit that leaves the ACL intact is still visible: the managed
  side reports a digest of its effective policy with every heartbeat, so an
  administrator sees the document change without a dispatch.
"""
from __future__ import annotations

import os
import re
import stat
import sys
from pathlib import Path
from typing import Any

STATE_NAME = "supervision.json"
CREDENTIAL_NAME = "supervision_credential.json"
DOCUMENTS = (STATE_NAME, CREDENTIAL_NAME)

# Well-known Windows SIDs; SDDL form so the check does not depend on locale.
SYSTEM_SID = "S-1-5-18"
ADMINISTRATORS_SID = "S-1-5-32-544"
OWNER_RIGHTS_SID = "OW"
_WINDOWS_ALLOWED = frozenset({SYSTEM_SID, ADMINISTRATORS_SID, OWNER_RIGHTS_SID})

# SDDL abbreviates well-known principals; normalise so a locale-free comparison
# works on both the abbreviated and the full form.
_SID_ALIASES = {
    "SY": SYSTEM_SID,
    "BA": ADMINISTRATORS_SID,
    "OW": OWNER_RIGHTS_SID,
    "WD": "S-1-1-0",
    "AU": "S-1-5-11",
    "BU": "S-1-5-32-545",
    "CO": "S-1-3-0",
    "AC": "S-1-15-2-1",
}

_OWNER_RE = re.compile(r"O:([A-Z]{2}|S-[\d-]+)")
_GROUP_RE = re.compile(r"G:([A-Z]{2}|S-[\d-]+)")
_ACE_RE = re.compile(r"\(([A-Z]*);([^;]*);([^;]*);([^;]*);([^;]*);([^)]+)\)")

WINDOW_REASON = "supervision_boundary_broken"


def _principal(value: str) -> str:
    """The full SID for a principal written abbreviated or in full."""

    text = str(value or "").strip()
    return _SID_ALIASES.get(text, text)


def _sddl_parts(value: str) -> tuple[str, str]:
    owner = _OWNER_RE.search(value)
    group = _GROUP_RE.search(value)
    return (
        _principal(owner.group(1)) if owner else "",
        _principal(group.group(1)) if group else "",
    )


def _sddl_aces(value: str) -> list[tuple[str, str, str]]:
    """(type, rights, principal) for each ACE after the DACL marker."""

    index = value.find("D:")
    if index < 0:
        return []
    return [
        (m.group(1), m.group(3), _principal(m.group(6)))
        for m in _ACE_RE.finditer(value[index:])
    ]


def _restrict_windows(base: Path) -> None:
    # The ctypes plumbing already exists for the live runtime read-only targets;
    # reuse it instead of a second copy of the security-descriptor calls.
    from orchestrator.live_runtime_acl import (
        _windows_get_sddl,
        _windows_set_sddl,
        windows_current_sid,
    )

    current = windows_current_sid()
    targets = [(base, "OICI")]
    for name in DOCUMENTS:
        target = base / name
        if target.exists():
            targets.append((target, ""))
    for target, inherit in targets:
        existing = _windows_get_sddl(target)
        owner, group = _sddl_parts(existing)
        owner = owner or current
        group = group or SYSTEM_SID
        prefix = "OICI" if inherit else ""
        aces = "".join(
            f"(A;{prefix};FA;;;{principal})"
            for principal in (SYSTEM_SID, ADMINISTRATORS_SID, current)
        )
        _windows_set_sddl(target, f"O:{owner}G:{group}D:P{aces}")


def _windows_permissions(base: Path) -> dict[str, Any]:
    from orchestrator.live_runtime_acl import _windows_get_sddl, windows_current_sid

    current = windows_current_sid()
    problems: list[str] = []
    try:
        entries = [(base, _windows_get_sddl(base))]
        for name in DOCUMENTS:
            target = base / name
            if target.exists():
                entries.append((target, _windows_get_sddl(target)))
    except OSError as exc:
        return {
            "owner_only": False,
            "mechanism": "windows-dacl",
            "detail": f"the state directory could not be read: {exc}",
        }
    for target, sddl in entries:
        label = target.name or str(target)
        if "D:P" not in sddl:
            problems.append(f"{label} inherits its permissions")
            continue
        owner, _group = _sddl_parts(sddl)
        allowed = _WINDOWS_ALLOWED | {owner or current, current}
        for kind, rights, principal in _sddl_aces(sddl):
            if kind != "A":
                problems.append(f"{label} carries a deny entry for {principal}")
            elif principal not in allowed:
                problems.append(f"{label} grants {principal}")
            elif rights not in ("FA", "0x1f01ff"):
                problems.append(f"{label} grants partial rights {rights}")
    if problems:
        return {
            "owner_only": False,
            "mechanism": "windows-dacl",
            "detail": "; ".join(problems[:4]),
        }
    return {
        "owner_only": True,
        "mechanism": "windows-dacl",
        "detail": "protected DACL: owner, SYSTEM and Administrators only",
    }


def _posix_permissions(base: Path) -> dict[str, Any]:
    mechanism = "posix-mode"
    try:
        info = base.stat()
    except OSError as exc:
        return {
            "owner_only": False,
            "mechanism": mechanism,
            "detail": f"the state directory could not be read: {exc}",
        }
    if stat.S_IMODE(info.st_mode) & 0o077:
        return {
            "owner_only": False,
            "mechanism": mechanism,
            "detail": "the state directory is reachable by group or others",
        }
    if info.st_uid != os.geteuid():
        return {
            "owner_only": False,
            "mechanism": mechanism,
            "detail": f"owned by uid {info.st_uid}, running as uid {os.geteuid()}",
        }
    for name in DOCUMENTS:
        target = base / name
        if not target.exists():
            continue
        mode = stat.S_IMODE(target.stat().st_mode)
        if mode & 0o077:
            return {
                "owner_only": False,
                "mechanism": mechanism,
                "detail": f"{name} is reachable by group or others ({oct(mode)})",
            }
    return {
        "owner_only": True,
        "mechanism": mechanism,
        "detail": "files 0600, directory 0700, owned by this user",
    }


def permissions(directory: str | Path) -> dict[str, Any]:
    """The boundary as it is on disk right now."""

    base = Path(directory)
    if os.name == "nt":
        return _windows_permissions(base)
    return _posix_permissions(base)


def restrict(directory: str | Path) -> dict[str, Any]:
    """Apply the owner-only boundary when it is missing; report the result."""

    base = Path(directory)
    if not base.exists():
        return permissions(base)
    report = permissions(base)
    if report["owner_only"]:
        return report
    try:
        if os.name == "nt":
            _restrict_windows(base)
        else:
            os.chmod(base, 0o700)
            for name in DOCUMENTS:
                target = base / name
                if target.exists():
                    os.chmod(target, 0o600)
    except (OSError, ValueError) as exc:
        return {**permissions(base), "error": f"{type(exc).__name__}: {exc}"}
    return permissions(base)


def current_session_id() -> int | None:
    """The Windows session this process runs in (0 is the service session)."""

    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        session = wintypes.DWORD()
        if not kernel32.ProcessIdToSessionId(
            kernel32.GetCurrentProcessId(), ctypes.byref(session)
        ):
            return None
        return int(session.value)
    except (OSError, AttributeError, ValueError):
        return None


def interactive_owner_session(session_id: int | None = None) -> tuple[bool, str]:
    """Is this process the device owner's console, not the service's own subject?

    An Agent runs inside the trusted service: on Windows that is session 0, and
    on POSIX its tool subprocesses have no controlling terminal. Both are kernel
    facts a prompt-injected Agent cannot forge -- which is the part an ACL cannot
    give when the service and the Agent share one principal.
    """

    if session_id is None:
        session_id = current_session_id()
    if session_id is not None:
        if session_id == 0:
            return False, "this process runs in the service session (Windows session 0)"
        return True, ""
    try:
        if sys.stdin is not None and sys.stdin.isatty():
            return True, ""
    except (ValueError, OSError):
        pass
    return False, "this process has no interactive terminal"


def owner_authorised(
    directory: str | Path, *, interactive: bool | None = None
) -> tuple[bool, str]:
    """Is the caller the owner the boundary was written for?

    The local release of a Supervision lock is authorised here: an operator who
    can merely run the CLI is not the device owner if the documents are readable
    or writable by anybody else, and a process running inside the service is not
    the owner's console even when the permissions look right.
    """

    report = permissions(directory)
    if not report.get("owner_only"):
        return False, str(
            report.get("detail") or "the Supervision documents are not owner-only"
        )
    if interactive is not None:
        return (True, "") if interactive else (
            False,
            "this process is not the device owner's interactive session",
        )
    return interactive_owner_session()
