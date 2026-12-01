"""Trusted per-Agent Bot API endpoint configuration shared by both connectors."""
from __future__ import annotations

import ipaddress
from typing import Any
from urllib.parse import urlsplit

# A LOCAL MODE Agent (Workbench + WhatsApp only) carries this sentinel instead
# of a Bot API token. It is a marker, never a credential.
LOCAL_MODE_TOKEN = "WORKBENCH_ONLY_NO_TOKEN"


def telegram_configured(runtime: Any) -> bool:
    """True only when this Agent was given a real Telegram Bot API token.

    LOCAL MODE Agents have no Telegram bot at all, so every Telegram call they
    make is a guaranteed ``InvalidToken``. Callers use this to stay silent
    instead of reporting a disconnected Telegram on every turn. A real token
    whose ingress merely dropped is still configured and keeps reporting.
    """

    token = getattr(runtime, "token", None)
    if token is None:
        # A partial runtime that exposes no credential at all keeps the
        # established behaviour: silence is reserved for a real missing bot.
        return True
    value = str(token).strip()
    return bool(value) and value != LOCAL_MODE_TOKEN


def bot_api_root(config) -> str | None:
    value = str((getattr(config, "extra", None) or {}).get("telegram_api_url") or "").strip()
    if not value:
        return None
    parsed = urlsplit(value)
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname
            or parsed.username or parsed.password or parsed.query or parsed.fragment
            or parsed.path not in {"", "/"}):
        raise ValueError("telegram_api_url requires an HTTP(S) origin without credentials")
    if parsed.scheme == "http":
        try:
            local = ipaddress.ip_address(parsed.hostname).is_loopback
        except ValueError:
            local = parsed.hostname.casefold() == "localhost"
        if not local:
            raise ValueError("Unencrypted Telegram Bot API must use loopback")
    return value.rstrip("/")


def bot_api_kwargs(config) -> dict[str, str]:
    root = bot_api_root(config)
    return {} if root is None else {
        "base_url": root + "/bot",
        "base_file_url": root + "/file/bot",
    }
# HASHI-Fingerprint: hfp_5ee47e44a994454286b6ebac689b8cc9
