"""``/hashibackup`` - pack this instance's settings and memory into one ZIP.

Five usages, nothing else:

* ``/hashibackup`` - the menu: what would be packed, and one-tap buttons to
  build the package, set a password, list packages, or restore one.
* ``/hashibackup pswd <password>`` (also ``password``) - build an encrypted
  package.  The value is accepted because the command is documented that way,
  but it is redacted in the slash-command audit and the invoking Telegram
  message is deleted; the menu path exists so nobody has to type it.
* ``/hashibackup plain`` - build a package without a password.
* ``/hashibackup list`` - the packages this instance already holds.
* ``/hashibackup restore <name|number> [pswd <password>]`` - restore one.

The packing rules, the ZIP writer and the all-or-nothing restore live in
:mod:`orchestrator.hashibackup` and :mod:`orchestrator.hashibackup_zip`; this
module only turns them into a card, buttons and a prompt.

A password typed into a chat is a password in a chat.  So the button path asks
for it in the one place each surface can keep it local - an inline text input on
the Workbench menu, and a forced reply on Telegram, whose message is deleted as
soon as it has been read - exactly the shape ``/remote token set`` uses.
"""

from __future__ import annotations

import html
import re
import time
from pathlib import Path
from typing import Any

from telegram import ForceReply, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest

from orchestrator import hashibackup, ui_language
from orchestrator.command_registry import RuntimeCallback, RuntimeCommand
from orchestrator.command_ui import card_title

PROMPT_TTL_SECONDS = 300
PENDING_ATTRIBUTE = "_hashibackup_pending"
CANCEL_WORDS = frozenset({"cancel", "取消", "取消备份"})
MAX_MENU_PACKAGES = 6

_ERROR_KEYS = {
    "hashibackup_missing": "hashibackup.error.missing",
    "hashibackup_encrypted": "hashibackup.error.encrypted",
    "hashibackup_password": "hashibackup.error.password",
    "hashibackup_empty_password": "hashibackup.error.empty_password",
    "hashibackup_format": "hashibackup.error.format",
    "hashibackup_version_newer": "hashibackup.error.version_newer",
    "hashibackup_package_invalid": "hashibackup.error.package_invalid",
    "hashibackup_restore_failed": "hashibackup.error.restore_failed",
    "hashibackup_restore_locked": "hashibackup.error.restore_locked",
    "hashibackup_restore_partial": "hashibackup.error.restore_partial",
    "hashibackup_restore_conflict": "hashibackup.error.restore_conflict",
    "hashibackup_restore_durability": "hashibackup.error.restore_durability",
    "hashibackup_write_failed": "hashibackup.error.write_failed",
    "hashibackup_empty": "hashibackup.error.empty",
    "hashibackup_unreadable": "hashibackup.error.unreadable",
    "hashibackup_no_instance": "hashibackup.error.no_instance",
}


def _tr(key: str, **values: Any) -> str:
    return ui_language.tr("hashibackup." + key, **values)


def _error_text(error: hashibackup.BackupError) -> str:
    key = _ERROR_KEYS.get(error.code)
    text = ui_language.tr(key, detail=error.message) if key else ""
    if not text or text == key:
        text = _tr("error.generic", detail=error.message)
    return html.escape(text)


def _authorized(runtime: Any, update: Any) -> bool:
    checker = getattr(runtime, "_is_authorized_user", None)
    if not callable(checker):
        return True
    user_id = getattr(getattr(update, "effective_user", None), "id", None)
    try:
        return bool(checker(user_id))
    except Exception:  # pragma: no cover - a broken policy fails closed
        return False


def _bridge_home(runtime: Any) -> Path | None:
    raw = str(getattr(getattr(runtime, "global_config", None), "bridge_home", "") or "")
    return Path(raw) if raw else None


def _code_root(runtime: Any) -> Path | None:
    raw = str(getattr(getattr(runtime, "global_config", None), "project_root", "") or "")
    return Path(raw) if raw else None


def _surface(update: Any) -> str:
    surface = str(getattr(update, "_hashi_session_surface", None) or "").strip().casefold()
    return surface or "telegram"


def _supports_text_input(update: Any) -> bool:
    """The Workbench menu can carry a value; a Telegram button cannot."""

    return _surface(update) in {"workbench", "backend_api", "web"}


