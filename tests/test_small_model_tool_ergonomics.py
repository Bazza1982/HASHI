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
    # Reading an existing Office file is starter-level too (no shell needed to
    # look inside a .xlsx); the remaining Office actions still wait behind
    # tool_find so the payload stays compact.
    assert OFFICE_INSPECT in _STARTER_TOOLS
    assert OFFICE_INSPECT in visible
    others = [
        name for name in OFFICE_TOOL_NAMES
        if name not in {OFFICE_CREATE, OFFICE_INSPECT}
    ]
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


FILE_LIST = "file_list"
WEB_SEARCH = "web_search"
WEB_FETCH = "web_fetch"
VISION = "vision_inspect"
OFFICE_INSPECT = "office_inspect"
QUESTION_TOOLS = ("ask_user", "get_user_answer")


class _QualifiedDailyRegistry(ToolRegistry):
    """Stands in for a host whose Office and vision runtimes qualified."""

    def tool_availability(self, tool_name):
        if tool_name in OFFICE_TOOL_NAMES or tool_name == VISION:
            return {"available": True, "source": "qualified_test_runtime"}
        return super().tool_availability(tool_name)


def _view_names(registry, **kwargs):
    from tools.tool_presentation import OnDemandToolView

    view = OnDemandToolView(registry, **kwargs)
    return view, {item["function"]["name"] for item in view.get_tool_definitions()}


def test_the_starter_pack_hands_a_local_model_the_daily_basics(tmp_path):
    from tools.tool_presentation import _STARTER_TOOLS

    # Looking something up, reading an Office file or an image, and listing a
    # directory are daily work: behind tool_find alone a small model answered
    # from memory, shelled out, or never looked.
    for name in (WEB_SEARCH, WEB_FETCH, OFFICE_INSPECT, VISION, FILE_LIST):
        assert name in _STARTER_TOOLS, name
    # Still a starter pack, not the catalogue.
    assert len(_STARTER_TOOLS) <= 22

    registry = _QualifiedDailyRegistry(
        allowed_tools=["*"], access_root=tmp_path, workspace_dir=tmp_path,
        secrets={}, tool_options={"vision_inspect": {"enabled": True}},
    )
    _view, visible = _view_names(registry, question_cards_available=True)
    for name in (WEB_SEARCH, WEB_FETCH, OFFICE_INSPECT, VISION, FILE_LIST):
        assert name in visible, name
    # question tools hidden: the pack a disabled-policy host actually sends.
    _view, trimmed = _view_names(registry, question_cards_available=False)
    assert len(trimmed) <= 20, sorted(trimmed)


def test_the_runtime_gate_still_hides_office_and_vision_inspection(tmp_path):
    """The starter list cannot bypass availability: no runtime, no schema."""
    from tools.tool_presentation import _STARTER_TOOLS

    registry = ToolRegistry(
        allowed_tools=["*"], access_root=tmp_path, workspace_dir=tmp_path,
        secrets={}, tool_options={},
    )
    _view, visible = _view_names(registry, question_cards_available=True)
    assert OFFICE_INSPECT in _STARTER_TOOLS and VISION in _STARTER_TOOLS
    assert OFFICE_INSPECT not in visible
    assert VISION not in visible
    # Tools that need no extra runtime are still there.
    assert WEB_SEARCH in visible and WEB_FETCH in visible and FILE_LIST in visible


class _OkToolResult:
    is_error = False

    def __init__(self, output):
        self.output = output


def test_a_disabled_question_policy_hides_both_question_tools(tmp_path):
    """ask_user on a disabled policy blocks ~15 s and then fails: never show it."""
    import json

    registry = ToolRegistry(
        allowed_tools=["*"], access_root=tmp_path, workspace_dir=tmp_path,
        secrets={}, tool_options={},
    )
    _on, when_on = _view_names(registry, question_cards_available=True)
    _unknown, when_unknown = _view_names(registry)
    off_view, when_off = _view_names(registry, question_cards_available=False)

    assert set(QUESTION_TOOLS) <= when_on
    # An unknown policy changes nothing: the registry still gates the call.
    assert set(QUESTION_TOOLS) <= when_unknown
    assert not set(QUESTION_TOOLS) & when_off

    # tool_find must not re-reveal them either.
    off_view._activate_after_success(
        "tool_find",
        {"names": list(QUESTION_TOOLS)},
        _OkToolResult(json.dumps({"ok": True, "tools": []})),
    )
    after = {item["function"]["name"] for item in off_view.get_tool_definitions()}
    assert not set(QUESTION_TOOLS) & after


