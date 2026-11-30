"""Stage 2A: the unified Session manager card on both frontends.

These tests pin the behaviour the card promises: one screen that shows the
active Session, lists the others as one-tap buttons, and carries archive (with
confirmation), memory consolidation and new-Session actions. Typed
``/sessions use|archive|promote`` keep working for scripts, and the four
retired slash commands leave the menus while staying callable.
"""

from __future__ import annotations

import sys
import types

# ruff: noqa: E402 -- edge_tts must be stubbed before runtime imports.
import pytest

sys.modules.setdefault("edge_tts", types.ModuleType("edge_tts"))

from orchestrator import runtime_command_binding, runtime_session, ui_language
from orchestrator.bridge_memory import BridgeMemoryStore
from orchestrator.command_interactions import (
    Binding,
    InteractionError,
    MenuStore,
    mark_rebindable,
)
from orchestrator.command_specs import COMMAND_SPECS
from orchestrator.flexible_agent_runtime import FlexibleAgentRuntime
from types import SimpleNamespace


OWNER = "user:123"
CHAT = 456
ACTOR = 123


class _SlottedUpdate:
    __slots__ = ("_message", "effective_chat", "effective_user", "message")

    def __init__(self, *, user_id=ACTOR, chat_id=CHAT):
        self.effective_user = SimpleNamespace(id=user_id)
        self.effective_chat = SimpleNamespace(id=chat_id)
        self.message = None
        self._message = None


def _update():
    return _SlottedUpdate()


def _context(*args):
    return SimpleNamespace(args=list(args))


class _FakeQuery:
    def __init__(self, data):
        self.data = data
        self.edits: list[tuple[str, dict]] = []
        self.answers: list[dict] = []

    async def edit_message_text(self, text, **kwargs):
        self.edits.append((text, kwargs))

    async def answer(self, text=None, **kwargs):
        self.answers.append({"text": text, **kwargs})

    @property
    def last(self) -> tuple[str, dict]:
        return self.edits[-1]


class _CallbackUpdate:
    def __init__(self, query):
        self.effective_user = SimpleNamespace(id=ACTOR)
        self.effective_chat = SimpleNamespace(id=CHAT)
        self.effective_message = SimpleNamespace(chat_id=CHAT)
        self.callback_query = query


def _runtime(tmp_path, *, supports_sessions=True):
    runtime = FlexibleAgentRuntime.__new__(FlexibleAgentRuntime)
    runtime.name = "arale"
    runtime.workspace_dir = tmp_path / "workspaces" / "arale"
    runtime.workspace_dir.mkdir(parents=True)
    runtime.global_config = SimpleNamespace(
        bridge_home=tmp_path,
        project_root=tmp_path,
        instance_id="HASHI8",
        authorized_id=ACTOR,
    )
    runtime.config = SimpleNamespace(active_backend="codex-cli")

    async def reset_backend():
        return None

    runtime.backend_manager = SimpleNamespace(
        current_backend=SimpleNamespace(
            capabilities=SimpleNamespace(supports_sessions=supports_sessions),
            handle_new_session=reset_backend,
        )
    )
    runtime._disabled_commands = set()
    runtime._command_policy_mode = "allow_all"
    runtime._authorized_telegram_ids = {ACTOR}
    runtime._backend_busy = lambda: False
    runtime._workzone_dir = None
    runtime._sync_workzone_to_backend_config = lambda: None
    runtime._clear_transfer_state = lambda: None
    runtime._context_compaction_tasks = set()
    runtime._pending_voice = {}
    runtime.context_assembler = SimpleNamespace(
        turns_injection_enabled=True,
        saved_memory_injection_enabled=True,
    )
    runtime.memory_store = BridgeMemoryStore(runtime.workspace_dir)
    runtime.logger = SimpleNamespace(
        exception=lambda *a, **k: None,
        error=lambda *a, **k: None,
        warning=lambda *a, **k: None,
    )
    replies: list[tuple[str, dict]] = []

    async def reply(update, text, **kwargs):
        replies.append((text, kwargs))
        return None

    runtime._reply_text = reply
    default = runtime_session.initialize_runtime_sessions(runtime)
    return runtime, default, replies


