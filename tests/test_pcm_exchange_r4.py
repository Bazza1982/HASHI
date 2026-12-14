"""PCM Exchange R4: chunked export, single snapshot, entry dedupe, omissions.

Each test drives the public functions the handlers use, so a regression is
visible without standing up the whole Workbench app.
"""
from __future__ import annotations

import tempfile
from pathlib import Path

from orchestrator import pcm_exchange as ex
from orchestrator.agent_pcm_edit import read_agent_pcm
from orchestrator.pcm import (
    PCMDocument,
    atomic_write_pcm,
    canonical_agent_md,
    render_pcm_document,
)

PERSONA = "You are kqs, a careful test agent."
SYSTEM = "Stay terse."


def make_workspace(memory: str = "- existing note") -> Path:
    workspace = Path(tempfile.mkdtemp()) / "ws"
    workspace.mkdir(parents=True)
    document = PCMDocument(
        path=None, persona=PERSONA, system=SYSTEM, memory=memory, content_sha256=""
    )
    atomic_write_pcm(
        canonical_agent_md(workspace),
        render_pcm_document(persona=document.persona, system=document.system, memory=document.memory),
    )
    return workspace


def snapshot(workspace: Path) -> tuple[str, str]:
    current = read_agent_pcm(workspace)
    return str(current["content"]), str(current["revision"])


def test_a_huge_wiki_exports_as_parts_the_importer_accepts():
    workspace = make_workspace()
    page = ("wiki paragraph " + "x" * 90 + "\n") * 600  # ~60 KB per page
    wiki = workspace / "memory" / "memory_plus_wiki"
    wiki.mkdir(parents=True)
    (wiki / "page1.md").write_text(page, encoding="utf-8")
    (wiki / "page2.md").write_text(page.replace("x", "y"), encoding="utf-8")

    exported = ex.export_agent(str(workspace), agent="kqs")

    sizes = [len(message["content"]) for message in exported["messages"]]
    assert max(sizes) <= ex.MAX_MESSAGE_CHARS, sizes
    assert len(exported["messages"]) > 1, "a 120 KB body must arrive as independently importable parts"
    parts = [meta.get("part") for meta in exported["message_metadata"]]
    totals = {meta.get("parts") for meta in exported["message_metadata"]}
    assert parts and all(isinstance(part, int) for part in parts)
    assert totals, "each part has to say how many parts the block has"

    # and the very document that was exported imports without a size refusal
    ex.validate_document(exported)
    memory, revision = snapshot(workspace)
    plan = ex.build_plan(exported, existing_memory=memory, origin="roundtrip")
    result = ex.apply_plan(plan, workspace_dir=str(workspace), expected_revision=revision, origin="roundtrip")
    assert result["ok"] is True


def test_a_re_export_keeps_the_imported_source_and_message_ids():
    workspace = make_workspace()
    incoming = {
        "format": ex.FORMAT,
        "version": ex.VERSION,
        "source": {"kind": "chatgpt-export", "title": "ChatGPT archive"},
        "exported_at": "2026-12-01T00:00:00Z",
        "messages": [{"role": "user", "content": "renew the domain in March"}],
        "message_metadata": [{"kind": "memory", "message_id": "conv-77-msg-3", "title": "Renewals"}],
    }
    memory, revision = snapshot(workspace)
    plan = ex.build_plan(incoming, existing_memory=memory, origin="chatgpt")
    ex.apply_plan(plan, workspace_dir=str(workspace), expected_revision=revision, origin="chatgpt")

    again = ex.export_agent(str(workspace), agent="kqs")

    imported = again["source"]["imported"]
    assert imported[0]["source"]["kind"] == "chatgpt-export"
    assert imported[0]["entries"][0]["message_id"] == "conv-77-msg-3"
    assert imported[0]["entries"][0]["title"] == "Renewals"
    ids = [meta.get("message_id") for meta in again["message_metadata"]]
    assert "conv-77-msg-3" in ids, "the persisted message keeps its identity on the next export"
    titles = [meta.get("title") for meta in again["message_metadata"]]
    assert "Renewals" in titles


def test_the_plan_token_binds_target_revision_and_actions():
    document = {
        "format": ex.FORMAT,
        "version": ex.VERSION,
        "exported_at": "2026-12-01T00:00:00Z",
        "messages": [{"role": "user", "content": "buy milk"}],
        "message_metadata": [{"kind": "memory"}],
    }
    base = ex.build_plan(document, existing_memory="", origin="paste", target="kqs", revision="r1")
    other_revision = ex.build_plan(document, existing_memory="", origin="paste", target="kqs", revision="r2")
    other_target = ex.build_plan(document, existing_memory="", origin="paste", target="angie", revision="r1")
    other_action = ex.build_plan(
        document, existing_memory="- buy milk", origin="paste", target="kqs", revision="r1"
    )

    assert base["plan_token"] != other_revision["plan_token"]
    assert base["plan_token"] != other_target["plan_token"]
    assert base["plan_token"] != other_action["plan_token"]
    assert base["target"] == "kqs" and base["revision"] == "r1"


def test_the_preview_snapshot_reads_the_document_once(monkeypatch):
    from orchestrator import pcm_exchange_api as api_module

    reads: list[str] = []

    def fake_read(workspace):
        reads.append(str(workspace))
        return {"content": "- one", "revision": "rev-7"}

    monkeypatch.setattr("orchestrator.agent_pcm_edit.read_agent_pcm", fake_read)

    current, revision = api_module.PcmExchangeApi._snapshot("ws-path")

    assert (current, revision) == ("- one", "rev-7")
    assert reads == ["ws-path"], "memory and revision must come from one read"
    source = Path(api_module.__file__).read_text(encoding="utf-8")
    assert source.count("self._snapshot(workspace)") == 2, "preview and import both use the snapshot"


def test_reversed_order_is_new_but_a_contiguous_rerun_is_a_duplicate():
    workspace = make_workspace("- step one\n- step two")
    reversed_doc = {
        "format": ex.FORMAT,
        "version": ex.VERSION,
        "exported_at": "2026-12-01T00:00:00Z",
        "messages": [{"role": "user", "content": "step two\nstep one"}],
        "message_metadata": [{"kind": "memory"}],
    }
    memory, _ = snapshot(workspace)
    reversed_plan = ex.build_plan(reversed_doc, existing_memory=memory, origin="note")
    assert reversed_plan["counts"]["add"] == 1, "the same lines in another order are new content"

    same_doc = {
        "format": ex.FORMAT,
        "version": ex.VERSION,
        "exported_at": "2026-12-01T00:00:00Z",
        "messages": [{"role": "user", "content": "step one\nstep two"}],
        "message_metadata": [{"kind": "memory"}],
    }
    same_plan = ex.build_plan(same_doc, existing_memory=memory, origin="note")
    assert same_plan["counts"]["duplicate"] == 1, "a re-run of the landed note must not append twice"


def test_memory_plus_reports_every_page_it_could_not_read():
    workspace = make_workspace()
    wiki = workspace / "memory" / "memory_plus_wiki"
    wiki.mkdir(parents=True)
    (wiki / "good.md").write_text("live page", encoding="utf-8")
    (wiki / "broken.md").mkdir()  # not a regular file: the export must say so

    exported = ex.export_agent(str(workspace), agent="kqs")

    omissions = exported["source"].get("omissions") or []
    assert any("broken.md" in note for note in omissions), omissions
    wiki_body = next(
        message["content"] for message in exported["messages"]
        if message["content"].startswith("### good.md")
    )
    assert "live page" in wiki_body
