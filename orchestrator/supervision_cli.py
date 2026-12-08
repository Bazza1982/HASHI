"""Local owner escape hatch for a Supervision lock (Supervision M2).

    python -m orchestrator.supervision_cli reset --home <bridge home> --reason "..."
    python -m orchestrator.supervision_cli flush --home <bridge home>

The command runs on the managed machine itself, records an audit entry and
returns the instance to Standalone. It never needs the network: when the
administrator is unreachable the departure notice is kept and delivered on the
next contact (the M1 rollback notice already carries it).
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from orchestrator import supervision_guard
from orchestrator.supervision import SupervisionService, SupervisionStore


def reset(
    home: str | Path,
    *,
    reason: str = "",
    secrets_path: str | Path | None = None,
    service: SupervisionService | None = None,
    identity: dict | None = None,
) -> dict:
    """Leave a managed lock from this machine, with an audit entry."""

    base = Path(home)
    store = SupervisionStore(base / "state")
    document = store.load("local")
    if service is None:
        service = SupervisionService(
            store=store,
            instance=str(document.get("instance") or base.name or "local"),
            secrets_path=secrets_path,
        )
    try:
        return service.escape_hatch(reason=reason, actor="local-owner", identity=identity)
    except OSError:
        # The running service keeps the documents open for writing, so only it can
        # release them: leave a request and take its answer.  The owner check above
        # already ran, so an unauthorised caller never reaches this.
        # The attempt above re-applied this process's own hold on its way out; it
        # must let go, or the holder could not perform the release either.
        supervision_guard.release_write_denied(store.directory)
        return supervision_guard.request_release(
            store.directory,
            reason=reason,
            facts=supervision_guard.release_facts(identity),
        )


def flush(
    home: str | Path,
    *,
    secrets_path: str | Path | None = None,
    service: SupervisionService | None = None,
) -> dict:
    """Deliver a departure notice an offline administrator never received."""

    base = Path(home)
    store = SupervisionStore(base / "state")
    document = store.load("local")
    if service is None:
        service = SupervisionService(
            store=store,
            instance=str(document.get("instance") or base.name or "local"),
            secrets_path=secrets_path,
        )
    return service.flush_pending_notice()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Supervision M2 owner escape hatch")
    parser.add_argument("command", choices=("reset", "flush"))
    parser.add_argument("--home", default=os.environ.get("HASHI_BRIDGE_HOME", ""))
    parser.add_argument("--reason", default="")
    parser.add_argument("--secrets", default=None)
    args = parser.parse_args(argv)
    if not args.home:
        parser.error("--home or HASHI_BRIDGE_HOME is required")
    if args.command == "flush":
        result = flush(args.home, secrets_path=args.secrets)
    else:
        result = reset(args.home, reason=args.reason, secrets_path=args.secrets)
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