def _callbacks(markup) -> list[str]:
    return [
        button.callback_data
        for row in markup.inline_keyboard
        for button in row
        if getattr(button, "callback_data", None)
    ]


def _button_labels(markup) -> list[str]:
    return [button.text for row in markup.inline_keyboard for button in row]


def _button(markup, callback_data):
    for row in markup.inline_keyboard:
        for button in row:
            if getattr(button, "callback_data", None) == callback_data:
                return button
    raise AssertionError(f"button {callback_data} not found in {_callbacks(markup)}")


def _seeded(tmp_path):
    runtime, default, replies = _runtime(tmp_path)
    other = runtime.session_store.create_session(
        owner_id=OWNER, agent_id="arale", title="Roadmap review"
    )
    return runtime, default, other, replies


# ── the card itself ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_bare_sessions_renders_one_screen_with_tappable_alternatives(tmp_path):
    runtime, default, other, replies = _seeded(tmp_path)

    await runtime.cmd_sessions(_update(), _context())

    text, kwargs = replies[-1]
    markup = kwargs["reply_markup"]
    assert "Roadmap review" in text
    assert default["session_id"] in text
    # The active Session is marked selected and listed once.
    labels = _button_labels(markup)
    assert any(label.startswith("✓") and "Roadmap review" not in label for label in labels)
    assert any("Roadmap review" in label for label in labels)
    # Every alternative is one tap away, addressed by Session id, not by index.
    assert f"sessions:u:{other['session_id']}" in _callbacks(markup)
    assert f"sessions:u:{default['session_id']}" in _callbacks(markup)
    # Management actions live on the same card.
    assert {"sessions:n", "sessions:x", "sessions:m", "sessions:r"} <= set(_callbacks(markup))
    assert "sessions:a:1" in _callbacks(markup)
    # No bare usage line survives.
    assert "Usage:" not in text


@pytest.mark.asyncio
async def test_card_reports_the_current_session_facts(tmp_path):
    runtime, default, _other, replies = _seeded(tmp_path)

    await runtime.cmd_sessions(_update(), _context())

    text, _kwargs = replies[-1]
    assert default["session_id"] in text
    assert str(default["title"]) in text
    assert "Messages" in text
    assert "Long-term memory" in text


@pytest.mark.asyncio
async def test_every_callback_token_fits_the_transport_limit(tmp_path):
    runtime, _default, _other, replies = _seeded(tmp_path)
    for index in range(9):
        runtime.session_store.create_session(
            owner_id=OWNER, agent_id="arale", title=f"Extra session {index}"
        )

    await runtime.cmd_sessions(_update(), _context(*([])))

    _text, kwargs = replies[-1]
    tokens = _callbacks(kwargs["reply_markup"])
    assert tokens
    assert all(len(token.encode("utf-8")) <= 64 for token in tokens)


@pytest.mark.asyncio
async def test_pagination_appears_only_when_needed(tmp_path):
    runtime, _default, _other, replies = _seeded(tmp_path)
    await runtime.cmd_sessions(_update(), _context())
    _text, kwargs = replies[-1]
    assert not any(token.startswith("sessions:pg:") for token in _callbacks(kwargs["reply_markup"]))

    for index in range(8):
        runtime.session_store.create_session(
            owner_id=OWNER, agent_id="arale", title=f"Paged {index}"
        )
    await runtime.cmd_sessions(_update(), _context())
    _text, kwargs = replies[-1]
    assert any(
        token.startswith("sessions:pg:6") for token in _callbacks(kwargs["reply_markup"])
    )


