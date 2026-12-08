from __future__ import annotations

import asyncio
import time
from collections.abc import Mapping
from typing import Any

from orchestrator import (
    frontend_incremental_delivery,
    runtime_background_status,
    runtime_delivery,
    runtime_delivery_order,
    runtime_pipeline,
    runtime_session,
    runtime_workzone,
    terminal_console,
)
from orchestrator.config import SESSION_RESET_SOURCE
from orchestrator.memory_plus_mode import (
    ensure_memory_plus_observer,
    is_memory_plus_enabled,
    migrate_legacy_memory_plus_runtime,
    prepare_memory_plus_store,
)

RUNTIME_TASK_SHUTDOWN_TIMEOUT_SECONDS = 5.0
from orchestrator.lifecycle_timing import timed, span
RUNTIME_SERVICE_SHUTDOWN_TIMEOUT_SECONDS = 5.0
# python-telegram-bot's default getUpdates request timeout is also 5 seconds.
# Updater.stop() performs one final, non-long-polling getUpdates request, so a
# matching outer deadline can cancel an otherwise healthy shutdown at the exact
# moment the request layer is about to return (for example during a transient
# Telegram 502).  Keep enough headroom for that cleanup request to settle while
# remaining inside the per-runtime teardown deadline.
RUNTIME_TELEGRAM_UPDATER_SHUTDOWN_TIMEOUT_SECONDS = 10.0

# A claim that never executed a write leaves the durable Run ``queued``, so the
# same request can still be served later.  Rather than commit a failure the user
# cannot retry, the item waits out the busy writer in place, bounded by the same
# window the previous single wait allowed.  Waiting in place -- instead of
# parking the item in a timer and re-queueing it -- keeps the turn slot it was
# dequeued with, so the Session order, the frozen admission snapshot and every
# existing stop path stay exactly as they were.
BUSY_CLAIM_RETRY_LIMIT = 60
BUSY_CLAIM_RETRY_BUDGET_SECONDS = 30.0
BUSY_CLAIM_RETRY_DELAY_SECONDS = 0.5


def _agent_stop_epoch(runtime: Any) -> int:
    """The runtime stop fence every existing stop path already advances."""

    try:
        return max(0, int(getattr(runtime, "_agent_stop_epoch", 0) or 0))
    except (TypeError, ValueError):
        return 0


def _stopped_by_user(runtime: Any, item: Any, epoch_at_start: int) -> bool:
    """Was this cancelled wait cancelled by a user stop rather than a shutdown?

    ``/stop`` both marks the exact request and advances the runtime stop fence,
    whose existing meaning is "everything from before this point is stopped"
    (that is what the queue recall and the reboot capture already read).  An
    ordinary queue or Worker shutdown does neither, so it must not invent a user
    stop.
    """

    from orchestrator import runtime_cancel

    if item.request_id in runtime_cancel.requested_ids(runtime):
        return True
    return _agent_stop_epoch(runtime) > epoch_at_start


