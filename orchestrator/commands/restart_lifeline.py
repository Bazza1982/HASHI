from __future__ import annotations

import asyncio
import logging
from typing import Any

from orchestrator import ui_language
from orchestrator.command_registry import RuntimeCommand
from orchestrator.commands import api_restart as legacy_restart
from orchestrator.restart_provider import (
    RestartProviderError,
    local_restart_provider,
    peer_restart_provider,
    restart_via_provider,
)

logger = logging.getLogger("BridgeU.RuntimeCommands.RestartLifeline")
_REMOTE_RESTART_INFLIGHT_ATTR = "_remote_restart_inflight"


def _target_argument(context: Any) -> str | None:
    args = [
        str(item).strip()
        for item in (getattr(context, "args", []) or [])
        if str(item).strip()
    ]
    if not args:
        return None
    target = args[0]
    if target.startswith("@"):
        target = target[1:]
    return target.strip().upper() or None


def _local_instance(runtime: Any) -> str:
    return str(legacy_restart._instance_id(runtime) or "HASHI").strip().upper()


async def _dispatch_remote_restart(
    runtime: Any,
    chat_id: int | None,
    provider: dict[str, Any],
    *,
    reason: str,
    request_source: str,
    origin: dict[str, Any] | None = None,
    locale: str | None = None,
) -> None:
    target = str(provider.get("target_instance") or "HASHI").upper()

    async def notice(text, *, unconfirmed=False):
        if origin:
            from orchestrator.frontend_notice_delivery import publish_runtime_notice

            await publish_runtime_notice(runtime, origin=origin, text=text,
                publication_id=str(origin["notice_id"]) + (":unconfirmed" if unconfirmed else ""))
        elif chat_id is not None:
            await runtime._send_text(chat_id, text)

    try:
        try:
            code, payload = await asyncio.to_thread(
                restart_via_provider,
                provider,
                reason=reason,
                requester_agent=str(getattr(runtime, "name", "") or ""),
                request_source=request_source,
                **({"notify_origin": origin, "notify_locale": locale} if origin else {}),
                timeout=25,
            )
        except Exception as exc:
            logger.warning("Trusted Remote restart request for %s failed: %s", target, exc)
            if isinstance(exc, RestartProviderError):
                await notice(ui_language.tr("api.restart.failed", locale=locale, reason=str(exc)))
            else:
                await notice(ui_language.tr("api.restart.ack_unknown", locale=locale), unconfirmed=True)
            return
        # New Remote owns a durable terminal notice independently of this
        # Worker. Never race it with another default-address completion send.
        if payload.get("notify_origin"):
            return
        if code != 0:
            detail = payload.get("error") or payload.get("detail") or "remote error"
            logger.warning("Trusted Remote restart rejected for %s: %s", target, detail)
            await notice(ui_language.tr("api.restart.failed", locale=locale, reason=str(detail)))
            return
        verified, detail = legacy_restart._verified_restart_receipt(
            payload,
            expected_target=target,
        )
        if not verified:
            logger.warning(
                "Trusted Remote returned an unverified restart result for %s: %s",
                target,
                detail,
            )
            await notice(ui_language.tr("api.restart.failed", locale=locale, reason=str(detail)))
            return
        with ui_language.language_scope(runtime, locale=locale):
            await notice(legacy_restart._restart_completed_text(payload))
    finally:
        setattr(runtime, _REMOTE_RESTART_INFLIGHT_ATTR, False)