# ── one-tap switching ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_tapping_a_session_switches_the_active_channel(tmp_path):
    runtime, default, other, _replies = _seeded(tmp_path)
    query = _FakeQuery(f"sessions:u:{other['session_id']}")

    await runtime_session.sessions_callback(runtime, _CallbackUpdate(query), None)

    assert (
        runtime_session.current_session_for_update(runtime, _update())["session_id"]
        == other["session_id"]
    )
    text, kwargs = query.last
    assert other["session_id"] in text
    assert "Switched to" in text
    assert kwargs["reply_markup"] is not None
    assert query.answers, "the button must always be acknowledged"


@pytest.mark.asyncio
async def test_tapping_an_archived_session_is_refused(tmp_path):
    runtime, _default, other, _replies = _seeded(tmp_path)
    runtime.session_store.archive_session(other["session_id"])
    query = _FakeQuery(f"sessions:u:{other['session_id']}")

    await runtime_session.sessions_callback(runtime, _CallbackUpdate(query), None)

    text, _kwargs = query.last
    assert "not found" in text.casefold()
    assert (
        runtime_session.current_session_for_update(runtime, _update())["session_id"]
        != other["session_id"]
    )


@pytest.mark.asyncio
async def test_typed_use_subcommand_still_switches(tmp_path):
    runtime, _default, other, replies = _seeded(tmp_path)

    await runtime.cmd_sessions(_update(), _context("use", other["session_id"]))

    assert (
        runtime_session.current_session_for_update(runtime, _update())["session_id"]
        == other["session_id"]
    )
    assert other["session_id"] in replies[-1][0]


# ── archive asks first ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_archive_button_asks_before_archiving_anything(tmp_path):
    runtime, default, _other, _replies = _seeded(tmp_path)
    query = _FakeQuery("sessions:x")

    await runtime_session.sessions_callback(runtime, _CallbackUpdate(query), None)

    text, kwargs = query.last
    assert "archive this session?" in text.casefold()
    tokens = _callbacks(kwargs["reply_markup"])
    # The confirmation carries the Session it is about.
    assert f"sessions:xc:{default['session_id']}" in tokens
    assert "sessions:r" in tokens
    # Nothing has happened yet.
    assert (
        runtime.session_store.get_session(default["session_id"])["status"] == "active"
    )


@pytest.mark.asyncio
async def test_confirming_archives_and_returns_to_the_default_session(tmp_path):
    runtime, default, other, _replies = _seeded(tmp_path)
    runtime.session_store.bind_primary_session(
        owner_id=OWNER, agent_id="arale", session_id=other["session_id"]
    )
    query = _FakeQuery(f"sessions:xc:{other['session_id']}")

    await runtime_session.sessions_callback(runtime, _CallbackUpdate(query), None)

    assert runtime.session_store.get_session(other["session_id"])["status"] == "archived"
    assert (
        runtime_session.current_session_for_update(runtime, _update())["session_id"]
        == default["session_id"]
    )
    text, _kwargs = query.last
    assert "Archived" in text


@pytest.mark.asyncio
async def test_the_permanent_default_session_cannot_be_archived(tmp_path):
    runtime, default, _other, _replies = _seeded(tmp_path)
    query = _FakeQuery(f"sessions:xc:{default['session_id']}")

    await runtime_session.sessions_callback(runtime, _CallbackUpdate(query), None)

    text, _kwargs = query.last
    assert "cannot be archived" in text
    assert runtime.session_store.get_session(default["session_id"])["status"] == "active"


# ── memory ─────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_memory_button_shows_the_schedule_and_actions(tmp_path):
    runtime, default, _other, _replies = _seeded(tmp_path)
    query = _FakeQuery("sessions:m")

    await runtime_session.sessions_callback(runtime, _CallbackUpdate(query), None)

    text, kwargs = query.last
    assert "long-term memory" in text.casefold()
    assert {"sessions:mn", "sessions:ma:1", "sessions:ma:0", "sessions:r"} <= set(
        _callbacks(kwargs["reply_markup"])
    )
    assert default["session_id"] not in text  # the memory card is not the list


