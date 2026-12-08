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
* :func:`hold_write_denied` closes the same-principal hole the ACL leaves open:
  after every publication the service keeps each document open with write
  sharing denied, so any other open that asks for write access -- the Agent's
  own included, whatever principal it runs as -- fails with a sharing violation.
  The service releases the holds around its own atomic publication only.
* :func:`owner_authorised` is what the local escape hatch consults: the release
  is authorised by the device owner's own *account* in the console session, not
  by the file permissions and not by a flag. The service subject (SYSTEM on
  Windows, root on POSIX) is refused even though it can read the documents.
* a same-principal edit that gets past both is still visible: the managed side
  reports a digest of its effective policy with every heartbeat, so an
  administrator sees the document change without a dispatch.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import re
import stat
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Mapping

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


# Documents this process holds open with write sharing denied, keyed by path.
_WRITE_HOLDS: dict[str, Any] = {}
_WRITE_HOLD_LOCK = threading.Lock()
# Serialises our own publication against the holds: taking a hold between
# another thread's release and its rename is exactly the Access-denied race.
_PUBLISH_LOCK = threading.RLock()


def _windows_open_read_deny_write(path: Path) -> Any:
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel32.CreateFileW.restype = wintypes.HANDLE
    handle = kernel32.CreateFileW(
        str(path),
        0x80000000,  # GENERIC_READ
        0x00000001,  # FILE_SHARE_READ: no writer may open it, any principal
        None,
        3,  # OPEN_EXISTING
        0x80,  # FILE_ATTRIBUTE_NORMAL
        None,
    )
    value = getattr(handle, "value", handle)
    if value in (None, 0, ctypes.c_void_p(-1).value):
        raise ctypes.WinError(ctypes.get_last_error())
    return handle


def _windows_close(handle: Any) -> None:
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    try:
        kernel32.CloseHandle(handle)
    except (OSError, ValueError):  # pragma: no cover - already closed
        pass


def hold_write_denied(directory: str | Path) -> dict[str, Any]:
    """Deny write access to the documents for every other open of them.

    An owner-only ACL still lets the service's own principal write, which on a
    machine whose Agent children share that principal is no separation at all.
    Holding each document open with write sharing denied is a kernel fact
    instead: another open asking for write access fails with a sharing
    violation.  The service releases the holds around its own publication.
    """

    base = Path(directory)
    held: list[str] = []
    try:
        with _PUBLISH_LOCK, _WRITE_HOLD_LOCK:
            for name in DOCUMENTS:
                target = base / name
                if not target.exists():
                    continue
                if os.name == "nt":
                    key = str(target)
                    if key in _WRITE_HOLDS:
                        continue
                    _WRITE_HOLDS[key] = _windows_open_read_deny_write(target)
                else:
                    os.chmod(target, 0o400)
                held.append(name)
    except (OSError, ValueError) as exc:
        return {"held": held, "error": f"{type(exc).__name__}: {exc}"}
    return {"held": held}


def release_write_denied(directory: str | Path | None = None) -> int:
    """Give writers access back; used for this process's own publication."""

    released = 0
    if os.name == "nt":
        with _PUBLISH_LOCK, _WRITE_HOLD_LOCK:
            keys = (
                list(_WRITE_HOLDS)
                if directory is None
                else [str(Path(directory) / name) for name in DOCUMENTS]
            )
            for key in keys:
                handle = _WRITE_HOLDS.pop(key, None)
                if handle is None:
                    continue
                _windows_close(handle)
                released += 1
        return released
    if directory is None:
        return 0
    for name in DOCUMENTS:
        target = Path(directory) / name
        if not target.exists():
            continue
        try:
            os.chmod(target, 0o600)
            released += 1
        except OSError:  # pragma: no cover - transient
            pass
    return released


@contextlib.contextmanager
def write_access(directory: str | Path):
    """Hold this process's own publication together, then re-deny writers.

    Releasing the holds and re-applying them around one rename has to be
    exclusive inside this process too: two threads publishing at once would have
    one thread's ``os.replace`` refused by the other thread's hold.
    """

    base = Path(directory)
    with _PUBLISH_LOCK:
        release_write_denied(base)
        try:
            yield
        finally:
            hold_write_denied(base)


