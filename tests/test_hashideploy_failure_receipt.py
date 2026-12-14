"""A /hashideploy that fails outside ``ReleaseUpdateError`` must still answer.

Review finding this file answers: the command replied only for
``ReleaseUpdateError``.  Any other exception ended the run with no chat
receipt at all - the operator sent ``/hashideploy force``, saw the single
progress line, and waited forever while nothing else ever spoke.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from orchestrator.commands import hashideploy  # noqa: E402


class _Runtime:
    def __init__(self, root: Path) -> None:
        self.global_config = SimpleNamespace(
            project_root=str(root),
            bridge_home=str(root / "home"),
            instance_id="review",
        )
        self.replies: list[str] = []
        self._hashideploy_inflight = None

    def _is_authorized_user(self, user_id: object) -> bool:
        return True

    async def _reply_text(self, update: object, text: str, parse_mode: str | None = None) -> None:
        self.replies.append(text)


def _update() -> SimpleNamespace:
    return SimpleNamespace(effective_user=SimpleNamespace(id=42))


def _context(args: list[str]) -> SimpleNamespace:
    return SimpleNamespace(args=args, source_channel="telegram")


@pytest.mark.parametrize("args", [[], ["force"]])
def test_a_plain_exception_still_sends_a_failure_receipt(tmp_path, monkeypatch, args):
    def boom(**kwargs: object) -> dict[str, object]:
        raise RuntimeError("build blew up with key=sk-live-SECRET123")

    monkeypatch.setattr(hashideploy, "run_staged_source_release", boom)
    runtime = _Runtime(tmp_path)

    asyncio.run(hashideploy.hashideploy_command(runtime, _update(), _context(args)))

    assert len(runtime.replies) >= 2, runtime.replies
    failure = runtime.replies[-1]
    assert "Deployment failed" in failure or "部署失败" in failure, failure
    assert "RuntimeError" in failure, failure
    assert "sk-live-SECRET123" not in failure, failure


def test_a_release_error_keeps_its_own_receipt(tmp_path, monkeypatch):
    from tools.release_update import ReleaseUpdateError

    def boom(**kwargs: object) -> dict[str, object]:
        raise ReleaseUpdateError("checkout_failed", "the checkout moved")

    monkeypatch.setattr(hashideploy, "run_staged_source_release", boom)
    runtime = _Runtime(tmp_path)

    asyncio.run(hashideploy.hashideploy_command(runtime, _update(), _context([])))

    assert len(runtime.replies) >= 2, runtime.replies
    assert "RuntimeError" not in runtime.replies[-1], runtime.replies[-1]