def test_tool_find_drops_hidden_question_tools_before_the_limit(tmp_path):
    """A disabled policy must also keep tool_find from offering the dead tools."""
    import asyncio
    import json

    registry = ToolRegistry(
        allowed_tools=["*"], access_root=tmp_path, workspace_dir=tmp_path,
        secrets={}, tool_options={},
    )
    view, _ = _view_names(registry, question_cards_available=False)

    def ask(args, call_id, *, audit=False):
        if audit:
            return asyncio.run(view.execute_with_audit_context(
                "tool_find", args, call_id, audit_context={}))
        return asyncio.run(view.execute("tool_find", args, call_id))

    exact = ask({"names": list(QUESTION_TOOLS)}, "call-exact")
    assert exact.is_error is False
    assert json.loads(exact.output)["tools"] == []

    # The dead tool must not eat the only requested slot.
    mixed = ask({"names": ["ask_user", "workspace_inspect"], "limit": 1}, "call-mixed")
    names = [item["name"] for item in json.loads(mixed.output)["tools"]]
    assert names == ["workspace_inspect"], names

    # The answer and the next request share one filtered selection: the tool
    # the answer named must reach the payload even at the tightest limit.
    mixed_payload = {item["function"]["name"] for item in view.get_tool_definitions()}
    assert "workspace_inspect" in mixed_payload, sorted(mixed_payload)
    assert not set(QUESTION_TOOLS) & mixed_payload, sorted(mixed_payload)

    # A wider limit keeps the same agreement.
    wide_view, _ = _view_names(registry, question_cards_available=False)
    wide = asyncio.run(wide_view.execute(
        "tool_find", {"names": ["ask_user", "workspace_inspect"], "limit": 2},
        "call-wide"))
    wide_names = [item["name"] for item in json.loads(wide.output)["tools"]]
    assert wide_names == ["workspace_inspect"], wide_names
    wide_payload = {item["function"]["name"] for item in wide_view.get_tool_definitions()}
    assert "workspace_inspect" in wide_payload, sorted(wide_payload)

    # Free-text search: the hidden tools never appear in the answer.
    query = ask({"query": "ask_user get_user_answer questions"}, "call-query")
    offered = {item["name"] for item in json.loads(query.output)["tools"]}
    assert not offered & set(QUESTION_TOOLS), offered

    # Same on the audit-context execution path.
    audit = ask({"names": list(QUESTION_TOOLS)}, "call-audit", audit=True)
    assert json.loads(audit.output)["tools"] == []

    # An enabled policy still offers them: the filter follows the live policy.
    on_view, _ = _view_names(registry, question_cards_available=True)
    kept = asyncio.run(on_view.execute(
        "tool_find", {"names": list(QUESTION_TOOLS)}, "call-on"))
    assert [item["name"] for item in json.loads(kept.output)["tools"]] == list(QUESTION_TOOLS)


def test_the_scheduler_family_is_the_real_tool_name():
    """Reminders live in hashi_scheduler_*; a bare 'hashi_scheduler' is not a tool."""
    family = [name for name in ALL_TOOL_NAMES if name.startswith("hashi_scheduler_")]
    assert family
    assert "hashi_scheduler" not in ALL_TOOL_NAMES


@pytest.mark.parametrize("query", ["看图", "图片里写了什么", "截图识别", "照片"])
def test_plain_chinese_image_queries_reach_vision_inspection(query):
    selection = _tool_find_selections({"query": query}, ALL_TOOL_NAMES)
    assert selection[0] == VISION, selection


@pytest.mark.parametrize("query", [
    "提醒我喝水", "定时任务", "闹钟", "日程安排", "schedule meeting", "remind me",
])
def test_plain_reminder_queries_reach_the_scheduler_family(query):
    selection = _tool_find_selections({"query": query}, ALL_TOOL_NAMES)
    assert selection, query
    assert selection[0].startswith("hashi_scheduler_"), selection
    for name in selection[:4]:
        assert name.startswith("hashi_scheduler_"), selection


@pytest.mark.parametrize("query", [
    "上网查资料", "新闻", "链接", "url", "查一下这个网页",
])
def test_plain_lookup_queries_reach_the_web_tools(query):
    selection = _tool_find_selections({"query": query}, ALL_TOOL_NAMES)
    assert selection[0] in {WEB_SEARCH, WEB_FETCH}, selection


@pytest.mark.parametrize(("query", "expected"), [
    ("记忆", "memory_search"), ("笔记", "memory_search"),
    ("知识库", "wiki_search"), ("wiki", "wiki_search"),
])
def test_plain_memory_queries_reach_the_memory_tools(query, expected):
    selection = _tool_find_selections({"query": query}, ALL_TOOL_NAMES)
    assert selection[0] == expected, selection
