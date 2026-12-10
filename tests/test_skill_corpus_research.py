"""Tests for the built-in corpus-research Skill Pack and helper CLI."""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
from pathlib import Path

import pytest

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


def test_strip_references_requires_standalone_heading_even_with_page_marker():
    helper = _load_helper()
    # Body prose starting with "[p.2] References to prior studies..." must NOT truncate
    prose = ("Method and findings section. " * 80) + "\n\n[p.2] References to prior studies show clear results.\nConclusion stays."
    cleaned, stripped = helper.strip_references(prose)
    assert not stripped
    assert "Conclusion stays." in cleaned

    # Standalone "[p.2] References" heading in second half MUST strip
    paper = ("Method and findings section. " * 100) + "\n\n[p.2] References\nSmith (2020)..."
    cleaned2, stripped2 = helper.strip_references(paper)
    assert stripped2
    assert "Smith (2020)" not in cleaned2
    assert "[References stripped for coding]" in cleaned2


def test_refuses_hardlink_overwrite_and_mismatched_jsonl_resume(tmp_path: Path):
    helper = _load_helper()
    corpus = tmp_path / "corpus.jsonl"
    corpus.write_text('{"record_kind":"extract","doc_id":"a.pdf","ok":true,"text":"[p.1] hi"}\n', encoding="utf-8")

    # Hardlink alias to input corpus must be rejected
    hardlink = tmp_path / "corpus_alias.jsonl"
    os.link(corpus, hardlink)
    with pytest.raises(SystemExit):
        helper._assert_safe_output(hardlink, [corpus], allow_resume_jsonl=True, expected_kind="coded")

    # Mixing coded JSONL into pdf-extract resume must be rejected
    coded = tmp_path / "coded.jsonl"
    coded.write_text('{"record_kind":"coded","doc_id":"a.pdf","ok":true,"coding":{"cat":"A"}}\n', encoding="utf-8")
    with pytest.raises(SystemExit):
        helper._assert_safe_output(coded, [], allow_resume_jsonl=True, expected_kind="extract")


def test_append_jsonl_handles_missing_trailing_newline(tmp_path: Path, monkeypatch):
    helper = _load_helper()
    pdf_dir = tmp_path / "pdfs"
    pdf_dir.mkdir()
    (pdf_dir / "a.pdf").write_bytes(b"%PDF")
    (pdf_dir / "b.pdf").write_bytes(b"%PDF")

    out_jsonl = tmp_path / "corpus.jsonl"
    # Existing record WITHOUT trailing newline
    out_jsonl.write_text(
        json.dumps({"record_kind": "extract", "doc_id": "a.pdf", "file": "a.pdf", "path": str(pdf_dir / "a.pdf"), "ok": True, "text": "[p.1] A"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(helper, "_read_pdf_pages", lambda p: (["Page B"], None))
    helper.cmd_pdf_extract(argparse.Namespace(dir=str(pdf_dir), out=str(out_jsonl), strip_refs=False, limit=0))

    lines = [l for l in out_jsonl.read_text(encoding="utf-8").splitlines() if l.strip()]
    assert len(lines) == 2
    assert {json.loads(l)["doc_id"] for l in lines} == {"a.pdf", "b.pdf"}


def test_legacy_extract_resume_resolves_relative_doc_id_from_path(tmp_path: Path, monkeypatch):
    helper = _load_helper()
    pdf_dir = tmp_path / "pdfs"
    (pdf_dir / "sub").mkdir(parents=True)
    root_pdf = pdf_dir / "paper.pdf"
    sub_pdf = pdf_dir / "sub" / "paper.pdf"
    root_pdf.write_bytes(b"%PDF")
    sub_pdf.write_bytes(b"%PDF")

    # Legacy record without doc_id, only file + path pointing to sub/paper.pdf
    out_jsonl = tmp_path / "corpus.jsonl"
    out_jsonl.write_text(
        json.dumps({"file": "paper.pdf", "path": str(sub_pdf), "pages": 1, "text": "[p.1] Sub content"}) + "\n",
        encoding="utf-8",
    )
    extracted_paths = []
    monkeypatch.setattr(helper, "_read_pdf_pages", lambda p: (extracted_paths.append(p.relative_to(pdf_dir).as_posix()) or ["Root content"], None))
    helper.cmd_pdf_extract(argparse.Namespace(dir=str(pdf_dir), out=str(out_jsonl), strip_refs=False, limit=0))

    # Must extract root paper.pdf and NOT re-extract sub/paper.pdf
    assert extracted_paths == ["paper.pdf"]


def test_batch_code_flags_fabricated_excerpt_and_invalid_locator(tmp_path: Path, monkeypatch):
    helper = _load_helper()
    corpus = tmp_path / "corpus.jsonl"
    corpus.write_text(
        "\n".join([
            json.dumps({"record_kind": "extract", "doc_id": "a.pdf", "file": "a.pdf", "ok": True, "pages": 2, "text": "[p.1] Real carbon audit finding.\n\n[p.2] Second page."}),
            json.dumps({"record_kind": "extract", "doc_id": "b.pdf", "file": "b.pdf", "ok": True, "pages": 2, "text": "[p.1] Genuine evidence quote here.\n\n[p.2] Another page."}),
            json.dumps({"record_kind": "extract", "doc_id": "c.pdf", "file": "c.pdf", "ok": True, "pages": 2, "text": "[p.1] Real text.\n\n[p.2] End."}),
        ]) + "\n",
        encoding="utf-8",
    )
    prompt = tmp_path / "rule.md"
    prompt.write_text("Return JSON.", encoding="utf-8")
    out_coded = tmp_path / "coded.jsonl"

    responses = iter([
        {"category": "A", "excerpt": "Totally fabricated quote", "locator": "unknown", "confidence": "high"},
        {"category": "B", "excerpt": "Genuine evidence quote here.", "locator": "[p.1]", "confidence": "high"},
        {"category": "C", "excerpt": "Hallucinated sentence not on page", "locator": "[p.2]", "confidence": "high"},
    ])
    monkeypatch.setattr(helper, "_call_llm_json", lambda *a, **kw: next(responses))

    helper.cmd_batch_code(argparse.Namespace(
        corpus=str(corpus), system_prompt=str(prompt), out=str(out_coded),
        endpoint="http://127.0.0.1:13100/v1/chat/completions", model="test",
        limit=10, max_chars=50000, temperature=0.1,
    ))

    rows = [json.loads(l) for l in out_coded.read_text(encoding="utf-8").splitlines() if l.strip()]
    summary = helper.summarize_coded_rows(rows, group_by="category")
    assert summary["ok"] == 3
    assert summary["failed"] == 0
    assert "a.pdf" in summary["review_queue"]
    assert "c.pdf" in summary["review_queue"]
    assert "b.pdf" not in summary["review_queue"]