async def _reply(runtime: Any, update: Any, text: str, *, reply_markup: Any = None) -> Any:
    if reply_markup is None:
        return await runtime._reply_text(update, text, parse_mode="HTML")
    return await runtime._reply_text(update, text, parse_mode="HTML", reply_markup=reply_markup)


def _now() -> float:
    return time.time()


def _clear_pending(runtime: Any) -> None:
    if hasattr(runtime, PENDING_ATTRIBUTE):
        try:
            delattr(runtime, PENDING_ATTRIBUTE)
        except AttributeError:  # pragma: no cover
            pass


# --------------------------------------------------------------------------- #
# Cards
# --------------------------------------------------------------------------- #


def _summary_lines(home: Path) -> list[str]:
    try:
        collection = hashibackup.collect(home)
    except hashibackup.BackupError as error:
        return ["", html.escape(_error_text(error))]
    lines = [
        "",
        _tr(
            "preview",
            agents=f"<code>{len(collection.agents)}</code>",
            files=f"<code>{len(collection.items)}</code>",
            size=f"<code>{html.escape(hashibackup.human_size(collection.total_bytes))}</code>",
        ),
        _tr("scope"),
    ]
    if collection.skipped:
        lines.append(
            _tr("preview_skipped", count=f"<code>{len(collection.skipped)}</code>")
        )
    return lines


def _password_input_button(callback_data: str) -> InlineKeyboardButton:
    """A button that also collects the value, on surfaces that can collect one."""

    return InlineKeyboardButton(
        _tr("button.enter_password"),
        callback_data=callback_data,
        api_kwargs={
            "hashi_text_input": {
                "label": _tr("input.password"),
                "value": "",
                "max_length": 200,
            }
        },
    )


def menu_markup(update: Any) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(_tr("button.build"), callback_data="hashibackup:build"),
            (
                _password_input_button("hashibackup:pswd")
                if _supports_text_input(update)
                else InlineKeyboardButton(
                    _tr("button.pswd"), callback_data="hashibackup:pswd"
                )
            ),
        ],
        [
            InlineKeyboardButton(_tr("button.list"), callback_data="hashibackup:list"),
            InlineKeyboardButton(_tr("button.help"), callback_data="hashibackup:help"),
        ],
    ]
    return InlineKeyboardMarkup(rows)


def _menu_text(home: Path | None) -> str:
    lines = [card_title("🗄️", "Hashibackup"), _tr("menu_intro")]
    if home is None:
        lines.append(_tr("error.no_instance"))
    else:
        lines.extend(_summary_lines(home))
    lines.extend(["", _tr("menu_hint")])
    return "\n".join(lines)