async def _claim_queue_item_waiting_for_writer(runtime: Any, item: Any) -> Any:
    """Claim this queued Run, retrying while the writer is briefly busy.

    ``mark_request_running`` spends a short bounded writer budget and raises
    ``WriteReservationBusy`` only when nothing was executed or committed, so the
    durable Run is still ``queued`` and the request is still serviceable.  The
    wait holds the Session this item already owns: a later request of the same
    Session cannot overtake it, other Sessions keep running, and a stop that
    lands during the wait still wins.  Returns ``None`` when the item must not
    start a turn at all.
    """

    from orchestrator import runtime_cancel
    from orchestrator.session_store import WriteReservationBusy

    deadline = time.monotonic() + BUSY_CLAIM_RETRY_BUDGET_SECONDS
    attempt = 0
    stop_epoch_at_start = _agent_stop_epoch(runtime)
    try:
        while True:
            try:
                async with runtime_cancel.transition_lock(runtime):
                    if (item.request_id in runtime_cancel.requested_ids(runtime)
                            or runtime_cancel.queued_run_is_terminal(runtime, item)):
                        runtime_cancel.requested_ids(runtime).discard(item.request_id)
                        await runtime_cancel.finish_queued_request(runtime, item)
                        return None
                    if not item.prompt or not item.prompt.strip():
                        runtime.logger.debug(f"Skipping empty prompt in queue (source={item.source}, id={item.request_id})")
                        return None
                    refusal = runtime_pipeline.turn_admission_refusal(runtime)
                    if refusal:
                        # Every enqueue path (user turn, Remote, bridge,
                        # scheduler) is claimed here, so a dispatched policy is
                        # consulted once, where the work would actually start.
                        runtime.logger.info(
                            "Refusing a new turn by policy (source=%s, id=%s): %s",
                            item.source,
                            item.request_id,
                            refusal,
                        )
                        await runtime_cancel.finish_queued_request(
                            runtime, item, error=refusal
                        )
                        return None
                    return runtime_pipeline.begin_queue_item(runtime, item)
            except WriteReservationBusy:
                attempt += 1
                if attempt > BUSY_CLAIM_RETRY_LIMIT or time.monotonic() >= deadline:
                    raise
                runtime.error_logger.warning(
                    "Writer busy before claim for %s: retrying in place (attempt %d, delay %.2fs)",
                    getattr(item, "request_id", "unknown"),
                    attempt,
                    BUSY_CLAIM_RETRY_DELAY_SECONDS,
                )
            await asyncio.sleep(BUSY_CLAIM_RETRY_DELAY_SECONDS)
    except asyncio.CancelledError:
        # A stop still wins while the claim waits: nothing was claimed, so settle
        # the queued Run through the normal terminal path instead of leaving it
        # behind in the queue.  A queue or Worker shutdown cancels the same task
        # without asking for a stop, though, and it must keep the pre-existing
        # wrap-up semantics: an unclaimed request stays queued and is admitted
        # again after restart, never persisted as a terminal user stop.
        if _stopped_by_user(runtime, item, stop_epoch_at_start):
            try:
                if not runtime_cancel.queued_run_is_terminal(runtime, item):
                    await runtime_cancel.finish_queued_request(
                        runtime,
                        item,
                        error="Cancelled while waiting for the writer",
                    )
            except Exception as terminal_exc:
                runtime.error_logger.exception(
                    "Queued-claim stop terminal persistence failed: "
                    f"{type(terminal_exc).__name__}: {terminal_exc}"
                )
            except asyncio.CancelledError:
                pass
        else:
            runtime.logger.debug(
                "Queue cancelled while waiting for the writer; leaving %s queued",
                getattr(item, "request_id", "unknown"),
            )
        raise


def arm_hchat_egress_fence_for_request(runtime: Any, item: Any) -> None:
    """Arm the send fence for the act-on-reply turn that is about to run.

    The fence belongs to the turn that reads the reply.  Arming it when the
    turn starts -- instead of when the request is admitted -- means a repeated
    delivery that reuses the existing Run cannot leave an ownerless entry
    behind, because no turn starts and nothing is armed.
    """

    metadata = getattr(item, "request_metadata", None)
    if not isinstance(metadata, dict) or not metadata.get("hchat_act_on_reply"):
        return
    arm = getattr(runtime, "arm_hchat_egress_fence_for_turn", None)
    if not callable(arm):
        return
    try:
        arm(metadata)
    except Exception as exc:  # pragma: no cover - defensive logging
        runtime.error_logger.warning(
            "HChat egress fence arming failed for %s: %s: %s",
            getattr(item, "request_id", "unknown"),
            type(exc).__name__,
            exc,
        )


def release_hchat_egress_fence_for_request(runtime: Any, item: Any) -> None:
    """Release the send fence that this turn armed, whatever its outcome was.

    An act-on-reply turn may end normally, fail, or be cancelled, and none of
    those paths necessarily reaches the automatic reply method.  The turn's own
    lifecycle is the only point that runs for all three, so the fence it armed
    is released here rather than from the reply route.
    """

    metadata = getattr(item, "request_metadata", None)
    if not isinstance(metadata, Mapping) or not metadata.get("hchat_act_on_reply"):
        return
    release = getattr(runtime, "release_hchat_egress_fence", None)
    if release is None:
        return
    try:
        release(metadata)
    except Exception as exc:  # pragma: no cover - defensive logging
        runtime.error_logger.warning(
            "HChat egress fence release failed for %s: %s: %s",
            getattr(item, "request_id", "unknown"),
            type(exc).__name__,
            exc,
        )


async def release_capability_task(runtime: Any, request_id: str) -> None:
    """Release PAO's device/browser binding once the whole Run is terminal."""

    facade = getattr(runtime, "orchestrator", None)
    release = getattr(facade, "cancel_capability_task", None)
    if not callable(release) or not str(request_id or "").strip():
        return
    try:
        await release(str(request_id))
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        runtime.error_logger.warning(
            "Capability task cleanup failed for %s: %s: %s",
            request_id,
            type(exc).__name__,
            exc,
        )