def write_denied(directory: str | Path) -> bool:
    """Is every existing document held against writers right now?"""

    base = Path(directory)
    documents = [base / name for name in DOCUMENTS if (base / name).exists()]
    if not documents:
        return False
    if os.name == "nt":
        with _WRITE_HOLD_LOCK:
            return all(str(target) in _WRITE_HOLDS for target in documents)
    for target in documents:
        try:
            if stat.S_IMODE(target.stat().st_mode) & stat.S_IWUSR:
                return False
        except OSError:  # pragma: no cover - transient
            return False
    return True


def permissions(directory: str | Path) -> dict[str, Any]:
    """The boundary as it is on disk right now."""

    base = Path(directory)
    report = _windows_permissions(base) if os.name == "nt" else _posix_permissions(base)
    report["write_denied"] = write_denied(base)
    return report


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


SERVICE_SUBJECT_SIDS = frozenset({SYSTEM_SID, "S-1-5-19", "S-1-5-20"})


def current_user_sid() -> str:
    """The token user this process runs as (SYSTEM for the service and children)."""

    if os.name != "nt":
        return ""
    try:
        from orchestrator.live_runtime_acl import windows_process_identity

        return str(windows_process_identity().get("sid") or "")
    except (ImportError, OSError, AttributeError, ValueError):
        return ""


def active_console_session_id() -> int | None:
    """The session the machine's console is attached to, if any."""

    if os.name != "nt":
        return None
    try:
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.WTSGetActiveConsoleSessionId.restype = ctypes.c_ulong
        value = int(kernel32.WTSGetActiveConsoleSessionId())
    except (OSError, AttributeError, ValueError):
        return None
    # 0xFFFFFFFF means no session is attached to the console.
    return None if value in (0, 0xFFFFFFFF) else value


def console_user_sid(session_id: int | None) -> str:
    """The SID of the account logged on to that session."""

    if os.name != "nt" or session_id is None:
        return ""
    try:
        import ctypes
        from ctypes import wintypes

        wtsapi = ctypes.WinDLL("wtsapi32", use_last_error=True)
        advapi = ctypes.WinDLL("advapi32", use_last_error=True)
        wtsapi.WTSQuerySessionInformationW.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            ctypes.c_int,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(wintypes.DWORD),
        ]
        buffer = ctypes.c_void_p()
        size = wintypes.DWORD()
        if not wtsapi.WTSQuerySessionInformationW(
            None, int(session_id), 5, ctypes.byref(buffer), ctypes.byref(size)  # WTSUserName
        ):
            return ""
        try:
            name = ctypes.wstring_at(buffer.value)
        finally:
            wtsapi.WTSFreeMemory(buffer)
        if not name:
            return ""
        sid_size = wintypes.DWORD(0)
        domain_size = wintypes.DWORD(0)
        use = wintypes.DWORD(0)
        advapi.LookupAccountNameW(
            None, name, None, ctypes.byref(sid_size), None, ctypes.byref(domain_size),
            ctypes.byref(use),
        )
        if not sid_size.value:
            return ""
        sid = ctypes.create_string_buffer(int(sid_size.value))
        domain = ctypes.create_unicode_buffer(int(domain_size.value) + 1)
        if not advapi.LookupAccountNameW(
            None, name, sid, ctypes.byref(sid_size), domain, ctypes.byref(domain_size),
            ctypes.byref(use),
        ):
            return ""
        text = wintypes.LPWSTR()
        advapi.ConvertSidToStringSidW.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(wintypes.LPWSTR),
        ]
        if not advapi.ConvertSidToStringSidW(sid, ctypes.byref(text)):
            return ""
        try:
            return str(text.value or "")
        finally:
            ctypes.WinDLL("kernel32", use_last_error=True).LocalFree(
                ctypes.cast(text, ctypes.c_void_p)
            )
    except (OSError, AttributeError, ValueError):
        return ""


