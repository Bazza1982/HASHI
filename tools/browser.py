"""
Browser tool executor for HASHI — powered by Playwright.

Supports two modes:
  - CDP mode: connect to an already-running Chrome/Chromium with
    --remote-debugging-port, reusing the user's existing session/cookies.
  - Standalone mode: launch a fresh headless (or headed) Chromium instance.

When no cdp_url is explicitly provided, the browser bridge auto-discovery
is used to find a running Chrome instance (localhost or WSL2 host).

Cross-platform: Linux, macOS, Windows.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import os
import platform
import re
import uuid
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, urlparse

logger = logging.getLogger("hashi.browser")

_BRIDGE_BACKEND_ENV = "HASHI_BROWSER_BACKEND"
_EXTENSION_BACKENDS = {"extension", "native", "option_d"}


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _find_chrome_executable() -> Optional[str]:
    """Best-guess path for Chrome/Chromium on the current OS."""
    os_name = platform.system()
    candidates: list[str] = []

    if os_name == "Darwin":
        candidates = [
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
        ]
    elif os_name == "Windows":
        import os
        pf = os.environ.get("PROGRAMFILES", r"C:\Program Files")
        pf86 = os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")
        local = os.environ.get("LOCALAPPDATA", "")
        candidates = [
            rf"{pf86}\Microsoft\Edge\Application\msedge.exe",
            rf"{pf}\Microsoft\Edge\Application\msedge.exe",
            rf"{local}\Microsoft\Edge\Application\msedge.exe",
            rf"{pf}\Google\Chrome\Application\chrome.exe",
            rf"{pf86}\Google\Chrome\Application\chrome.exe",
            rf"{pf}\Chromium\Application\chrome.exe",
        ]
    else:  # Linux / WSL
        candidates = [
            "/usr/bin/google-chrome",
            "/usr/bin/chromium-browser",
            "/usr/bin/chromium",
            "/snap/bin/chromium",
        ]

    import shutil
    for c in candidates:
        if shutil.which(c) or __import__("os").path.isfile(c):
            return c
    return None


def _standalone_launch_options(*, headed: bool = False) -> dict:
    options: dict = {"headless": not headed}
    if executable := _find_chrome_executable():
        options["executable_path"] = executable
    return options


async def probe_standalone_headless() -> None:
    """Launch a disposable browser without a profile, CDP or navigation."""
    from playwright.async_api import async_playwright

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(**_standalone_launch_options())
        try:
            await browser.new_page()
        finally:
            await browser.close()


async def _get_page(
    cdp_url: Optional[str] = None,
    headed: bool = False,
    *,
    headless_only: bool = False,
):
    """
    Return (playwright, browser, context, page).
    Caller is responsible for cleanup.

    cdp_url       — e.g. "http://localhost:9222"  → CDP attach mode
    headed        — ignored in CDP mode; in standalone mode launches visible window
    headless_only — the /browser 1 route: never auto-discover a CDP endpoint,
                    because that endpoint is the user's logged-in browser.

    If cdp_url is not provided, attempts auto-discovery via browser_bridge.
    """
    try:
        from playwright.async_api import async_playwright
    except ModuleNotFoundError as exc:
        raise RuntimeError(
            "Playwright is not installed for the standalone HASHI browser. "
            "Run: python -m pip install -e '.[browser]' && playwright install chromium"
        ) from exc

    # Auto-discover CDP if not explicitly provided
    if not cdp_url and not headless_only:
        try:
            from tools.browser_bridge import get_cdp_url
            cdp_url = get_cdp_url()
            if cdp_url:
                logger.info("Auto-discovered CDP: %s", cdp_url)
        except ImportError:
            pass

    pw = await async_playwright().start()

    if cdp_url:
        browser = await pw.chromium.connect_over_cdp(cdp_url)
        # reuse the first existing context (has user's cookies / session)
        contexts = browser.contexts
        if contexts:
            context = contexts[0]
        else:
            context = await browser.new_context()
        pages = context.pages
        page = pages[0] if pages else await context.new_page()
    else:
        browser = await pw.chromium.launch(**_standalone_launch_options(headed=headed))
        context = await browser.new_context(
            viewport={"width": 1280, "height": 900},
            user_agent="Mozilla/5.0 (compatible; HASHI-Browser/2.2)",
        )
        page = await context.new_page()

    return pw, browser, context, page


async def _page_for(args: dict):
    """Open the page an executor was asked for, honouring the turn's route."""

    return await _get_page(
        cdp_url=args.get("cdp_url"),
        headed=bool(args.get("headed", False)),
        headless_only=bool(args.get("_route_headless")),
    )


def _prefer_extension_bridge(args: dict) -> bool:
    mode = str(args.get("bridge_backend") or os.environ.get(_BRIDGE_BACKEND_ENV, "auto")).lower()
    return mode == "auto" or mode in _EXTENSION_BACKENDS


def _normalize_extension_bridge_output(action: str, output: str) -> str:
    if action == "screenshot" and output.startswith("data:image/"):
        _, _, payload = output.partition(",")
        if payload:
            return f"screenshot:{payload}"
    return output