async def _publish_worker_metadata(runtime: Any, *, transition: str) -> None:
    """Republish Worker-owned runtime state without becoming its state owner."""

    publisher = getattr(runtime, "_publish_worker_metadata", None)
    if not callable(publisher):
        return
    try:
        from orchestrator.runtime_execution import bind
        with bind(None):
            await publisher()
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        runtime.error_logger.warning(
            "Worker metadata publication failed after "
            f"{transition}: {type(exc).__name__}: {exc}"
        )


def _consume_shutdown_task_result(task: asyncio.Future) -> None:
    try:
        task.result()
    except (asyncio.CancelledError, Exception):
        pass


async def _settle_shutdown_task(
    runtime: Any,
    task: asyncio.Future,
    *,
    label: str,
    timeout_s: float,
    cancel_first: bool,
    allow_exception: bool = False,
) -> bool:
    if cancel_first:
        task.cancel()
    try:
        done, _pending = await asyncio.wait({task}, timeout=timeout_s)
    except asyncio.CancelledError:
        task.cancel()
        if not task.done():
            task.add_done_callback(_consume_shutdown_task_result)
        raise
    if task not in done:
        task.cancel()
        task.add_done_callback(_consume_shutdown_task_result)
        runtime.error_logger.warning(
            f"Shutdown step '{label}' timed out after {timeout_s:.1f}s."
        )
        return False
    try:
        task.result()
    except asyncio.CancelledError:
        return True
    except Exception as exc:
        runtime.error_logger.warning(
            f"Shutdown step '{label}' failed: {type(exc).__name__}: {exc}"
        )
        return allow_exception
    return True


async def _run_shutdown_step(
    runtime: Any,
    awaitable,
    *,
    label: str,
    timeout_s: float | None = None,
    allow_exception: bool = False,
) -> bool:
    if timeout_s is None:
        timeout_s = RUNTIME_SERVICE_SHUTDOWN_TIMEOUT_SECONDS
    task = asyncio.create_task(awaitable, name=f"shutdown-{runtime.name}-{label}")
    return await _settle_shutdown_task(
        runtime,
        task,
        label=label,
        timeout_s=timeout_s,
        cancel_first=False,
        allow_exception=allow_exception,
    )


@timed("agent.initialize")
async def initialize(runtime: Any) -> bool:
    runtime.logger.info(f"Initializing flex agent '{runtime.name}'...")
    permission_settings = getattr(runtime.backend_manager, "_agent_permission_settings", None)
    if callable(permission_settings):
        settings, _ = permission_settings()
        if settings is not None and settings.requested_level.value != "L0":
            from orchestrator.permissions.bootstrap import bind_agent

            await bind_agent(runtime)
    with span("agent.backend_initialize", agent=runtime.name):
        result = await runtime.backend_manager.initialize_active_backend()
    if result:
        if str(getattr(runtime.config, "active_backend", "")) == "her-v2":
            from orchestrator.context_compaction import ensure_route_state

            if ensure_route_state(runtime):
                runtime.logger.info(
                    "Persisted HER v2 Compact default: active Quick/Light at high effort"
                )
        migrated = migrate_legacy_memory_plus_runtime(runtime)
        if is_memory_plus_enabled(runtime.workspace_dir):
            ensure_memory_plus_observer(runtime.workspace_dir)
            prepare_memory_plus_store(runtime.workspace_dir)
        if migrated:
            runtime.logger.info(
                "Migrated legacy memory+ mode to mode=%s with continuity enabled",
                runtime.backend_manager.agent_mode,
            )
    with span("agent.reload_observers", agent=runtime.name):
        runtime.reload_post_turn_observers()
    if result:
        from orchestrator.runtime_model_selection import (
            schedule_current_model_metadata,
        )

        schedule_current_model_metadata(runtime)
        backend = runtime.backend_manager.current_backend
        supports_sessions = bool(
            getattr(getattr(backend, "capabilities", None), "supports_sessions", False)
        )
        session_enabled = runtime.backend_manager.agent_mode == "fixed" and supports_sessions
        if hasattr(backend, "set_session_mode"):
            backend.set_session_mode(session_enabled)
        if session_enabled:
            runtime.logger.info(
                f"fixed mode active — session persistence enabled on {runtime.config.active_backend}"
            )
        runtime_session.start_automatic_promotion(runtime)
        frontend_incremental_delivery.start_incremental_telegram_delivery(runtime)
        permission_owner = getattr(runtime, "permission_runs", None)
        if permission_owner is not None:
            await permission_owner.start()
    return result