@pytest.mark.asyncio
async def test_consolidate_now_promotes_completed_exchanges(tmp_path):
    runtime, default, _other, _replies = _seeded(tmp_path)
    accepted = runtime.session_store.accept_run(
        session_id=default["session_id"],
        owner_id=OWNER,
        agent_id="arale",
        request_id="req-promote",
        text="remember this",
        source="text",
        idempotency_key="promote-1",
    )
    runtime.session_store.mark_request_running(accepted.request_id, worker_id="w1")
    runtime.session_store.finish_request(
        accepted.request_id,
        success=True,
        assistant_text="remembered",
        assistant_source="test",
    )
    query = _FakeQuery("sessions:mn")

    await runtime_session.sessions_callback(runtime, _CallbackUpdate(query), None)

    text, _kwargs = query.last
    assert "Promoted 1" in text
    assert runtime.session_store.promotion_status(agent_id="arale")["pending_count"] == 0


@pytest.mark.asyncio
async def test_auto_consolidation_toggle_is_recorded(tmp_path):
    runtime, _default, _other, _replies = _seeded(tmp_path)
    query = _FakeQuery("sessions:ma:0")

    await runtime_session.sessions_callback(runtime, _CallbackUpdate(query), None)

    schedule = runtime.session_store.get_promotion_schedule(agent_id="arale")
    assert bool(schedule["enabled"]) is False
    text, _kwargs = query.last
    assert "disabled" in text


# ── new session ────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_new_button_creates_and_activates_a_session(tmp_path):
    runtime, default, _other, _replies = _seeded(tmp_path)
    query = _FakeQuery("sessions:n")

    await runtime_session.sessions_callback(runtime, _CallbackUpdate(query), None)

    current = runtime_session.current_session_for_update(runtime, _update())
    assert current["session_id"] != default["session_id"]
    text, _kwargs = query.last
    assert "Started" in text


# ── compatibility surfaces ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_bare_use_opens_the_card_instead_of_a_usage_line(tmp_path):
    runtime, _default, _other, replies = _seeded(tmp_path)

    await runtime.cmd_use(_update(), _context())

    text, kwargs = replies[-1]
    assert "Usage:" not in text
    assert kwargs.get("reply_markup") is not None


@pytest.mark.asyncio
async def test_current_shows_the_same_card(tmp_path):
    runtime, default, _other, replies = _seeded(tmp_path)

    await runtime.cmd_current(_update(), _context())

    text, kwargs = replies[-1]
    assert default["session_id"] in text
    assert kwargs.get("reply_markup") is not None


def test_retired_session_commands_leave_the_menus_but_stay_callable():
    specs = {spec.name: spec for spec in COMMAND_SPECS}
    assert specs["sessions"].menu_visible is True
    for retired in ("use", "current", "archive", "promote"):
        assert specs[retired].menu_visible is False, retired
        assert specs[retired].picker_visible is not True, retired
        assert specs[retired].alias_of == "sessions", retired

    metadata = {binding.name for binding in runtime_command_binding.BOT_COMMAND_BINDINGS}
    assert "sessions" in metadata
    assert not metadata & {"use", "current", "archive", "promote"}

    dispatchable = {binding.name for binding in runtime_command_binding.COMMAND_BINDINGS}
    assert {"use", "current", "archive", "promote"} <= dispatchable


def test_session_callback_is_registered_for_both_frontends():
    patterns = [binding.pattern for binding in runtime_command_binding.CALLBACK_BINDINGS]
    assert r"^sessions:" in patterns
    assert hasattr(FlexibleAgentRuntime, "callback_sessions")


# ── the card survives its own Session switch (Workbench) ───────────────────


def _binding(**overrides):
    values = dict(
        instance="HASHI8",
        agent="arale",
        actor=str(ACTOR),
        session="ses_a",
        context_generation=1,
        client="client-1",
        connection="binding-abcdefghijkl",
    )
    values.update(overrides)
    return Binding(**values)


