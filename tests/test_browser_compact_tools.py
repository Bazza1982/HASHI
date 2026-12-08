"""Compact browser facade: three entry points, route binding, legacy compat.

The facade only changes what a small model is shown and what it has to pass.
Permission, capability availability, audit and dispatch keep operating on the
concrete ``browser_*`` tool, which is what these tests pin.
"""

from __future__ import annotations

import json
import time
from types import SimpleNamespace

import pytest

from tools import browser as browser_module
from tools.browser_compact import COMPACT_BROWSER_TOOLS, expand_browser_call
from tools.registry import TOOL_TIERS, ToolRegistry, resolve_tiers
from tools.schemas import ALL_TOOL_NAMES, TOOL_SCHEMA_MAP
from tools.tool_presentation import OnDemandToolView

LEGACY_BROWSER_TOOLS = tuple(
    name for name in ALL_TOOL_NAMES
    if name.startswith("browser_") and name not in COMPACT_BROWSER_TOOLS
)


class _CapabilityFacade:
    """The authenticated Worker facade, reduced to what the route needs."""

    is_function_worker_facade = True

    def __init__(self, capabilities=()) -> None:
        self.calls: list = []
        self.capabilities = {
            "protocol_version": 1,
            "instance_id": "MSI",
            "capabilities": list(capabilities),
            "leases": [],
        }

    def capability_status(self):
        return self.capabilities

    async def invoke_capability(self, kind, action, args, **kwargs):
        self.calls.append((kind, action, dict(args), dict(kwargs)))
        return "page text"


def _registry(tmp_path, *, source: str = "", browsers=(), facade=None):
    audit_context = {"request_source": source}
    if facade is not None:
        audit_context["_runtime"] = SimpleNamespace(orchestrator=facade)
        audit_context["global_config"] = SimpleNamespace(instance_id="MSI")
    registry = ToolRegistry(
        allowed_tools=["*"],
        access_root=tmp_path,
        workspace_dir=tmp_path,
        secrets={},
        audit_context=audit_context,
    )
    # A real Worker facade is not available in a unit test; availability is a
    # separate concern already covered by the device-capability suite.
    registry.tool_availability = lambda name: {"available": True}
    if facade is None:
        # No Worker facade in the plain unit cases: the catalogue is stubbed.
        registry._capability_status_snapshot = lambda: {
            "instance_id": "MSI",
            "capabilities": list(browsers),
        }
    return registry


def _browser_row(browser_id: str, name: str = "Chrome") -> dict:
    return {
        "capability_kind": "browser_control",
        "browser_id": browser_id,
        "browser_name": name,
        "supported_actions": ["get_text", "click", "evaluate", "screenshot"],
        "expires_at": time.time() + 120,
    }


def _payload(seen: dict) -> dict:
    """Dispatch adds private transport keys (``_audit``); the model sees none."""

    return {key: value for key, value in seen.items() if not str(key).startswith("_")}


def _definitions(registry) -> dict[str, dict]:
    return {
        item["function"]["name"]: item
        for item in registry.get_tool_definitions(tiers=None)
    }


def test_the_browser_pack_is_only_the_compact_three(tmp_path):
    assert TOOL_TIERS["browser"] == list(COMPACT_BROWSER_TOOLS)
    assert set(resolve_tiers(["browser"])) == set(COMPACT_BROWSER_TOOLS)

    definitions = [
        item["function"]["name"]
        for item in _registry(tmp_path).get_tool_definitions(["browser"])
    ]
    assert definitions == list(COMPACT_BROWSER_TOOLS)


def test_the_pack_payload_is_far_smaller_than_the_21_tool_surface():
    legacy_chars = sum(
        len(json.dumps(TOOL_SCHEMA_MAP[name])) for name in LEGACY_BROWSER_TOOLS
    )
    compact_chars = sum(
        len(json.dumps(TOOL_SCHEMA_MAP[name])) for name in COMPACT_BROWSER_TOOLS
    )
    # 21 tools are ~36k characters (~9k tokens); the facade must land in the
    # small-model budget instead of shaving a few percent.
    assert len(LEGACY_BROWSER_TOOLS) == 21
    assert compact_chars < 4000
    assert compact_chars * 8 < legacy_chars