async def shutdown(runtime: Any) -> None:
    runtime.logger.info(f"Shutting down flex agent '{runtime.name}'...")
    runtime.is_shutting_down = True
    frontend_incremental_delivery.unbind_telegram_delivery_wakeup(runtime)
    frontend_incremental_delivery.notify_incremental_telegram_delivery(runtime)
    speech_tasks = getattr(runtime, "_speech_tasks", None)
    clean_speech = True
    if speech_tasks is not None:
        clean_speech = await _run_shutdown_step(
            runtime, speech_tasks.close(), label="speech-tasks", timeout_s=5.0,
        )
        if clean_speech:
            runtime._speech_tasks = None
    permission_owner = getattr(runtime, "permission_runs", None)
    clean_permissions = True
    if permission_owner is not None:
        clean_permissions = await _run_shutdown_step(
            runtime, permission_owner.close(), label="permission-epochs", timeout_s=5.0,
        )
    promotion_task = getattr(runtime, "_session_promotion_task", None)
    if isinstance(promotion_task, asyncio.Task):
        clean_promotion = await _settle_shutdown_task(
            runtime,
            promotion_task,
            label="session-promotion",
            timeout_s=RUNTIME_TASK_SHUTDOWN_TIMEOUT_SECONDS,
            cancel_first=True,
        )
        runtime._session_promotion_task = None
    else:
        clean_promotion = True
    incremental_task = getattr(runtime, "_incremental_telegram_delivery_task", None)
    if isinstance(incremental_task, asyncio.Task):
        clean_incremental = await _settle_shutdown_task(
            runtime,
            incremental_task,
            label="incremental-telegram-delivery",
            timeout_s=RUNTIME_TASK_SHUTDOWN_TIMEOUT_SECONDS,
            cancel_first=True,
        )
        runtime._incremental_telegram_delivery_task = None
    else:
        clean_incremental = True
    try:
        from orchestrator.context_compaction import cancel_runtime_compaction

        await cancel_runtime_compaction(runtime)
    except Exception as exc:
        runtime.error_logger.warning(
            "Context compaction cancellation warning during shutdown: %s: %s",
            type(exc).__name__,
            exc,
        )
    clean_retry = await _cancel_tasks(
        runtime,
        runtime._scheduled_retry_tasks,
        label="retry-tasks",
    )
    clean = clean_speech and clean_permissions and clean_promotion and clean_incremental and clean_retry
    clean = (
        await _cancel_tasks(
            runtime,
            getattr(runtime, "_context_compaction_tasks", set()),
            label="context-compaction-tasks",
        )
        and clean
    )
    long_batch_tasks = {
        task
        for task in (
            getattr(runtime, "_long_buffer_timeout_task", None),
            getattr(runtime, "_long_finalize_task", None),
        )
        if isinstance(task, asyncio.Task)
    }
    clean = (
        await _cancel_tasks(
            runtime,
            long_batch_tasks,
            label="long-batch-tasks",
        )
        and clean
    )
    runtime._long_buffer_timeout_task = None
    runtime._long_finalize_task = None
    clean = (
        await _cancel_tasks(
            runtime,
            getattr(runtime, "_persona_background_status_tasks", set()),
            label="persona-status-tasks",
        )
        and clean
    )
    clean = (
        await _cancel_tasks(
            runtime,
            runtime._background_tasks,
            label="background-tasks",
        )
        and clean
    )
    if runtime.process_task:
        process_stopped = await _settle_shutdown_task(
            runtime,
            runtime.process_task,
            label="queue-processor",
            timeout_s=RUNTIME_TASK_SHUTDOWN_TIMEOUT_SECONDS,
            cancel_first=True,
        )
        clean = process_stopped and clean
        if process_stopped:
            runtime.process_task = None
    from orchestrator.frontend_call.transient_live_media import clear_live_frames

    clear_live_frames(runtime)
    clean = (
        await _run_shutdown_step(
            runtime,
            runtime.backend_manager.shutdown(),
            label="backend",
        )
        and clean
    )
    control_lane = getattr(runtime, "control_lane", None)
    if control_lane is not None:
        clean = (
            await _run_shutdown_step(
                runtime,
                asyncio.to_thread(control_lane.close),
                label="agent-control-lane",
            )
            and clean
        )

    if runtime.startup_success:
        telegram_steps = []
        if getattr(runtime.app.updater, "running", False):
            telegram_steps.append(
                (
                "telegram-updater",
                runtime.app.updater.stop,
                RUNTIME_TELEGRAM_UPDATER_SHUTDOWN_TIMEOUT_SECONDS,
                )
            )
        if getattr(runtime.app, "running", False):
            telegram_steps.append(
                (
                "telegram-app-stop",
                runtime.app.stop,
                RUNTIME_SERVICE_SHUTDOWN_TIMEOUT_SECONDS,
                )
            )
        telegram_steps.append(
            (
                "telegram-app-shutdown",
                runtime.app.shutdown,
                RUNTIME_SERVICE_SHUTDOWN_TIMEOUT_SECONDS,
            )
        )
        for label, action, timeout_s in telegram_steps:
            clean = (
                await _run_shutdown_step(
                    runtime,
                    action(),
                    label=label,
                    timeout_s=timeout_s,
                    allow_exception=True,
                )
                and clean
            )
        if clean:
            runtime.logger.info("Telegram app shut down cleanly.")

    canonical_audit_buffer = getattr(runtime, "canonical_audit_buffer", None)
    if canonical_audit_buffer is not None:
        clean = (
            await _run_shutdown_step(
                runtime,
                asyncio.to_thread(canonical_audit_buffer.close),
                label="canonical-audit-buffer",
            )
            and clean
        )

    runtime._mark_runtime_shutdown(clean=clean)
    if not clean:
        raise RuntimeError(
            "Runtime shutdown was incomplete; at least one task or service exceeded "
            "its shutdown deadline."
        )