async def _maybe_execute_extension_bridge(action: str, args: dict) -> Optional[str]:
    # Route 1 is the isolated headless browser: the extension bridge is the
    # user's logged-in browser, so it is not a fallback for this route.
    if args.get("_route_headless"):
        return None
    if args.get("cdp_url"):
        return None
    if not _prefer_extension_bridge(args):
        return None

    # The isolated Fixed-backend MCP gateway is intentionally a separate
    # process.  It cannot inherit the Browser Worker's process-local bridge
    # transport, so the registry may inject the same operator-configured
    # endpoint and key-file path as private execution metadata.  Remove those
    # values before building the extension payload or audit record.
    bridge_args = dict(args)
    bridge_args.pop("_bound_browser_worker", None)
    # Route metadata is registry-side transport, not an extension argument.
    bridge_args.pop("_browser_provider", None)
    bridge_endpoint = str(bridge_args.pop("_bridge_endpoint", "") or "").strip()
    bridge_auth_raw = str(bridge_args.pop("_bridge_auth_file", "") or "").strip()
    bridge_auth_file = Path(bridge_auth_raw).expanduser() if bridge_auth_raw else None
    transport_kwargs = {}
    if bridge_endpoint:
        transport_kwargs["socket_path"] = bridge_endpoint
    if bridge_auth_file is not None:
        transport_kwargs["auth_file"] = bridge_auth_file

    try:
        from tools.browser_extension_bridge import (
            BrowserBridgeError,
            bridge_available,
            ensure_bridge_session,
            project_browser_audit_metadata,
            send_bridge_command,
        )
    except ImportError:
        return None

    if not bridge_available(**transport_kwargs):
        mode = str(args.get("bridge_backend") or os.environ.get(_BRIDGE_BACKEND_ENV, "auto")).lower()
        if mode in _EXTENSION_BACKENDS:
            return (
                "Error: HASHI browser extension bridge is not connected. "
                "Check the selected browser and its Option D bridge."
            )
        return None

    audit = project_browser_audit_metadata(bridge_args.get("_audit"))
    bridge_args["_audit"] = audit
    owner = str(
        bridge_args.get("agent_name")
        or audit.get("agent_name")
        or os.environ.get("HASHI_AGENT_NAME")
        or os.environ.get("CLAUDE_FLOW_WORKER")
        or (audit.get("workspace_dir") and os.path.basename(str(audit.get("workspace_dir"))))
        or "unknown"
    )
    safety_mode = str(bridge_args.get("safety_mode") or audit.get("safety_mode") or "read_write")
    requested_session_id = bridge_args.get("session_id") or audit.get("session_id")
    try:
        session = await asyncio.to_thread(
            ensure_bridge_session,
            session_id=requested_session_id or f"default::{owner}",
            args={**bridge_args, "_audit": audit, "agent_name": owner},
            url=bridge_args.get("url"),
            safety_mode=safety_mode,
            **transport_kwargs,
        )
        if session.get("session", {}).get("session_id"):
            bridge_args["session_id"] = session["session"]["session_id"]
        extension_meta = session.get("extension_meta") or {}
        advertised_actions = {
            str(item).strip()
            for item in (extension_meta.get("actions") or [])
            if str(item).strip()
        }
        contract_required_actions = {
            "session",
            "scroll",
            "evaluate",
            "active_tab",
            "media_state",
            "media_play",
        }
        if action in contract_required_actions and action not in advertised_actions:
            version = str(extension_meta.get("extension_version") or "unknown")
            return (
                f"Error: browser extension {version} does not advertise the '{action}' contract. "
                "Reload the HASHI Browser Bridge extension before using this tool."
            )
        if advertised_actions and action not in advertised_actions:
            return f"Error: browser extension does not support action '{action}'"
        bridge_args["_audit"] = {
            **audit,
            "agent_name": owner,
            "call_id": audit.get("call_id") or str(uuid.uuid4()),
        }
        bridge_args.setdefault("agent_name", owner)
        bridge_args.setdefault("safety_mode", safety_mode)
    except BrowserBridgeError as exc:
        return f"Error: extension bridge session failure: {exc}"

    try:
        response = await asyncio.to_thread(
            send_bridge_command,
            action,
            bridge_args,
            **transport_kwargs,
        )
    except BrowserBridgeError as exc:
        return f"Error: extension bridge failure: {exc}"

    if response.get("ok"):
        output = str(response.get("output", ""))
        return _normalize_extension_bridge_output(action, output)
    return f"Error: {response.get('error', 'unknown extension bridge error')}"


# ---------------------------------------------------------------------------
# Public executors (called by ToolRegistry)
# ---------------------------------------------------------------------------

def _decode_structured_browser_result(value: str) -> tuple[Optional[dict], Optional[str]]:
    text = str(value or "").strip()
    if text.startswith("Error:"):
        return None, text.removeprefix("Error:").strip()
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return None, f"browser bridge returned a non-JSON result: {text[:240]}"
    if not isinstance(payload, dict):
        return None, "browser bridge returned a non-object result"
    return payload, None


def _youtube_video_id(value: str) -> str:
    parsed = urlparse(str(value or ""))
    host = (parsed.hostname or "").casefold()
    if host in {"youtu.be", "www.youtu.be"}:
        return parsed.path.strip("/").split("/", 1)[0]
    if host.endswith("youtube.com"):
        if parsed.path == "/watch":
            return str((parse_qs(parsed.query).get("v") or [""])[0])
        match = re.match(r"^/(?:shorts|live|embed)/([^/?#]+)", parsed.path)
        if match:
            return match.group(1)
    return ""


def _urls_refer_to_same_page(expected: str, actual: str) -> bool:
    expected_video_id = _youtube_video_id(expected)
    actual_video_id = _youtube_video_id(actual)
    if expected_video_id or actual_video_id:
        return bool(expected_video_id and expected_video_id == actual_video_id)
    left = urlparse(expected)
    right = urlparse(actual)
    return bool(
        (left.hostname or "").casefold() == (right.hostname or "").casefold()
        and left.path.rstrip("/") == right.path.rstrip("/")
    )


async def _wait_for_extension_connection(timeout_s: float) -> dict:
    from tools.browser_extension_bridge import healthcheck

    deadline = asyncio.get_running_loop().time() + max(0.5, timeout_s)
    last: dict = {}
    while asyncio.get_running_loop().time() < deadline:
        last = await asyncio.to_thread(healthcheck, timeout_s=1.5)
        if last.get("connected"):
            return last
        await asyncio.sleep(0.25)
    return last


async def execute_browser_active_tab(args: dict) -> str:
    """Return the visible Chrome active tab and verified Chrome window state."""
    bridge_args = {**args, "bridge_backend": "extension"}
    result = await _maybe_execute_extension_bridge("active_tab", bridge_args)
    if result is None:
        return "Error: browser_active_tab requires the HASHI browser bridge extension"
    return result


