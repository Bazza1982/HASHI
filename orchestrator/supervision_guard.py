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
# The facts a release is authenticated with, by their documented names.
IDENTITY_FACT_KEYS = ("session_id", "user_sid", "console_id", "console_sid")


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


def named_pipe_client_process(connection: Any) -> int | None:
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
        handle = wintypes.HANDLE(int(connection.fileno()))
        if not kernel32.GetNamedPipeClientProcessId(handle, ctypes.byref(process_id)):
            return None
        return int(process_id.value) or None
    except (OSError, AttributeError, ValueError, TypeError):
        return None


def release_caller(connection: Any) -> dict[str, Any]:
    """The identity of the process at the other end of a pipe connection."""

    process_id = named_pipe_client_process(connection)
    if process_id is None:
        return {}
    return caller_identity(process_id)


def request_release(
    directory: str | Path,
    *,
    reason: str = "",
    timeout: float = RELEASE_WAIT_SECONDS,
    payload: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Owner side: ask the holder to release the documents, and return its answer.

    The request names no identity of its own: the holder reads that from the
    system for this process.  ``payload`` exists so a test can send a request
    that *claims* an identity, which the holder must ignore.
    """

    if not delegation_needed():
        return {"ok": False, "answered": False, "error": "release_requires_delegation"}
    body = dict(payload or {})
    body["reason"] = str(reason or body.get("reason") or "")[:200]
    from multiprocessing.connection import Client  # local import: Windows-only path

    connection: Any = None
    deadline = time.monotonic() + max(0.0, float(timeout))
    while connection is None:
        try:
            connection = Client(release_pipe_name(directory), family="AF_PIPE")
        except OSError:
            if time.monotonic() >= deadline:
                return {
                    "ok": False,
                    "answered": False,
                    "error": "release_server_unavailable",
                }
            time.sleep(RELEASE_CONNECT_POLL_SECONDS)
    try:
        connection.send(body)
        try:
            answer = connection.recv()
        except (EOFError, OSError):
            return {"ok": False, "answered": False, "error": "release_not_answered"}
    finally:
        connection.close()
    if not isinstance(answer, dict):
        return {"ok": False, "answered": False, "error": "release_not_answered"}
    return {**answer, "answered": True}


def serve_release_requests(
    directory: str | Path,
    handler: Callable[[str, Mapping[str, Any]], Mapping[str, Any]],
    *,
    caller: Callable[[Any], Mapping[str, Any]] | None = None,
    stop: threading.Event | None = None,
) -> bool:
    """Holder side: answer release requests on the local pipe until stopped.

    ``handler(reason, identity)`` performs the release and returns the answer;
    ``caller(connection)`` supplies the caller's identity and defaults to the
    operating system's report for the connecting process.  Returns whether this
    platform serves requests at all, so a caller can tell "not needed" from
    "served until stopped".
    """

    if not delegation_needed():
        return False
    identity_of = caller or release_caller
    from multiprocessing.connection import Listener  # local import: Windows-only path

    listener = Listener(release_pipe_name(directory), family="AF_PIPE")
    try:
        while True:
            if stop is not None and stop.is_set():
                return True
            try:
                connection = listener.accept()
            except (OSError, EOFError):
                return True
            try:
                if stop is not None and stop.is_set():
                    return True
                connection.send(_answer_release(connection, handler, identity_of))
            except (OSError, EOFError):
                continue
            finally:
                connection.close()
    finally:
        with contextlib.suppress(OSError):
            listener.close()


def stop_release_server(
    directory: str | Path, stop: threading.Event | None
) -> None:
    """Ask a serving holder to stop: raise its flag, then connect once to wake it."""

    if stop is not None:
        stop.set()
    if not delegation_needed():
        return
    from multiprocessing.connection import Client

    with contextlib.suppress(OSError, EOFError, ValueError):
        connection = Client(release_pipe_name(directory), family="AF_PIPE")
        connection.close()


def _answer_release(
    connection: Any,
    handler: Callable[[str, Mapping[str, Any]], Mapping[str, Any]],
    identity_of: Callable[[Any], Mapping[str, Any]],
) -> dict[str, Any]:
    """One request/answer exchange, judged on the caller the system reports."""

    try:
        request = connection.recv()
    except (EOFError, OSError):
        return {"ok": False, "error": "release_request_unreadable"}
    payload = request if isinstance(request, dict) else {}
    reason = str(payload.get("reason") or "")[:200]
    try:
        facts = dict(identity_of(connection) or {})
    except (OSError, ValueError, TypeError):
        facts = {}
    if facts.get("session_id") is None or not str(facts.get("user_sid") or ""):
        return {
            "ok": False,
            "error": WINDOW_REASON,
            "message": (
                "releasing this lock is a device-owner action: the operating "
                "system did not identify the calling process, so it cannot be "
                "the device owner"
            ),
        }
    try:
        return dict(handler(reason, facts) or {})
    except Exception as exc:  # answer the caller instead of killing the server
        return {
            "ok": False,
            "error": "release_failed",
            "message": f"{type(exc).__name__}: {exc}",
        }