async def process_queue(runtime: Any) -> None:
    from orchestrator.runtime_execution import SessionQueue, process_sessions
    runtime.logger.info("Flex queue processor started.")
    try:
        if isinstance(runtime.queue, SessionQueue):
            await process_sessions(runtime, _process_single_item)
        else:
            while True:
                item = await runtime.queue.get()
                await _process_single_item(runtime, item)
    except asyncio.CancelledError:
        return


async def _process_single_item(runtime: Any, item: Any) -> None:
    from orchestrator import runtime_cancel

    feedback = None
    feedback_cleaned = False
    try:
        queue_start = await _claim_queue_item_waiting_for_writer(runtime, item)
        if queue_start is None:
            return
        await _publish_worker_metadata(
            runtime,
            transition="request start",
        )
        is_bridge_request = queue_start.is_bridge_request
        queued_at = queue_start.queued_at
        queued_monotonic = queue_start.queued_monotonic
        queue_wait_s = queue_start.queue_wait_s
        remote_backend_block = runtime._remote_backend_block_reason(item.source)
        if remote_backend_block:
            runtime.error_logger.warning(remote_backend_block)
            if item.deliver_to_telegram:
                await runtime.send_long_message(
                    item.chat_id,
                    f"⚠️ {remote_backend_block}",
                    request_id=item.request_id,
                    purpose="remote-backend-policy",
                )
            await runtime._notify_request_listeners(
                item.request_id,
                {
                    "request_id": item.request_id,
                    "success": False,
                    "text": None,
                    "error": remote_backend_block,
                    "error_code": "REMOTE_BACKEND_BLOCKED",
                    "error_retryable": False,
                    "source": item.source,
                    "summary": item.summary,
                },
            )
            return
        # The turn is now going to run, so the act-on-reply fence is armed here
        # rather than at admission (where a reusable Run could own no turn).
        arm_hchat_egress_fence_for_request(runtime, item)
        await runtime_workzone.activate_backend_state(runtime)
        turn_prompt = await runtime_pipeline.build_turn_prompt(
            runtime,
            item,
            is_bridge_request=is_bridge_request,
        )
        effective_prompt = turn_prompt.effective_prompt
        final_prompt = turn_prompt.final_prompt
        incremental = turn_prompt.incremental
        if item.request_id in runtime_cancel.requested_ids(runtime):
            await runtime_cancel.finish_queued_request(runtime, item)
            return
        runtime_pipeline.surface_context_compaction_warnings(
            runtime,
            item,
            turn_prompt.context_warnings,
        )
        runtime._notify_right_brain_started(
            item,
            effective_prompt,
            final_prompt=final_prompt,
            is_bridge_request=is_bridge_request,
        )

        feedback = await runtime_pipeline.setup_interactive_feedback(runtime, item)
        runtime_background_status.prepare(runtime, item)

        generation = await runtime_pipeline.run_backend_generation(
            runtime,
            item,
            final_prompt,
            on_stream_event=feedback.on_stream_event,
        )
        # Advance the PCM incremental baseline only when this delivery
        # actually succeeded; failed turns re-send changed sections next time.
        runtime_pipeline.promote_pcm_baseline_after_delivery(
            runtime,
            item,
            generation,
        )
        await _publish_worker_metadata(
            runtime,
            transition="generation end",
        )
        response = generation.response
        backend_started_monotonic = generation.backend_started_monotonic

        if generation.detached:
            if feedback.stop_typing:
                feedback.stop_typing.set()
            await runtime_pipeline.settle_interactive_feedback_task(
                runtime,
                feedback.typing_task,
                label="typing-detach",
            )
            await runtime_pipeline.settle_interactive_feedback_task(
                runtime,
                feedback.escalation_task,
                label="escalation-detach",
            )
            await runtime_pipeline.settle_interactive_feedback_task(
                runtime,
                feedback.answer_preview_task,
                label="answer-preview-detach",
            )
            await runtime_pipeline.settle_interactive_feedback_task(
                runtime,
                feedback.think_flush_task,
                label="thinking-flush-detach",
                cancel_first=True,
            )
            runtime_pipeline.release_display_preference_event(
                runtime,
                feedback.preference_event,
            )
            setattr(item, "_her_message_router", feedback.her_message_router)
            status_placeholder = feedback.placeholder
            if feedback.verbose_display_state is not None:
                if feedback.verbose_display_state.current_message is not None:
                    status_placeholder = feedback.verbose_display_state.current_message
                elif feedback.verbose_display_state.ever_activated:
                    status_placeholder = None
            if (
                feedback.answer_stream_state is not None
                and feedback.answer_stream_state.has_text
            ):
                # Never overwrite a real streamed answer preview with status.
                status_placeholder = None
            runtime_background_status.schedule_delivery(
                runtime,
                item,
                generation.generation_task,
                status_placeholder,
            )
            runtime._register_background_task(generation.generation_task, item)
            runtime.logger.info(
                f"Detached {item.request_id} to background "
                f"(threshold={generation.detach_after_s}s, backend={runtime.config.active_backend})"
            )
            runtime._log_maintenance(item, "bg_detached", detach_after_s=generation.detach_after_s)
            feedback_cleaned = True
            feedback = None
            return

        recovered = await runtime_pipeline.recover_typed_context_capacity_rejection(
            runtime,
            item,
            response,
            on_stream_event=feedback.on_stream_event,
        )
        if recovered is not None:
            response, final_prompt = recovered
        if item.request_id in runtime_cancel.requested_ids(runtime):
            response = runtime_pipeline._cancelled_generation_response()

        backend_elapsed = max(
            0.0, time.monotonic() - backend_started_monotonic
        )
        runtime_pipeline.log_backend_finished(
            runtime,
            item,
            response,
            backend_elapsed_s=backend_elapsed,
            final_prompt=final_prompt,
        )

        await runtime_pipeline.cleanup_interactive_feedback(
            runtime,
            item,
            stop_typing=feedback.stop_typing,
            typing_task=feedback.typing_task,
            escalation_task=feedback.escalation_task,
            answer_preview_task=feedback.answer_preview_task,
            think_flush_task=feedback.think_flush_task,
            placeholder=feedback.placeholder,
            verbose_display_state=feedback.verbose_display_state,
            preference_event=feedback.preference_event,
            delete_placeholder=not (
                response.is_success
                and bool(response.text)
                and feedback.answer_stream_state is not None
            ),
        )
        feedback_cleaned = True

        has_deliverable_content = runtime_pipeline.response_has_deliverable_content(
            response
        )
        if runtime_pipeline.is_safe_voice_discard(response):
            runtime._notify_right_brain_interrupted(
                item,
                effective_prompt,
                is_bridge_request=is_bridge_request,
                reason=response.stop_reason,
                error="",
            )
            await runtime_pipeline.handle_safe_voice_discard(
                runtime, item, reason=response.stop_reason
            )
        elif response.is_success and runtime_pipeline.is_shadow_inbox_delivery(
            response
        ):
            # A shadow inbox hand-off is a file side effect, not a chat reply:
            # settle it without an ack bubble or an empty-success error bubble.
            await runtime_pipeline.handle_shadow_inbox_delivery(
                runtime, item, response
            )
        elif (
            silent_completion
            := runtime_pipeline.oneway_silent_completion_response(item, response)
        ) is not None:
            # A one-way HChat notice finished its work and answered nothing, as
            # it was told to; silence is the receipt, not an empty provider
            # response, so no error bubble and no automatic fault report.
            await runtime_pipeline.handle_oneway_silent_completion(
                runtime, item, silent_completion
            )
        elif response.is_success and not has_deliverable_content:
            runtime._notify_right_brain_interrupted(
                item,
                effective_prompt,
                is_bridge_request=is_bridge_request,
                reason="empty_success",
                error="backend returned success with empty text",
            )
            await runtime_pipeline.handle_empty_success_response(runtime, item)
        elif response.is_success and has_deliverable_content:
            success_result = await runtime_pipeline.prepare_successful_response(
                runtime,
                item,
                completion_path="foreground",
                response=response,
            )
            if success_result.cancelled:
                return
            visible_text = success_result.visible_text
            if (
                not visible_text.strip()
                and not runtime_pipeline.response_has_deliverable_content(response)
            ):
                runtime._notify_right_brain_interrupted(
                    item,
                    effective_prompt,
                    is_bridge_request=is_bridge_request,
                    reason="empty_visible_success",
                    error="backend returned only hidden control content",
                )
                await runtime_pipeline.handle_empty_success_response(runtime, item)
                return
            runtime._notify_right_brain_completed(
                item,
                effective_prompt,
                visible_text,
                is_bridge_request=is_bridge_request,
                completion_path="foreground",
            )
            runtime_pipeline.record_foreground_usage_audit(
                runtime,
                item,
                response,
                visible_text=visible_text,
                final_prompt=final_prompt,
                effective_prompt=effective_prompt,
                incremental=incremental,
            )
            if not item.silent:
                await runtime_pipeline.handle_success_delivery(
                    runtime,
                    item,
                    response,
                    visible_text=visible_text,
                        is_bridge_request=is_bridge_request,
                    session_reset_source=SESSION_RESET_SOURCE,
                    queued_at=queued_at,
                    queue_wait_s=queue_wait_s,
                    backend_elapsed_s=backend_elapsed,
                    answer_stream_state=feedback.answer_stream_state,
                    her_message_router=feedback.her_message_router,
                    queued_monotonic=queued_monotonic,
                )
        else:
            from orchestrator.runtime_control import consume_user_interrupt

            # /stop, /steer, and /retry already notified with user_* reason; do not
            # re-label the intentional kill as backend_error or show ❌.
            interrupt_reason = consume_user_interrupt(
                runtime, getattr(item, "request_id", None)
            )
            if not interrupt_reason:
                runtime._notify_right_brain_interrupted(
                    item,
                    effective_prompt,
                    is_bridge_request=is_bridge_request,
                    reason="backend_error",
                    error=response.error or "Unknown error",
                )
            await runtime_pipeline.handle_backend_error(
                runtime,
                item,
                response,
                queued_at=queued_at,
                queue_wait_s=queue_wait_s,
                backend_elapsed_s=backend_elapsed,
                user_interrupt_reason=interrupt_reason,
                queued_monotonic=queued_monotonic,
            )

    except runtime_session.ExecutionClaimLost as exc:
        runtime.error_logger.warning(
            "Skipped Provider execution after durable claim loss for %s: %s",
            getattr(item, "request_id", "unknown"),
            exc,
        )
        return
    except runtime_session.TerminalResolutionPending as exc:
        # The Provider result must never be replayed merely because the
        # canonical terminal projection is temporarily unresolved.
        runtime.error_logger.error(
            "Canonical terminal projection remains unresolved for %s: %s",
            getattr(item, "request_id", "unknown"),
            exc,
        )
        return
    except asyncio.CancelledError:
        runtime.is_generating = False
        if item is not None:
            from orchestrator.runtime_control import peek_user_interrupt

            intentional_stop = (
                item.request_id in runtime_cancel.requested_ids(runtime)
                and peek_user_interrupt(runtime, item.request_id) == "user_stop"
            )
            if intentional_stop:
                try:
                    await runtime_cancel.finish_queued_request(
                        runtime,
                        item,
                        error="Interrupted by user_stop",
                    )
                except Exception as terminal_exc:
                    runtime.error_logger.exception(
                        "User-stop terminal persistence failed: "
                        f"{type(terminal_exc).__name__}: {terminal_exc}"
                    )
        raise
    except Exception as exc:
        runtime._mark_error(str(exc))
        if item is not None:
            terminal_console.observe_exception(
                runtime.name, item.request_id, exc
            )
            terminal_console.finish_request(
                runtime.name,
                item.request_id,
                success=False,
                error="[RUNTIME_EXCEPTION]",
            )
            try:
                is_bridge_request = item.source.startswith("bridge:") or item.source.startswith("bridge-transfer:")
                runtime._notify_right_brain_interrupted(
                    item,
                    item.prompt,
                    is_bridge_request=is_bridge_request,
                    reason="runtime_exception",
                    error=str(exc),
                )
            except Exception:
                pass
            try:
                await runtime._notify_request_listeners(item.request_id, {
                    "request_id": item.request_id,
                    "success": False,
                    "text": None,
                    "error": str(exc),
                    **runtime_delivery.runtime_exception_fields(runtime, item, exc),
                    "source": item.source,
                    "summary": item.summary,
                })
            except Exception as terminal_exc:
                runtime.error_logger.exception(
                    "Runtime exception terminal persistence failed: "
                    f"{type(terminal_exc).__name__}: {terminal_exc}"
                )
        runtime.error_logger.exception(f"Error in flex queue processing: {exc}")
        runtime.is_generating = False
    except BaseException as exc:
        permission_owner = getattr(runtime, "permission_runs", None)
        if (permission_owner is None or not permission_owner.is_park(exc)
                or not await permission_owner.park(item, exc)):
            raise
    finally:
        if item is not None:
            release_hchat_egress_fence_for_request(runtime, item)
        permission_owner = getattr(runtime, "permission_runs", None)
        if permission_owner is not None and item is not None:
            try:
                await permission_owner.settle(item)
            except Exception as permission_error:
                runtime.error_logger.error("Permission settlement remains unverified: %s",
                                           type(permission_error).__name__)
        if item is not None:
            runtime.is_generating = False
        if (
            feedback is not None
            and not feedback_cleaned
            and item is not None
        ):
            try:
                await runtime_pipeline.cleanup_interactive_feedback(
                    runtime,
                    item,
                    stop_typing=feedback.stop_typing,
                    typing_task=feedback.typing_task,
                    escalation_task=feedback.escalation_task,
                    answer_preview_task=feedback.answer_preview_task,
                    think_flush_task=feedback.think_flush_task,
                    placeholder=feedback.placeholder,
                    verbose_display_state=feedback.verbose_display_state,
                    preference_event=feedback.preference_event,
                )
            except Exception as cleanup_exc:
                runtime.error_logger.warning(
                    "Interactive feedback emergency cleanup failed: "
                    f"{type(cleanup_exc).__name__}: {cleanup_exc}"
                )
        if item is not None:
            background_ids = getattr(runtime, "_background_request_ids", set())
            if item.request_id not in background_ids:
                from orchestrator.runtime_control import consume_user_interrupt
                from orchestrator.frontend_call.transient_live_media import (
                    discard_live_frames,
                )

                consume_user_interrupt(runtime, item.request_id)
                discard_live_frames(runtime, item.request_id)
                runtime_cancel.requested_ids(runtime).discard(item.request_id)
                runtime_cancel.finalizing_ids(runtime).discard(item.request_id)
                registry = getattr(runtime, "_request_meta_by_id", None)
                if isinstance(registry, dict):
                    registry.pop(item.request_id, None)
            current_meta = getattr(runtime, "current_request_meta", None)
            if isinstance(current_meta, dict) and current_meta.get("request_id") == item.request_id:
                runtime.current_request_meta = None
            if item.request_id not in background_ids:
                await release_capability_task(runtime, item.request_id)
                await runtime_delivery_order.complete_turn(runtime, item.request_id)
                runtime_pipeline.clear_context_compaction_request_state(
                    runtime,
                    item.request_id,
                )
            runtime.queue.task_done()
        else:
            runtime.current_request_meta = None
        if item is not None:
            await _publish_worker_metadata(
                runtime,
                transition="request cleanup",
            )


async def _cancel_tasks(
    runtime: Any,
    tasks: set[asyncio.Task],
    *,
    label: str,
) -> bool:
    task_list = [task for task in list(tasks) if not task.done()]
    for task in task_list:
        task.cancel()
    if not task_list:
        return True
    try:
        done, pending = await asyncio.wait(
            task_list,
            timeout=RUNTIME_TASK_SHUTDOWN_TIMEOUT_SECONDS,
        )
    except asyncio.CancelledError:
        for task in task_list:
            task.cancel()
            if not task.done():
                task.add_done_callback(_consume_shutdown_task_result)
        raise
    for task in done:
        _consume_shutdown_task_result(task)
    if not pending:
        return True
    for task in pending:
        task.cancel()
        task.add_done_callback(_consume_shutdown_task_result)
    runtime.error_logger.warning(
        f"Shutdown step '{label}' left {len(pending)} task(s) pending after "
        f"{RUNTIME_TASK_SHUTDOWN_TIMEOUT_SECONDS:.1f}s."
    )
    return False
# HASHI-Fingerprint: hfp_57a03eff450c42bdb22516c695357325
