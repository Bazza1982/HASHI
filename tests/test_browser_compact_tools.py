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


def _registry(
    tmp_path, *, source: str = "", browsers=(), facade=None,
    real_availability: bool = False,
):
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
    # separate concern already covered by the device-capability suite. A route
    # rule that lives in availability must be exercised for real.
    if not real_availability:
        registry.tool_availability = lambda name: {"available": True}
    if facade is None:
        # No Worker facade in the plain unit cases: the catalogue is stubbed.
        registry._capability_status_snapshot = lambda: {
            "instance_id": "MSI",
            "capabilities": list(browsers),
        }
    return registry


def _browser_row(
    browser_id: str, name: str = "Chrome", provider: str = "extension"
) -> dict:
    return {
        "capability_kind": "browser_control",
        "browser_id": browser_id,
        "browser_name": name,
        "provider_id": provider,
        "supported_actions": ["get_text", "click", "evaluate", "screenshot"],
        "expires_at": time.time() + 120,
    }


def _payload(seen: dict) -> dict:
    """Dispatch adds private transport keys (``_audit``); the model sees none."""

    return {key: value for key, value in seen.items() if not str(key).startswith("_")}


def _model_arguments(name: str, **values) -> dict:
    """Arguments a model could really send for ``name``."""

    parameters = TOOL_SCHEMA_MAP[name]["function"]["parameters"]
    properties = set(parameters.get("properties") or {})
    unknown = set(values) - properties
    assert not unknown, f"{name} does not publish {sorted(unknown)}"
    missing = set(parameters.get("required") or ()) - set(values)
    assert not missing, f"{name} requires {sorted(missing)}"
    return dict(values)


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
    # Built from the published schema: the explicit choice has to be one a
    # model can really make, not an argument smuggled past the definition.
    await registry.execute(
        "browser_read",
        _model_arguments(
            "browser_read", url="https://example.test", browser_target="edge-work"
        ),
    )
    assert facade.calls[0][2]["_browser_target"] == "edge-work"


def test_the_extension_route_advertises_the_browser_choice(tmp_path):
    registry = _registry(
        tmp_path,
        source="browser:extension",
        browsers=[_browser_row("chrome-main")],
    )
    definition = _definitions(registry)["browser_read"]
    properties = definition["function"]["parameters"]["properties"]
    assert "browser_target" in properties
    assert "Connected browser choices" in definition["function"]["description"]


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


# -- /browser 1 is the standalone headless browser -------------------------
#
# A registered browser worker speaks for the user's logged-in browser
# (provider extension/embedded) and the CLI gateway relays to one, so route 1
# must not reach either of them, and the standalone executor must not attach to
# a discovered CDP endpoint or the extension bridge.


@pytest.mark.asyncio
async def test_the_headless_route_never_uses_the_extension_worker(
    tmp_path, monkeypatch
):
    seen: dict = {}

    async def fake(args):
        seen.update(args)
        return "page text"

    monkeypatch.setattr(browser_module, "execute_browser_get_text", fake)
    facade = _CapabilityFacade([_browser_row("chrome-main")])
    registry = _registry(tmp_path, source="browser:headless", facade=facade)
    result = await registry.execute("browser_read", {"url": "https://example.test"})
    assert result.output == "page text"
    assert facade.calls == [], "route 1 dispatched to the logged-in browser worker"
    assert seen["_route_headless"] is True


@pytest.mark.asyncio
async def test_the_headless_route_never_relays_through_the_cli_gateway(
    tmp_path, monkeypatch
):
    relayed: list = []
    seen: dict = {}

    async def fake_gateway(self, tool_name, arguments, *, tool_call_id):
        relayed.append(tool_name)
        return "gateway"

    async def fake(args):
        seen.update(args)
        return "page text"

    monkeypatch.setattr(browser_module, "execute_browser_get_text", fake)
    monkeypatch.setattr(
        ToolRegistry, "_dispatch_gateway_browser", fake_gateway, raising=False
    )
    registry = ToolRegistry(
        allowed_tools=["*"],
        access_root=tmp_path,
        workspace_dir=tmp_path,
        secrets={},
        audit_context={
            "request_source": "browser:headless",
            "browser_gateway_proxy": {
                "url": "http://127.0.0.1:9/browser-tool",
                "token": "t",
            },
        },
    )
    registry.tool_availability = lambda name: {"available": True}
    result = await registry.execute("browser_read", {"url": "https://example.test"})
    assert result.output == "page text"
    assert relayed == [], "route 1 relayed the call to the browser gateway"