async def restart_command(runtime: Any, update: Any, context: Any) -> None:
    """Cold restart self or a trusted peer through a surviving Hashi Remote.

    `/restart` restarts the local instance. `/restart INSTANCE` restarts a peer.
    Peer restart is only exposed after the local Remote records an accepted
    handshake and the running target still advertises rescue_restart. Child or
    supervised mode is diagnostic, not an authorization gate. The provider is
    revalidated immediately before the POST.
    """

    if not legacy_restart._authorized(runtime, update):
        return
    if getattr(runtime, _REMOTE_RESTART_INFLIGHT_ATTR, False) or getattr(
        runtime, legacy_restart._RESTART_INFLIGHT_ATTR, False
    ):
        await runtime._reply_text(update, ui_language.tr("api.restart.in_progress"))
        return

    requested_target = _target_argument(context)
    local_instance = _local_instance(runtime)
    hashi_root = legacy_restart._hashi_root(runtime)
    target = requested_target or local_instance
    request_source = legacy_restart._restart_request_source(context)

    try:
        if target == local_instance:
            provider = await asyncio.to_thread(
                local_restart_provider,
                instance_id=local_instance,
                hashi_root=hashi_root,
            )
        else:
            provider = await asyncio.to_thread(
                peer_restart_provider,
                target,
                source_instance=local_instance,
                hashi_root=hashi_root,
            )
    except RestartProviderError as exc:
        if target != local_instance:
            await runtime._reply_text(
                update,
                ui_language.tr("api.restart.failed", reason=str(exc)),
            )
            return
        logger.info("Local Remote restart provider unavailable: %s", exc)
        await runtime._reply_text(
            update,
            ui_language.tr("api.restart.remote_unavailable"),
        )
        return
    except Exception as exc:
        if target != local_instance:
            await runtime._reply_text(
                update,
                ui_language.tr("api.restart.failed", reason=str(exc)),
            )
            return
        logger.info("Local Remote restart probe failed: %s", exc)
        await runtime._reply_text(
            update,
            ui_language.tr("api.restart.remote_unavailable"),
        )
        return

    setattr(runtime, _REMOTE_RESTART_INFLIGHT_ATTR, True)
    from orchestrator.runtime_reboot import origin_from_update
    from uuid import uuid4

    origin = origin_from_update(runtime, update)
    origin.update(instance_id=local_instance, agent_id=runtime.name,
                  notice_id="restart:" + str(getattr(update, "update_id", None) or uuid4().hex))
    # Use the same bound request locale for both Workbench receipts.
    locale = (ui_language.current_locale() if origin.get("surface") in {"workbench", "backend_api"}
              else ui_language.preferred_locale(runtime, update))
    chat_id = getattr(getattr(update, "effective_chat", None), "id", None)
    await runtime._reply_text(
        update,
        ui_language.tr("api.restart.requested", instance=target),
    )
    reason = f"{request_source} /restart {target} via trusted Hashi Remote"
    if target == local_instance:
        try:
            code, receipt = await asyncio.to_thread(
                restart_via_provider, provider, reason=reason, requester_agent=runtime.name,
                request_source=request_source, notify_origin=origin, notify_locale=locale,
                detached=True, timeout=25,
            )
            if code != 0 or receipt.get("state") not in {"accepted", "verifying", "completed"}:
                raise RestartProviderError("Remote did not accept the restart")
            from remote.restart_receipts import project_restart
            operation = project_restart(receipt, instance_id=local_instance,
                owner_id=origin["owner_id"], agent_id=runtime.name)
            if operation is None:
                raise RestartProviderError("Remote restart receipt identity mismatch")
            return {**legacy_restart._cold_restart_result(accepted=True), "operation": operation}
        except Exception:
            logger.exception("Remote restart admission could not be confirmed")
            return legacy_restart._cold_restart_result(accepted=False, reason="restart_admission_unconfirmed")
        finally:
            setattr(runtime, _REMOTE_RESTART_INFLIGHT_ATTR, False)
    asyncio.create_task(
        _dispatch_remote_restart(
            runtime,
            chat_id,
            provider,
            reason=reason,
            request_source=request_source,
            origin=origin,
            locale=locale,
        )
    )


COMMANDS = [
    RuntimeCommand(
        name="restart",
        description="Hard restart this HASHI or a trusted peer [INSTANCE]",
        callback=restart_command,
    )
]
# HASHI-Fingerprint: hfp_652f0a732cbb4596bbbb55f8b5e530fb