async def execute_browser_get_media_state(args: dict) -> str:
    """Return structured state for the primary visible HTML video/audio element."""
    bridge_args = {**args, "bridge_backend": "extension"}
    result = await _maybe_execute_extension_bridge("media_state", bridge_args)
    if result is None:
        return "Error: browser_get_media_state requires the HASHI browser bridge extension"
    return result


async def execute_browser_play(args: dict) -> str:
    """Idempotently start media and verify that its playback time advances."""
    bridge_args = {**args, "bridge_backend": "extension"}
    result = await _maybe_execute_extension_bridge("media_play", bridge_args)
    if result is None:
        return "Error: browser_play requires the HASHI browser bridge extension"
    return result


async def execute_browser_open_play_verify(args: dict) -> str:
    """Open a visible Chrome page, maximize it, play media, and verify postconditions."""
    if args.get("_route_headless"):
        # Route 1 is the isolated headless browser. This tool probes the
        # extension and, on Windows, may launch a desktop browser; the refusal
        # has to come before either of those.
        return (
            "Error: browser_open_play_verify requires the HASHI browser bridge "
            "extension; /browser 1 runs the standalone headless browser"
        )
    url = str(args.get("url") or "").strip()
    expected_title = str(args.get("expected_title") or "").strip()
    if not url:
        return "Error: url is required"
    parsed_url = urlparse(url)
    if parsed_url.scheme not in {"http", "https"} or not parsed_url.hostname:
        return "Error: url must be an absolute http(s) URL"
    if not expected_title:
        return "Error: expected_title is required for verified playback"

    try:
        connect_timeout_s = max(2.0, min(float(args.get("connect_timeout_s", 18)), 60.0))
        media_timeout_ms = max(500, min(int(args.get("media_timeout_ms", 10000)), 30000))
        min_progress_seconds = max(
            0.1,
            min(float(args.get("min_progress_seconds", 0.75)), 10.0),
        )
    except (TypeError, ValueError):
        return "Error: timeout and progress values must be numeric"

    stages: list[dict] = []
    health = await _wait_for_extension_connection(0.6)
    if not health.get("connected"):
        if args.get("_bound_browser_worker"):
            return "Error: the selected browser bridge disconnected; HASHI will not switch browsers"
        if platform.system() != "Windows":
            return json.dumps(
                {
                    "ok": False,
                    "action": "open_play_verify",
                    "failed_stage": "browser_launch",
                    "error": "browser extension is disconnected and automatic launch is only available on Windows",
                    "stages": stages,
                },
                ensure_ascii=False,
            )
        chrome = _find_chrome_executable()
        if not chrome:
            return json.dumps(
                {
                    "ok": False,
                    "action": "open_play_verify",
                    "failed_stage": "browser_launch",
                    "error": "Google Chrome executable was not found",
                    "stages": stages,
                },
                ensure_ascii=False,
            )
        from tools.windows_use import execute_windows_launch

        launch_result = await execute_windows_launch(
            {
                "target": chrome,
                "arguments": [url],
                "wait_for_window_ms": 1200,
            }
        )
        launch_ok = not launch_result.startswith("Error:")
        stages.append({"stage": "browser_launch", "ok": launch_ok, "result": launch_result})
        if not launch_ok:
            return json.dumps(
                {
                    "ok": False,
                    "action": "open_play_verify",
                    "failed_stage": "browser_launch",
                    "error": launch_result,
                    "stages": stages,
                },
                ensure_ascii=False,
            )
        health = await _wait_for_extension_connection(connect_timeout_s)
        if not health.get("connected"):
            stages.append({"stage": "bridge_connect", "ok": False, "health": health})
            return json.dumps(
                {
                    "ok": False,
                    "action": "open_play_verify",
                    "failed_stage": "bridge_connect",
                    "error": "Chrome opened but the HASHI Browser Bridge did not connect",
                    "stages": stages,
                },
                ensure_ascii=False,
            )
    stages.append(
        {
            "stage": "bridge_connect",
            "ok": True,
            "extension_version": (
                (health.get("response") or {}).get("extension_meta") or {}
            ).get("extension_version"),
        }
    )

    active_raw = await execute_browser_active_tab(
        {
            **args,
            "url": url,
            "maximize": True,
            "wait_ms": int(args.get("page_wait_ms", 750)),
        }
    )
    active_tab, active_error = _decode_structured_browser_result(active_raw)
    if active_error or active_tab is None:
        stages.append({"stage": "open_and_maximize", "ok": False, "error": active_error})
        return json.dumps(
            {
                "ok": False,
                "action": "open_play_verify",
                "failed_stage": "open_and_maximize",
                "error": active_error,
                "stages": stages,
            },
            ensure_ascii=False,
        )

    actual_url = str(active_tab.get("url") or "")
    actual_title = str(active_tab.get("title") or "")
    url_verified = _urls_refer_to_same_page(url, actual_url)
    title_verified = expected_title.casefold() in actual_title.casefold()
    extension_maximized = bool(active_tab.get("maximized"))

    native_maximized = True
    native_result = "not required on this platform"
    if platform.system() == "Windows":
        from tools.windows_use import execute_windows_window_focus

        title_hint = "YouTube" if (parsed_url.hostname or "").casefold().endswith("youtube.com") else re.sub(
            r"[*?\[\]]", "", actual_title
        )[:80]
        native_result = await execute_windows_window_focus(
            {
                "title_contains": title_hint or "Google Chrome",
                "maximize": True,
                # This composite action already owns the exact Chrome tab and
                # needs a bounded Win32 postcondition check. Avoid waiting for
                # an optional helper service before the local verifier runs.
                "_skip_helper": True,
            }
        )
        native_maximized = not native_result.startswith("Error:")

    open_ok = url_verified and title_verified and extension_maximized and native_maximized
    stages.append(
        {
            "stage": "open_and_maximize",
            "ok": open_ok,
            "active_tab": active_tab,
            "url_verified": url_verified,
            "title_verified": title_verified,
            "extension_maximized": extension_maximized,
            "native_maximized": native_maximized,
            "native_result": native_result,
        }
    )
    if not open_ok:
        return json.dumps(
            {
                "ok": False,
                "action": "open_play_verify",
                "failed_stage": "open_and_maximize",
                "error": "page identity or normal-window maximization could not be verified",
                "stages": stages,
            },
            ensure_ascii=False,
        )

    play_raw = await execute_browser_play(
        {
            **args,
            "url": actual_url,
            "timeout_ms": media_timeout_ms,
            "min_progress_seconds": min_progress_seconds,
        }
    )
    playback, play_error = _decode_structured_browser_result(play_raw)
    play_verified = bool(playback and playback.get("verified")) and not play_error
    stages.append(
        {
            "stage": "play_and_verify",
            "ok": play_verified,
            "result": playback,
            "error": play_error,
        }
    )

    final_raw = await execute_browser_active_tab({**args, "maximize": False})
    final_tab, final_error = _decode_structured_browser_result(final_raw)
    final_identity_verified = bool(
        final_tab
        and _urls_refer_to_same_page(url, str(final_tab.get("url") or ""))
        and expected_title.casefold() in str(final_tab.get("title") or "").casefold()
        and final_tab.get("maximized")
    )
    stages.append(
        {
            "stage": "final_identity_check",
            "ok": final_identity_verified,
            "active_tab": final_tab,
            "error": final_error,
        }
    )
    success = play_verified and final_identity_verified
    return json.dumps(
        {
            "ok": success,
            "action": "open_play_verify",
            "failed_stage": None if success else (
                "play_and_verify" if not play_verified else "final_identity_check"
            ),
            "url": actual_url,
            "title": actual_title,
            "maximized": bool(extension_maximized and native_maximized),
            "playback_verified": play_verified,
            "playback": playback,
            "stages": stages,
            "error": None if success else (
                (playback or {}).get("error")
                if not play_verified
                else "final page identity or maximized state changed before completion"
            ),
        },
        ensure_ascii=False,
    )