@pytest.mark.asyncio
async def test_the_headless_route_ignores_the_extension_bridge(monkeypatch):
    # The operator asked for the extension backend: on every other route that
    # is a hard requirement, but route 1 must still refuse to use it.
    monkeypatch.setenv("HASHI_BROWSER_BACKEND", "extension")
    assert (
        await browser_module._maybe_execute_extension_bridge(
            "get_text", {"url": "https://example.test", "_route_headless": True}
        )
        is None
    )
    assert (
        await browser_module._maybe_execute_extension_bridge(
            "screenshot", {"url": "https://example.test", "_route_headless": True}
        )
        is None
    )


@pytest.mark.asyncio
async def test_the_standalone_page_is_told_the_route_is_isolated(monkeypatch):
    seen: dict = {}

    async def fake_get_page(cdp_url=None, headed=False, *, headless_only=False):
        seen.update(
            {"cdp_url": cdp_url, "headed": headed, "headless_only": headless_only}
        )
        return (None, None, None, None)

    monkeypatch.setattr(browser_module, "_get_page", fake_get_page)
    await browser_module._page_for(
        {"cdp_url": "http://127.0.0.1:9222", "headed": True, "_route_headless": True}
    )
    assert seen == {
        "cdp_url": "http://127.0.0.1:9222",
        "headed": True,
        "headless_only": True,
    }
    seen.clear()
    await browser_module._page_for({"url": "https://example.test"})
    assert seen["headless_only"] is False


def test_the_headless_route_refuses_without_the_standalone_executor(
    tmp_path, monkeypatch
):
    from tools import registry as registry_module

    # A logged-in extension worker is registered, and yet it is not the
    # executor for route 1: the route reports the standalone browser instead.
    facade = _CapabilityFacade([_browser_row("chrome-main")])
    registry = ToolRegistry(
        allowed_tools=["*"],
        access_root=tmp_path,
        workspace_dir=tmp_path,
        secrets={},
        audit_context={
            "request_source": "browser:headless",
            "_runtime": SimpleNamespace(orchestrator=facade),
            "global_config": SimpleNamespace(instance_id="MSI"),
        },
    )
    monkeypatch.setattr(
        registry_module, "_standalone_headless_ready", lambda: False
    )
    availability = registry.tool_availability("browser_read")
    assert availability["available"] is False
    assert availability["reason"] == "headless_executor_not_installed"
    admission = registry.evaluate_admission("browser_read", {"url": "https://x"})
    assert admission is not None and admission.is_error is True
    assert admission.details["reason"] == "headless_executor_not_installed"
    assert facade.calls == []

    monkeypatch.setattr(
        registry_module, "_standalone_headless_ready", lambda: True
    )
    availability = registry.tool_availability("browser_read")
    assert availability == {
        "available": True,
        "source": "standalone_headless_executor",
        "capability_kind": "browser_control",
        "action": "get_text",
    }


# -- the route is decided per turn, not per view ---------------------------


def test_a_later_turn_preloads_the_compact_tools(tmp_path):
    import logging

    from adapters.hli_api import HLIAdapter

    registry = _registry(tmp_path)  # constructed on a turn without a route
    adapter = SimpleNamespace(
        tool_registry=registry,
        logger=logging.getLogger("test.hli"),
        _hli_on_demand_view_installed=False,
        _hli_on_demand_base=None,
    )
    # The real HLI install method, exactly as the provider calls it.
    HLIAdapter._install_on_demand_tool_view(adapter)
    view = adapter.tool_registry
    assert isinstance(view, OnDemandToolView)
    before = {item["function"]["name"] for item in view.get_tool_definitions()}
    assert not set(COMPACT_BROWSER_TOOLS) & before

    # The backend manager refreshes the per-request context on tool_registry.
    view.audit_context = {**registry.audit_context, "request_source": "browser:headless"}

    after = {item["function"]["name"] for item in view.get_tool_definitions()}
    assert set(COMPACT_BROWSER_TOOLS).issubset(after)
    # The wrapped registry sees the same turn: binding and availability agree
    # with the schemas the model was just shown.
    assert registry.browser_route() == "headless"