def test_session_card_keeps_working_after_the_generation_changes():
    store = MenuStore()
    opened = store.create(_binding(), "sessions")
    mark_rebindable(SimpleNamespace(menu=opened))
    assert opened.rebindable is True

    moved = _binding(session="ses_b", context_generation=7)
    assert store.require(opened.id, moved) is opened
    # The card adopted the new context instead of silently keeping the old one.
    assert opened.binding.session == "ses_b"


def test_a_rebound_card_still_enforces_caller_identity():
    store = MenuStore()
    opened = store.create(_binding(), "sessions")
    mark_rebindable(SimpleNamespace(menu=opened))

    for overrides in (
        {"actor": "999"},
        {"client": "other-client"},
        {"connection": "other-binding"},
        {"agent": "other-agent"},
        {"instance": "HASHI7"},
    ):
        with pytest.raises(InteractionError):
            store.require(opened.id, _binding(**overrides))


def test_other_cards_still_expire_when_the_session_moves():
    store = MenuStore()
    opened = store.create(_binding(), "notify")
    mark_rebindable(SimpleNamespace(menu=opened))
    assert opened.rebindable is False

    with pytest.raises(InteractionError):
        store.require(opened.id, _binding(session="ses_b", context_generation=7))


@pytest.mark.asyncio
async def test_workbench_capture_turns_the_same_card_into_real_buttons(tmp_path):
    """The Workbench path is the shared Capture/MenuStack, not a second card."""
    from orchestrator.command_interactions import Capture

    runtime, default, other, _replies = _seeded(tmp_path)
    store = MenuStore()
    binding = _binding(
        session=default["session_id"],
        context_generation=int(default["context_generation"]),
    )
    fingerprint = ("native", "^sessions:", "callback_sessions", 1)

    def resolve(data):
        return (fingerprint, None, False, "callback_sessions") if data.startswith("sessions:") else None

    capture = Capture(store, binding, "sessions", resolve)
    capture.chat_id = ACTOR

    async def reply(_update, text, **kwargs):
        return await capture.capture_send(ACTOR, text, **kwargs)

    runtime._reply_text = reply

    await runtime.cmd_sessions(_update(), _context())

    message = capture.messages[-1]
    rows = message["command_ui"]["rows"]
    labels = [button["text"] for row in rows for button in row]
    assert any("Roadmap review" in label for label in labels)
    assert all(button["disabled"] is False for row in rows for button in row), rows

    menu = store.menus[message["command_ui"]["menu_id"]]
    issued = {data for data, _fingerprint in menu.actions.values()}
    assert f"sessions:u:{other['session_id']}" in issued
    assert {"sessions:n", "sessions:x", "sessions:m"} <= issued

    # The card the frontend holds keeps working after its own switch moved the
    # context generation — that is what mark_rebindable is for.
    moved = _binding(
        session=other["session_id"], context_generation=int(default["context_generation"]) + 1
    )
    assert store.require(menu.id, moved) is menu


# ── the four reviewed P1s ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_archive_never_acts_on_a_session_the_user_did_not_see(tmp_path):
    """The confirmation names its target; a moved channel re-confirms instead."""
    runtime, default, other, _replies = _seeded(tmp_path)
    runtime.session_store.bind_primary_session(
        owner_id=OWNER, agent_id="arale", session_id=other["session_id"]
    )

    ask = _FakeQuery("sessions:x")
    await runtime_session.sessions_callback(runtime, _CallbackUpdate(ask), None)
    _text, kwargs = ask.last
    token = next(
        item for item in _callbacks(kwargs["reply_markup"]) if item.startswith("sessions:xc:")
    )
    assert token == f"sessions:xc:{other['session_id']}"

    # The channel moves to another Session before the tap lands.
    runtime.session_store.bind_primary_session(
        owner_id=OWNER, agent_id="arale", session_id=default["session_id"]
    )
    confirm = _FakeQuery(token)
    await runtime_session.sessions_callback(runtime, _CallbackUpdate(confirm), None)

    assert runtime.session_store.get_session(other["session_id"])["status"] == "active"
    assert runtime.session_store.get_session(default["session_id"])["status"] == "active"
    text, _kwargs = confirm.last
    assert "nothing was archived" in text