async def execute_browser_screenshot(args: dict, *, typed_media: bool = False) -> str:
    """
    Navigate to a URL and return a base64-encoded PNG screenshot.
    Returns:  "screenshot:<base64>" on success  or  "Error: ..."
    """
    url = str(args.get("url", "")).strip()
    if not url:
        return "Error: url is required"

    cdp_url = args.get("cdp_url")  # e.g. "http://localhost:9222"
    headed = bool(args.get("headed", False))
    wait_ms = int(args.get("wait_ms", 1500))
    full_page = bool(args.get("full_page", False))

    bridge_result = await _maybe_execute_extension_bridge("screenshot", args)
    if bridge_result is not None:
        if typed_media and bridge_result.startswith("screenshot:"):
            from tools.typed_media_result import screenshot_tool_result
            try:
                payload = base64.b64decode(
                    bridge_result.partition(":")[2], validate=True,
                )
                return screenshot_tool_result(payload, "Browser screenshot captured")
            except (ValueError, binascii.Error) as exc:
                return f"Error: browser screenshot returned invalid image bytes: {type(exc).__name__}"
        if typed_media and not bridge_result.startswith("Error:"):
            return (
                "Error: browser screenshot unavailable: legacy worker returned "
                "unstructured output. Update the browser worker and retry."
            )
        return bridge_result

    pw = browser = context = page = None
    try:
        pw, browser, context, page = await _page_for(args)

        if not cdp_url or page.url == "about:blank" or url != page.url:
            await page.goto(url, wait_until="domcontentloaded", timeout=30000)

        if wait_ms > 0:
            await asyncio.sleep(wait_ms / 1000)

        png_bytes = await page.screenshot(full_page=full_page)
        if typed_media:
            from tools.typed_media_result import screenshot_tool_result
            return screenshot_tool_result(png_bytes, "Browser screenshot captured")
        b64 = base64.b64encode(png_bytes).decode()
        return f"screenshot:{b64}"

    except Exception as e:
        return f"Error taking screenshot of {url}: {e}"
    finally:
        if pw:
            try:
                if not cdp_url and browser:
                    await browser.close()
                await pw.stop()
            except Exception:
                pass


async def execute_browser_get_text(args: dict) -> str:
    """
    Navigate to a URL, fully render JS, and return visible text content.
    Much richer than web_fetch for JS-heavy pages.
    """
    url = str(args.get("url", "")).strip()
    if not url:
        return "Error: url is required"

    cdp_url = args.get("cdp_url")
    headed = bool(args.get("headed", False))
    wait_ms = int(args.get("wait_ms", 1500))
    max_length = int(args.get("max_length", 15000))

    bridge_result = await _maybe_execute_extension_bridge("get_text", args)
    if bridge_result is not None:
        return bridge_result

    pw = browser = context = page = None
    try:
        pw, browser, context, page = await _page_for(args)
        await page.goto(url, wait_until="networkidle", timeout=30000)

        if wait_ms > 0:
            await asyncio.sleep(wait_ms / 1000)

        text = await page.evaluate("() => document.body.innerText")
        text = text.strip()
        if len(text) > max_length:
            text = text[:max_length] + "\n...[truncated]"
        return text

    except Exception as e:
        return f"Error fetching text from {url}: {e}"
    finally:
        if pw:
            try:
                if not cdp_url and browser:
                    await browser.close()
                await pw.stop()
            except Exception:
                pass


