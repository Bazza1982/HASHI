from __future__ import annotations

from dataclasses import dataclass
from html import escape
from typing import TYPE_CHECKING

from orchestrator import ui_language
from orchestrator.command_ui import card_title


BROWSER_MODE_SOURCE_PREFIX = "browser"

if TYPE_CHECKING:
    from orchestrator.browser_readiness import BrowserReadiness


@dataclass(frozen=True)
class BrowserRoute:
    route_id: str
    name: str
    source: str
    summary: str
    instruction: str


BROWSER_ROUTES: dict[str, BrowserRoute] = {
    "1": BrowserRoute(
        route_id="1",
        name="HASHI headless browser",
        source="browser:headless",
        summary="Browser task via HASHI headless browser",
        instruction=(
            "Use HASHI browser tools in standalone/headless mode for public web pages, "
            "JavaScript-heavy pages, screenshots, extraction, and careful page interaction. "
            "Do not use the logged-in browser extension bridge for this route. "
            "Use browser_read, browser_act and browser_eval; this route already runs the "
            "headless browser, so do not pass cdp_url, headed or browser_target."
        ),
    ),
    "2": BrowserRoute(
        route_id="2",
        name="CLI backend native browsing",
        source="browser:native-cli",
        summary="Browser task via CLI-native browsing",
        instruction=(
            "Use only this CLI backend's native web search and page retrieval for browsing. "
            "Report any provider or account error without switching routes."
        ),
    ),
    "3": BrowserRoute(
        route_id="3",
        name="Brave search",
        source="browser:brave",
        summary="Browser task via Brave search",
        instruction=(
            "Use HASHI web_search first for discovery, then web_fetch or other direct HTTP "
            "fetching for public source pages. Prefer source links and concise citations. "
            "Stay on this search route for the whole task."
        ),
    ),
    "4": BrowserRoute(
        route_id="4",
        name="HASHI browser extension",
        source="browser:extension",
        summary="Browser task via HASHI browser extension",
        instruction=(
            "Use the HASHI browser extension bridge for the real logged-in Windows browser "
            "when authentication, cookies, or the user's live browser state are required. "
            "Use the connected browser choices shown by HASHI tools. If the user named "
            "Chrome or Edge, pass its browser_target. Otherwise use the sole connected "
            "browser, or ask which browser to use when several are available. Keep the selected browser for the whole task. "
            "If an action may have run before a disconnect, report the uncertain outcome and do not repeat it. "
            "Read and inspect freely when authorized by the task, but ask for explicit "
            "confirmation before destructive actions, submissions, purchases, account changes, "
            "or bulk edits. "
            "Use browser_read, browser_act and browser_eval; this route already binds the "
            "connected bridge browser, so omit browser_target unless the user named another "
            "connected browser."
        ),
    ),
}


def get_browser_menu_text() -> str:
    return get_browser_status_text()


def get_browser_examples_text() -> str:
    return (
        f"{card_title('🌐', 'Browser examples')}\n\n"
        f"<b>{ui_language.tr('common.current')}</b> · {ui_language.tr('browser.reference')}\n\n"
        f"<b>{ui_language.tr('browser.example.headless')}</b>\n"
        f"{ui_language.tr('browser.example.headless_command')}\n\n"
        f"<b>{ui_language.tr('browser.example.native')}</b>\n"
        f"{ui_language.tr('browser.example.native_command')}\n\n"
        f"<b>{ui_language.tr('browser.example.search')}</b>\n"
        f"{ui_language.tr('browser.example.search_command')}\n\n"
        f"<b>{ui_language.tr('browser.example.logged_in')}</b>\n"
        f"{ui_language.tr('browser.example.logged_in_command')}"
    )


def browser_readiness_text(result: BrowserReadiness) -> str:
    message = ui_language.tr("browser.available" if result.ready else f"browser.preflight.{result.reason}")
    if result.recovery:
        message += " " + ui_language.tr(f"browser.preflight.{result.recovery}")
    return message


def get_browser_status_text(
    *, active_backend: str | None = None, readiness: dict[str, BrowserReadiness] | None = None,
) -> str:
    backend = (active_backend or "unknown").strip() or "unknown"
    readiness = readiness or {}

    def line(route: str) -> tuple[str, str]:
        result = readiness.get(route)
        if result is None:
            return "🟡", ui_language.tr("browser.not_checked")
        return ("🟢" if result.ready else "🔴"), browser_readiness_text(result)

    headless_icon, headless_status = line("1")
    native_icon, native_status = line("2")
    brave_icon, brave_status = line("3")
    extension_icon, extension_status = line("4")
    extension = readiness.get("4")
    connected_browsers = extension.browsers if extension else ()

    browser_choices = ""
    if connected_browsers:
        labels = [
            f"{escape(str(row.get('browser_name') or 'Browser'))} "
            f"<code>{escape(str(row.get('browser_id') or row.get('capability_id') or ''))}</code>"
            for row in connected_browsers
        ]
        browser_choices = "\n" + "\n".join(labels) + "\n"
    return (
        f"{card_title('🌐', 'Browser routes')}\n\n"
        f"<b>{ui_language.tr('common.current')}</b> · "
        f"{ui_language.tr('common.backend')} <code>{escape(backend)}</code>\n"
        f"<b>{ui_language.tr('common.changes')}</b> · {ui_language.tr('browser.changes')}\n\n"
        f"{ui_language.tr('browser.legend')}\n\n"
        f"<b>{ui_language.tr('browser.routes')}</b>\n"
        f"{headless_icon} <b>1 · {ui_language.tr('browser.route.headless')}</b> · {headless_status}\n"
        f"   {ui_language.tr('browser.route.headless_desc')}\n"
        f"{native_icon} <b>2 · {ui_language.tr('browser.route.native')}</b> · {native_status}\n"
        f"   {ui_language.tr('browser.route.native_desc', backend=f'<code>{escape(backend)}</code>')}\n"
        f"{brave_icon} <b>3 · {ui_language.tr('browser.route.search')}</b> · {brave_status}\n"
        f"   {ui_language.tr('browser.route.search_desc')}\n"
        f"{extension_icon} <b>4 · {ui_language.tr('browser.route.logged_in')}</b> · {extension_status}\n"
        f"   {ui_language.tr('browser.route.logged_in_desc')}{browser_choices}\n\n"
        f"<b>{ui_language.tr('common.use')}</b>\n"
        "<code>/browser &lt;1-4&gt; &lt;task&gt;</code>\n"
        "<code>/browser examples</code>"
    )


def build_browser_task_prompt(route_id: str, task: str) -> tuple[str, str, str]:
    route = BROWSER_ROUTES.get((route_id or "").strip())
    if route is None:
        raise ValueError("route must be one of 1, 2, 3, or 4")

    cleaned = (task or "").strip()
    if not cleaned:
        raise ValueError("task is required")

    prompt = (
        f"The user wants this handled in /browser route {route.route_id}: {route.name}.\n"
        f"{route.instruction}\n\n"
        "Task:\n"
        f"{cleaned}"
    ).strip()
    return prompt, route.source, route.summary
