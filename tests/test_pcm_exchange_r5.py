"""PCM Exchange R5: schema contract, capacity hand-off, memory-scoped dedup, Memory+ shape."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from orchestrator import pcm_exchange as ex
from orchestrator import pcm_exchange_api as ex_api
from orchestrator.pcm import (
    atomic_write_pcm,
    canonical_agent_md,
    load_pcm_document,
    render_pcm_document,
)

PERSONA = "You are Angie, a careful HASHI agent."
SYSTEM = "Speak plainly and never invent evidence."
MEMORY = "- The user prefers Sydney time.\n- Budget review is due in March."


def make_workspace(tmp_path: Path) -> Path:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    atomic_write_pcm(
        canonical_agent_md(workspace),
        render_pcm_document(persona=PERSONA, system=SYSTEM, memory=MEMORY),
    )
    return workspace


def revision_of(workspace: Path) -> str:
    from orchestrator.agent_pcm_edit import read_agent_pcm

    return str(read_agent_pcm(workspace)["revision"])


def memory_of(workspace: Path) -> str:
    document = load_pcm_document(canonical_agent_md(workspace), workspace_dir=str(workspace))
    return str(document.memory)


def document_of(blocks: dict[str, str]) -> dict:
    exported = ex.build_export(blocks, agent="kqs", instance="MSI")
    return ex.parse_import(json.dumps(exported), filename="hashi-pcm-export.json").document


def test_the_published_schema_declares_every_metadata_key():
    schema = json.loads(Path("docs/pcm-exchange.v1.schema.json").read_text(encoding="utf-8"))
    declared = set(schema["properties"]["message_metadata"]["items"]["properties"])
    assert {"part", "parts"} <= declared
    exported = ex.build_export({"memory": "\n".join(f"note {n}" for n in range(60))}, agent="kqs")
    for entry in exported["message_metadata"]:
        assert set(entry) <= declared, set(entry) - declared


def test_an_export_over_the_agent_md_limit_is_refused_before_it_writes(tmp_path):
    workspace = make_workspace(tmp_path)
    before = canonical_agent_md(workspace).read_bytes()
    revision = revision_of(workspace)
    payload = "\n".join(f"line {n} " + "x" * 80 for n in range(25_000))
    plan = ex.build_plan(
        document_of({"memory": payload}),
        existing_memory=memory_of(workspace),
        target="kqs",
        revision=revision,
    )
    token = str(plan.get("plan_token") or plan.get("token") or "")
    with pytest.raises(ex.PcmExchangeError) as info:
        ex.apply_plan(
            plan,
            workspace_dir=str(workspace),
            expected_revision=revision,
            plan_token=token,
        )
    # Reuse the canonical PCM capacity code the editor already raises, so a
    # caller handles one too-large error instead of two spellings of it.
    assert info.value.code == "pcm_too_large"
    assert info.value.status == 413
    assert canonical_agent_md(workspace).read_bytes() == before

    # The three routes all answer through _error(), so this is the shape a
    # caller actually sees: no bare 500, the code and the readable reason.
    response = ex_api._error(info.value)
    assert response.status == 413
    body = json.loads(response.text)
    assert body["ok"] is False
    assert body["error_code"] == "pcm_too_large"
    assert "canonical limit" in body["error"]


def test_deduplication_only_counts_what_is_already_in_memory(tmp_path):
    workspace = make_workspace(tmp_path)
    revision = revision_of(workspace)
    memory = memory_of(workspace)
    elsewhere = ex.build_plan(
        document_of({"memory": PERSONA}),
        existing_memory=memory,
        target="kqs",
        revision=revision,
    )
    assert int((elsewhere.get("counts") or {}).get("duplicate") or 0) == 0
    assert int((elsewhere.get("counts") or {}).get("add") or 0) >= 1
    already = ex.build_plan(
        document_of({"memory": "- Budget review is due in March."}),
        existing_memory=memory,
        target="kqs",
        revision=revision,
    )
    assert int((already.get("counts") or {}).get("duplicate") or 0) >= 1


def test_a_memory_plus_path_of_the_wrong_shape_is_reported(tmp_path):
    workspace = make_workspace(tmp_path)
    memory_dir = workspace / "memory"
    memory_dir.mkdir(exist_ok=True)
    (memory_dir / "memory_plus_notepad.md").mkdir()
    (memory_dir / "memory_plus_wiki").write_text("not a directory", encoding="utf-8")
    exported = ex.export_agent(str(workspace), agent="kqs", instance="MSI")
    omissions = exported["source"].get("omissions") or []
    assert any(item.startswith("notebook/") for item in omissions), omissions
    assert any(item.startswith("wiki") for item in omissions), omissions