async def execute_browser_get_html(args: dict) -> str:
    """Return the rendered (post-JS) outer HTML of a page."""
    url = str(args.get("url", "")).strip()
    if not url:
        return "Error: url is required"

    cdp_url = args.get("cdp_url")
    headed = bool(args.get("headed", False))
    wait_ms = int(args.get("wait_ms", 1500))
    max_length = int(args.get("max_length", 20000))

    bridge_result = await _maybe_execute_extension_bridge("get_html", args)
    if bridge_result is not None:
        return bridge_result

    pw = browser = context = page = None
    try:
        pw, browser, context, page = await _page_for(args)
        await page.goto(url, wait_until="networkidle", timeout=30000)

        if wait_ms > 0:
            await asyncio.sleep(wait_ms / 1000)

        html = await page.content()
        if len(html) > max_length:
            html = html[:max_length] + "\n<!-- truncated -->"
        return html

    except Exception as e:
        return f"Error fetching HTML from {url}: {e}"
    finally:
        if pw:
            try:
                if not cdp_url and browser:
                    await browser.close()
                await pw.stop()
            except Exception:
                pass


async def execute_browser_click(args: dict) -> str:
    """Click an element on the current page by CSS selector."""
    url = str(args.get("url", "")).strip()
    selector = str(args.get("selector", "")).strip()
    if not url:
        return "Error: url is required"
    if not selector:
        return "Error: selector is required"

    cdp_url = args.get("cdp_url")
    headed = bool(args.get("headed", False))

    bridge_result = await _maybe_execute_extension_bridge("click", args)
    if bridge_result is not None:
        return bridge_result

    pw = browser = context = page = None
    try:
        pw, browser, context, page = await _page_for(args)
        await page.goto(url, wait_until="domcontentloaded", timeout=30000)
        await page.click(selector, timeout=10000)
        await asyncio.sleep(0.5)
        return f"OK: clicked '{selector}' on {url}"

    except Exception as e:
        return f"Error clicking '{selector}' on {url}: {e}"
    finally:
        if pw:
            try:
                if not cdp_url and browser:
                    await browser.close()
                await pw.stop()
            except Exception:
                pass


async def execute_browser_react(args: dict) -> str:
    """Apply and verify a reaction on one uniquely identified feed post."""
    url = str(args.get("url", "")).strip()
    post_text = str(args.get("post_text", "")).strip()
    if not url:
        return "Error: url is required"
    if not post_text:
        return "Error: post_text is required"

    bridge_result = await _maybe_execute_extension_bridge("react", args)
    if bridge_result is not None:
        return bridge_result
    return "Error: browser_react requires the HASHI browser bridge extension"


async def execute_browser_fill(args: dict) -> str:
    """Fill a form field (by CSS selector) with text, then optionally submit."""
    url = str(args.get("url", "")).strip()
    selector = str(args.get("selector", "")).strip()
    text = str(args.get("text", ""))
    if not url:
        return "Error: url is required"
    if not selector:
        return "Error: selector is required"

    cdp_url = args.get("cdp_url")
    headed = bool(args.get("headed", False))
    submit = bool(args.get("submit", False))

    bridge_result = await _maybe_execute_extension_bridge("fill", args)
    if bridge_result is not None:
        return bridge_result

    pw = browser = context = page = None
    try:
        pw, browser, context, page = await _page_for(args)
        await page.goto(url, wait_until="domcontentloaded", timeout=30000)
        await page.fill(selector, text, timeout=10000)
        if submit:
            await page.keyboard.press("Enter")
            await asyncio.sleep(0.5)
        return f"OK: filled '{selector}' with text on {url}" + (" and submitted" if submit else "")

    except Exception as e:
        return f"Error filling '{selector}' on {url}: {e}"
    finally:
        if pw:
            try:
                if not cdp_url and browser:
                    await browser.close()
                await pw.stop()
            except Exception:
                pass


async def execute_browser_type_text(args: dict) -> str:
    """Type text into a contenteditable element using CDP Input.insertText (React-compatible)."""
    url = str(args.get("url", "")).strip()
    selector = str(args.get("selector", "")).strip()
    if not url:
        return "Error: url is required"
    if not selector:
        return "Error: selector is required"

    bridge_result = await _maybe_execute_extension_bridge("type_text", args)
    if bridge_result is not None:
        return bridge_result

    return "Error: type_text requires the HASHI browser bridge extension (not available in standalone Playwright mode)"


async def execute_browser_scroll(args: dict) -> str:
    """
    Scroll the page or a specific element.
    Use x/y for pixel offset, or selector to scroll an element into view.
    """
    url = str(args.get("url", "")).strip()
    if not url:
        return "Error: url is required"

    cdp_url = args.get("cdp_url")
    headed = bool(args.get("headed", False))
    selector = args.get("selector")
    x = int(args.get("x", 0))
    y = int(args.get("y", 500))

    bridge_result = await _maybe_execute_extension_bridge("scroll", args)
    if bridge_result is not None:
        return bridge_result

    pw = browser = context = page = None
    try:
        pw, browser, context, page = await _page_for(args)
        await page.goto(url, wait_until="domcontentloaded", timeout=30000)

        if selector:
            el = await page.query_selector(selector)
            if el:
                await el.scroll_into_view_if_needed()
                return f"OK: scrolled '{selector}' into view on {url}"
            else:
                return f"Error: selector '{selector}' not found"
        else:
            await page.mouse.wheel(x, y)
            return f"OK: scrolled by ({x}, {y}) on {url}"

    except Exception as e:
        return f"Error scrolling on {url}: {e}"
    finally:
        if pw:
            try:
                if not cdp_url and browser:
                    await browser.close()
                await pw.stop()
            except Exception:
                pass


async def execute_browser_hover(args: dict) -> str:
    """Hover the mouse over an element by CSS selector."""
    url = str(args.get("url", "")).strip()
    selector = str(args.get("selector", "")).strip()
    if not url:
        return "Error: url is required"
    if not selector:
        return "Error: selector is required"

    cdp_url = args.get("cdp_url")
    headed = bool(args.get("headed", False))
    wait_ms = int(args.get("wait_ms", 500))

    bridge_result = await _maybe_execute_extension_bridge("hover", args)
    if bridge_result is not None:
        return bridge_result

    pw = browser = context = page = None
    try:
        pw, browser, context, page = await _page_for(args)
        await page.goto(url, wait_until="domcontentloaded", timeout=30000)
        await page.hover(selector, timeout=10000)
        if wait_ms > 0:
            await asyncio.sleep(wait_ms / 1000)
        return f"OK: hovered over '{selector}' on {url}"

    except Exception as e:
        return f"Error hovering '{selector}' on {url}: {e}"
    finally:
        if pw:
            try:
                if not cdp_url and browser:
                    await browser.close()
                await pw.stop()
            except Exception:
                pass