def test_a_turn_without_a_route_does_not_gain_the_compact_tools(tmp_path):
    import logging

    from adapters.hli_api import HLIAdapter

    registry = _registry(tmp_path)
    adapter = SimpleNamespace(
        tool_registry=registry,
        logger=logging.getLogger("test.hli"),
        _hli_on_demand_view_installed=False,
        _hli_on_demand_base=None,
    )
    HLIAdapter._install_on_demand_tool_view(adapter)
    view = adapter.tool_registry
    view.audit_context = {**registry.audit_context, "request_source": "browser:brave"}
    names = {item["function"]["name"] for item in view.get_tool_definitions()}
    assert not set(COMPACT_BROWSER_TOOLS) & names


# -- /browser 1 publishes only the actions its executor can run -------------
#
# The isolated executor drives Playwright itself: it has no extension, so
# rich-editor typing, the user's own tab and media playback do not exist on
# this route. Advertising them is what made a first turn recommend 'type' and
# answer "requires the extension" -- and what kept them discoverable.

_EXTENSION_ONLY_TOOLS = (
    "browser_type_text",
    "browser_react",
    "browser_active_tab",
    "browser_get_media_state",
    "browser_play",
    "browser_open_play_verify",
)


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", _EXTENSION_ONLY_TOOLS)
async def test_route_one_refuses_what_only_the_extension_can_run(
    tool_name, tmp_path, monkeypatch
):
    from tools import registry as registry_module

    monkeypatch.setattr(registry_module, "_standalone_headless_ready", lambda: True)
    facade = _CapabilityFacade([_browser_row("chrome-main")])
    registry = _registry(
        tmp_path,
        source="browser:headless",
        facade=facade,
        real_availability=True,
    )
    availability = registry.tool_availability(tool_name)
    assert availability["available"] is False
    assert availability["reason"] == "headless_action_unsupported"

    arguments = {"url": "https://example.test"}
    if tool_name == "browser_open_play_verify":
        arguments["expected_title"] = "Example"
    result = await registry.execute(tool_name, arguments)
    assert result.is_error is True
    assert result.details["reason"] == "headless_action_unsupported"
    assert facade.calls == [], "an extension-only action reached the browser worker"


@pytest.mark.asyncio
async def test_route_one_still_runs_what_it_can(tmp_path, monkeypatch):
    from tools import registry as registry_module

    seen: dict = {}

    async def fake(args):
        seen.update(args)
        return "page text"

    monkeypatch.setattr(browser_module, "execute_browser_click", fake)
    monkeypatch.setattr(registry_module, "_standalone_headless_ready", lambda: True)
    registry = _registry(
        tmp_path,
        source="browser:headless",
        facade=_CapabilityFacade([_browser_row("chrome-main")]),
        real_availability=True,
    )
    assert registry.tool_availability("browser_click")["available"] is True
    result = await registry.execute(
        "browser_click", {"url": "https://example.test", "selector": "#go"}
    )
    assert result.output == "page text"
    assert seen["_route_headless"] is True


def test_route_one_offers_only_the_actions_it_can_run(tmp_path, monkeypatch):
    from tools import registry as registry_module

    monkeypatch.setattr(registry_module, "_standalone_headless_ready", lambda: True)
    registry = _registry(
        tmp_path,
        source="browser:headless",
        facade=_CapabilityFacade([]),
        real_availability=True,
    )
    definitions = _definitions(registry)
    properties = definitions["browser_act"]["function"]["parameters"]["properties"]
    assert properties["action"]["enum"] == [
        "click",
        "fill",
        "scroll",
        "key",
        "wait",
        "select",
        "hover",
    ]
    assert "type" not in properties["action"]["enum"]
    # Discovery agrees with the schema: nothing extension-only is offered.
    assert not set(_EXTENSION_ONLY_TOOLS) & set(definitions)
    assert "browser_click" in definitions


