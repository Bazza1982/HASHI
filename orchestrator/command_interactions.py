"""Bounded command-menu projections (Frontend Connector / Functions).

No Telegram network client, model execution, or configuration writer lives here.
The bridge supplies registered callbacks and an authenticated, canonical binding.
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import re
import secrets
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, Awaitable, Callable, Mapping
from urllib.parse import urlsplit

from orchestrator.steer_command_contract import (
    SteerCommandContractError,
    is_steer_command_line,
)
from orchestrator.sys_command_contract import (
    MAX_SYS_COMMAND_CHARS,
    SysCommandContractError,
    is_sys_command_line,
    validate_command_line_length,
)

VERSION = 1
MAX_TEXT = 65536
MAX_REQUEST_TEXT = MAX_SYS_COMMAND_CHARS + 4096
MAX_BUTTONS = 100
ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{16,96}$")
_UNSET = object()


def _request_text_size(payload: Mapping, encoded: str) -> int:
    """Measure /sys command text logically, without JSON escape inflation."""

    command = payload.get("command")
    if not isinstance(command, str) or not (
        is_sys_command_line(command) or is_steer_command_line(command)
    ):
        return len(encoded)
    encoded_command = json.dumps(command, ensure_ascii=False, allow_nan=False)
    return len(encoded) - len(encoded_command) + len(command) + 2


class InteractionError(Exception):
    def __init__(
        self, code: str, status: int = 409, error_message: str | None = None
    ):
        super().__init__(code)
        self.code, self.status = code, status
        self.error_message = str(error_message or "").strip()

    def result(self):
        return {
            "ok": False,
            "command_ui_version": VERSION,
            "error_code": self.code,
            "error": self.code,
            "http_status": self.status,
            **(
                {"error_message": self.error_message}
                if self.error_message
                else {}
            ),
        }


def validate_operation(payload: Any) -> None:
    """Small public wire validation, shared by API ingress and Worker dispatch."""
    if not isinstance(payload, Mapping) or type(payload.get("version")) is not int or payload["version"] != VERSION:
        raise InteractionError("command_menu_version_unsupported", 400)
    op = payload.get("op")
    if not isinstance(op, str) or op not in {"catalogue", "open", "act", "close"}:
        raise InteractionError("command_menu_operation_invalid", 400)
    for request_field in ("client_id", "request_id"):
        value = payload.get(request_field)
        if not isinstance(value, str) or not ID_PATTERN.fullmatch(value):
            raise InteractionError("command_menu_request_invalid", 400)
    if "ui_locale" in payload and payload["ui_locale"] is not None and (
        not isinstance(payload["ui_locale"], str) or len(payload["ui_locale"]) > 24
    ):
        raise InteractionError("command_menu_request_invalid", 400)
    if "ephemeral" in payload and type(payload["ephemeral"]) is not bool:
        raise InteractionError("command_menu_request_invalid", 400)
    if op in {"act", "close"}:
        if not isinstance(payload.get("menu_id"), str) or not ID_PATTERN.fullmatch(payload["menu_id"]):
            raise InteractionError("command_menu_request_invalid", 400)
        if type(payload.get("revision")) is not int or payload["revision"] < 1:
            raise InteractionError("command_menu_request_invalid", 400)
    if op == "act" and (not isinstance(payload.get("button_id"), str) or not ID_PATTERN.fullmatch(payload["button_id"])):
        raise InteractionError("command_menu_request_invalid", 400)
    if "input_text" in payload and (
        op != "act" or not isinstance(payload["input_text"], str) or len(payload["input_text"]) > 500
    ):
        raise InteractionError("command_menu_input_invalid", 422)
    if "reply_reference" in payload:
        from orchestrator.quoted_reply import normalize_quoted_reply
        try:
            if op != "open":
                raise ValueError("quote is only valid for an open command")
            normalize_quoted_reply(payload["reply_reference"])
        except (ValueError, TypeError):
            raise InteractionError("command_menu_request_invalid", 400) from None
    if op == "open":
        command = payload.get("command")
        if not isinstance(command, str) or not command.lstrip().startswith("/"):
            raise InteractionError("command_menu_command_invalid", 400)
        try:
            validate_command_line_length(command)
        except SysCommandContractError as exc:
            raise InteractionError(
                exc.error_code, 413, exc.error_message
            ) from None
        except SteerCommandContractError as exc:
            raise InteractionError(
                exc.error_code, exc.status, exc.error_message
            ) from None
        except ValueError:
            raise InteractionError("command_menu_command_invalid", 400) from None


def replay_without_actions(result: Mapping[str, Any]) -> dict[str, Any]:
    """Return a saved outcome without reissuing now-stale interaction actions."""

    replay = copy.deepcopy(dict(result))
    replay["replayed"] = True
    messages = replay.get("messages")
    if not isinstance(messages, list):
        return replay
    sanitized = []
    for message in messages:
        if not isinstance(message, Mapping):
            sanitized.append(message)
            continue
        item = dict(message)
        item.pop("command_ui", None)
        presentation = item.get("presentation")
        if isinstance(presentation, Mapping):
            projected = dict(presentation)
            blocks = projected.get("content_blocks")
            if isinstance(blocks, list):
                projected["content_blocks"] = [
                    block
                    for block in blocks
                    if not (
                        isinstance(block, Mapping)
                        and str(block.get("type") or "") == "action"
                    )
                ]
            item["presentation"] = projected
        sanitized.append(item)
    replay["messages"] = sanitized
    replay["refresh_required"] = True
    return replay


@dataclass(frozen=True)
class Binding:
    """Identity must be supplied by an authenticated ingress, never a button."""
    instance: str
    agent: str
    actor: str
    session: str
    context_generation: int
    client: str
    connection: str

    @property
    def owner_scope(self) -> tuple[str, str, str, str, str]:
        """Caller identity that must never change while a card stays open.

        Session and context generation are conversational context, not identity:
        a card that deliberately manages Sessions (the Session manager) keeps
        working across a switch while every one of these fields still matches.
        """
        return (self.instance, self.agent, self.actor, self.client, self.connection)


@dataclass
class Menu:
    id: str
    message_id: int
    binding: Binding
    command: str
    expires: float
    expires_at: float
    revision: int = 1
    text: str = ""
    parse_mode: str = "HTML"
    rows: list = field(default_factory=list)
    actions: dict = field(default_factory=dict)
    closed: bool = False
    presentation_message_id: str | None = None
    presentation_session_id: str | None = None
    # Only the Session manager sets this: its own buttons switch the Session
    # and generation a menu is otherwise pinned to, and the card must survive
    # that switch instead of expiring mid-use.
    rebindable: bool = False


def safe_url(value: Any) -> str | None:
    if not isinstance(value, str) or len(value) > 4096 or any(ord(c) < 32 for c in value):
        return None
    try:
        parts = urlsplit(value)
        if parts.scheme not in {"https", "http"} or not parts.netloc or parts.username or parts.password:
            return None
        return value
    except ValueError:
        return None


def markup_rows(value: Any) -> list:
    """Accept public to_dict() or a JSON mapping; never parse repr()/eval()."""
    if value is None:
        return []
    if hasattr(value, "to_dict"):
        value = value.to_dict()
    if not isinstance(value, Mapping) or "inline_keyboard" not in value:
        raise InteractionError("command_menu_markup_unsupported", 422)
    rows = value["inline_keyboard"]
    if not isinstance(rows, (list, tuple)) or len(rows) > MAX_BUTTONS:
        raise InteractionError("command_menu_markup_invalid", 422)
    total = 0
    output = []
    for row in rows:
        if not isinstance(row, (list, tuple)):
            raise InteractionError("command_menu_markup_invalid", 422)
        total += len(row)
        if total > MAX_BUTTONS:
            raise InteractionError("command_menu_too_large", 422)
        output.append(list(row))
    return output


REBINDABLE_MENU_COMMANDS = frozenset({"sessions"})


def mark_rebindable(message: Any) -> None:
    """Opt one rendered card into surviving an in-place Session switch.

    Only the Session manager asks for this: its buttons change the very
    Session and context generation a menu is otherwise pinned to. Every
    identity field of the binding is still enforced on every later click, so a
    card can never be driven by a different caller. Non-capture transports
    (real Telegram messages) have no menu and are left untouched.
    """
    menu = getattr(message, "menu", None)
    if isinstance(menu, Menu) and menu.command in REBINDABLE_MENU_COMMANDS:
        menu.rebindable = True


class MenuStore:
    def __init__(self, *, ttl: float = 900, max_menus: int = 128,
                 max_requests: int = 2048, clock=time.monotonic, wall_clock=time.time):
        self.ttl, self.max_menus, self.max_requests = ttl, max_menus, max_requests
        self.clock, self.wall_clock = clock, wall_clock
        self.menus: OrderedDict[str, Menu] = OrderedDict()
        self.requests: OrderedDict[tuple, tuple] = OrderedDict()
        self.lock = asyncio.Lock()
        self._sequence = 0

    def prune(self):
        now = self.clock()
        for key, menu in list(self.menus.items()):
            if menu.expires <= now:
                del self.menus[key]
        for key, (_, _, expires) in list(self.requests.items()):
            if expires <= now:
                del self.requests[key]

    def create(self, binding: Binding, command: str) -> Menu:
        self.prune()
        if len(self.menus) >= self.max_menus:
            # Only disposable closed cards may be evicted early.
            victim = next((k for k, m in self.menus.items() if m.closed), None)
            if victim is None:
                raise InteractionError("command_menu_capacity", 429)
            del self.menus[victim]
        self._sequence += 1
        menu = Menu(secrets.token_urlsafe(24), -self._sequence, binding, command,
                    self.clock() + self.ttl, self.wall_clock() + self.ttl)
        self.menus[menu.id] = menu
        return menu

    def require(self, menu_id: str, binding: Binding, revision: Any = _UNSET) -> Menu:
        self.prune()
        if not isinstance(menu_id, str) or not ID_PATTERN.fullmatch(menu_id):
            raise InteractionError("command_menu_expired")
        menu = self.menus.get(menu_id)
        if menu is None:
            raise InteractionError("command_menu_expired")
        if menu.binding != binding:
            if not menu.rebindable or menu.binding.owner_scope != binding.owner_scope:
                raise InteractionError("command_menu_expired")
            # Adopt the caller's current Session/generation so the refreshed
            # card keeps working after the Session it manages.
            menu.binding = binding
        if revision is not _UNSET and (type(revision) is not int or menu.revision != revision):
            raise InteractionError("command_menu_stale")
        return menu

    def invalidate(self, binding: Binding) -> list[Menu]:
        changed = []
        for menu in self.menus.values():
            if menu.binding == binding and not menu.closed:
                menu.revision += 1
                menu.actions.clear()
                menu.closed = True
                changed.append(menu)
        return changed

    async def once(self, binding: Binding, request_id: str, payload: Mapping,
                   perform: Callable[[], Awaitable[dict]]) -> dict:
        if not isinstance(request_id, str) or not ID_PATTERN.fullmatch(request_id):
            raise InteractionError("command_menu_request_invalid", 400)
        try:
            encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise InteractionError("command_menu_request_invalid", 400) from exc
        if _request_text_size(payload, encoded) > MAX_REQUEST_TEXT:
            raise InteractionError("command_menu_request_too_large", 413)
        digest = hashlib.sha256(encoded.encode()).hexdigest()
        key = (binding, request_id)
        # All local menu writes for an Agent are serialized. The normal command
        # executor retains its existing independent local-admin lock.
        async with self.lock:
            self.prune()
            if key in self.requests:
                prior_digest, result, _ = self.requests[key]
                if prior_digest != digest:
                    raise InteractionError("command_menu_request_conflict")
                return replay_without_actions(result)
            if len(self.requests) >= self.max_requests:
                raise InteractionError("command_menu_request_capacity", 429)
            uncertain = InteractionError("command_menu_outcome_unknown").result()
            # Reserve BEFORE awaiting a handler, even when it later raises or is
            # cancelled. A duplicate must never execute an uncertain operation.
            self.requests[key] = (digest, uncertain, self.clock() + self.ttl)
            try:
                result = await perform()
                json.dumps(result, allow_nan=False)  # Validate the public boundary.
            except InteractionError as exc:
                result = exc.result()
            except BaseException:
                # No exception strings/credentials or private callback payloads in UI.
                raise
            self.requests[key] = (digest, copy.deepcopy(result), self.clock() + self.ttl)
            return result

    def render(self, menu: Menu) -> dict:
        return {"version": VERSION, "menu_id": menu.id, "revision": menu.revision,
                "expires_at": int(menu.expires_at * 1000), "closed": menu.closed,
                "rows": copy.deepcopy(menu.rows) if not menu.closed else []}

    def message(self, menu: Menu, *, deleted: bool = False) -> dict:
        parse_mode = str(menu.parse_mode or "").strip().casefold()
        rendered = self.render(menu)
        return {
            "message_ref": "command-ui:" + menu.id,
            "channel": "command-ui",
            "op": "delete" if deleted else "upsert",
            "text": menu.text,
            "meta": {"parse_mode": menu.parse_mode},
            "command_ui": rendered,
            "presentation": command_menu_presentation(
                menu.text, "telegram-html" if parse_mode == "html" else
                "markdown" if parse_mode.startswith("markdown") else "plain-text",
                rendered, deleted=deleted,
            ),
        }


def command_menu_presentation(text, content_format, menu, *, deleted=False):
    """One typed renderer for capture and legacy stored-menu updates."""
    from orchestrator.frontend_contracts import normalize_content_blocks
    from orchestrator.frontend_projection import transport_text_component

    blocks = [transport_text_component(text, content_format)]
    rows = [] if menu.get("closed") or deleted else menu.get("rows") or []
    for row_index, row in enumerate(rows):
        for column_index, button in enumerate(row):
            if not isinstance(button, Mapping) or bool(button.get("disabled")):
                continue
            action_id = str(button.get("button_id") or "").strip()
            payload = {}
            url = safe_url(button.get("url"))
            if not action_id and url:
                material = f"{menu.get('menu_id', '')}\0{row_index}\0{column_index}\0{url}"
                action_id = "link_" + hashlib.sha256(material.encode("utf-8")).hexdigest()[:24]
                payload["url"] = url
            if action_id:
                blocks.append({"type": "action", "action_id": action_id,
                               "label": str(button.get("text") or "Action"),
                               "style": "primary", "payload": payload})
    return {"interface_kind": "display", "semantic_kind": "command_result",
            "content_blocks": normalize_content_blocks(blocks)}


class Capture:
    """A narrow Telegram-compatible reply/edit projection, scoped to one request."""
    def __init__(self, store: MenuStore, binding: Binding, command: str,
                 resolve_callback: Callable[[str], tuple | None], *,
                 persist_menu: Callable[[Menu], None] | None = None):
        self.store, self.binding, self.command = store, binding, command
        self.resolve_callback = resolve_callback
        self.persist_menu = persist_menu
        self.active = True
        self.messages: list[dict] = []
        self.notifications: list[dict] = []
        self.chat_id: int | str = 0
        self._owned: dict[int, Menu] = {}
        # The Session a deliberate switch bound during this request. A frontend
        # that pins an explicit Session (Workbench) must be told the new one,
        # otherwise it keeps asking about the one the user has left.
        self.session_binding: dict[str, Any] | None = None

    def _ensure(self):
        if not self.active:
            raise InteractionError("command_menu_capture_closed")

    def _record(self, menu: Menu, *, deleted=False):
        item = self.store.message(menu, deleted=deleted)
        self.messages[:] = [m for m in self.messages if m["message_ref"] != item["message_ref"]]
        self.messages.append(item)
        if menu.presentation_message_id and self.persist_menu is not None:
            self.persist_menu(menu)

    def attach(self, menu: Menu):
        self._owned[menu.message_id] = menu
        return CapturedMessage(self, menu)

    def _set(self, menu: Menu, text: str, parse_mode: str | None, markup: Any):
        self._ensure()
        if not isinstance(text, str) or len(text) > MAX_TEXT:
            raise InteractionError("command_menu_text_invalid", 422)
        rows = []
        actions = {}
        for row in markup_rows(markup):
            buttons = []
            for button in row:
                if hasattr(button, "to_dict"):
                    button = button.to_dict()
                if not isinstance(button, Mapping):
                    raise InteractionError("command_menu_button_invalid", 422)
                label = str(button.get("text") or "")[:256]
                if not label:
                    raise InteractionError("command_menu_button_invalid", 422)
                item = {"text": label, "disabled": True, "reason": "unsupported"}
                callback = button.get("callback_data")
                url = safe_url(button.get("url"))
                # Telegram specialty buttons are visible but never reinterpreted.
                special = any(button.get(k) is not None for k in (
                    "web_app", "login_url", "switch_inline_query", "switch_inline_query_current_chat",
                    "switch_inline_query_chosen_chat", "callback_game", "pay", "copy_text"))
                if str(callback or "").startswith("getfile:") and button.get("hashi_disabled_reason"):
                    item["reason"] = str(button["hashi_disabled_reason"])[:256]
                    # No action token is issued for an unavailable file.
                elif not special and isinstance(callback, str) and not button.get("url"):
                    if 0 < len(callback.encode("utf-8")) <= 64:
                        resolved = self.resolve_callback(callback)
                        if resolved:
                            # ``token_urlsafe`` may begin with ``-`` or ``_``.
                            # Prefix issued IDs so they always satisfy the
                            # connector-neutral action token contract.
                            key = "act_" + secrets.token_urlsafe(18)
                            # Raw callback data stays server-side.
                            actions[key] = (callback, resolved[0])
                            item = {"text": label, "button_id": key, "disabled": False}
                            field=button.get("hashi_text_input")
                            if isinstance(field, Mapping) and callback.startswith(("voice:manual:save","call:manualsave:","getfile:path:")):
                                item["text_input"]={"label":str(field.get("label",""))[:100],
                                    "value":str(field.get("value",""))[:500],"max_length":500}
                        else:
                            item["reason"] = "callback_unavailable"
                elif not special and url and callback is None:
                    item = {"text": label, "url": url, "disabled": False}
                buttons.append(item)
            if buttons:
                rows.append(buttons)
        menu.text, menu.parse_mode = text, str(parse_mode or "")
        menu.rows, menu.actions = rows, actions
        menu.closed = not bool(rows)
        self._record(menu)

    async def capture_reply(self, text: str, **kwargs):
        return await self.capture_send(self.chat_id, text, **kwargs)

    async def capture_send(self, chat_id: int | str, text: str, **kwargs):
        self._ensure()
        # The local output channel may not silently redirect a cross-chat send.
        if str(chat_id) != str(self.chat_id):
            raise InteractionError("command_menu_cross_chat_unsupported", 422)
        menu = self.store.create(self.binding, self.command)
        self._owned[menu.message_id] = menu
        try:
            self._set(menu, text, kwargs.get("parse_mode"), kwargs.get("reply_markup"))
        except BaseException:
            self.store.menus.pop(menu.id, None)
            raise
        return CapturedMessage(self, menu)

    def record_session_binding(self, *, session_id: str, context_generation: int) -> None:
        """Remember the Session this request deliberately bound.

        Structured, not textual: the frontend follows a binding the server
        itself performed, and never has to parse rendered card copy.
        """
        self.session_binding = {
            "session_id": str(session_id),
            "context_generation": int(context_generation),
        }

    def result(self, **extra):
        return {"ok": True, "command_ui_version": VERSION, "messages": self.messages,
                "notifications": self.notifications,
                **({"active_session": dict(self.session_binding)}
                   if self.session_binding else {}),
                **extra}


class CapturedMessage:
    def __init__(self, capture: Capture, menu: Menu):
        self.capture, self.menu = capture, menu
        self.message_id = menu.message_id
        self.chat_id = capture.chat_id
        self.chat = SimpleNamespace(id=self.chat_id, type="private")
        self.from_user = SimpleNamespace(id=0, is_bot=True)

    @property
    def text(self):
        return self.menu.text

    @property
    def text_html(self):
        return self.menu.text

    @property
    def _hashi_transport_message_id(self):
        """Stable identity shared by the direct response and Session projection."""
        return "command-ui:" + self.menu.id

    @property
    def _hashi_message_context(self):
        projected = self.capture.store.message(self.menu)
        return {
            "command_ui": projected["command_ui"],
            "frontend_presentation": projected["presentation"],
        }

    def _hashi_bind_presentation_message(self, record: Mapping[str, Any] | None):
        message_id = str((record or {}).get("message_id") or "").strip()
        if message_id and self.menu.presentation_message_id is None:
            self.menu.presentation_message_id = message_id
            self.menu.presentation_session_id = str(
                (record or {}).get("session_id") or self.capture.binding.session
            )

    async def reply_text(self, text, **kwargs):
        return await self.capture.capture_send(self.chat_id, text, **kwargs)

    async def edit_text(self, text, *, parse_mode=None, reply_markup=None, **kwargs):
        self.capture._set(self.menu, text, parse_mode, reply_markup)
        return self

    async def edit_reply_markup(self, reply_markup=None, **kwargs):
        self.capture._set(self.menu, self.menu.text, self.menu.parse_mode, reply_markup)
        return self

    async def delete(self, **kwargs):
        self.capture._ensure()
        self.menu.actions.clear()
        self.menu.closed = True
        self.capture._record(self.menu, deleted=True)
        return True


class CapturedQuery:
    def __init__(self, capture: Capture, menu: Menu, data: str, actor_id: int):
        self.capture = capture
        self.data = data
        self.id = secrets.token_urlsafe(18)
        self.from_user = SimpleNamespace(id=actor_id, is_bot=False)
        self.message = capture.attach(menu)
        self.chat_instance = capture.binding.session
        self.inline_message_id = None

    async def answer(self, text=None, show_alert=False, **kwargs):
        self.capture._ensure()
        if text:
            self.capture.notifications.append({"text": str(text)[:4096], "alert": bool(show_alert)})
        return True

    async def edit_message_text(self, text, **kwargs):
        return await self.message.edit_text(text, **kwargs)

    async def edit_message_reply_markup(self, reply_markup=None, **kwargs):
        return await self.message.edit_reply_markup(reply_markup=reply_markup, **kwargs)

    async def delete_message(self, **kwargs):
        return await self.message.delete(**kwargs)


def _disable_action_rows(menu: Menu, reason: str) -> None:
    """Fence callback actions without making the visible card disappear."""

    rows = []
    for row in menu.rows:
        projected = []
        for button in row:
            item = copy.deepcopy(button)
            if item.get("button_id"):
                item["disabled"] = True
                item["reason"] = reason
            projected.append(item)
        if projected:
            rows.append(projected)
    menu.rows = rows
    menu.actions.clear()
    menu.closed = False


async def perform_action(store: MenuStore, binding: Binding, payload: Mapping,
                         capture: Capture, *, actor_id: int,
                         authorize: Callable[[str], bool],
                         invoke: Callable[[tuple, CapturedQuery], Awaitable[Any]]) -> dict:
    """Called inside once(); reserve the revision before invoking any callback."""
    menu = store.require(payload.get("menu_id"), binding, payload.get("revision"))
    if menu.closed:
        raise InteractionError("command_menu_closed")
    if not authorize(menu.command):
        raise InteractionError("command_menu_forbidden", 403)
    action = menu.actions.get(payload.get("button_id"))
    if action is None:
        raise InteractionError("command_menu_button_invalid", 400)
    data, fingerprint = action
    field=next((item.get("text_input") for row in menu.rows for item in row
        if item.get("button_id")==payload.get("button_id")), None)
    input_text=payload.get("input_text")
    if field is not None:
        if not isinstance(input_text,str) or not input_text.strip() or len(input_text)>500:
            raise InteractionError("command_menu_input_invalid",422)
    elif input_text is not None:
        raise InteractionError("command_menu_input_invalid",422)
    resolved = capture.resolve_callback(data)
    if not resolved or resolved[0] != fingerprint:
        raise InteractionError("command_menu_handler_changed")
    capture.command = menu.command
    menu.revision += 1
    _disable_action_rows(menu, "processing")
    capture._record(menu)
    query = CapturedQuery(capture, menu, data, actor_id)
    query.input_text=input_text
    try:
        handler_result = await invoke(resolved, query)
    except BaseException:
        _disable_action_rows(menu, "outcome_unknown")
        capture._record(menu)
        raise
    extra = {}
    if isinstance(handler_result, Mapping):
        extra["result"] = copy.deepcopy(dict(handler_result))
    return capture.result(**extra)
# HASHI-Fingerprint: hfp_2abd4f5d52014ff4bdabdf2bbd30e4e5