async def execute_browser_key(args: dict) -> str:
    """
    Press one or more keyboard keys on a page (or focused element).
    key examples: "Enter", "Tab", "Escape", "ArrowDown", "Control+a", "Control+c"
    """
    url = str(args.get("url", "")).strip()
    key = str(args.get("key", "")).strip()
    if not url:
        return "Error: url is required"
    if not key:
        return "Error: key is required"

    cdp_url = args.get("cdp_url")
    headed = bool(args.get("headed", False))
    selector = args.get("selector")  # optional: focus this element first

    bridge_result = await _maybe_execute_extension_bridge("key", args)
    if bridge_result is not None:
        return bridge_result

    pw = browser = context = page = None
    try:
        pw, browser, context, page = await _page_for(args)
        await page.goto(url, wait_until="domcontentloaded", timeout=30000)
        if selector:
            await page.click(selector, timeout=10000)
        await page.keyboard.press(key)
        await asyncio.sleep(0.3)
        return f"OK: pressed '{key}' on {url}"

    except Exception as e:
        return f"Error pressing '{key}' on {url}: {e}"
    finally:
        if pw:
            try:
                if not cdp_url and browser:
                    await browser.close()
                await pw.stop()
            except Exception:
                pass


async def execute_browser_select(args: dict) -> str:
    """Select an option from a <select> dropdown by value, label, or index."""
    url = str(args.get("url", "")).strip()
    selector = str(args.get("selector", "")).strip()
    if not url:
        return "Error: url is required"
    if not selector:
        return "Error: selector is required"

    cdp_url = args.get("cdp_url")
    headed = bool(args.get("headed", False))
    value = args.get("value")
    label = args.get("label")
    index = args.get("index")

    if value is None and label is None and index is None:
        return "Error: one of value, label, or index is required"

    bridge_result = await _maybe_execute_extension_bridge("select", args)
    if bridge_result is not None:
        return bridge_result

    pw = browser = context = page = None
    try:
        pw, browser, context, page = await _page_for(args)
        await page.goto(url, wait_until="domcontentloaded", timeout=30000)

        select_args: dict = {}
        if value is not None:
            select_args["value"] = str(value)
        elif label is not None:
            select_args["label"] = str(label)
        elif index is not None:
            select_args["index"] = int(index)

        selected = await page.select_option(selector, **select_args, timeout=10000)
        return f"OK: selected {selected} in '{selector}' on {url}"

    except Exception as e:
        return f"Error selecting in '{selector}' on {url}: {e}"
    finally:
        if pw:
            try:
                if not cdp_url and browser:
                    await browser.close()
                await pw.stop()
            except Exception:
                pass


async def execute_browser_wait_for(args: dict) -> str:
    """
    Navigate to a URL and wait until a CSS selector appears in the DOM.
    Returns element's innerText once found.
    """
    url = str(args.get("url", "")).strip()
    selector = str(args.get("selector", "")).strip()
    if not url:
        return "Error: url is required"
    if not selector:
        return "Error: selector is required"

    cdp_url = args.get("cdp_url")
    headed = bool(args.get("headed", False))
    timeout_ms = int(args.get("timeout_ms", 10000))

    bridge_result = await _maybe_execute_extension_bridge("wait_for", args)
    if bridge_result is not None:
        return bridge_result

    pw = browser = context = page = None
    try:
        pw, browser, context, page = await _page_for(args)
        await page.goto(url, wait_until="domcontentloaded", timeout=30000)
        el = await page.wait_for_selector(selector, timeout=timeout_ms)
        text = await el.inner_text() if el else ""
        return f"OK: found '{selector}' — text: {text[:500]}"

    except Exception as e:
        return f"Error waiting for '{selector}' on {url}: {e}"
    finally:
        if pw:
            try:
                if not cdp_url and browser:
                    await browser.close()
                await pw.stop()
            except Exception:
                pass


async def execute_browser_get_attribute(args: dict) -> str:
    """Get the value of an HTML attribute from an element."""
    url = str(args.get("url", "")).strip()
    selector = str(args.get("selector", "")).strip()
    attribute = str(args.get("attribute", "")).strip()
    if not url:
        return "Error: url is required"
    if not selector:
        return "Error: selector is required"
    if not attribute:
        return "Error: attribute is required"

    cdp_url = args.get("cdp_url")
    headed = bool(args.get("headed", False))

    bridge_result = await _maybe_execute_extension_bridge("get_attribute", args)
    if bridge_result is not None:
        return bridge_result

    pw = browser = context = page = None
    try:
        pw, browser, context, page = await _page_for(args)
        await page.goto(url, wait_until="domcontentloaded", timeout=30000)
        value = await page.get_attribute(selector, attribute, timeout=10000)
        if value is None:
            return f"Error: attribute '{attribute}' not found on '{selector}'"
        return value

    except Exception as e:
        return f"Error getting attribute '{attribute}' from '{selector}' on {url}: {e}"
    finally:
        if pw:
            try:
                if not cdp_url and browser:
                    await browser.close()
                await pw.stop()
            except Exception:
                pass


async def execute_browser_drag(args: dict) -> str:
    """Drag an element from source selector to target selector."""
    url = str(args.get("url", "")).strip()
    source = str(args.get("source", "")).strip()
    target = str(args.get("target", "")).strip()
    if not url:
        return "Error: url is required"
    if not source or not target:
        return "Error: source and target selectors are required"

    cdp_url = args.get("cdp_url")
    headed = bool(args.get("headed", False))

    bridge_result = await _maybe_execute_extension_bridge("drag", args)
    if bridge_result is not None:
        return bridge_result

    pw = browser = context = page = None
    try:
        pw, browser, context, page = await _page_for(args)
        await page.goto(url, wait_until="domcontentloaded", timeout=30000)
        await page.drag_and_drop(source, target, timeout=15000)
        return f"OK: dragged '{source}' → '{target}' on {url}"

    except Exception as e:
        return f"Error dragging '{source}' → '{target}' on {url}: {e}"
    finally:
        if pw:
            try:
                if not cdp_url and browser:
                    await browser.close()
                await pw.stop()
            except Exception:
                pass


