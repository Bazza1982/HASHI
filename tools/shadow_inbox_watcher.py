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

A heartbeat write that loses a Windows sharing race (HASHI reads
``.presence.json`` on every send) is retried inside the helper and again here.
If it still fails the watcher keeps waiting, and it still prints a batch it has
already accepted: a stale heartbeat recovers on the next refresh, a message
nobody picked up does not.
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
# A publish that still fails after the helper's own retry leaves a stale claim;
# that is not a reason to stop watching. Retry once more here, then carry on.
PUBLISH_ATTEMPTS = 2
PUBLISH_RETRY_SECONDS = 0.2
PUBLISH_TIMEOUT_SECONDS = 30.0


def publish(inbox, state: str, pid: int, ttl_seconds: float | None = None) -> bool:
    """Publish one heartbeat through the shipped helper; never raise.

    A watcher in another language, or without HASHI on ``sys.path``, cannot
    import the helper, so the reference uses its CLI. ``--pid`` names the
    process that is actually watching (this one).

    Returns ``False`` when the heartbeat could not be published after a bounded
    retry (the helper already retries a Windows sharing conflict internally).
    Callers read that as "the claim is stale", never as "stop watching": a
    heartbeat that fails to publish recovers on the next refresh, while exiting
    would drop a message the watcher had already accepted.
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
    failure: BaseException | None = None
    for attempt in range(1, PUBLISH_ATTEMPTS + 1):
        try:
            subprocess.run(command, check=True, timeout=PUBLISH_TIMEOUT_SECONDS)
            return True
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as exc:
            failure = exc
            if attempt < PUBLISH_ATTEMPTS:
                time.sleep(PUBLISH_RETRY_SECONDS)
    print(
        f"warning: could not publish the {state!r} heartbeat ({failure}); "
        "keeping the inbox and retrying on the next refresh",
        file=sys.stderr,
        flush=True,
    )
    return False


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
            # Hand-off: from here the agent works, it does not watch. The batch is
            # printed even when this claim cannot be published - the files are
            # already in the inbox, and a stale heartbeat is recoverable while a
            # message left behind is not.
            publish(inbox, "processing", me, args.ttl_seconds)
            print(f"=== INBOX_BATCH: {len(files)} unread message(s) ===", flush=True)
            for index, target in enumerate(files, start=1):
                print(f"=== NEW_INBOX_MESSAGE [{index}/{len(files)}]: {target} ===", flush=True)
                print(target.read_text(encoding="utf-8", errors="replace"), flush=True)
            return 0
        if time.monotonic() - published >= args.refresh_seconds:
            # Still waiting: re-claim the inbox before the heartbeat expires. A
            # failed refresh must not end the wait; try again next interval.
            publish(inbox, "listening", me, args.ttl_seconds)
            published = time.monotonic()
        time.sleep(args.poll_seconds)


if __name__ == "__main__":
    raise SystemExit(main())