def release_identity(
    *,
    session_id: int | None = None,
    user_sid: str | None = None,
    console_id: int | None = None,
    console_sid: str | None = None,
) -> tuple[bool, str, dict[str, Any]]:
    """(authorised, detail, facts) for releasing this machine's lock locally.

    The release belongs to the device owner's own account -- a different subject
    from the one the service and its Agent children run as -- so an Agent cannot
    talk its way out even where the files are writable for its principal.  The
    arguments exist so a test (or a caller with a token in hand) can supply the
    facts instead of reading them from the kernel.
    """

    if os.name == "nt":
        if session_id is None:
            session_id = current_session_id()
        if user_sid is None:
            user_sid = current_user_sid()
        if console_id is None:
            console_id = active_console_session_id()
        if console_sid is None:
            console_sid = console_user_sid(console_id)
        facts: dict[str, Any] = {
            "mechanism": "windows-token",
            "session_id": session_id,
            "console_session_id": console_id,
            "user_sid": str(user_sid or ""),
            "console_user_sid": str(console_sid or ""),
        }
        subject = facts["user_sid"]
        if session_id is None:
            return False, "this process has no Windows session", facts
        if int(session_id) == 0:
            return False, "this process runs in the service session (Windows session 0)", facts
        if not subject:
            return False, "the calling process identity could not be read", facts
        if subject in SERVICE_SUBJECT_SIDS:
            return False, (
                f"this process runs as the service subject ({subject}), "
                "not the device owner's account"
            ), facts
        if console_id is None:
            return False, "no interactive console session is active", facts
        if int(session_id) != int(console_id):
            return False, (
                f"this process runs in session {session_id}, "
                f"not the console session {console_id}"
            ), facts
        if not facts["console_user_sid"]:
            return False, "the console session's account could not be resolved", facts
        if subject != facts["console_user_sid"]:
            return False, (
                f"{subject} is not the console user {facts['console_user_sid']}"
            ), facts
        return True, "", facts

    facts: dict[str, Any] = {
        "mechanism": "posix-tty",
        "session_id": session_id,
        "console_session_id": console_id,
        "user_sid": str(user_sid if user_sid is not None else os.geteuid()),
        "console_user_sid": str(console_sid or ""),
    }
    if facts["user_sid"] == "0":
        return False, "this process runs as root (the service subject)", facts
    if console_sid is not None:
        # Injected facts -- a test, or a caller holding the owner's own identity.
        # POSIX has no console-user lookup here, so the account on the console
        # has to be supplied and must be the caller's.
        if not facts["console_user_sid"]:
            return False, "no interactive console session is active", facts
        if facts["console_user_sid"] != facts["user_sid"]:
            return False, (
                f"{facts['user_sid']} is not the console user "
                f"{facts['console_user_sid']}"
            ), facts
        return True, "", facts
    try:
        if sys.stdin is not None and sys.stdin.isatty():
            return True, "", facts
    except (ValueError, OSError):
        pass
    return False, "this process has no interactive terminal", facts


def release_authority(
    directory: str | Path, *, identity: dict[str, Any] | None = None
) -> dict[str, Any]:
    """What this process may do about a release: for status and heartbeats."""

    authorised, detail, facts = release_identity(**(identity or {}))
    report = permissions(directory)
    return {
        "owner": bool(authorised and report.get("owner_only")),
        "detail": detail,
        **facts,
    }


def owner_authorised(
    directory: str | Path, *, identity: dict[str, Any] | None = None
) -> tuple[bool, str]:
    """Is the caller the owner this boundary was written for?

    Two independent facts must hold: the documents are owner-only, and the caller
    is the device owner's own account in the console session.  A process running
    as the service subject is refused even when the permissions look right, which
    is the part an ACL cannot give when service and Agent share one principal.
    """

    report = permissions(directory)
    if not report.get("owner_only"):
        return False, str(
            report.get("detail") or "the Supervision documents are not owner-only"
        )
    authorised, detail, _ = release_identity(**(identity or {}))
    return authorised, detail


# ---- releasing a lock the running service holds ------------------------------

# The holder keeps the documents open against writers, so the owner's own
# command cannot write them and asks the holder to do it instead.  The request
# travels over a local named pipe, and the holder learns who is calling from the
# operating system -- the process at the other end of the pipe -- never from the
# request body, which any process able to start a pipe client could author.  A
# caller the system cannot identify (a remote client, a dead process) is refused
# before the holder is consulted.
RELEASE_PIPE_PREFIX = r"\\.\pipe\hashi-supervision-release-"
RELEASE_WAIT_SECONDS = 10.0
RELEASE_CONNECT_POLL_SECONDS = 0.05
RELEASE_FRAME_BYTES = 4096
# How long the service waits for an admitted release to settle on shutdown.  The
# thread reference is kept while it is still running, so shutdown never pretends
# an operation it abandoned is gone.
RELEASE_SETTLE_SECONDS = 10.0
# How long a successor listener keeps trying to claim the pipe name.  A
# predecessor that admitted a release before it was asked to stop keeps the
# name until that release finishes; giving up on the first refusal would leave
# the process with no owner release entry for the rest of its life.
RELEASE_REGISTER_SECONDS = 120.0
RELEASE_REGISTER_POLL_SECONDS = 0.2