@pytest.mark.asyncio
async def test_the_media_verification_refuses_before_it_probes_the_extension(
    monkeypatch,
):
    probed: list = []

    async def fake_wait(timeout_s):
        probed.append(timeout_s)
        return {"connected": False}

    monkeypatch.setattr(
        browser_module, "_wait_for_extension_connection", fake_wait
    )
    refusal = await browser_module.execute_browser_open_play_verify(
        {
            "url": "https://example.test/clip.mp4",
            "expected_title": "Example",
            "_route_headless": True,
        }
    )
    assert refusal.startswith("Error:")
    assert "extension" in refusal
    assert probed == [], "route 1 probed the extension before refusing"

    branch = await browser_module.execute_browser_open_play_verify(
        {
            "url": "https://example.test/clip.mp4",
            "expected_title": "Example",
            "_bound_browser_worker": True,
        }
    )
    assert probed, "the extension route stopped probing the bridge"
    assert "disconnected" in branch


# -- /browser 4 is the extension provider, never the embedded worker --------


def test_route_four_does_not_advertise_the_embedded_worker(tmp_path):
    embedded_only = _registry(
        tmp_path,
        source="browser:extension",
        browsers=[_browser_row("embed-1", provider="embedded")],
    )
    description = _definitions(embedded_only)["browser_read"]["function"][
        "description"
    ]
    assert "Connected browser choices" not in description
    assert "embed-1" not in description

    with_extension = _registry(
        tmp_path,
        source="browser:extension",
        browsers=[_browser_row("chrome-main")],
    )
    assert "chrome-main" in _definitions(with_extension)["browser_read"][
        "function"
    ]["description"]


@pytest.mark.asyncio
async def test_route_four_auto_selects_the_single_extension(tmp_path):
    facade = _CapabilityFacade(
        [
            _browser_row("embed-1", provider="embedded"),
            _browser_row("chrome-main"),
        ]
    )
    registry = _registry(tmp_path, source="browser:extension", facade=facade)
    await registry.execute("browser_read", {"url": "https://example.test"})
    payload = facade.calls[0][2]
    assert payload["_browser_target"] == "chrome-main"
    assert payload["_browser_provider"] == "extension"


@pytest.mark.asyncio
async def test_route_four_states_the_extension_for_an_explicit_choice(tmp_path):
    facade = _CapabilityFacade(
        [_browser_row("chrome-main"), _browser_row("edge-work", "Edge")]
    )
    registry = _registry(tmp_path, source="browser:extension", facade=facade)
    await registry.execute(
        "browser_read",
        _model_arguments(
            "browser_read", url="https://example.test", browser_target="edge-work"
        ),
    )
    payload = facade.calls[0][2]
    assert payload["_browser_target"] == "edge-work"
    assert payload["_browser_provider"] == "extension"


@pytest.mark.asyncio
async def test_route_four_refuses_when_only_the_embedded_worker_is_connected(
    tmp_path,
):
    facade = _CapabilityFacade([_browser_row("embed-1", provider="embedded")])
    registry = _registry(
        tmp_path,
        source="browser:extension",
        facade=facade,
        real_availability=True,
    )
    availability = registry.tool_availability("browser_read")
    assert availability["available"] is False
    assert availability["reason"] == "extension_bridge_not_connected"

    result = await registry.execute("browser_read", {"url": "https://example.test"})
    assert result.is_error is True
    assert facade.calls == [], "the embedded worker stood in for the extension"


@pytest.mark.asyncio
async def test_a_declared_extension_route_never_selects_the_embedded_provider(
    tmp_path,
):
    from orchestrator.capability_broker import (
        CapabilityBroker,
        CapabilityRegistration,
        CapabilityUnavailableError,
    )

    broker = CapabilityBroker(
        SimpleNamespace(
            global_cfg=SimpleNamespace(instance_id="MSI"),
            paths=SimpleNamespace(bridge_home=tmp_path, instance_id="MSI"),
        )
    )

    def register(capability_id: str, provider: str) -> CapabilityRegistration:
        registration = CapabilityRegistration(
            capability_id,
            "browser_control",
            "MSI",
            "device-a",
            "user-a",
            "windows",
            "http",
            "http://127.0.0.1:19111",
            1,
            ("get_text",),
            123,
            "generation-a",
            "key-a",
            time.time(),
            time.time() + 60,
            browser_id="chrome-main",
            browser_name="Chrome",
            provider_id=provider,
        )
        broker._records[registration.capability_id] = (registration, "private")
        return registration

    register("cap-embedded", "embedded")

    async def transport(registration, token, payload, timeout):
        return {
            "ok": True,
            "identity": payload["identity"],
            "worker_generation": registration.worker_generation,
            "result": "page text",
        }

    broker.set_transport_for_testing(transport)
    with pytest.raises(CapabilityUnavailableError):
        await broker.invoke(
            "browser_control",
            "get_text",
            {"_browser_provider": "extension"},
            agent_id="agent-a",
            task_id="task-a",
        )

    register("cap-external", "extension")
    result = await broker.invoke(
        "browser_control",
        "get_text",
        {"_browser_provider": "extension"},
        agent_id="agent-a",
        task_id="task-a",
    )
    assert result == "page text"


