"""Small-model (Ollama / HLI) tool ergonomics: send-file discoverability."""
from __future__ import annotations

import asyncio
import shutil
from collections import namedtuple
from pathlib import Path

import pytest

from tools.developer_toolkit import _tool_find_selections
from tools.office.contract import OFFICE_TOOL_NAMES
from tools.office.gateway import MAX_BYTES, OfficeGateway
from tools.registry import TOOL_TIERS, ToolRegistry, resolve_tiers
from tools.schemas import ALL_TOOL_NAMES, TOOL_SCHEMA_MAP

SEND = "frontend_send_attachments"


class _StubRuntime:
    def __init__(self, state_root: Path, options: dict):
        self.state_root = Path(state_root)
        self.options = dict(options)

    def manifest(self, verify: bool = False):  # pragma: no cover - passthrough
        return {}


def test_core_and_daily_tiers_hand_a_local_model_the_send_file_tool():
    assert SEND in TOOL_TIERS["core"]
    assert SEND in TOOL_TIERS["daily"]
    assert SEND in resolve_tiers(["core"])
    assert SEND in resolve_tiers(["daily"])
    # The folded communication pack keeps offering it as before.
    assert SEND in TOOL_TIERS["communication"]


def test_small_model_starter_view_shows_it_before_any_tool_find(tmp_path):
    from tools.tool_presentation import OnDemandToolView

    registry = ToolRegistry(
        allowed_tools=["*"], access_root=tmp_path, workspace_dir=tmp_path,
        secrets={}, tool_options={},
    )
    view = OnDemandToolView(registry)
    visible = {item["function"]["name"] for item in view.get_tool_definitions()}
    assert SEND in visible


def test_send_file_description_states_the_plain_workbench_outcome():
    description = TOOL_SCHEMA_MAP[SEND]["function"]["description"]
    assert description.startswith(
        "Send local files (Excel, PDF, images, audio, docs) to the user in Workbench")
    # The canonical contract wording stays intact for existing readers.
    assert "current Session's final assistant reply" in description


@pytest.mark.parametrize("query", [
    "workbench发送文件", "send file", "发送附件", "传文件", "把文件发送到workbench",
])
def test_plain_language_send_queries_put_the_send_tool_first(query):
    selection = _tool_find_selections({"query": query}, ALL_TOOL_NAMES)
    assert selection[0] == SEND, selection


def test_workbench_pack_resolves_to_the_communication_tier():
    selection = _tool_find_selections({"pack": "workbench"}, ALL_TOOL_NAMES)
    assert SEND in selection


@pytest.mark.parametrize("pack", ["xlsx", "docx", "pptx", "pdf"])
def test_office_format_packs_resolve_to_office_tools(pack):
    selection = _tool_find_selections({"pack": pack}, ALL_TOOL_NAMES)
    assert "office_create" in selection


@pytest.mark.parametrize("query", ["创建Excel文件", "做一个excel表格", "create spreadsheet file"])
def test_an_excel_request_ranks_office_create_above_generic_file_tools(query):
    selection = _tool_find_selections({"query": query}, ALL_TOOL_NAMES)
    assert "office_create" in selection
    for generic in ("file_search", "file_list", "file_read"):
        if generic in selection:
            assert selection.index("office_create") < selection.index(generic), selection


