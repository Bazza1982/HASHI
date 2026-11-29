"""``/config her`` — HERV3 Provider configuration entry point.

The command is a thin front end over the same ``HerProviderAdminService`` the
admin HTTP API uses, so both surfaces share one validation, one atomic writer
and one credential store.  Secrets are never echoed back.
"""

from __future__ import annotations

from typing import Any

from orchestrator.her_provider_admin import (
    PROVIDER_ENGINES,
    REASONING_STYLES,
    HerProviderAdminService,
    HerProviderError,
)

USAGE = (
    "/config her — list HERV3 Providers\n"
    "/config her add — show the add template\n"
    "/config her add name=<id> engine=<engine> base_url=<url|host:port>"
    " [api_key=...] [models=a,b] [default_model=a] [efforts=low,high]"
    " [model_efforts=model:low|high] [default_reasoning=high]"
    " [reasoning_style=openai_effort|deepseek_thinking|model_native|none]"
    " [status=stable|provisional|disabled] [skip_test=yes]\n"
    "/config her edit <name> [base_url=...] [models=a,b] [default_model=a]"
    " [api_key=...] [status=disabled] [test=yes]\n"
    "/config her test <name> | /config her remove <name> confirm=yes"
)

ADD_TEMPLATE = (
    "/config her add name=<provider-id> engine=<engine> base_url=<url> "
    "models=<model-a,model-b> default_model=<model-a> "
    "default_reasoning=<low|medium|high> [api_key=...]\n"
    f"Supported engines: {', '.join(PROVIDER_ENGINES)}\n"
    f"reasoning_style: {', '.join(REASONING_STYLES)}\n"
    "In the TUI, /config her add opens a form and collects api_key in a hidden "
    "field; never paste a key into a chat window.\n"
    "Leave api_key out for local endpoints (Ollama / LAN) that need no key."
)


def _probe_failure_text(probe: dict[str, Any], tail: str) -> str:
    """Explain a failed probe without blurring reachable and verified."""

    code = str(probe.get("error_code") or "")
    detail = str(probe.get("error") or code or "unknown error")
    if code == "provider_not_verified":
        return (
            f"{tail.capitalize()}: {detail}\n"
            "The address answered but is not confirmed as an inference service. "
            "Fill models manually and re-run with skip_test=yes to save it as "
            "unverified."
        )
    return (
        f"{tail.capitalize()}: {detail}\n"
        "Re-run with skip_test=yes to save anyway."
    )


def _service(runtime: Any) -> HerProviderAdminService:
    global_config = getattr(runtime, "global_config", None)
    config_path = getattr(global_config, "config_path", None)
    if not config_path:
        raise HerProviderError(
            "This instance has no configuration path",
            error_code="configuration_unavailable",
            status_code=500,
        )
    secrets_path = getattr(global_config, "secrets_path", None)
    return HerProviderAdminService(
        config_path,
        secrets_path or config_path.parent / "secrets.json",
        global_config=global_config,
    )


def _is_authorized(runtime: Any, update: Any) -> bool:
    checker = getattr(runtime, "_is_authorized_user", None)
    user_id = getattr(getattr(update, "effective_user", None), "id", None)
    return bool(checker(user_id)) if callable(checker) else True


async def _reply(runtime: Any, update: Any, text: str) -> None:
    responder = getattr(runtime, "_reply_text", None)
    if callable(responder):
        await responder(update, text)
        return
    message = getattr(update, "effective_message", None)
    if message is not None:
        await message.reply_text(text)


def _tokens(args: list[str]) -> tuple[list[str], dict[str, str]]:
    """Split ``key=value`` pairs from positional words."""

    positional: list[str] = []
    options: dict[str, str] = {}
    for raw in args:
        text = str(raw or "").strip()
        if not text:
            continue
        if "=" in text:
            key, value = text.split("=", 1)
            options[key.strip().casefold()] = value.strip()
        else:
            positional.append(text)
    return positional, options


def _truthy(value: str | None) -> bool:
    return str(value or "").strip().casefold() in {"yes", "y", "true", "1", "on"}


def _provider_lines(providers: list[dict[str, Any]]) -> list[str]:
    if not providers:
        return ["No HERV3 Provider is configured. Use /config her add to create one."]
    lines = [f"HERV3 Providers ({len(providers)})"]
    for provider in providers:
        models = provider.get("models") or []
        secret = "key set" if provider.get("secret_configured") else "no key"
        default = provider.get("default_model") or "-"
        lines.append(
            f"• {provider['name']} · {provider['engine']} · {provider['status']}"
            f" · {secret} · {len(models)} model(s) · default {default}"
            f"\n    {provider.get('base_url') or ''}"
        )
    return lines