def test_nothing_but_the_three_facades_is_added_to_the_browser_surface():
    # The 21 original tools must stay callable: a skill or an older prompt
    # that names them still has to work.
    assert len(LEGACY_BROWSER_TOOLS) == 21
    for name in LEGACY_BROWSER_TOOLS:
        assert name in ALL_TOOL_NAMES
        assert name in TOOL_SCHEMA_MAP


@pytest.mark.parametrize(
    ("what", "concrete"),
    [("text", "browser_get_text"), ("html", "browser_get_html"),
     ("screenshot", "browser_screenshot")],
)
def test_read_intents_map_to_the_concrete_tool(what, concrete):
    assert expand_browser_call(
        "browser_read", {"url": "https://example.test", "what": what}
    ) == (concrete, {"url": "https://example.test"})


def test_read_defaults_to_visible_text():
    assert expand_browser_call(
        "browser_read", {"url": "https://example.test"}
    ) == ("browser_get_text", {"url": "https://example.test"})


@pytest.mark.parametrize(
    ("action", "concrete"),
    [
        ("click", "browser_click"),
        ("fill", "browser_fill"),
        ("type", "browser_type_text"),
        ("scroll", "browser_scroll"),
        ("key", "browser_key"),
        ("wait", "browser_wait_for"),
        ("select", "browser_select"),
        ("hover", "browser_hover"),
    ],
)
def test_act_intents_map_to_the_concrete_tool(action, concrete):
    name, arguments = expand_browser_call(
        "browser_act", {"url": "https://example.test", "action": action}
    )
    assert name == concrete
    assert arguments == {"url": "https://example.test"}


def test_the_facade_cannot_smuggle_connection_parameters():
    name, arguments = expand_browser_call(
        "browser_act",
        {
            "url": "https://example.test",
            "action": "click",
            "selector": "#go",
            "cdp_url": "http://127.0.0.1:9222",
            "headed": True,
            "browser_target": "chrome",
        },
    )
    assert name == "browser_click"
    # cdp_url/headed are the transport knobs the route owns; an explicit
    # browser choice survives so route 4 can honour "use Edge".
    assert arguments == {
        "url": "https://example.test",
        "selector": "#go",
        "browser_target": "chrome",
    }


def test_eval_accepts_expression_and_speaks_script():
    assert expand_browser_call(
        "browser_eval",
        {"url": "https://example.test", "expression": "() => 1"},
    ) == ("browser_evaluate", {"url": "https://example.test", "script": "() => 1"})


def test_an_unusable_intent_answers_one_sentence():
    assert expand_browser_call(
        "browser_read", {"url": "u", "what": "pdf"}
    ).startswith("Error: browser_read 'what' must be one of")
    assert expand_browser_call(
        "browser_act", {"url": "u", "action": "teleport"}
    ).startswith("Error: browser_act 'action' must be one of")


def test_only_the_read_facade_is_read_only(tmp_path):
    registry = _registry(tmp_path)
    assert registry.is_read_only("browser_read") is True
    assert registry.is_read_only("browser_act") is False
    assert registry.is_read_only("browser_eval") is False


@pytest.mark.asyncio
async def test_a_compact_call_runs_the_concrete_tool(tmp_path, monkeypatch):
    seen: dict = {}

    async def fake(args):
        seen.update(args)
        return "page text"

    monkeypatch.setattr(browser_module, "execute_browser_get_text", fake)
    registry = _registry(tmp_path)
    result = await registry.execute(
        "browser_read", {"url": "https://example.test", "what": "text"}
    )
    assert result.output == "page text"
    assert _payload(seen) == {"url": "https://example.test"}


@pytest.mark.asyncio
async def test_an_unusable_intent_never_dispatches(tmp_path, monkeypatch):
    calls: list = []

    async def fake(args):
        calls.append(dict(args))
        return "should not run"

    monkeypatch.setattr(browser_module, "execute_browser_click", fake)
    registry = _registry(tmp_path)
    result = await registry.execute(
        "browser_act", {"url": "u", "action": "teleport", "selector": "#a"}
    )
    assert result.is_error is True
    assert "click, fill, type" in result.output
    assert calls == []