def test_storage_limit_names_the_path_free_space_and_threshold(tmp_path):
    state_root = tmp_path / "state"
    work_root = tmp_path / "office-work"
    free = shutil.disk_usage(tmp_path).free
    minimum_free = free + 1024 ** 3
    runtime = _StubRuntime(state_root, {
        "state_root": str(state_root), "work_root": str(work_root),
        "minimum_free_bytes": minimum_free,
    })
    gateway = OfficeGateway(
        runtime, read_roots=(tmp_path,), write_roots=(tmp_path,), cwd=tmp_path,
        context={"agent_name": "office-a", "hashi_session_id": "session-a",
                 "instance_id": "TEST"},
    )
    outcome = asyncio.run(gateway.execute(
        "office_create", {"format": "xlsx", "output": "budget.xlsx", "content": "A\n1"}, "call-1"))

    assert outcome["status"] == "error"
    assert outcome["code"] == "STORAGE_LIMIT"
    data = outcome["data"]
    required = minimum_free + 3 * MAX_BYTES
    assert data["work_root"] == str(work_root)
    assert data["minimum_free_bytes"] == minimum_free
    assert data["required_bytes"] == required
    assert data["free_gib"] == round(data["free_bytes"] / 1024 ** 3, 2)
    assert data["required_gib"] == round(required / 1024 ** 3, 2)
    assert abs(data["free_bytes"] - free) < 64 * 1024 ** 2
    summary = outcome["summary"]
    assert str(work_root) in summary
    assert f"{data['free_gib']:.2f} GiB" in summary
    assert f"{data['required_gib']:.2f} GiB" in summary
    assert "no fallback is allowed" in summary

def _disk_usage_by_prefix(monkeypatch, free_by_prefix):
    """Two volumes: disk_usage answers per directory, like separately mounted disks."""
    usage = namedtuple("usage", "total used free")

    def fake(path):
        text = str(path)
        for prefix, free in free_by_prefix.items():
            if text.startswith(prefix):
                return usage(free * 4, free * 3, free)
        raise AssertionError(f"unexpected disk_usage({text})")

    monkeypatch.setattr("tools.office.gateway.shutil.disk_usage", fake)


def test_storage_limit_attributes_the_figures_to_the_measured_directory(tmp_path, monkeypatch):
    """State root and work root on different disks: the numbers must name their own disk."""
    state_root = tmp_path / "state"
    work_root = tmp_path / "office-work"
    state_free = int(0.5 * 1024 ** 3)
    work_free = int(40 * 1024 ** 3)
    _disk_usage_by_prefix(monkeypatch, {str(state_root): state_free, str(work_root): work_free})
    runtime = _StubRuntime(state_root, {
        "state_root": str(state_root), "work_root": str(work_root),
        "minimum_free_bytes": 2 * 1024 ** 3,
    })
    gateway = OfficeGateway(
        runtime, read_roots=(tmp_path,), write_roots=(tmp_path,), cwd=tmp_path,
        context={"agent_name": "office-a", "hashi_session_id": "session-a",
                 "instance_id": "TEST"},
    )
    outcome = asyncio.run(gateway.execute(
        "office_create", {"format": "xlsx", "output": "budget.xlsx", "content": "A\n1"}, "call-1"))

    assert outcome["code"] == "STORAGE_LIMIT"
    data = outcome["data"]
    measured = data["measured_path"]  # per-session scope dir under state_root
    assert measured.startswith(str(state_root))
    assert not measured.startswith(str(work_root))
    assert data["work_root"] == str(work_root)
    assert data["free_bytes"] == state_free
    assert data["free_gib"] == 0.50

    summary = outcome["summary"]
    # The free/required figures sit next to the directory they were measured on.
    assert f"measured_path={measured}" in summary
    assert f"free={data['free_gib']:.2f} GiB" in summary
    assert f"required={data['required_gib']:.2f} GiB" in summary
    assert summary.index("measured_path=") < summary.index("free=")
    # work_root is still reported, and labelled as the output directory only.
    assert f"work_root={work_root}" in summary
    assert "output directory only; the figures above describe measured_path" in summary
    assert summary.index("free=") < summary.index("work_root=")
    # 40 GiB on the other disk is never presented as the headroom.
    assert "40.00 GiB" not in summary