def _packages_markup(home: Path) -> tuple[str, InlineKeyboardMarkup | None]:
    packages = hashibackup.list_packages(home, limit=MAX_MENU_PACKAGES)
    lines = [card_title("🗄️", "Hashibackup"), _tr("packages_title")]
    if not packages:
        lines.append(_tr("packages_empty"))
        return "\n".join(lines), None
    rows: list[list[InlineKeyboardButton]] = []
    for index, row in enumerate(packages):
        badge = _tr("badge.encrypted") if row.get("encrypted") else ""
        label = f"{index + 1}. {row['name']}"[:60]
        if badge:
            label = f"{label} {badge}"
        lines.append(
            "<code>"
            + html.escape(f"{index + 1}. {row['name']} · {hashibackup.human_size(row['bytes'])}")
            + "</code>"
        )
        detail = ""
        if row.get("agents") is not None:
            detail = _tr(
                "package_row",
                agents=f"<code>{row['agents']}</code>",
                instance=html.escape(str(row.get("instance_id") or "—")),
            )
            lines.append("   " + detail)
        if row.get("broken"):
            lines.append("   " + _tr("package_broken"))
        rows.append(
            [
                InlineKeyboardButton(
                    _tr("button.restore") + f" {index + 1}",
                    callback_data=f"hashibackup:pick:{index}",
                )
            ]
        )
    rows.append([InlineKeyboardButton(_tr("button.cancel"), callback_data="hashibackup:menu")])
    lines.extend(["", _tr("packages_hint")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def _restore_report_text(report: dict[str, Any]) -> str:
    lines = [
        card_title("🗄️", "Hashibackup"),
        _tr(
            "restored",
            files=f"<code>{report.get('files', 0)}</code>",
            agents=f"<code>{len(report.get('agents') or [])}</code>",
        ),
        "<code>" + html.escape(str(report.get("package") or "")) + "</code>",
    ]
    for agent in report.get("agents") or []:
        status = _tr("agent_status." + str(agent.get("config") or "updated"))
        lines.append(
            f"• <b>{html.escape(str(agent.get('name') or ''))}</b> · "
            + _tr("agent_row", files=f"<code>{agent.get('files', 0)}</code>", status=status)
        )
    for note in report.get("notes") or []:
        lines.append("• " + html.escape(str(note)))
    lines.extend(["", _tr("restore_next")])
    return "\n".join(lines)


def _built_text(report: dict[str, Any]) -> str:
    lines = [
        card_title("🗄️", "Hashibackup"),
        _tr(
            "built",
            size=f"<code>{html.escape(hashibackup.human_size(report['bytes']))}</code>",
            agents=f"<code>{len(report.get('agents') or [])}</code>",
            files=f"<code>{report['counts']['files']}</code>",
        ),
        _tr("built_encryption." + ("on" if report["encrypted"] else "off")),
        "<code>" + html.escape(str(report["path"])) + "</code>",
    ]
    if report.get("skipped"):
        lines.append(_tr("built_skipped", count=f"<code>{len(report['skipped'])}</code>"))
    lines.extend(["", _tr("built_next")])
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Actions
# --------------------------------------------------------------------------- #


async def _deliver_package(runtime: Any, update: Any, report: dict[str, Any]) -> None:
    """Attach the package when the surface is Telegram; never fail the build."""

    path = Path(str(report.get("path") or ""))
    chat_id = getattr(getattr(update, "effective_chat", None), "id", None)
    bot = getattr(getattr(runtime, "app", None), "bot", None)
    if bot is None or not isinstance(chat_id, int) or not path.is_file():
        return
    try:
        with open(path, "rb") as handle:
            await bot.send_document(
                chat_id,
                document=handle,
                filename=path.name,
                caption=_tr("delivered_caption"),
            )
    except Exception:  # pragma: no cover - delivery is a bonus, not the receipt
        return


async def _build_package(
    runtime: Any,
    update: Any,
    *,
    password: str | None = None,
    query: Any = None,
) -> dict[str, Any]:
    home = _bridge_home(runtime)
    if home is None:
        await _reply(runtime, update, html.escape(_tr("error.no_instance")))
        return {"ok": False, "error_code": "hashibackup_no_instance"}
    try:
        report = hashibackup.build_package(
            home, password=password, code_root=_code_root(runtime)
        )
    except hashibackup.BackupError as error:
        text = _error_text(error)
        if query is not None:
            await query.answer(text[:190], show_alert=True)
            return {"ok": False, "error_code": error.code}
        await _reply(runtime, update, text)
        return {"ok": False, "error_code": error.code}

    text = _built_text(report)
    if query is not None:
        await query.answer()
        try:
            await query.edit_message_text(
                text, parse_mode="HTML", reply_markup=menu_markup(update)
            )
        except BadRequest as exc:  # pragma: no cover - identical card
            if "message is not modified" not in str(exc).casefold():
                raise
    else:
        await _reply(runtime, update, text, reply_markup=menu_markup(update))
    await _deliver_package(runtime, update, report)
    return {"ok": True, "command": "hashibackup", **report}


async def _restore(
    runtime: Any,
    update: Any,
    name: str,
    *,
    password: str | None = None,
    query: Any = None,
) -> dict[str, Any]:
    home = _bridge_home(runtime)
    if home is None:
        await _reply(runtime, update, html.escape(_tr("error.no_instance")))
        return {"ok": False, "error_code": "hashibackup_no_instance"}
    package = _resolve_package(home, name)
    if package is None:
        text = html.escape(_tr("error.missing", detail=str(name)))
        if query is not None:
            await query.answer(text[:190], show_alert=True)
            return {"ok": False, "error_code": "hashibackup_missing"}
        await _reply(runtime, update, text)
        return {"ok": False, "error_code": "hashibackup_missing"}
    try:
        report = hashibackup.restore_package(home, package, password=password)
    except hashibackup.BackupError as error:
        if error.code == "hashibackup_encrypted" and password is None:
            # Not an error: the package simply needs the password the person
            # already knows.  Ask for it through the surface's own input.
            if query is not None and _supports_text_input(update):
                await query.answer()
                await _edit(
                    query,
                    update,
                    html.escape(_tr("password_prompt", name=package.name)),
                    InlineKeyboardMarkup(
                        [[_password_input_button(f"hashibackup:pick:{_index_of(home, package)}")]]
                    ),
                )
                return {"ok": False, "error_code": error.code, "needs_password": True}
            await _start_password_prompt(
                runtime, update, action="restore", package=str(package)
            )
            return {"ok": False, "error_code": error.code, "needs_password": True}
        text = _error_text(error)
        if query is not None:
            await query.answer(text[:190], show_alert=True)
            return {"ok": False, "error_code": error.code}
        await _reply(runtime, update, text)
        return {"ok": False, "error_code": error.code}

    text = _restore_report_text(report)
    if query is not None:
        await query.answer()
        try:
            await query.edit_message_text(
                text, parse_mode="HTML", reply_markup=menu_markup(update)
            )
        except BadRequest as exc:  # pragma: no cover
            if "message is not modified" not in str(exc).casefold():
                raise
    else:
        await _reply(runtime, update, text, reply_markup=menu_markup(update))
    return {"ok": True, "command": "hashibackup", "restore": report}


def _index_of(home: Path, package: Path) -> int:
    for index, row in enumerate(hashibackup.list_packages(home, limit=MAX_MENU_PACKAGES)):
        if row["name"] == package.name:
            return index
    return 0


def _resolve_package(home: Path, name: str) -> Path | None:
    text = str(name or "").strip().strip("<>'\"")
    if not text:
        return None
    directory = hashibackup.backup_dir(home)
    direct = Path(text)
    if direct.is_file():
        return direct
    if directory.is_dir():
        candidate = directory / Path(text).name
        if candidate.is_file():
            return candidate
    if text.isdigit():
        rows = hashibackup.list_packages(home, limit=MAX_MENU_PACKAGES)
        index = int(text) - 1
        if 0 <= index < len(rows):
            return Path(rows[index]["path"])
    return None


async def _start_password_prompt(
    runtime: Any,
    update: Any,
    *,
    action: str,
    package: str = "",
) -> None:
    """Ask for the password in a forced reply and remember why we asked."""

    prompt = await runtime._reply_text(
        update,
        _tr("password_prompt" if action == "restore" else "password_prompt_build"),
        parse_mode="HTML",
        reply_markup=ForceReply(
            selective=True,
            input_field_placeholder=_tr("password_placeholder"),
        ),
    )
    prompt_id = getattr(prompt, "message_id", None)
    if prompt_id is None:
        await runtime._reply_text(update, _tr("error.prompt_unavailable"))
        return
    setattr(
        runtime,
        PENDING_ATTRIBUTE,
        {
            "prompt_message_id": prompt_id,
            "user_id": getattr(getattr(update, "effective_user", None), "id", None),
            "chat_id": getattr(getattr(update, "effective_chat", None), "id", None),
            "action": action,
            "package": package,
            "expires_at": _now() + PROMPT_TTL_SECONDS,
        },
    )


def is_pending_prompt_reply(runtime: Any, update: Any) -> bool:
    """Identity check only: never consumes, clears or deletes anything."""

    pending = getattr(runtime, PENDING_ATTRIBUTE, None)
    if not isinstance(pending, dict):
        return False
    message = getattr(update, "message", None)
    if message is None:
        return False
    reply_to = getattr(message, "reply_to_message", None)
    if getattr(reply_to, "message_id", None) != pending.get("prompt_message_id"):
        return False
    user_id = getattr(getattr(update, "effective_user", None), "id", None)
    if pending.get("user_id") is not None and user_id != pending.get("user_id"):
        return False
    chat_id = getattr(getattr(update, "effective_chat", None), "id", None)
    if pending.get("chat_id") is not None and chat_id != pending.get("chat_id"):
        return False
    return True


async def handle_pending_reply(runtime: Any, update: Any) -> bool:
    """Consume the reply to a password prompt. Returns True when handled.

    Runs before history, queue or Agent dispatch, so a password never becomes a
    chat message or an Agent task.
    """

    if not is_pending_prompt_reply(runtime, update):
        return False
    pending = getattr(runtime, PENDING_ATTRIBUTE, None) or {}
    message = getattr(update, "message", None)
    if float(pending.get("expires_at") or 0) < _now():
        _clear_pending(runtime)
        await runtime._reply_text(update, _tr("password_expired"))
        return True

    text = str(getattr(message, "text", "") or "").strip()
    action = str(pending.get("action") or "build")
    package = str(pending.get("package") or "")
    _clear_pending(runtime)
    try:
        await message.delete()
    except Exception:  # pragma: no cover - best effort, never a blocker
        pass

    if not text or text.casefold() in CANCEL_WORDS:
        await runtime._reply_text(update, _tr("cancelled"))
        return True

    if action == "restore":
        await _restore(runtime, update, package, password=text)
    else:
        await _build_package(runtime, update, password=text)
    return True


# --------------------------------------------------------------------------- #
# Entry points
# --------------------------------------------------------------------------- #


def _raw_arguments(update: Any, context: Any) -> str:
    message = getattr(update, "effective_message", None) or getattr(update, "message", None)
    raw = str(getattr(message, "text", "") or "").strip()
    if raw.startswith("/hashibackup"):
        parts = raw.split(maxsplit=1)
        return parts[1].strip() if len(parts) == 2 else ""
    return " ".join(str(arg) for arg in (getattr(context, "args", None) or [])).strip()


_PASSWORD_MARKER = re.compile(r"(?i)^(.*?)\s+(?:pswd|password)(?:\s+(.*))?$")


def _parse_request(body: str) -> tuple[str, str, str | None]:
    """Split one command line into ``(verb, target, password)``.

    ``/hashibackup pswd a b``       -> ("build", "", "a b")
    ``/hashibackup restore x``      -> ("restore", "x", None)
    ``/hashibackup restore x pswd p`` -> ("restore", "x", "p")
    ``/hashibackup restore x pswd`` -> ("restore", "x", "")   (ask privately)
    """

    text = str(body or "").strip()
    if not text:
        return "menu", "", None
    head, _, tail = text.partition(" ")
    verb = head.casefold()
    tail = tail.strip()
    if verb in {"pswd", "password"}:
        return "build", "", tail
    if verb in {"restore", "import"}:
        if not tail:
            return "restore", "", None
        match = _PASSWORD_MARKER.match(tail)
        if match:
            return "restore", match.group(1).strip(), (match.group(2) or "").strip()
        return "restore", tail, None
    return verb, tail, None


async def _delete_invoking_message(update: Any) -> None:
    message = getattr(update, "effective_message", None) or getattr(update, "message", None)
    if message is None or not hasattr(message, "delete"):
        return
    try:
        await message.delete()
    except Exception:  # pragma: no cover - surface may not allow deletion
        return


async def hashibackup_command(runtime: Any, update: Any, context: Any) -> dict[str, Any]:
    if not _authorized(runtime, update):
        await _reply(runtime, update, html.escape(_tr("denied")))
        return {"ok": False, "error_code": "hashibackup_denied"}

    body = _raw_arguments(update, context)
    lowered = body.casefold()
    home = _bridge_home(runtime)

    if not body or lowered in {"menu", "status"}:
        await _reply(runtime, update, _menu_text(home), reply_markup=menu_markup(update))
        return {"ok": True, "command": "hashibackup", "view": "menu"}

    if lowered in {"help", "-h", "--help", "?"}:
        await _reply(runtime, update, _tr("help"))
        return {"ok": True, "command": "hashibackup", "view": "help"}

    if lowered in {"cancel"}:
        _clear_pending(runtime)
        await _reply(runtime, update, _tr("cancelled"))
        return {"ok": True, "command": "hashibackup", "cancelled": True}

    if lowered in {"plain", "zip", "build"}:
        return await _build_package(runtime, update)

    if lowered in {"list", "ls", "packages"}:
        if home is None:
            await _reply(runtime, update, html.escape(_tr("error.no_instance")))
            return {"ok": False, "error_code": "hashibackup_no_instance"}
        text, markup = _packages_markup(home)
        await _reply(runtime, update, text, reply_markup=markup)
        return {"ok": True, "command": "hashibackup", "view": "packages"}

    if lowered.startswith(("restore", "import")):
        _verb, target, password = _parse_request(body)
        if not target:
            await _reply(runtime, update, html.escape(_tr("error.restore_needs_name")))
            return {"ok": False, "error_code": "hashibackup_usage"}
        if password is None:
            return await _restore(runtime, update, target)
        await _delete_invoking_message(update)
        if not password:
            # No value inline: ask for it the private way instead of failing.
            await _start_password_prompt(
                runtime, update, action="restore", package=target
            )
            return {"ok": True, "command": "hashibackup", "prompt": "password"}
        return await _restore(runtime, update, target, password=password)

    _verb, _target, password = _parse_request(body)
    if password is not None:
        await _delete_invoking_message(update)
        if not password:
            await _start_password_prompt(runtime, update, action="build")
            return {"ok": True, "command": "hashibackup", "prompt": "password"}
        return await _build_package(runtime, update, password=password)

    await _reply(runtime, update, _tr("usage"))
    return {"ok": False, "error_code": "hashibackup_usage"}


async def hashibackup_callback(runtime: Any, update: Any, context: Any) -> None:
    query = getattr(update, "callback_query", None)
    if query is None:
        return
    if not _authorized(runtime, update):
        await query.answer(_tr("denied"), show_alert=True)
        return
    parts = str(getattr(query, "data", "") or "").split(":")
    action = parts[1] if len(parts) > 1 else ""
    home = _bridge_home(runtime)

    if action == "menu":
        await query.answer()
        await _edit(query, update, _menu_text(home), menu_markup(update))
        return

    if action == "help":
        await query.answer()
        await _edit(query, update, _tr("help"), menu_markup(update))
        return

    if action == "list":
        await query.answer()
        if home is None:
            await _edit(query, update, html.escape(_tr("error.no_instance")), menu_markup(update))
            return
        text, markup = _packages_markup(home)
        await _edit(query, update, text, markup or menu_markup(update))
        return

    if action == "build":
        await _build_package(runtime, update, query=query)
        return

    if action == "pswd":
        password = getattr(query, "input_text", None)
        if isinstance(password, str) and password.strip():
            await _build_package(runtime, update, password=password.strip(), query=query)
            return
        await query.answer()
        # No value on this surface: ask for it privately, keep the card.
        await _start_password_prompt(runtime, update, action="build")
        return

    if action == "pick" and len(parts) == 3:
        index = int(parts[2]) if parts[2].isdigit() else -1
        home = _bridge_home(runtime)
        if home is None:
            await query.answer(_tr("error.no_instance"), show_alert=True)
            return
        rows = hashibackup.list_packages(home, limit=MAX_MENU_PACKAGES)
        if not (0 <= index < len(rows)):
            await query.answer(_tr("error.missing", detail=str(index)), show_alert=True)
            return
        password = getattr(query, "input_text", None)
        package = rows[index]["path"]
        if isinstance(password, str) and password.strip():
            await _restore(runtime, update, package, password=password.strip(), query=query)
            return
        if rows[index].get("encrypted"):
            await query.answer()
            if _supports_text_input(update):
                await _edit(
                    query,
                    update,
                    html.escape(_tr("password_prompt", name=rows[index]["name"])),
                    InlineKeyboardMarkup(
                        [[_password_input_button(f"hashibackup:pick:{index}")]]
                    ),
                )
                return
            await _start_password_prompt(
                runtime, update, action="restore", package=package
            )
            return
        await _restore(runtime, update, package, query=query)
        return

    await query.answer(_tr("error.unknown_action"), show_alert=True)


async def _edit(query: Any, update: Any, text: str, markup: Any) -> None:
    try:
        await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
    except BadRequest as exc:  # pragma: no cover - unchanged card
        if "message is not modified" not in str(exc).casefold():
            raise


COMMANDS = [
    RuntimeCommand(
        name="hashibackup",
        description="Pack this instance's settings and memory into one package",
        callback=hashibackup_command,
    ),
]
CALLBACKS = [
    RuntimeCallback(pattern=r"^hashibackup:(?:menu|help|list|build|pswd|pick:\d{1,3})$", callback=hashibackup_callback),
]