@pytest.mark.asyncio
async def test_the_telegram_card_redraws_the_session_it_just_switched_to(tmp_path):
    """A callback is pinned to the card's Session; the card must not redraw it."""
    runtime, default, other, _replies = _seeded(tmp_path)
    query = _FakeQuery(f"sessions:u:{other['session_id']}")
    update = _CallbackUpdate(query)
    update._hashi_session_id = default["session_id"]
    update._hashi_session_owner_id = OWNER
    update._hashi_session_surface = "telegram"
    update._hashi_session_channel_key = str(CHAT)

    await runtime_session.sessions_callback(runtime, update, None)

    text, _kwargs = query.last
    header = text.split("<b>" + ui_language.tr("session.card.list") + "</b>")[0]
    assert other["session_id"] in header
    assert default["session_id"] not in header


@pytest.mark.asyncio
async def test_a_tap_cannot_reset_a_busy_backend(tmp_path, monkeypatch):
    """One switch path: the button obeys the same busy guard as the command."""
    runtime, default, other, replies = _seeded(tmp_path)
    resets: list[str] = []

    async def fake_reset(_runtime, *, reason):
        resets.append(reason)
        return reason

    monkeypatch.setattr(runtime_session, "_reset_cli_backend", fake_reset)
    runtime._backend_busy = lambda: True

    await runtime.cmd_sessions(_update(), _context("use", other["session_id"]))
    assert "blocked while a request is running" in replies[-1][0]

    query = _FakeQuery(f"sessions:u:{other['session_id']}")
    await runtime_session.sessions_callback(runtime, _CallbackUpdate(query), None)

    text, _kwargs = query.last
    assert "blocked while a request is running" in text
    assert resets == []
    assert (
        runtime_session.current_session_for_update(runtime, _update())["session_id"]
        == default["session_id"]
    )


@pytest.mark.asyncio
async def test_archived_paging_keeps_the_filter_and_numbers_match_the_command(
    tmp_path, monkeypatch
):
    runtime, _default, other, _replies = _seeded(tmp_path)
    monkeypatch.setattr(ui_language, "current_locale", lambda: "zh-CN")
    # Archive first, then add Sessions: the archived one sorts last, so it lands
    # on the second page and proves the filter survived the page turn.
    runtime.session_store.archive_session(other["session_id"])
    for index in range(7):
        runtime.session_store.create_session(
            owner_id=OWNER, agent_id="arale", title=f"Filler {index}"
        )

    show = _FakeQuery("sessions:a:1")
    await runtime_session.sessions_callback(runtime, _CallbackUpdate(show), None)
    _text, kwargs = show.last
    token = next(
        item for item in _callbacks(kwargs["reply_markup"]) if item.startswith("sessions:pg:")
    )
    # The page button carries the archived filter it was rendered under.
    assert token.endswith(":1")

    page = _FakeQuery(token)
    await runtime_session.sessions_callback(runtime, _CallbackUpdate(page), None)
    text, kwargs = page.last
    # Page two is still the archived view: the archived Session is on it.
    assert "Roadmap review" in text

    active = runtime.session_store.list_sessions(owner_id=OWNER, agent_id="arale")
    numbers = {row["title"]: index for index, row in enumerate(active, start=1)}
    labels = _button_labels(kwargs["reply_markup"])
    # A shown number is the number ``/sessions use <n>`` resolves to.
    for title in ("Filler 1", "Filler 0"):
        matches = [label for label in labels if label.endswith(title)]
        assert matches, (title, labels)
        prefix = matches[0].replace(title, "").strip().lstrip("✓ ").strip()
        assert prefix == f"{numbers[title]}.", (title, prefix)
    # The archived row carries no active number at all.
    archived_labels = [label for label in labels if label.endswith("Roadmap review")]
    assert archived_labels, labels
    assert not any(ch.isdigit() for ch in archived_labels[0]), archived_labels
    # Its state is the catalogue word, never the internal column value.
    assert "已归档" in text
    assert "archived" not in text.casefold()