@pytest.mark.asyncio
async def test_route_four_carries_the_extension_through_the_cli_gateway(
    tmp_path, monkeypatch
):
    from tools import registry as registry_module

    seen: dict = {}

    class _Response:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, limit=-1):
            return b'{"output": "page text", "is_error": false}'

    def fake_urlopen(request, timeout=None):
        seen["body"] = json.loads(request.data.decode("utf-8"))
        return _Response()

    monkeypatch.setattr(registry_module.urllib_request, "urlopen", fake_urlopen)
    registry = ToolRegistry(
        allowed_tools=["*"],
        access_root=tmp_path,
        workspace_dir=tmp_path,
        secrets={},
        audit_context={
            "request_source": "browser:extension",
            "browser_gateway_proxy": {
                "url": "http://127.0.0.1:9/browser-tool",
                "token": "t",
            },
        },
    )
    registry.tool_availability = lambda name: {"available": True}
    result = await registry.execute("browser_read", {"url": "https://example.test"})
    assert result.output == "page text"
    assert seen["body"]["arguments"]["_browser_provider"] == "extension"


@pytest.mark.asyncio
async def test_the_transport_marker_never_reaches_the_extension_bridge(monkeypatch):
    from tools import browser_extension_bridge as bridge_module

    sent: dict = {}

    monkeypatch.setattr(bridge_module, "bridge_available", lambda **kwargs: True)
    monkeypatch.setattr(
        bridge_module,
        "ensure_bridge_session",
        lambda **kwargs: {
            "session": {"session_id": "s-1"},
            "extension_meta": {"actions": ["get_text"]},
        },
    )

    def fake_send(action, args, **kwargs):
        sent.update(args)
        return {"ok": True, "output": "page text"}

    monkeypatch.setattr(bridge_module, "send_bridge_command", fake_send)
    monkeypatch.setattr(
        bridge_module, "project_browser_audit_metadata", lambda audit: {}
    )
    output = await browser_module._maybe_execute_extension_bridge(
        "get_text",
        {"url": "https://example.test", "_browser_provider": "extension"},
    )
    assert output == "page text"
    assert "_browser_provider" not in sent


# -- the route's transport outranks the model's target ----------------------


def _broker(tmp_path):
    """A real broker with a recording transport and a registration helper."""

    from orchestrator.capability_broker import (
        CapabilityBroker,
        CapabilityRegistration,
    )

    broker = CapabilityBroker(
        SimpleNamespace(
            global_cfg=SimpleNamespace(instance_id="MSI"),
            paths=SimpleNamespace(bridge_home=tmp_path, instance_id="MSI"),
        )
    )
    calls: list = []

    def register(capability_id: str, provider: str, name: str = "Chrome"):
        registration = CapabilityRegistration(
            capability_id,
            "browser_control",
            "MSI",
            "device-a",
            "user-a",
            "windows",
            "http",
            "http://127.0.0.1:19111",
            1,
            ("get_text",),
            123,
            "generation-a",
            "key-a",
            time.time(),
            time.time() + 60,
            browser_id=capability_id,
            browser_name=name,
            provider_id=provider,
        )
        broker._records[registration.capability_id] = (registration, "private")
        return registration

    async def transport(registration, token, payload, timeout):
        calls.append(registration.capability_id)
        return {
            "ok": True,
            "identity": payload["identity"],
            "worker_generation": registration.worker_generation,
            "result": "page text",
        }

    broker.set_transport_for_testing(transport)
    return broker, register, calls