def delegation_needed() -> bool:
    """Whether this platform needs the holder to perform the release.

    Only Windows keeps a share-mode hold on the documents; elsewhere the owner
    writes them directly, so no request is ever served or waited for.
    """

    return os.name == "nt"


def release_pipe_name(directory: str | Path) -> str:
    """The pipe a document directory's holder listens on."""

    key = str(Path(directory).resolve()).casefold().encode("utf-8")
    return RELEASE_PIPE_PREFIX + hashlib.sha256(key).hexdigest()[:16]


def _session_of_process(process_id: int) -> int | None:
    """The Windows session a process runs in (0 is the service session)."""

    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        value = wintypes.DWORD()
        if not kernel32.ProcessIdToSessionId(
            wintypes.DWORD(int(process_id)), ctypes.byref(value)
        ):
            return None
        return int(value.value)
    except (OSError, AttributeError, ValueError, TypeError):
        return None


def caller_identity(process_id: int) -> dict[str, Any]:
    """The facts the operating system reports for that process.

    Read from the process's own session and token, not from anything the caller
    wrote, so a process running as the service subject -- or one that merely
    claims an owner session -- is described as what it is.
    """

    sid = ""
    try:
        from orchestrator.live_runtime_acl import windows_process_identity

        sid = str(windows_process_identity(int(process_id)).get("sid") or "")
    except (ImportError, OSError, AttributeError, ValueError, TypeError):
        sid = ""
    console = active_console_session_id()
    return {
        "session_id": _session_of_process(process_id),
        "user_sid": sid,
        "console_id": console,
        "console_sid": console_user_sid(console),
    }


def named_pipe_client_process(pipe_handle: int) -> int | None:
    """The local process behind a named-pipe connection, if the system has one.

    A remote client, or a handle that is not a named pipe, has no local process;
    that caller is unidentified and so cannot be the device owner.
    """

    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        process_id = wintypes.ULONG()
        handle = wintypes.HANDLE(pipe_handle)
        if not kernel32.GetNamedPipeClientProcessId(handle, ctypes.byref(process_id)):
            return None
        return int(process_id.value) or None
    except (OSError, AttributeError, ValueError, TypeError):
        return None


def release_caller(handle: int) -> dict[str, Any]:
    """The identity of the process at the other end of a pipe connection."""

    process_id = named_pipe_client_process(handle)
    if process_id is None:
        return {}
    return caller_identity(process_id)


def _wait_release_io(operation: Any, deadline: float | None, stop: threading.Event | None = None):
    import _winapi

    try:
        while stop is None or not stop.is_set():
            remaining = 0.05 if deadline is None else deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("release pipe I/O deadline expired")
            waited = _winapi.WaitForSingleObject(operation.event, max(1, int(min(0.05, remaining) * 1000)))
            if waited == _winapi.WAIT_OBJECT_0:
                # The event already signalled. CPython's already-connected
                # pipe case needs the waiting form to retrieve its result.
                return operation.GetOverlappedResult(True)
            if waited != _winapi.WAIT_TIMEOUT:
                raise OSError("release pipe I/O failed")
        raise InterruptedError("release pipe server stopped")
    except BaseException:
        # Drain the cancelled operation before freeing its buffer or closing its handle.
        with contextlib.suppress(OSError):
            operation.cancel()
        with contextlib.suppress(OSError):
            operation.GetOverlappedResult(True)
        raise


def _unique_release_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("duplicate release field")
    return value


def _receive_release(handle: int, deadline: float, stop: threading.Event | None = None) -> dict[str, Any]:
    import _winapi

    if time.monotonic() >= deadline:
        raise TimeoutError("release pipe read deadline expired")
    operation, _ = _winapi.ReadFile(handle, RELEASE_FRAME_BYTES, overlapped=True)
    size, error = _wait_release_io(operation, deadline, stop)
    if error or not size:
        raise ValueError("incomplete or oversized release frame")
    try:
        value = json.loads(operation.getbuffer().decode("utf-8"), object_pairs_hook=_unique_release_object)
    except RecursionError as exc:
        raise ValueError("invalid release frame") from exc
    if not isinstance(value, dict):
        raise ValueError("release frame must be an object")
    return value