@pytest.mark.asyncio
async def test_the_headless_route_owns_the_connection_arguments(
    tmp_path, monkeypatch
):
    seen: dict = {}

    async def fake(args):
        seen.update(args)
        return "page text"

    monkeypatch.setattr(browser_module, "execute_browser_get_text", fake)
    registry = _registry(tmp_path, source="browser:headless")
    result = await registry.execute(
        "browser_read",
        {
            "url": "https://example.test",
            "cdp_url": "http://127.0.0.1:9222",
            "headed": True,
            "browser_target": "chrome",
        },
    )
    assert result.output == "page text"
    assert _payload(seen) == {"url": "https://example.test"}


def test_the_headless_route_stops_offering_extension_parameters(tmp_path):
    registry = _registry(tmp_path, source="browser:headless")
    definitions = _definitions(registry)
    for name in ("browser_read", "browser_get_text"):
        properties = definitions[name]["function"]["parameters"]["properties"]
        assert "cdp_url" not in properties
        assert "headed" not in properties
        assert "browser_target" not in properties
        assert "headless browser (route 1)" in definitions[name]["function"]["description"]


def test_a_turn_without_a_route_still_offers_the_extension_target(tmp_path):
    registry = _registry(
        tmp_path, source="telegram", browsers=[_browser_row("chrome-main")]
    )
    properties = _definitions(registry)["browser_get_text"]["function"]["parameters"]["properties"]
    assert "browser_target" in properties
    assert "cdp_url" not in properties


@pytest.mark.asyncio
async def test_the_extension_route_selects_the_only_connected_browser(tmp_path):
    facade = _CapabilityFacade([_browser_row("chrome-main")])
    registry = _registry(tmp_path, source="browser:extension", facade=facade)
    await registry.execute("browser_read", {"url": "https://example.test"})
    assert facade.calls, "the call never reached the browser worker"
    payload = facade.calls[0][2]
    assert payload["_browser_target"] == "chrome-main"
    assert payload["url"] == "https://example.test"


@pytest.mark.asyncio
async def test_the_extension_route_keeps_an_explicit_browser(tmp_path):
    facade = _CapabilityFacade(
        [_browser_row("chrome-main"), _browser_row("edge-work", "Edge")]
    )
    registry = _registry(tmp_path, source="browser:extension", facade=facade)
    await registry.execute(
        "browser_read",
        {"url": "https://example.test", "browser_target": "edge-work"},
    )
    assert facade.calls[0][2]["_browser_target"] == "edge-work"


@pytest.mark.asyncio
async def test_two_connected_browsers_are_never_chosen_for_the_model(tmp_path):
    facade = _CapabilityFacade(
        [_browser_row("chrome-main"), _browser_row("edge-work", "Edge")]
    )
    registry = _registry(tmp_path, source="browser:extension", facade=facade)
    await registry.execute("browser_read", {"url": "https://example.test"})
    # Nothing is invented: the Worker keeps its own default selection.
    assert "browser_target" not in facade.calls[0][2]
    assert "_browser_target" not in facade.calls[0][2]


def test_a_browser_turn_pre_attaches_the_compact_tools(tmp_path):
    routed = OnDemandToolView(_registry(tmp_path, source="browser:headless"))
    names = {
        item["function"]["name"] for item in routed.get_tool_definitions()
    }
    assert set(COMPACT_BROWSER_TOOLS).issubset(names)

    plain = OnDemandToolView(_registry(tmp_path, source="telegram"))
    plain_names = {item["function"]["name"] for item in plain.get_tool_definitions()}
    assert not plain_names.intersection(COMPACT_BROWSER_TOOLS)


@pytest.mark.asyncio
async def test_the_original_tools_stay_callable(tmp_path, monkeypatch):
    seen: dict = {}

    async def fake(args):
        seen.update(args)
        return "OK: uploaded"

    monkeypatch.setattr(browser_module, "execute_browser_upload", fake)
    registry = _registry(tmp_path)
    assert registry.is_allowed("browser_upload") is True
    result = await registry.execute(
        "browser_upload",
        {"url": "u", "selector": "#f", "file_path": "C:/tmp/a.png"},
    )
    assert result.output == "OK: uploaded"
    assert _payload(seen) == {
        "url": "u",
        "selector": "#f",
        "file_path": "C:/tmp/a.png",
    }