@pytest.mark.asyncio
async def test_the_route_transport_is_not_overridden_by_the_model_target(tmp_path):
    from orchestrator.capability_broker import CapabilityUnavailableError

    broker, register, calls = _broker(tmp_path)
    register("cap-embedded", "embedded")
    register("cap-external", "extension")

    with pytest.raises(CapabilityUnavailableError) as conflict:
        await broker.invoke(
            "browser_control",
            "get_text",
            {"_browser_provider": "extension", "browser_target": "embedded"},
            agent_id="agent-a",
            task_id="task-a",
        )
    assert conflict.value.reason == "browser_target_conflicts_with_route"
    assert calls == [], "a target overriding the route still reached a worker"

    assert (
        await broker.invoke(
            "browser_control",
            "get_text",
            {"_browser_provider": "extension"},
            agent_id="agent-a",
            task_id="task-a",
        )
        == "page text"
    )
    assert calls == ["cap-external"]


@pytest.mark.asyncio
async def test_an_explicit_target_selects_only_browsers_on_the_route_transport(
    tmp_path,
):
    from orchestrator.capability_broker import CapabilityUnavailableError

    broker, register, calls = _broker(tmp_path)
    register("chrome-desktop", "embedded", name="Chrome")
    register("edge-work", "extension", name="Edge")

    with pytest.raises(CapabilityUnavailableError) as missing:
        await broker.invoke(
            "browser_control",
            "get_text",
            {"_browser_provider": "extension", "browser_target": "chrome"},
            agent_id="agent-a",
            task_id="task-a",
        )
    assert missing.value.reason == "requested_browser_not_connected"
    assert calls == [], "the embedded Chrome answered a route 4 call"

    assert (
        await broker.invoke(
            "browser_control",
            "get_text",
            {"_browser_provider": "extension", "browser_target": "edge"},
            agent_id="agent-a",
            task_id="task-a",
        )
        == "page text"
    )
    assert calls == ["edge-work"]


@pytest.mark.asyncio
async def test_the_route_still_honours_an_explicit_extension_browser(tmp_path):
    broker, register, calls = _broker(tmp_path)
    register("chrome-main", "extension", name="Chrome")
    register("edge-work", "extension", name="Edge")

    await broker.invoke(
        "browser_control",
        "get_text",
        {"_browser_provider": "extension", "browser_target": "edge-work"},
        agent_id="agent-a",
        task_id="task-a",
    )
    assert calls == ["edge-work"], "the explicit extension browser was ignored"


@pytest.mark.asyncio
async def test_the_gateway_marker_is_not_the_callers_to_set(tmp_path, monkeypatch):
    from tools import registry as registry_module

    seen: dict = {}

    class _Response:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, limit=-1):
            return b'{"output": "page text", "is_error": false}'

    def fake_urlopen(request, timeout=None):
        seen["body"] = json.loads(request.data.decode("utf-8"))
        return _Response()

    monkeypatch.setattr(registry_module.urllib_request, "urlopen", fake_urlopen)
    registry = ToolRegistry(
        allowed_tools=["*"],
        access_root=tmp_path,
        workspace_dir=tmp_path,
        secrets={},
        audit_context={
            "request_source": "browser:extension",
            "browser_gateway_proxy": {
                "url": "http://127.0.0.1:9/browser-tool",
                "token": "t",
            },
        },
    )
    registry.tool_availability = lambda name: {"available": True}
    result = await registry.execute(
        "browser_get_text",
        {"url": "https://example.test", "_browser_provider": "embedded"},
    )
    assert result.output == "page text"
    assert seen["body"]["arguments"]["_browser_provider"] == "extension"


def test_the_headless_act_help_names_only_the_actions_it_can_run(
    tmp_path, monkeypatch
):
    from tools import registry as registry_module

    monkeypatch.setattr(registry_module, "_standalone_headless_ready", lambda: True)
    registry = _registry(
        tmp_path,
        source="browser:headless",
        facade=_CapabilityFacade([]),
        real_availability=True,
    )
    function = _definitions(registry)["browser_act"]["function"]
    action_schema = function["parameters"]["properties"]["action"]
    assert action_schema["enum"] == [
        "click",
        "fill",
        "scroll",
        "key",
        "wait",
        "select",
        "hover",
    ]
    assert "type" not in function["description"], (
        "the help still recommends an action this route cannot run"
    )
    assert "type" not in action_schema["description"]
    for name in action_schema["enum"]:
        assert name in function["description"]

    open_turn = _definitions(
        _registry(tmp_path, browsers=[_browser_row("chrome-main")])
    )["browser_act"]["function"]
    assert "type" in open_turn["parameters"]["properties"]["action"]["enum"]
    assert "type" in open_turn["description"], "the extension route lost 'type'"
