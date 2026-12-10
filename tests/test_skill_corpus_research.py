"""Tests for the built-in corpus-research Skill Pack and helper CLI."""
from __future__ import annotations

import argparse
import importlib.util
import json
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


def test_strip_references_handles_page_markers_and_early_mentions():
    helper = _load_helper()
    short_early = "References\nEarly mention\n" + ("body text " * 200)
    cleaned, stripped = helper.strip_references(short_early)
    assert not stripped
    assert cleaned == short_early

    # Page-marked heading produced by pdf-extract ([p.2] References)
    paper = ("Method and findings section. " * 100) + "\n\n[p.2] References\nSmith (2020)..."
    cleaned2, stripped2 = helper.strip_references(paper)
    assert stripped2
    assert "Smith (2020)" not in cleaned2
    assert "[References stripped for coding]" in cleaned2


def test_refuses_overwrite_of_source_or_existing_one_shot_output(tmp_path: Path):
    helper = _load_helper()
    src = tmp_path / "source.docx"
    src.write_bytes(b"original-bytes")

    # Reject writing onto source file
    with pytest.raises(SystemExit):
        helper._assert_safe_output(src, [src], allow_resume_jsonl=False)

    # Reject overwriting an existing one-shot output file
    existing = tmp_path / "already.md"
    existing.write_text("keep me", encoding="utf-8")
    with pytest.raises(SystemExit):
        helper._assert_safe_output(existing, [src], allow_resume_jsonl=False)

    # Reject appending batch-code output into input corpus file
    corpus = tmp_path / "corpus.jsonl"
    corpus.write_text('{"doc_id":"a.pdf","text":"hi"}\n', encoding="utf-8")
    with pytest.raises(SystemExit):
        helper._assert_safe_output(corpus, [corpus], allow_resume_jsonl=True)

    # Reject appending JSONL to a non-JSONL binary/text file
    bad = tmp_path / "notes.txt"
    bad.write_text("not json at all", encoding="utf-8")
    with pytest.raises(SystemExit):
        helper._assert_safe_output(bad, [], allow_resume_jsonl=True)


def test_pdf_inventory_and_extract_reject_missing_dir(tmp_path: Path):
    helper = _load_helper()
    missing = tmp_path / "does_not_exist"
    with pytest.raises(SystemExit):
        helper.cmd_pdf_inventory(argparse.Namespace(dir=str(missing), out="", limit=0))
    with pytest.raises(SystemExit):
        helper.cmd_pdf_extract(
            argparse.Namespace(dir=str(missing), out=str(tmp_path / "c.jsonl"), strip_refs=False, limit=0)
        )


def test_pdf_extract_resume_uses_relative_doc_id_and_retries_failed(tmp_path: Path, monkeypatch):
    helper = _load_helper()
    (tmp_path / "sub1").mkdir()
    (tmp_path / "sub2").mkdir()
    p1 = tmp_path / "sub1" / "paper.pdf"
    p2 = tmp_path / "sub2" / "paper.pdf"
    p1.write_bytes(b"%PDF-1.4")
    p2.write_bytes(b"%PDF-1.4")

    calls = []
    fail_once = {"sub2/paper.pdf": True}

    def fake_read(path: Path):
        rel = path.relative_to(tmp_path).as_posix()
        calls.append(rel)
        if fail_once.get(rel):
            fail_once[rel] = False
            return [], "transient read error"
        return [f"Content of {rel}"], None

    monkeypatch.setattr(helper, "_read_pdf_pages", fake_read)
    out_jsonl = tmp_path / "out" / "corpus.jsonl"

    # Pilot limit=1 extracts sub1/paper.pdf
    helper.cmd_pdf_extract(
        argparse.Namespace(dir=str(tmp_path), out=str(out_jsonl), strip_refs=False, limit=1)
    )
    # Resume processes sub2/paper.pdf (even though basename is also paper.pdf), fails once
    helper.cmd_pdf_extract(
        argparse.Namespace(dir=str(tmp_path), out=str(out_jsonl), strip_refs=False, limit=0)
    )
    # Resume again retries the previously failed sub2/paper.pdf and succeeds
    helper.cmd_pdf_extract(
        argparse.Namespace(dir=str(tmp_path), out=str(out_jsonl), strip_refs=False, limit=0)
    )

    records = [json.loads(l) for l in out_jsonl.read_text(encoding="utf-8").splitlines() if l.strip()]
    ok_ids = {r["doc_id"] for r in records if r.get("ok")}
    assert ok_ids == {"sub1/paper.pdf", "sub2/paper.pdf"}
    assert calls.count("sub1/paper.pdf") == 1
    assert calls.count("sub2/paper.pdf") == 2


def test_batch_code_rejects_empty_payload_and_flags_missing_audit_evidence(tmp_path: Path, monkeypatch):
    helper = _load_helper()
    corpus = tmp_path / "corpus.jsonl"
    corpus.write_text(
        "\n".join([
            json.dumps({"doc_id": "a.pdf", "file": "a.pdf", "ok": True, "pages": 5, "text": "[p.1] text a"}),
            json.dumps({"doc_id": "b.pdf", "file": "b.pdf", "ok": True, "pages": 5, "text": "[p.1] text b"}),
            json.dumps({"doc_id": "c.pdf", "file": "c.pdf", "ok": True, "pages": 5, "text": "[p.1] text c"}),
        ]) + "\n",
        encoding="utf-8",
    )
    prompt = tmp_path / "rule.md"
    prompt.write_text("Return JSON.", encoding="utf-8")
    out_coded = tmp_path / "coded.jsonl"

    responses = iter([
        {},  # empty -> must fail
        {"category": "A"},  # missing excerpt/locator/confidence -> must flag needs_review
        {"category": "B", "excerpt": "verbatim quote", "locator": "[p.1]", "confidence": "high"},
    ])
    monkeypatch.setattr(helper, "_call_llm_json", lambda *a, **kw: next(responses))

    helper.cmd_batch_code(argparse.Namespace(
        corpus=str(corpus), system_prompt=str(prompt), out=str(out_coded),
        endpoint="http://127.0.0.1:13100/v1/chat/completions", model="test",
        limit=10, max_chars=50000, temperature=0.1,
    ))

    rows = [json.loads(l) for l in out_coded.read_text(encoding="utf-8").splitlines() if l.strip()]
    summary = helper.summarize_coded_rows(rows, group_by="category")
    assert summary["failed"] == 1
    assert summary["failed_files"] == ["a.pdf"]
    assert summary["ok"] == 2
    assert summary["missing_audit_count"] == 1
    assert "b.pdf" in summary["review_queue"]
    assert "c.pdf" not in summary["review_queue"]
    assert summary["group_distribution"] == {"A": 1, "B": 1}
