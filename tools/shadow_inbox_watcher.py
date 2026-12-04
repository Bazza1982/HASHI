"""Reference Shadow inbox watcher: keep the heartbeat fresh while waiting.

HASHI refuses delivery to an inbox with no *live* ``.presence.json`` heartbeat
(``adapters/shadow_inbox.py``), so the heartbeat has to be republished while the
watcher waits. A single publish before the wait loop goes stale after the 45 s
``listening`` TTL, and senders are then refused while the watcher is still
perfectly able to receive.

This file is the reference implementation of ``docs/SHADOW_INBOX.md`` section
2.2: copy it (with ``tools/shadow_inbox_presence.py`` beside it) or use it as the
pattern. It is a short-lived reactive watcher -- on a message it publishes the
``processing`` hand-off, prints the batch so a supervisor or reactive wakeup can
run the agent, and exits 0. Archiving the files into ``processed/`` is the
agent's step (section 3), not this watcher's.

Usage::

    python -B tools/shadow_inbox_watcher.py --inbox D:\\Projects\\my-agent\\inbox

``--ttl-seconds`` mirrors the heartbeat field of the same name; it exists so a
test (or a deliberately snappy inbox) can prove that the refresh keeps a long
wait alive without sitting through the 45 s default.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path

HELPER = Path(__file__).resolve().with_name("shadow_inbox_presence.py")
DEFAULT_POLL_SECONDS = 1.5
# Well inside the 45 s ``listening`` TTL: two refreshes fit in one window.
DEFAULT_REFRESH_SECONDS = 15.0


def publish(inbox, state: str, pid: int, ttl_seconds: float | None = None) -> None:
    """Publish one heartbeat through the shipped helper.

    A watcher in another language, or without HASHI on ``sys.path``, cannot
    import the helper, so the reference uses its CLI. ``--pid`` names the
    process that is actually watching (this one).
    """
    command = [
        sys.executable,
        "-B",
        str(HELPER),
        "--inbox",
        str(inbox),
        "--state",
        state,
        "--pid",
        str(pid),
    ]
    if ttl_seconds is not None:
        command += ["--ttl-seconds", str(ttl_seconds)]
    subprocess.run(command, check=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Watch a Shadow inbox and keep its presence heartbeat fresh."
    )
    parser.add_argument("--inbox", required=True, help="inbox directory shared with HASHI")
    parser.add_argument("--poll-seconds", type=float, default=DEFAULT_POLL_SECONDS)
    parser.add_argument(
        "--refresh-seconds",
        type=float,
        default=DEFAULT_REFRESH_SECONDS,
        help="how often to republish 'listening' while waiting",
    )
    parser.add_argument(
        "--ttl-seconds",
        type=float,
        default=None,
        help="heartbeat TTL to publish (default: the helper's 45 s / 120 s)",
    )
    args = parser.parse_args(argv)

    inbox = Path(args.inbox).expanduser()
    inbox.mkdir(parents=True, exist_ok=True)
    (inbox / "processed").mkdir(exist_ok=True)
    me = os.getpid()

    publish(inbox, "listening", me, args.ttl_seconds)
    published = time.monotonic()
    while True:
        files = sorted(inbox.glob("message_*.md"))
        if files:
            # Hand-off: from here the agent works, it does not watch.
            publish(inbox, "processing", me, args.ttl_seconds)
            print(f"=== INBOX_BATCH: {len(files)} unread message(s) ===", flush=True)
            for index, target in enumerate(files, start=1):
                print(f"=== NEW_INBOX_MESSAGE [{index}/{len(files)}]: {target} ===", flush=True)
                print(target.read_text(encoding="utf-8", errors="replace"), flush=True)
            return 0
        if time.monotonic() - published >= args.refresh_seconds:
            # Still waiting: re-claim the inbox before the heartbeat expires.
            publish(inbox, "listening", me, args.ttl_seconds)
            published = time.monotonic()
        time.sleep(args.poll_seconds)


if __name__ == "__main__":
    raise SystemExit(main())