# ── wording ────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_card_wording_comes_from_the_catalogue(tmp_path, monkeypatch):
    runtime, _default, _other, replies = _seeded(tmp_path)
    monkeypatch.setattr(ui_language, "current_locale", lambda: "zh-CN")

    await runtime.cmd_sessions(_update(), _context())

    text, kwargs = replies[-1]
    assert "会话管理" in text
    assert "会话列表" in text
    assert "Session manager" not in text
    labels = _button_labels(kwargs["reply_markup"])
    assert any("新建" in label for label in labels)
    assert any("归档" in label for label in labels)
    assert not any("Archive" in label for label in labels)
# ── the Session the Workbench card was opened on ─────────────────────────────


def _workbench_metadata(session, *, generation=None, owner=OWNER):
    """What the Workbench command bridge hands a native handler."""
    return {
        "actor_id": ACTOR,
        "instance_id": "HASHI8",
        "session_surface": "workbench",
        "session_channel_key": "default",
        "connection_binding": "bindingabcdefghijk",
        "session_id": session["session_id"],
        "context_generation": int(
            session["context_generation"] if generation is None else generation
        ),
        "owner_id": owner,
    }


async def _workbench_open(runtime, session, *, durable=False):
    from orchestrator.command_interaction_bridge import dispatch_command_interaction

    return await dispatch_command_interaction(
        runtime,
        {
            "version": 1,
            "op": "open",
            "client_id": "clientabcdefghijk",
            "request_id": "requestabcdefghijkl",
            "ui_locale": "en",
            "command": "/sessions",
        },
        {**_workbench_metadata(session), "_durable_command_invocation": durable},
    )


async def _workbench_act(runtime, session, menu, label, *, durable=False):
    from orchestrator.command_interaction_bridge import dispatch_command_interaction

    button = next(
        item for row in menu["rows"] for item in row if label in item["text"]
    )
    return await dispatch_command_interaction(
        runtime,
        {
            "version": 1,
            "op": "act",
            "client_id": "clientabcdefghijk",
            # One tap is one request: reusing an id would replay the first answer.
            "request_id": f"request-{menu['menu_id'][:12]}-{int(menu['revision'])}",
            "ui_locale": "en",
            "menu_id": menu["menu_id"],
            "revision": int(menu["revision"]),
            "button_id": button["button_id"],
        },
        {**_workbench_metadata(session), "_durable_command_invocation": durable},
    )


def _workbench_seeded(tmp_path):
    """Seeded runtime whose replies flow through the bridge's local capture."""
    runtime, default, other, _replies = _seeded(tmp_path)
    runtime._reply_text = FlexibleAgentRuntime._reply_text.__get__(runtime)
    return runtime, default, other


@pytest.mark.asyncio
async def test_the_workbench_card_answers_for_the_session_it_was_opened_on(tmp_path):
    """Viewing a Session is not the same as the shared primary conversation."""
    runtime, default, other = _workbench_seeded(tmp_path)
    runtime.session_store.bind_primary_session(
        owner_id=OWNER, agent_id="arale", session_id=default["session_id"]
    )

    result = await _workbench_open(runtime, other)

    assert result["ok"] is True, result
    message = result["messages"][-1]
    text = message["text"]
    assert other["session_id"] in text
    assert default["session_id"] not in text
    assert f"<b>{other['title']}</b>" in text
    labels = [button["text"] for row in message["command_ui"]["rows"] for button in row]
    selected = [label for label in labels if label.startswith("✓")]
    assert len(selected) == 1, labels
    assert selected[0].endswith(other["title"])


