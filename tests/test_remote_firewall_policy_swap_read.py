"""A policy swap must never be read as "no policy configured".

The writer replaces ``firewall_policy.json`` by renaming over it. A reader that
opens by path can hit the instant in which the name is unresolvable, and
``read_policy`` would answer "not configured" - which falls back to the default
policy and widens rules the operator had narrowed. ``read_policy`` retries
briefly, so this test drives real concurrent swaps and asserts the product
reader never sees that gap.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from remote.api import firewall_policy as pol

SWAPS = 60


def _write_document(path: Path, policy: str) -> None:
    path.write_text(
        json.dumps({"schema_version": 1, "policy": policy}),
        encoding="utf-8",
    )


def _swap_in(tmp: Path, path: Path) -> None:
    """Replace like the worker does: retry while a reader holds the file."""
    for _ in range(200):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            time.sleep(0.005)
    raise AssertionError("the swap never went through")


@pytest.mark.skipif(os.name != "nt", reason="atomic replace semantics are Windows specific")
def test_a_concurrent_swap_is_never_read_as_unconfigured(tmp_path):
    path = pol.policy_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_document(path, "strict_paired")

    done = threading.Event()
    failures = []

    def swap() -> None:
        tmp = path.with_name(path.name + ".swap")
        try:
            for _ in range(SWAPS):
                _write_document(tmp, "strict_paired")
                _swap_in(tmp, path)
                # The maintenance loop writes at most once per 120s; this pace
                # keeps the test real without a pathological 100% duty cycle.
                time.sleep(0.01)
        except Exception as exc:  # pragma: no cover - reported below
            failures.append("writer: %r" % (exc,))
        finally:
            done.set()

    writer = threading.Thread(target=swap, daemon=True)
    writer.start()

    reads = 0
    problems = []
    while not done.is_set() or reads < 20:
        configured, policy, problem = pol.read_policy(tmp_path)
        reads += 1
        if not configured:
            problems.append("read %d: a swap was read as no policy" % reads)
        elif problem:
            problems.append("read %d: %s" % (reads, problem))
        elif policy != "strict_paired":
            problems.append("read %d: policy=%r" % (reads, policy))
    writer.join(timeout=10)

    assert failures == []
    assert problems == [], problems[:5]
    assert reads > SWAPS, "the reader must outpace the writer: %d reads" % reads


def test_the_writer_replaces_the_destination_instead_of_deleting_it():
    root = Path(__file__).resolve().parents[1]
    text = (root / "bin" / "hashi_remote_ctl.ps1").read_text(encoding="utf-8")
    assert text.count("[IO.File]::Replace($TempPath, $Path, [NullString]::Value, $true)") == 1
    assert text.count("[IO.File]::Move($TempPath, $Path)") == 1, "the first write stays a move"
    assert "MoveFileEx" not in text
    assert "Move-Item -Force $TempPath" not in text
