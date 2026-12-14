"""The maintenance tick must decide from one retried read, not a bare stat.

``is_configured()`` was a plain ``policy_path(root).is_file()``: a writer that
swaps the document in by renaming leaves the name unresolvable for an instant,
so the tick skipped although ``read_policy`` would have answered ``strict_paired``
right afterwards. These tests pin the new shape and the single read.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from remote.api import firewall_policy
from remote.api import server


def _write_policy(root: Path, mode: str = "strict_paired") -> Path:
    directory = root / "remote"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "firewall_policy.json"
    path.write_text(json.dumps({"policy": mode}), encoding="utf-8")
    return path


def test_is_configured_rereads_through_the_retrying_reader() -> None:
    source = Path(firewall_policy.__file__).read_text(encoding="utf-8")
    assert "return read_policy(root)[0]" in source
    assert ".is_file()" not in source.split("def is_configured", 1)[1].split("def ", 2)[1]


@pytest.mark.asyncio
async def test_a_tick_reads_the_policy_exactly_once(tmp_path: Path) -> None:
    _write_policy(tmp_path)
    calls: list[Path] = []
    real = firewall_policy.read_policy

    def counting(root):
        calls.append(Path(root))
        return real(root)

    firewall_policy.read_policy = counting
    try:
        await server.maintain_firewall_once(
            root=tmp_path,
            port=18778,
            code_root=tmp_path,
            hashi_root=tmp_path,
            runner=lambda **_: {"ok": True, "repaired": True},
        )
    finally:
        firewall_policy.read_policy = real

    assert len(calls) == 1, f"one tick must read the policy once, saw {len(calls)}"


@pytest.mark.asyncio
async def test_the_tick_does_not_use_the_bare_stat_any_more(tmp_path: Path) -> None:
    source = Path(server.__file__).read_text(encoding="utf-8")
    start = source.index("async def maintain_firewall_once")
    body = source[start : source.index("\nasync def ", start + 10) if "\nasync def " in source[start + 10 :] else len(source)]
    assert "firewall_policy.is_configured" not in body
    assert "firewall_policy.read_policy(root)" in body


@pytest.mark.asyncio
async def test_an_unreadable_policy_skips_instead_of_falling_back(tmp_path: Path) -> None:
    path = _write_policy(tmp_path)
    path.write_text("{ not json", encoding="utf-8")
    called = []
    outcome = await server.maintain_firewall_once(
        root=tmp_path,
        port=18778,
        code_root=tmp_path,
        hashi_root=tmp_path,
        runner=lambda **kw: called.append(kw) or {"ok": True},
    )
    assert outcome["action"] == "skip"
    assert outcome["reason"] in {"policy_invalid", "policy_unreadable"}
    assert called == []
