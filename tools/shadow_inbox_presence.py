"""Publish the ``.presence.json`` heartbeat that proves a Shadow inbox watcher is live.

HASHI's shadow backend (``adapters/shadow_inbox.py``) only writes a
``message_*.md`` file while the inbox carries a fresh heartbeat, so a Workbench
chat never sits on a ``...`` typing indicator for an agent nobody is listening
for. A watcher adopts this module in three calls::

    from tools.shadow_inbox_presence import write_presence

    write_presence(inbox, "listening")     # before it starts waiting
    write_presence(inbox, "processing")    # before handing a file to the agent
    write_presence(inbox, "listening")     # when it resumes waiting

A blocking wait loop must republish ``listening`` on a timer (15 s is comfortable
inside the 45 s TTL) or use :class:`Heartbeat`: a single publish before the loop
expires and a watcher that is still waiting is then reported offline.
``tools/shadow_inbox_watcher.py`` is the reference watcher.

A publish that loses a Windows sharing race with a reader is retried for about
1.5 s instead of failing at once: see :func:`write_presence`.

Watchers in another language, or without HASHI on ``sys.path``, can call the CLI
instead::

    python -B /path/to/HASHI/tools/shadow_inbox_presence.py --inbox DIR --state listening
    python -B /path/to/HASHI/tools/shadow_inbox_presence.py --inbox DIR --clear

Rollout order only works in one direction: a HASHI that does not read the file
yet ignores it, while a HASHI that requires it refuses every inbox without one.
Upgrade the watchers first, then HASHI (``docs/SHADOW_INBOX.md`` section 2.2).
"""

from __future__ import annotations

import argparse
import json
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

PRESENCE_FILENAME = ".presence.json"
DEFAULT_TTL_SECONDS = {"listening": 45.0, "processing": 120.0}
MIN_TTL_SECONDS = 1.0
MAX_TTL_SECONDS = 3600.0
PREFERRED_REFRESH_SECONDS = 15.0

# Windows refuses ``os.replace`` onto a file another process holds open without
# delete sharing, and HASHI itself reads ``.presence.json`` on every send. A
# heartbeat write can therefore lose a race that lasts milliseconds and fail with
# WinError 5/32 instead of queueing. That is not cosmetic: a ``processing``
# publish that fails is a message the watcher already accepted and nobody picked
# up. Retry for about 1.5 s, then fail loudly - never loop forever.
REPLACE_RETRY_ATTEMPTS = 10
REPLACE_RETRY_FIRST_DELAY_SECONDS = 0.02
REPLACE_RETRY_MAX_DELAY_SECONDS = 0.25
TRANSIENT_WINERRORS = frozenset({5, 32, 33})


def _utc_text(moment: datetime | None = None) -> str:
    stamp = moment or datetime.now(timezone.utc)
    return stamp.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _ttl_for(state: str, ttl_seconds: float | None) -> float:
    default = DEFAULT_TTL_SECONDS[state]
    if ttl_seconds is None:
        return default
    try:
        value = float(ttl_seconds)
    except (TypeError, ValueError):
        return default
    return value if MIN_TTL_SECONDS <= value <= MAX_TTL_SECONDS else default


def _normalize_state(state: str) -> str:
    cleaned = str(state or "").strip().casefold()
    if cleaned not in DEFAULT_TTL_SECONDS:
        raise ValueError(
            f"unsupported presence state {cleaned!r}; use one of "
            f"{sorted(DEFAULT_TTL_SECONDS)}"
        )
    return cleaned


def _is_transient_replace_error(exc: OSError) -> bool:
    """True for the sharing/access races Windows reports as a plain OSError."""
    if getattr(exc, "winerror", None) in TRANSIENT_WINERRORS:
        return True
    return os.name == "nt" and isinstance(exc, PermissionError)


def _replace_with_retry(staging: Path, target: Path) -> None:
    delay = REPLACE_RETRY_FIRST_DELAY_SECONDS
    for attempt in range(1, REPLACE_RETRY_ATTEMPTS + 1):
        try:
            os.replace(staging, target)
            return
        except OSError as exc:
            if attempt == REPLACE_RETRY_ATTEMPTS or not _is_transient_replace_error(exc):
                raise
            time.sleep(delay)
            delay = min(delay * 2, REPLACE_RETRY_MAX_DELAY_SECONDS)


