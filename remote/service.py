"""Run an installed Hashi Remote supervisor as a Windows service.

``bin/hashi_remote_ctl.ps1`` registers this entrypoint with the Service
Control Manager (``NT AUTHORITY\\LocalService``, ``Automatic``) so the
supervisor starts at boot instead of waiting for an interactive logon. The
service account is deliberately not ``LocalSystem``: peer terminal commands and
the LAN control API run under this account, so they must stay unprivileged and
only the instance-bound fixed tasks (``RunLevel Highest``) elevate.

The SCM plumbing is the repository's existing scheduler-independent host in
``orchestrator.permissions.windows_service``; no new service framework, binary
wrapper or configuration switch is introduced. Remote's own CLI arguments
travel as a JSON array so paths and flags survive SCM quoting unchanged.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import binascii
import json
import sys
import threading
from pathlib import Path


if __package__ in (None, ""):
    # The SCM starts ``python <code-root>\remote\service.py`` with no working
    # directory contract, so the checkout that owns this file must be
    # importable explicitly.
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from orchestrator.permissions.windows_service import ServiceHost  # noqa: E402
from remote.main import main as remote_main  # noqa: E402


def decode_remote_arguments(encoded: str) -> list[str]:
    """Decode the base64 JSON ``--remote-args-base64`` payload."""
    if not encoded:
        return []
    try:
        raw = base64.b64decode(encoded, validate=True)
        arguments = json.loads(raw.decode("utf-8"))
    except (binascii.Error, UnicodeDecodeError, ValueError) as error:
        raise SystemExit(f"Invalid --remote-args-base64 payload: {error}") from error
    if not isinstance(arguments, list) or not all(
        isinstance(item, str) for item in arguments
    ):
        raise SystemExit("Invalid --remote-args-base64 payload: expected a JSON array of strings")
    return arguments


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run Hashi Remote as an installed Windows service",
    )
    parser.add_argument("--service-name", required=True, help="Installed SCM service name")
    parser.add_argument("--hashi-root", required=True, help="Instance home this service owns")
    parser.add_argument(
        "--remote-args-base64",
        default="",
        help="Base64 JSON array of additional 'python -m remote' arguments",
    )
    return parser.parse_args(argv)


def build_serve(remote_args: list[str]):
    """Return the SCM service coroutine for one Remote argument vector."""

    async def serve(installation, *, stopped, on_ready):
        # Remote runs its own asyncio loop on a worker thread; the SCM host
        # owns this loop and translates its STOP control into ``stopped``.
        stop_event = threading.Event()
        ready_event = threading.Event()
        running = asyncio.get_running_loop().run_in_executor(
            None,
            lambda: remote_main(remote_args, stop_event=stop_event, ready_event=ready_event),
        )
        stopping = asyncio.ensure_future(stopped.wait())
        try:
            # SCM must not see RUNNING until Remote actually listens: an
            # installed service that reports ready during model/socket setup
            # hides a start that never accepts a peer. A STOP that arrives
            # during this window cancels the start instead of letting it claim
            # the runtime and open the listener behind a stop request.
            while not (running.done() or stopped.is_set() or ready_event.is_set()):
                await asyncio.sleep(0.02)
            if ready_event.is_set() and not stopped.is_set():
                on_ready()
            if not running.done():
                await asyncio.wait({running, stopping}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            stopping.cancel()
            # Startup is cancelled from here on: Remote polls this flag between
            # initialisation steps and stops inside its own event loop.
            stop_event.set()
        try:
            status = await running
        except Exception as error:  # noqa: BLE001 - reported as an SCM failure
            raise RuntimeError(f"Hashi Remote failed to start: {error}") from error
        if not stopped.is_set():
            raise RuntimeError(
                "Hashi Remote exited without a service stop request "
                f"(status {status})"
            )
        if status:
            raise RuntimeError(f"Hashi Remote stopped with status {status}")

    return serve


def main(argv: list[str] | None = None) -> int:
    arguments = parse_args(argv)
    hashi_root = Path(arguments.hashi_root).expanduser().resolve()
    remote_args = [
        "--hashi-root",
        str(hashi_root),
        *decode_remote_arguments(arguments.remote_args_base64),
    ]
    ServiceHost(arguments.service_name, build_serve(remote_args), hashi_root).run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
