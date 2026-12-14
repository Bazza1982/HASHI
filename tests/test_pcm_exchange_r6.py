"""A real import-then-export has to satisfy the published v1 JSON Schema."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

jsonschema = pytest.importorskip("jsonschema")

from orchestrator import agent_pcm_edit
from orchestrator import pcm_exchange as exchange
from orchestrator.pcm import (
    atomic_write_pcm,
    canonical_agent_md,
    parse_pcm_text,
    render_pcm_document,
)

SCHEMA_PATH = Path(__file__).resolve().parents[1] / "docs" / "pcm-exchange.v1.schema.json"


def _validator() -> "jsonschema.Draft7Validator":
    return jsonschema.Draft7Validator(json.loads(SCHEMA_PATH.read_text(encoding="utf-8")))


def _workspace(root: Path, name: str, memory: str, persona: str = "You are Angie.", system: str = "Speak plainly.") -> Path:
    workspace = root / name
    workspace.mkdir()
    atomic_write_pcm(
        canonical_agent_md(workspace),
        render_pcm_document(persona=persona, system=system, memory=memory),
    )
    return workspace


def _memory(workspace: Path) -> str:
    return parse_pcm_text(canonical_agent_md(workspace).read_text(encoding="utf-8")).memory


def _revision(workspace: Path) -> str:
    result = agent_pcm_edit.read_agent_pcm(str(workspace))
    return result[1] if isinstance(result, tuple) else getattr(result, "revision", "")


def _export(workspace: Path) -> dict:
    return exchange.build_export({"memory": _memory(workspace)}, agent="kqs", instance="MSI")


def _errors(document: dict) -> list[str]:
    return [
        f"{'.'.join(str(part) for part in error.path) or '<root>'}: {error.message}"
        for error in _validator().iter_errors(document)
    ]


def test_a_real_reexport_still_satisfies_the_published_schema(tmp_path: Path) -> None:
    source = _workspace(tmp_path, "source", "- The user prefers Sydney time.\n- Budget review is due in March.")
    fresh = _export(source)
    assert _errors(fresh) == [], "a fresh export must already satisfy the published schema"

    target = _workspace(tmp_path, "target", "- nothing imported yet.")
    parsed = exchange.parse_import(exchange.render_export(fresh), filename="hashi-pcm-export.json")
    plan = exchange.build_plan(
        parsed.document,
        existing_memory=_memory(target),
        revision=_revision(target),
        target="kqs",
    )
    applied = exchange.apply_plan(
        plan,
        workspace_dir=str(target),
        expected_revision=_revision(target),
        origin="test",
        plan_token=plan.get("plan_token"),
    )
    assert applied["applied"] == 1

    second = _export(target)
    assert _errors(second) == [], "an import that landed on disk must re-export inside the same schema"

    keys = {key for item in second.get("message_metadata", []) for key in item}
    assert "message_ids" in keys, "the re-export keeps the identifiers of the messages it came from"
    assert second.get("source", {}).get("imported"), "the re-export keeps where its memory came from"


def test_the_schema_rejects_a_metadata_key_nobody_published(tmp_path: Path) -> None:
    export = _export(_workspace(tmp_path, "guard", "- one note."))
    export["message_metadata"][0]["undeclared_key"] = "x"
    assert any("Additional properties" in error for error in _errors(export)), (
        "the draft 7 check has to reject keys the schema does not publish"
    )



def test_a_titled_note_survives_the_round_trip_and_the_schema(tmp_path: Path) -> None:
    """A note imported with its own title has to come back out legally."""

    source = _workspace(tmp_path, 'source', memory='- renewals live in the wiki')
    document = _export(source)
    document['message_metadata'][0]['title'] = 'Renewals'
    document['message_metadata'][0]['message_id'] = 'note-1'

    target = _workspace(tmp_path, 'target', memory='')
    plan = exchange.build_plan(
        document,
        existing_memory=_memory(target),
        origin='round-trip',
        target='kqs',
        revision=_revision(target),
    )
    exchange.apply_plan(
        plan,
        workspace_dir=str(target),
        expected_revision=_revision(target),
        origin='round-trip',
        plan_token=plan['plan_token'],
    )

    again = _export(target)
    metadata = again['message_metadata']
    assert any(entry.get('message_ids') for entry in metadata), 'the imported id has to survive'
    assert any(entry.get('titles') for entry in metadata), 'the imported title has to survive'
    assert not _errors(again), _errors(again)
