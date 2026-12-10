"""Tests for the built-in corpus-research Skill Pack and helper CLI."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

from orchestrator.skill_manager import SkillManager


REPO_ROOT = Path(__file__).resolve().parent.parent
SKILL_DIR = REPO_ROOT / "skills" / "corpus-research"
HELPER_PATH = SKILL_DIR / "scripts" / "research_helper.py"


def _load_helper():
    spec = importlib.util.spec_from_file_location("corpus_research_helper", HELPER_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_corpus_research_skill_discovered_by_skill_manager(tmp_path: Path):
    mgr = SkillManager(project_root=REPO_ROOT, tasks_path=tmp_path / "tasks.json")
    skill = mgr.get_skill("corpus-research")
    assert skill is not None
    assert skill.name == "corpus-research"
    assert skill.skill_dir == SKILL_DIR
    assert "PDF" in skill.description or "corpus" in skill.description.lower()
    assert HELPER_PATH.is_file()


def test_strip_references_only_in_second_half():
    helper = _load_helper()
    short_early = "References\nEarly mention\n" + ("body text " * 200)
    cleaned, stripped = helper.strip_references(short_early)
    assert not stripped
    assert cleaned == short_early

    paper = ("Method and findings section. " * 100) + "\nReferences\nSmith (2020)..."
    cleaned2, stripped2 = helper.strip_references(paper)
    assert stripped2
    assert "Smith (2020)" not in cleaned2
    assert "[References stripped for coding]" in cleaned2


def test_summarize_coded_rows_counts_and_flags_low_confidence():
    helper = _load_helper()
    rows = [
        {"file": "p1.pdf", "ok": True, "coding": {"category": "A", "confidence": "high"}},
        {"file": "p2.pdf", "ok": True, "coding": {"category": "B", "confidence": "low"}},
        {"file": "p3.pdf", "ok": True, "coding": {"category": "A", "uncertain": True}},
        {"file": "p4.pdf", "ok": False, "error": "empty_text_or_scanned_pdf"},
    ]
    summary = helper.summarize_coded_rows(rows, group_by="category")
    assert summary["total_records"] == 4
    assert summary["ok"] == 3
    assert summary["failed"] == 1
    assert summary["failed_files"] == ["p4.pdf"]
    assert summary["group_distribution"] == {"A": 2, "B": 1}
    assert summary["low_confidence_count"] == 2
    assert summary["low_confidence_files"] == ["p2.pdf", "p3.pdf"]
