"""The bytes of a local notify file come from the object that was authorised.

The workspace containment and the regular-file/size checks run on a path, so a
path swapped between those checks and the read (symlink swap, rename race) would
otherwise deliver a file nobody authorised.  These cases lock that the read is
bound to the descriptor actually opened.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from orchestrator import notify_attachments as mod
from orchestrator.notify_attachments import NotifyAttachmentError, build_attachment


def _attach(path: Path, *, limit: int = 1024):
    return build_attachment({"path": str(path), "filename": path.name}, limit=limit, path_guard=lambda p: p)


def test_a_path_swapped_before_the_open_is_refused(tmp_path, monkeypatch):
    victim = tmp_path / "report.txt"
    victim.write_text("the authorised content", encoding="utf-8")
    replacement = tmp_path / "elsewhere.txt"
    replacement.write_text("a file nobody authorised", encoding="utf-8")

    real_open = os.open
    attempts: list[str] = []

    def swapping_open(path, flags, *args, **kwargs):
        if not attempts:
            attempts.append(str(path))
            os.replace(replacement, victim)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(mod.os, "open", swapping_open)

    with pytest.raises(NotifyAttachmentError) as excinfo:
        _attach(victim)

    assert "changed while it was being opened" in str(excinfo.value)
    assert attempts, "the read path must open the file to bind the checks to it"


def test_the_size_check_runs_on_the_opened_descriptor(tmp_path, monkeypatch):
    victim = tmp_path / "report.txt"
    victim.write_text("tiny", encoding="utf-8")

    real_open = os.open
    swapped: list[int] = []

    def growing_open(path, flags, *args, **kwargs):
        if not swapped:
            swapped.append(1)
            victim.write_bytes(b"x" * 4096)  # same inode, grown past the limit
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(mod.os, "open", growing_open)

    with pytest.raises(NotifyAttachmentError) as excinfo:
        _attach(victim, limit=1024)

    assert "over the 1024 byte limit" in str(excinfo.value)


def test_an_authorised_read_still_returns_the_bytes(tmp_path):
    victim = tmp_path / "report.txt"
    victim.write_text("hello shadow", encoding="utf-8")

    attachment = _attach(victim)

    assert attachment.payload == b"hello shadow"
    assert attachment.filename == "report.txt"


def test_the_guard_still_rejects_outside_paths(tmp_path):
    outside = tmp_path / "secret.txt"
    outside.write_text("no", encoding="utf-8")

    def refusing_guard(path: Path) -> Path:
        raise NotifyAttachmentError("file.path must be inside the agent workspace")

    with pytest.raises(NotifyAttachmentError) as excinfo:
        build_attachment({"path": str(outside), "filename": outside.name}, limit=1024, path_guard=refusing_guard)

    assert "inside the agent workspace" in str(excinfo.value)


def test_the_read_no_longer_reopens_by_pathname():
    source = Path(mod.__file__).read_text(encoding="utf-8")

    assert "handle = os.open(path, flags)" in source
    assert "(opened.st_dev, opened.st_ino) != (authorized.st_dev, authorized.st_ino)" in source
    assert "path.open(\"rb\")" not in source