async def execute_browser_upload(args: dict) -> str:
    """Upload a file to a file input element."""
    url = str(args.get("url", "")).strip()
    selector = str(args.get("selector", "")).strip()
    file_path = str(args.get("file_path", "")).strip()
    if not url:
        return "Error: url is required"
    if not selector:
        return "Error: selector is required"
    if not file_path:
        return "Error: file_path is required"

    cdp_url = args.get("cdp_url")
    headed = bool(args.get("headed", False))

    bridge_result = await _maybe_execute_extension_bridge("upload", args)
    if bridge_result is not None:
        return bridge_result

    pw = browser = context = page = None
    try:
        pw, browser, context, page = await _page_for(args)
        await page.goto(url, wait_until="domcontentloaded", timeout=30000)
        await page.set_input_files(selector, file_path, timeout=10000)
        return f"OK: uploaded '{file_path}' to '{selector}' on {url}"

    except Exception as e:
        return f"Error uploading file to '{selector}' on {url}: {e}"
    finally:
        if pw:
            try:
                if not cdp_url and browser:
                    await browser.close()
                await pw.stop()
            except Exception:
                pass


async def execute_browser_session(args: dict, *, typed_media: bool = False) -> str:
    """
    Execute a multi-step browser session — multiple actions on the same page
    without reloading between steps.

    steps: list of action dicts, each with an "action" key:
      { "action": "goto",         "url": "..." }
      { "action": "click",        "selector": "..." }
      { "action": "fill",         "selector": "...", "text": "..." }
      { "action": "scroll",       "x": 0, "y": 500 }
      { "action": "scroll_to",    "selector": "..." }
      { "action": "hover",        "selector": "..." }
      { "action": "screenshot",   "full_page": false }   -> appends base64 to results
      { "action": "get_text" }                           -> appends visible text
      { "action": "evaluate",     "script": "() => ..." }
      { "action": "wait",         "ms": 1000 }

    Returns a summary of each step result.
    """
    url = str(args.get("url", "")).strip()
    steps = args.get("steps", [])
    if not url and not steps:
        return "Error: provide url (initial) and/or steps"

    cdp_url = args.get("cdp_url")
    headed = bool(args.get("headed", False))

    bridge_result = await _maybe_execute_extension_bridge("session", args)
    if bridge_result is not None:
        if typed_media and not bridge_result.startswith("Error:"):
            # The authenticated Chrome extension returns a structured Session
            # step list. Use its declared action, never search the returned
            # page/source text for image-looking strings.
            try:
                envelope = json.loads(bridge_result)
            except (TypeError, ValueError):
                envelope = None
            if isinstance(envelope, dict) and isinstance(envelope.get("steps"), list):
                from tools.registry import StructuredToolOutput
                from tools.typed_media_result import screenshot_tool_result

                parts: list[dict] = []
                summary: list[str] = []
                found_image = False
                partial_error = False
                requested_screenshots = {index for index, step in enumerate(steps) if isinstance(step, dict) and step.get("action") == "screenshot"}
                observed_screenshots = set()
                for raw in envelope["steps"]:
                    if not isinstance(raw, dict):
                        continue
                    step_type = str(raw.get("action") or "")
                    step_no = raw.get("index")
                    label = f"[{step_no}:{step_type}]"
                    if step_type == "screenshot" and step_no in requested_screenshots:
                        observed_screenshots.add(step_no)
                    if step_type == "screenshot" and raw.get("ok") is True:
                        data_url = raw.get("output")
                        try:
                            if not isinstance(data_url, str):
                                raise ValueError("missing screenshot image")
                            header, separator, encoded = data_url.partition(",")
                            if not separator or header.casefold() != "data:image/png;base64":
                                raise ValueError("invalid screenshot envelope")
                            payload = base64.b64decode(encoded, validate=True)
                            native = screenshot_tool_result(
                                payload, f"{label} screenshot captured"
                            )
                        except (ValueError, binascii.Error):
                            partial_error = True
                            line = f"{label} ERROR: screenshot returned invalid image"
                            summary.append(line)
                            parts.append({"type": "text", "text": line})
                            continue
                        summary.append(f"{label} image attached")
                        parts.extend(native.content)
                        found_image = True
                    else:
                        if raw.get("ok") is False:
                            partial_error = True
                        value = raw.get("output") if raw.get("ok") else raw.get("error")
                        line = label + " " + (
                            value if isinstance(value, str)
                            else json.dumps(value, ensure_ascii=False, default=str)
                        )
                        summary.append(line)
                        parts.append({"type": "text", "text": line})
                for missing in sorted(requested_screenshots - observed_screenshots):
                    partial_error = True
                    line = f"[{missing}:screenshot] ERROR: requested screenshot step missing"
                    summary.append(line)
                    parts.append({"type": "text", "text": line})
                if found_image or requested_screenshots:
                    return StructuredToolOutput(
                        output="\n".join(summary), content=parts, is_error=partial_error,
                    )
            if any(
                isinstance(step, dict) and step.get("action") == "screenshot"
                for step in steps
            ):
                return (
                    "Error: browser session screenshot unavailable: legacy worker "
                    "returned unstructured output. Update the browser worker and retry."
                )
        return bridge_result

    pw = browser = context = page = None
    results: list[str] = []
    screenshots: dict[int, dict] = {}
    partial_error = False

    try:
        pw, browser, context, page = await _page_for(args)

        # Navigate to initial URL if provided
        if url:
            await page.goto(url, wait_until="domcontentloaded", timeout=30000)
            results.append(f"[goto] {url}")

        for i, step in enumerate(steps):
            action = str(step.get("action", "")).strip()
            try:
                if action == "goto":
                    dest = str(step["url"])
                    await page.goto(dest, wait_until="domcontentloaded", timeout=30000)
                    results.append(f"[goto] {dest}")

                elif action == "click":
                    sel = str(step["selector"])
                    await page.click(sel, timeout=10000)
                    await asyncio.sleep(0.3)
                    results.append(f"[click] {sel}")

                elif action == "fill":
                    sel = str(step["selector"])
                    text = str(step.get("text", ""))
                    await page.fill(sel, text, timeout=10000)
                    results.append(f"[fill] {sel} = '{text}'")

                elif action == "submit":
                    await page.keyboard.press("Enter")
                    await asyncio.sleep(0.5)
                    results.append("[submit] Enter pressed")

                elif action == "key":
                    key = str(step["key"])
                    sel = step.get("selector")
                    if sel:
                        await page.click(sel, timeout=5000)
                    await page.keyboard.press(key)
                    await asyncio.sleep(0.2)
                    results.append(f"[key] {key}")

                elif action == "scroll":
                    x = int(step.get("x", 0))
                    y = int(step.get("y", 500))
                    await page.mouse.wheel(x, y)
                    results.append(f"[scroll] ({x}, {y})")

                elif action == "scroll_to":
                    sel = str(step["selector"])
                    el = await page.query_selector(sel)
                    if el:
                        await el.scroll_into_view_if_needed()
                        results.append(f"[scroll_to] {sel}")
                    else:
                        results.append(f"[scroll_to] ERROR: '{sel}' not found")

                elif action == "hover":
                    sel = str(step["selector"])
                    await page.hover(sel, timeout=10000)
                    await asyncio.sleep(0.2)
                    results.append(f"[hover] {sel}")

                elif action == "select":
                    sel = str(step["selector"])
                    select_args: dict = {}
                    if "value" in step:
                        select_args["value"] = str(step["value"])
                    elif "label" in step:
                        select_args["label"] = str(step["label"])
                    elif "index" in step:
                        select_args["index"] = int(step["index"])
                    selected = await page.select_option(sel, **select_args, timeout=10000)
                    results.append(f"[select] {sel} → {selected}")

                elif action == "wait_for":
                    sel = str(step["selector"])
                    timeout_ms = int(step.get("timeout_ms", 10000))
                    el = await page.wait_for_selector(sel, timeout=timeout_ms)
                    text = (await el.inner_text())[:200] if el else ""
                    results.append(f"[wait_for] {sel} found — '{text}'")

                elif action == "screenshot":
                    full_page = bool(step.get("full_page", False))
                    png = await page.screenshot(full_page=full_page)
                    if typed_media:
                        from tools.typed_media_result import screenshot_tool_result
                        native = screenshot_tool_result(png, "[screenshot] image attached")
                        screenshots[len(results)] = native.content[-1]
                        results.append("[screenshot] image attached")
                    else:
                        b64 = base64.b64encode(png).decode()
                        results.append(f"[screenshot] base64:{b64}")

                elif action == "get_text":
                    text = await page.evaluate("() => document.body.innerText")
                    max_len = int(step.get("max_length", 5000))
                    results.append(f"[get_text] {text.strip()[:max_len]}")

                elif action == "evaluate":
                    script = str(step["script"])
                    result = await page.evaluate(script)
                    results.append(f"[evaluate] {result}")

                elif action == "wait":
                    ms = int(step.get("ms", 1000))
                    await asyncio.sleep(ms / 1000)
                    results.append(f"[wait] {ms}ms")

                elif action == "back":
                    await page.go_back()
                    results.append("[back]")

                elif action == "forward":
                    await page.go_forward()
                    results.append("[forward]")

                elif action == "reload":
                    await page.reload()
                    results.append("[reload]")

                else:
                    partial_error = True
                    results.append(f"[step {i}] ERROR: unknown action '{action}'")

            except Exception as step_err:
                partial_error = True
                results.append(f"[{action}] ERROR: {step_err}")

        if typed_media and any(
            isinstance(step, dict) and step.get("action") == "screenshot"
            for step in steps
        ):
            from tools.registry import StructuredToolOutput

            # Preserve the original step order with typed text and image parts.
            parts: list[dict] = []
            for index, line in enumerate(results):
                parts.append({"type": "text", "text": line})
                if index in screenshots:
                    parts.append(screenshots[index])
            return StructuredToolOutput(
                output="\n".join(results), content=parts, is_error=partial_error,
            )
        return "\n".join(results)

    except Exception as e:
        return f"Error in browser session: {e}"
    finally:
        if pw:
            try:
                if not cdp_url and browser:
                    await browser.close()
                await pw.stop()
            except Exception:
                pass


async def execute_browser_evaluate(args: dict) -> str:
    """
    Navigate to a URL and run arbitrary JS, returning the result as a string.
    Useful for extracting specific data from a page.
    """
    url = str(args.get("url", "")).strip()
    script = str(args.get("script", "")).strip()
    if not url:
        return "Error: url is required"
    if not script:
        return "Error: script is required"

    cdp_url = args.get("cdp_url")
    headed = bool(args.get("headed", False))
    wait_ms = int(args.get("wait_ms", 1000))

    bridge_result = await _maybe_execute_extension_bridge("evaluate", args)
    if bridge_result is not None:
        return bridge_result

    pw = browser = context = page = None
    try:
        pw, browser, context, page = await _page_for(args)
        await page.goto(url, wait_until="networkidle", timeout=30000)

        if wait_ms > 0:
            await asyncio.sleep(wait_ms / 1000)

        result = await page.evaluate(script)
        return str(result)

    except Exception as e:
        return f"Error evaluating script on {url}: {e}"
    finally:
        if pw:
            try:
                if not cdp_url and browser:
                    await browser.close()
                await pw.stop()
            except Exception:
                pass