def _payload_from(options: dict[str, str]) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    for key in ("name", "engine", "base_url", "api_key", "default_model", "fast_model",
                "pro_model", "default_reasoning", "default_effort", "reasoning_style",
                "status"):
        if key in options:
            payload[key] = options[key]
    if "models" in options:
        payload["models"] = [
            part for part in options["models"].replace(",", " ").split() if part
        ]
    if "efforts" in options:
        payload["efforts"] = [
            part for part in options["efforts"].replace(",", " ").split() if part
        ]
    if "model_efforts" in options:
        mapping: dict[str, list[str]] = {}
        for entry in options["model_efforts"].split(";"):
            if not entry.strip():
                continue
            model, _, values = entry.partition(":")
            mapping[model.strip()] = [part for part in values.replace(",", " ").replace("|", " ").split() if part]
        payload["model_efforts"] = mapping
    return payload


async def config_command(runtime: Any, update: Any, context: Any) -> None:  # noqa: C901 - bounded routing
    if not _is_authorized(runtime, update):
        return
    positional, options = _tokens(list(getattr(context, "args", None) or []))
    if not positional:
        await _reply(runtime, update, "HASHI configuration\n\n" + USAGE)
        return
    scope = positional[0].casefold()
    if scope not in {"her", "herv3", "her-v3", "herv2"}:
        await _reply(runtime, update, USAGE)
        return
    action = positional[1].casefold() if len(positional) > 1 else "list"
    try:
        service = _service(runtime)
        if action in {"list", "show"}:
            await _reply(runtime, update, "\n".join(_provider_lines(service.list_providers())))
            return
        if action == "add" and len(positional) == 2 and not options:
            await _reply(runtime, update, ADD_TEMPLATE)
            return
        if action == "add":
            payload = _payload_from(options)
            if not _truthy(options.get("skip_test")):
                probe = await service.test_connection(
                    engine=payload.get("engine"),
                    base_url=payload.get("base_url"),
                    api_key=payload.get("api_key"),
                    default_model=payload.get("default_model"),
                )
                if not probe.get("ok"):
                    await _reply(
                        runtime,
                        update,
                        _probe_failure_text(probe, "nothing was saved"),
                    )
                    return
                discovered = probe.get("models") or []
                if discovered and not payload.get("models"):
                    payload["models"] = discovered
                    payload.setdefault("default_model", discovered[0])
            result = service.create_provider(payload)
            service.apply_runtime_state(getattr(runtime.backend_manager, "secrets", None))
            state = (
                " Connectivity was not verified (skip_test)."
                if _truthy(options.get("skip_test"))
                else ""
            )
            await _reply(
                runtime,
                update,
                f"Saved Provider {result['provider']['name']} "
                f"({result['provider']['engine']}).{state} "
                "Workers pick this up after the next restart.",
            )
            return
        if action in {"edit", "update", "set"}:
            if len(positional) < 3:
                await _reply(runtime, update, "Usage: /config her edit <name> field=value ...")
                return
            name = positional[2]
            payload = _payload_from(options)
            if _truthy(options.get("test")):
                probe = await service.test_connection(
                    provider=name,
                    base_url=payload.get("base_url"),
                    api_key=payload.get("api_key"),
                )
                if not probe.get("ok"):
                    await _reply(
                        runtime,
                        update,
                        _probe_failure_text(
                            probe, f"nothing was saved for {name}"
                        ),
                    )
                    return
            result = service.update_provider(name, payload)
            service.apply_runtime_state(getattr(runtime.backend_manager, "secrets", None))
            await _reply(runtime, update, f"Updated Provider {result['provider']['name']}.")
            return
        if action == "remove" or action == "delete":
            if len(positional) < 3:
                await _reply(runtime, update, "Usage: /config her remove <name> confirm=yes")
                return
            name = positional[2]
            if not _truthy(options.get("confirm")):
                provider = service.get_provider(name)
                await _reply(
                    runtime,
                    update,
                    f"Will remove Provider {provider['name']} ({provider['engine']}).\n"
                    f"Re-send: /config her remove {provider['name']} confirm=yes",
                )
                return
            result = service.delete_provider(name)
            service.apply_runtime_state(getattr(runtime.backend_manager, "secrets", None))
            await _reply(runtime, update, f"Removed Provider {result['deleted']}.")
            return
        if action == "test":
            if len(positional) < 3:
                await _reply(runtime, update, "Usage: /config her test <name>")
                return
            probe = await service.test_connection(provider=positional[2])
            if probe.get("ok"):
                models = probe.get("models") or []
                listing = ", ".join(models[:20]) if models else "no model list advertised"
                await _reply(
                    runtime,
                    update,
                    f"{positional[2]}: verified and reachable "
                    f"({probe.get('latency_ms')} ms).\n{listing}",
                )
            else:
                reach = "reachable" if probe.get("reachable") else "unreachable"
                await _reply(
                    runtime,
                    update,
                    f"{positional[2]}: {reach}, not verified — "
                    f"{probe.get('error') or probe.get('error_code')}",
                )
            return
        await _reply(runtime, update, USAGE)
    except HerProviderError as exc:
        await _reply(runtime, update, f"✗ {exc}")
# HASHI-Fingerprint: hfp_1b24dadc73a24a379186f6abc7ae4643