def write_presence(
    inbox_dir,
    state: str = "listening",
    *,
    ttl_seconds: float | None = None,
    pid: int | None = None,
    now: datetime | None = None,
) -> Path:
    """Atomically publish one heartbeat and return the file it wrote."""
    state = _normalize_state(state)
    inbox = Path(inbox_dir).expanduser()
    inbox.mkdir(parents=True, exist_ok=True)
    payload = {
        "state": state,
        "updated_at": _utc_text(now),
        "ttl_seconds": _ttl_for(state, ttl_seconds),
    }
    if state == "listening":
        payload["pid"] = int(os.getpid() if pid is None else pid)
    staging = inbox / f"{PRESENCE_FILENAME}.tmp{os.getpid()}-{threading.get_ident()}"
    staging.write_text(json.dumps(payload), encoding="utf-8")
    target = inbox / PRESENCE_FILENAME
    try:
        _replace_with_retry(staging, target)
    except OSError:
        # Never leave staging litter behind when the replace gives up.
        try:
            staging.unlink()
        except OSError:
            pass
        raise
    return target


def clear_presence(inbox_dir) -> bool:
    """Remove the heartbeat so senders see "offline" instead of a stale claim."""
    try:
        (Path(inbox_dir).expanduser() / PRESENCE_FILENAME).unlink()
    except OSError:
        return False
    return True


class Heartbeat:
    """Keep ``listening`` fresh in the background while a watcher blocks.

    ``stop(clear=False)`` is the hand-off path: it stops refreshing but leaves
    the file alone so the caller can immediately publish ``processing``.
    """

    def __init__(
        self,
        inbox_dir,
        state: str = "listening",
        *,
        interval: float = PREFERRED_REFRESH_SECONDS,
        ttl_seconds: float | None = None,
        pid: int | None = None,
    ):
        self.inbox_dir = Path(inbox_dir).expanduser()
        self.state = _normalize_state(state)
        self.interval = max(0.05, float(interval))
        self.ttl_seconds = ttl_seconds
        self.pid = pid
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._resolved = False

    def write(self, state: str | None = None) -> Path:
        if state is not None:
            self.state = _normalize_state(state)
        return write_presence(
            self.inbox_dir,
            self.state,
            ttl_seconds=self.ttl_seconds,
            pid=self.pid,
        )

    def start(self) -> "Heartbeat":
        self.write()
        self._thread = threading.Thread(
            target=self._refresh, name="shadow-presence", daemon=True
        )
        self._thread.start()
        return self

    def _refresh(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                self.write()
            except OSError:
                # Shutdown races are the watcher's business, not this thread's.
                pass

    def stop(self, clear: bool = True) -> None:
        """Stop refreshing; ``clear=False`` leaves the file for a hand-off."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5.0)
            self._thread = None
        if not self._resolved:
            self._resolved = True
            if clear:
                clear_presence(self.inbox_dir)

    def __enter__(self) -> "Heartbeat":
        return self.start()

    def __exit__(self, *_exc) -> None:
        self.stop()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Publish or clear the heartbeat that proves a Shadow inbox watcher is live."
    )
    parser.add_argument("--inbox", required=True, help="inbox directory shared with HASHI")
    parser.add_argument(
        "--state", default="listening", choices=sorted(DEFAULT_TTL_SECONDS)
    )
    parser.add_argument("--ttl-seconds", type=float, default=None)
    parser.add_argument(
        "--pid",
        type=int,
        default=None,
        help="process that must be alive (default: the process writing the file)",
    )
    parser.add_argument(
        "--clear", action="store_true", help="remove the heartbeat instead of writing one"
    )
    args = parser.parse_args(argv)
    if args.clear:
        print("cleared" if clear_presence(args.inbox) else "absent")
        return 0
    if args.state == "listening" and args.pid is None:
        # This process exits in milliseconds; naming its pid would advertise a
        # listener that is already gone. The watcher must name itself.
        parser.error("--pid is required with --state listening (the process that is watching)")
    # Silent on success: a watcher that shells out to this CLI must not
    # pollute its own stdout (agents read that). The exit code is the receipt.
    write_presence(args.inbox, args.state, ttl_seconds=args.ttl_seconds, pid=args.pid)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