def _send_release(
    handle: int, body: Mapping[str, Any], deadline: float, stop: threading.Event | None = None
) -> None:
    import _winapi

    payload = json.dumps(body, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    if len(payload) > RELEASE_FRAME_BYTES:
        raise ValueError("oversized release frame")
    if time.monotonic() >= deadline:
        raise TimeoutError("release pipe write deadline expired")
    operation, _ = _winapi.WriteFile(handle, payload, overlapped=True)
    size, error = _wait_release_io(operation, deadline, stop)
    if error or size != len(payload):
        raise OSError("incomplete release frame")


def _valid_release_reply(body: dict[str, Any]) -> bool:
    if body.get("ok") is False:
        return (
            body.keys() <= {"ok", "error", "message"}
            and isinstance(body.get("error"), str)
            and bool(body["error"])
            and ("message" not in body or isinstance(body["message"], str))
        )
    required = {"ok", "role", "changed", "audit"}
    if (
        body.get("ok") is not True
        or not required <= body.keys() <= required | {"notified", "notice_pending"}
        or body["role"] not in ("standalone", "administrator", "managed")
        or type(body["changed"]) is not bool
        or ("notified" in body and (type(body["notified"]) is not int or body["notified"] < 0))
        or ("notice_pending" in body and type(body["notice_pending"]) is not bool)
    ):
        return False
    audit = body["audit"]
    if not body["changed"]:
        return audit is None
    fields = {"at", "actor", "action", "reason", "role_before", "administrator"}
    return (
        isinstance(audit, dict)
        and fields <= audit.keys() <= fields | {"authority"}
        and all(isinstance(value, str) for value in audit.values())
    )


def _connect_release(name: str, deadline: float) -> int:
    import _winapi

    while time.monotonic() < deadline:
        try:
            # SECURITY_SQOS_PRESENT | SECURITY_IDENTIFICATION: the server
            # can identify its caller without impersonating its full access.
            handle = _winapi.CreateFile(
                name, _winapi.GENERIC_READ | _winapi.GENERIC_WRITE, 0, 0,
                _winapi.OPEN_EXISTING, _winapi.FILE_FLAG_OVERLAPPED | 0x00110000, 0,
            )
        except OSError as exc:
            if exc.winerror not in (2, _winapi.ERROR_PIPE_BUSY):  # not found or busy
                raise
            time.sleep(max(0, min(RELEASE_CONNECT_POLL_SECONDS, deadline - time.monotonic())))
            continue
        try:
            _winapi.SetNamedPipeHandleState(handle, _winapi.PIPE_READMODE_MESSAGE, None, None)
        except BaseException:
            _winapi.CloseHandle(handle)
            raise
        return handle
    raise TimeoutError("release pipe connection deadline expired")


def request_release(
    directory: str | Path, *, reason: str = "", timeout: float = RELEASE_WAIT_SECONDS
) -> dict[str, Any]:
    """Ask the holder over a local pipe using one deadline for the exchange."""

    if not delegation_needed():
        return {"ok": False, "answered": False, "error": "release_requires_delegation"}
    import _winapi

    duration = float(timeout)
    if not math.isfinite(duration) or duration <= 0:
        return {"ok": False, "answered": False, "error": "release_server_unavailable"}
    deadline = time.monotonic() + duration
    try:
        handle = _connect_release(release_pipe_name(directory), deadline)
    except OSError:
        return {"ok": False, "answered": False, "error": "release_server_unavailable"}
    try:
        answer = _receive_release(handle, deadline)
        if answer.keys() == {"ready"} and answer["ready"] is True:
            _send_release(handle, {"reason": str(reason or "")[:200]}, deadline)
            answer = _receive_release(handle, deadline)
        elif answer.get("ok") is not False:
            raise ValueError("release admission frame is missing")
        if not _valid_release_reply(answer):
            raise ValueError("invalid release reply")
    except (OSError, ValueError):
        return {"ok": False, "answered": False, "error": "release_not_answered"}
    finally:
        _winapi.CloseHandle(handle)
    return {**answer, "answered": True}


def _listen_release(name: str, *, first: bool = False) -> int:
    import _winapi

    flags = _winapi.PIPE_ACCESS_DUPLEX | _winapi.FILE_FLAG_OVERLAPPED
    if first:
        flags |= _winapi.FILE_FLAG_FIRST_PIPE_INSTANCE
    return _winapi.CreateNamedPipe(
        name, flags,
        _winapi.PIPE_TYPE_MESSAGE | _winapi.PIPE_READMODE_MESSAGE | _winapi.PIPE_WAIT | 0x8,  # reject remote clients
        2, RELEASE_FRAME_BYTES, RELEASE_FRAME_BYTES, 0, _winapi.NULL,
    )


def _listen_release_when_free(
    name: str, stop: threading.Event | None = None
) -> int:
    """Claim the first pipe instance, waiting for a predecessor to let go.

    The name is process-wide, so a listener still settling a release it
    admitted before the last stop holds it.  Registering once and giving up
    would leave this process with no owner release entry at all, so wait
    (bounded, and only while this listener is meant to run) for the
    predecessor to exit and its instances to close.
    """

    deadline = time.monotonic() + RELEASE_REGISTER_SECONDS
    while True:
        try:
            return _listen_release(name, first=True)
        except OSError:
            if stop is not None and stop.is_set():
                raise
            if time.monotonic() >= deadline:
                raise
            time.sleep(RELEASE_REGISTER_POLL_SECONDS)


def serve_release_requests(
    directory: str | Path,
    handler: Callable[[str, Mapping[str, Any]], Mapping[str, Any]],
    *,
    caller: Callable[[int], Mapping[str, Any]] | None = None,
    stop: threading.Event | None = None,
) -> bool:
    """Authorise the OS peer before reading a bounded release request."""

    if not delegation_needed():
        return False
    import _winapi

    identity_of = caller or release_caller
    name = release_pipe_name(directory)
    pending = _listen_release_when_free(name, stop)
    try:
        while stop is None or not stop.is_set():
            handle = pending
            # Reserve the next instance before accepting so the name stays owned
            # when a connection closes, even on an error or timeout.
            pending = _listen_release(name)
            try:
                try:
                    operation = _winapi.ConnectNamedPipe(handle, overlapped=True)
                except OSError as exc:
                    if exc.winerror != _winapi.ERROR_PIPE_CONNECTED:
                        raise
                else:
                    _, error = _wait_release_io(operation, None, stop)
                    if error:
                        continue
                _serve_release_client(handle, handler, identity_of, stop)
            except (OSError, ValueError):
                continue
            finally:
                _winapi.CloseHandle(handle)
    finally:
        _winapi.CloseHandle(pending)
    return True


def _serve_release_client(
    handle: int,
    handler: Callable[[str, Mapping[str, Any]], Mapping[str, Any]],
    identity_of: Callable[[int], Mapping[str, Any]],
    stop: threading.Event | None,
) -> None:
    deadline = time.monotonic() + RELEASE_WAIT_SECONDS
    try:
        facts = dict(identity_of(handle) or {})
    except (OSError, TypeError, ValueError):
        facts = {}
    if facts.get("session_id") is None or not facts.get("user_sid"):
        authorised, detail = False, "the operating system did not identify the calling process"
        resolved = {}
    else:
        authorised, detail, resolved = release_identity(
            session_id=facts["session_id"], user_sid=facts["user_sid"],
            console_id=facts.get("console_id"), console_sid=facts.get("console_sid"),
        )
    if not authorised:
        _send_release(handle, {
            "ok": False, "error": WINDOW_REASON,
            "message": "releasing this lock is a device-owner action: " + detail,
        }, deadline, stop)
        return

    _send_release(handle, {"ready": True}, deadline, stop)
    try:
        request = _receive_release(handle, deadline, stop)
        reason = request.get("reason")
        if request.keys() != {"reason"} or not isinstance(reason, str) or len(reason) > 200:
            raise ValueError("invalid release reason")
        reason.encode("utf-8")
    except ValueError:
        _send_release(handle, {"ok": False, "error": "release_request_unreadable"}, deadline, stop)
        return
    if stop is not None and stop.is_set():
        return
    try:
        reply = dict(handler(reason, resolved) or {})
    except Exception:
        reply = {"ok": False, "error": "release_failed"}
    if not _valid_release_reply(reply):
        reply = {"ok": False, "error": "release_failed"}
    _send_release(handle, reply, deadline, stop)