def test_storage_limit_says_so_when_both_paths_are_the_same(tmp_path, monkeypatch):
    state_root = tmp_path / "state"
    free = 1024 ** 3
    _disk_usage_by_prefix(monkeypatch, {str(state_root): free})
    runtime = _StubRuntime(state_root, {
        "state_root": str(state_root), "minimum_free_bytes": 2 * 1024 ** 3,
    })
    gateway = OfficeGateway(
        runtime, read_roots=(tmp_path,), write_roots=(tmp_path,), cwd=tmp_path,
        context={"agent_name": "office-a", "hashi_session_id": "session-a",
                 "instance_id": "TEST"},
    )
    outcome = asyncio.run(gateway.execute(
        "office_create", {"format": "xlsx", "output": "budget.xlsx", "content": "A\n1"}, "call-1"))

    assert outcome["code"] == "STORAGE_LIMIT"
    measured = outcome["data"]["measured_path"]
    summary = outcome["summary"]
    assert f"measured_path={measured}" in summary
    assert f"work_root={measured} (same directory as measured_path)" in summary


OFFICE_CREATE = "office_create"


def test_the_daily_tier_already_hands_a_local_model_office_creation():
    assert OFFICE_CREATE in TOOL_TIERS["daily"]
    assert OFFICE_CREATE in resolve_tiers(["daily"])


class _QualifiedOfficeRegistry(ToolRegistry):
    """Stands in for a host whose Office runtime passed qualification."""

    def tool_availability(self, tool_name):
        if tool_name in OFFICE_TOOL_NAMES:
            return {"available": True, "source": "qualified_office_runtime"}
        return super().tool_availability(tool_name)


def _starter_visible_names(registry):
    from tools.tool_presentation import OnDemandToolView

    view = OnDemandToolView(registry)
    return {item["function"]["name"] for item in view.get_tool_definitions()}


def test_small_model_starter_view_shows_office_create_before_any_tool_find(tmp_path):
    from tools.tool_presentation import _STARTER_TOOLS

    assert OFFICE_CREATE in _STARTER_TOOLS
    registry = _QualifiedOfficeRegistry(
        allowed_tools=["*"], access_root=tmp_path, workspace_dir=tmp_path,
        secrets={}, tool_options={},
    )
    visible = _starter_visible_names(registry)
    assert OFFICE_CREATE in visible
    # Only the everyday creation entry was lifted out of the Office pack; the
    # remaining tools still wait behind tool_find so payloads stay small.
    others = [name for name in OFFICE_TOOL_NAMES if name != OFFICE_CREATE]
    assert others
    for name in others:
        assert name not in _STARTER_TOOLS
        assert name not in visible, name


def test_the_office_availability_gate_still_hides_creation(tmp_path):
    """No qualified runtime means no schema: the starter list cannot bypass it."""
    from tools.tool_presentation import _STARTER_TOOLS

    registry = ToolRegistry(
        allowed_tools=["*"], access_root=tmp_path, workspace_dir=tmp_path,
        secrets={}, tool_options={},
    )
    assert OFFICE_CREATE in _STARTER_TOOLS
    assert OFFICE_CREATE not in _starter_visible_names(registry)


def test_office_create_description_says_it_writes_the_file_without_a_shell():
    description = TOOL_SCHEMA_MAP[OFFICE_CREATE]["function"]["description"]
    assert description.startswith(
        "Create a Word (.docx), Excel (.xlsx) or PowerPoint (.pptx) file directly")
    lowered = description.casefold()
    assert "no shell" in lowered
    assert "pip install" in lowered
    assert "office com" in lowered
    # PDF is an office_edit action, not a tool: the hint must stay callable.
    assert "tool_find" in lowered
    assert "office_edit" in lowered
    assert 'action "office_convert"' in lowered
    assert 'content "pdf"' in lowered
    assert "Do not write Python scripts." in description


def test_the_pdf_hint_names_the_real_tool_and_stays_callable():
    """office_convert is an office_edit action; no such tool exists."""
    description = TOOL_SCHEMA_MAP[OFFICE_CREATE]["function"]["description"]
    assert "office_convert" not in ALL_TOOL_NAMES
    for query in ("pdf", "pdf 转换", "convert pdf", "docx to pdf"):
        selection = _tool_find_selections({"query": query}, ALL_TOOL_NAMES)
        assert "office_edit" in selection, query
        assert "office_convert" not in selection, query