@pytest.mark.asyncio
async def test_workbench_archive_acts_on_the_session_the_user_opened(tmp_path):
    """The confirmation names the viewed Session, and archives exactly that one."""
    runtime, default, other = _workbench_seeded(tmp_path)
    store = runtime.session_store
    store.bind_primary_session(
        owner_id=OWNER, agent_id="arale", session_id=default["session_id"]
    )

    opened = await _workbench_open(runtime, other)
    asked = await _workbench_act(
        runtime, other, opened["messages"][-1]["command_ui"], "Archive"
    )

    confirmation = asked["messages"][-1]
    assert other["title"] in confirmation["text"]
    assert default["title"] not in confirmation["text"]

    confirmed = await _workbench_act(
        runtime, other, confirmation["command_ui"], "Archive it"
    )
    assert confirmed["ok"] is True, confirmed
    assert store.get_session(other["session_id"])["status"] == "archived"
    assert store.get_session(default["session_id"])["status"] == "active"
    stored_cards = [
        message for message in store.messages(other["session_id"], owner_id=OWNER)
        if (message.get("message_context") or {}).get("command_ui")
    ]
    assert len(stored_cards) == 1
    assert stored_cards[0]["text"] == confirmed["messages"][-1]["text"]


@pytest.mark.asyncio
async def test_a_workbench_switch_publishes_the_session_it_moved_to(tmp_path):
    """The page pins an explicit Session; it must learn the one the tap bound."""
    runtime, default, other = _workbench_seeded(tmp_path)
    store = runtime.session_store
    store.bind_primary_session(
        owner_id=OWNER, agent_id="arale", session_id=default["session_id"]
    )

    opened = await _workbench_open(runtime, default, durable=True)
    original = opened["messages"][-1]
    switched = await _workbench_act(
        runtime, default, original["command_ui"], other["title"], durable=True
    )

    assert switched["ok"] is True, switched
    active = store.get_session(other["session_id"])
    assert switched["active_session"] == {
        "session_id": other["session_id"],
        "context_generation": int(active["context_generation"]),
    }
    switched_card = switched["messages"][-1]
    assert switched_card["message_ref"] == original["message_ref"]
    refreshed = await _workbench_act(
        runtime, active, switched_card["command_ui"], "Refresh", durable=True
    )
    assert refreshed["ok"] is True, refreshed
    refreshed_card = refreshed["messages"][-1]
    assert refreshed_card["message_ref"] == original["message_ref"]
    assert other["title"] in refreshed_card["text"]

    asked = await _workbench_act(
        runtime, active, refreshed_card["command_ui"], "Archive", durable=True
    )
    confirmation = asked["messages"][-1]
    assert other["title"] in confirmation["text"]
    origin_cards = [
        message for message in store.messages(default["session_id"], owner_id=OWNER)
        if (message.get("message_context") or {}).get("command_ui")
    ]
    assert len(origin_cards) == 1, origin_cards
    assert origin_cards[0]["text"] == confirmation["text"]
    assert not any(
        (message.get("message_context") or {}).get("command_ui")
        for message in store.messages(other["session_id"], owner_id=OWNER)
    )

    accepted = await _workbench_act(
        runtime, active, confirmation["command_ui"], "Archive it", durable=True
    )
    assert accepted["ok"] is True, accepted
    assert accepted["messages"][-1]["message_ref"] == original["message_ref"]
    assert accepted["active_session"]["session_id"] == default["session_id"]
    assert store.get_session(other["session_id"])["status"] == "archived"
    assert store.get_session(default["session_id"])["status"] == "active"


@pytest.mark.asyncio
async def test_a_workbench_action_that_switches_nothing_publishes_no_binding(tmp_path):
    """Only a real switch may move the page; asking to archive leaves it alone."""
    runtime, default, other = _workbench_seeded(tmp_path)
    runtime.session_store.bind_primary_session(
        owner_id=OWNER, agent_id="arale", session_id=default["session_id"]
    )

    opened = await _workbench_open(runtime, other)
    asked = await _workbench_act(
        runtime, other, opened["messages"][-1]["command_ui"], "Archive"
    )

    assert asked["ok"] is True, asked
    assert "active_session" not in asked


# HASHI-Fingerprint: hfp_99d260c88c484fc7babf06ee1964f1b7
