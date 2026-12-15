"""Frontend-owned reboot notification and status rendering."""

from collections.abc import Mapping
from datetime import datetime, timezone
from html import escape
from math import ceil

from orchestrator import ui_language

# Frontends that give the Remote catch-up its own status bar take the structured
# projection (operation["remote"] plus the receipt warnings) instead of a
# sentence glued onto the reboot answer. Everything else still gets the line:
# a Telegram reader has no status bar to fall back on.
STATUS_BAR_SURFACES = frozenset({"workbench"})


def renders_own_status_bar(surface) -> bool:
    return str(surface or "").strip().casefold() in STATUS_BAR_SURFACES


def render_notice(
    record,
    *,
    starting=False,
    sender=None,
    sender_display=None,
    locale=None,
    surface=None,
):
    language = locale or record.get("locale")
    mode = record.get("mode", "same")
    if mode not in {"min", "number", "same", "max", "group"}:
        mode = "generic"
    scope = ui_language.tr("reboot.scope." + mode, locale=language)
    names = record.get("display_names", {})
    all_targets = list(record.get("targets", []))
    total_count = len(all_targets)
    targets = all_targets
    recovered_targets = []
    outcome = record.get("outcome")
    warnings = list(record.get("warnings") or ())
    actionable_warnings = [
        warning for warning in warnings
        if warning not in {"connectors_unavailable", "old_worker_exit_pending"}
    ]
    confidence = record.get("observation_confidence")
    if not starting and outcome in {"partial", "failed"}:
        recovered_targets = [
            name for name in targets if record.get("online", {}).get(name)
        ]
        targets = [name for name in targets if name not in recovered_targets]
    elif not starting and record["status"] == "failed" and not record.get("restored"):
        recovered_targets = [
            name for name in targets if record.get("online", {}).get(name)
        ]
        targets = [name for name in targets if name not in recovered_targets]
    shown = [escape(str(names.get(name) or name)) for name in targets[:6]]
    if len(targets) > 6:
        shown.append(
            ui_language.tr(
                "reboot.more_targets", locale=language, count=len(targets) - 6
            )
        )
    target = ", ".join(shown) or escape(
        str(names.get(record.get("source_agent")) or record.get("source_agent") or "")
    )
    lifecycle = record.get("lifecycle_state")
    partial = outcome == "partial" or bool(recovered_targets and targets)
    if record.get("phase") == "waiting_idle":
        # Queued, not started: nothing has been fenced or restarted yet.
        status = "waiting"
    elif starting:
        status = "starting"
    elif partial and confidence == "unconfirmed":
        status = "partial_unconfirmed"
    elif partial:
        status = "partial"
    elif outcome == "succeeded_with_warning":
        status = (
            "online" if warnings and not actionable_warnings and confidence != "unconfirmed"
            else "succeeded_with_warning"
        )
    elif outcome == "rolled_back":
        status = "rolled_back"
    elif outcome == "failed":
        status = "unconfirmed" if confidence == "unconfirmed" else "unavailable"
    elif outcome == "rejected":
        status = "rejected"
    elif outcome == "succeeded":
        status = "online"
    elif lifecycle == "unconfirmed" and record.get("status") == "failed":
        status = "unavailable"
    elif lifecycle in {
        "candidate_rejected",
        "committed",
        "rolled_back",
        "online",
        "rejected",
        "unconfirmed",
    }:
        status = lifecycle
    else:
        status = record["status"]
        if status == "failed":
            status = "restored" if record.get("restored") else "unavailable"
    reason = record.get("reason")
    source_update_incomplete = reason == "source_update_incomplete"
    key = "reboot.notice." + (
        "source_update_incomplete" if source_update_incomplete else status
    )
    broad = mode == "max"
    if broad and not source_update_incomplete and status in {
        "starting",
        "candidate_rejected",
        "committed",
        "rolled_back",
        "online",
        "succeeded",
        "succeeded_with_warning",
        "partial",
        "partial_unconfirmed",
        "rejected",
        "restored",
        "unavailable",
        "unconfirmed",
    }:
        key += "_broad"
    elif mode == "min" and not source_update_incomplete and status in {"online", "succeeded"}:
        key = "reboot.notice.online_min"
    elif total_count == 1 and status in {
        "starting",
        "online",
        "succeeded",
        "succeeded_with_warning",
    }:
        key += "_single"
    adoption = (record.get("shared_replacement") or {}).get("adoption") or {}
    fallback = adoption.get("status") == "fallback"
    fallback_reason_code = str(adoption.get("reason_code") or "qualification_failed")
    if fallback_reason_code not in {"source_uncommitted", "qualification_failed"}:
        fallback_reason_code = "qualification_failed"
    if fallback and not starting and record.get("status") == "succeeded":
        key = "reboot.notice.fallback_broad" if broad else "reboot.notice.fallback"
    text = ui_language.tr(
        key,
        locale=language,
        scope=scope,
        agents=target,
        count=total_count,
        duration=(
            f"{float(record.get('duration_seconds') or 0):.1f}".rstrip("0").rstrip(".")
        ),
        online_count=len(recovered_targets),
        failed_count=len(targets),
        fallback_reason=ui_language.tr(
            "reboot.fallback_reason." + fallback_reason_code, locale=language
        ),
        minutes=max(
            1,
            ceil(float((record.get("wait_limits") or {}).get("delay_seconds") or 0) / 60),
        ),
    )
    if starting:
        return text
    if fallback and not starting and record.get("status") != "succeeded":
        text += "\n" + ui_language.tr(
            "reboot.notice.fallback_detail",
            locale=language,
            fallback_reason=ui_language.tr(
                "reboot.fallback_reason." + fallback_reason_code, locale=language
            ),
        )
    if recovered_targets and not partial:
        text += "\n" + ui_language.tr(
            "reboot.restored_targets",
            locale=language,
            agents=", ".join(
                escape(str(names.get(name) or name)) for name in recovered_targets[:6]
            ),
        )
    failure_details = []
    workers = record.get("workers") or {}
    for name in targets[:6]:
        checks = list((workers.get(name) or {}).get("failed_checks") or ())
        if not checks:
            continue
        check_text = ", ".join(
            ui_language.tr("reboot.check." + check, locale=language)
            for check in checks[:3]
        )
        failure_details.append(
            ui_language.tr(
                "reboot.failed_target",
                locale=language,
                agent=escape(str(names.get(name) or name)),
                checks=check_text,
            )
        )
    if failure_details:
        text += "\n" + "\n".join(failure_details)
    if confidence == "unconfirmed" and outcome in {"partial", "failed"}:
        text += "\n" + ui_language.tr(
            "reboot.observation_unconfirmed", locale=language
        )
    remote_restart = record.get("remote_restart") or {}
    remote_status = (
        str(remote_restart.get("status") or "")
        if isinstance(remote_restart, Mapping)
        else ""
    )
    if broad and status in {"online", "succeeded", "succeeded_with_warning"}:
        # The Remote follows a broad reboot once the answer is out. A catch-up
        # that did not settle gets its own line below instead of the generic
        # "Remote is separate" scope note, which no longer describes it.
        if remote_status not in {"failed", "unconfirmed"}:
            text += "\n" + ui_language.tr(
                "reboot.notice.remote_scope", locale=language
            )
    if (
        not starting
        and remote_status in {"failed", "unconfirmed"}
        and not renders_own_status_bar(surface)
    ):
        # The reboot itself succeeded; the Remote not following it is a real
        # degradation of the same operation and must be readable, not buried in
        # a warnings array the operator never opens. A surface that shows this
        # in its own status bar gets it from the projection, not from prose that
        # would land in the middle of the conversation.
        text += "\n" + ui_language.tr(
            "reboot.notice.remote_catch_up_" + remote_status, locale=language
        )
    resume = record.get("resume") or {}
    if resume and not starting:
        text += "\n" + ui_language.tr(
            "reboot.resume_summary",
            locale=language,
            pending=int(resume.get("pending") or 0),
            turns=int(resume.get("turns") or 0),
            delayed=int(resume.get("delayed") or 0),
            unconfirmed=int(resume.get("unconfirmed") or 0),
        )
    warning_keys = {
        "connectors_unavailable",
        "old_worker_exit_pending",
        "topology_publish_failed",
        "generation_state_publish_failed",
    }
    for warning in warnings:
        # Normal retirement is diagnostic; a verified min result needs no progress footer.
        if warning == "old_worker_exit_pending" or (
            warning == "connectors_unavailable" and mode == "min"
            and status in {"online", "succeeded"}
        ):
            continue
        warning_key = warning if warning in warning_keys else "followup_incomplete"
        text += "\n" + ui_language.tr(
            "reboot.warning." + warning_key,
            locale=language,
        )
    if (
        reason
        and not starting
        and not source_update_incomplete
        and not (reason == "readiness" and failure_details)
    ):
        text += "\n" + ui_language.tr(
            "reboot.reason",
            locale=language,
            reason=ui_language.tr("reboot.reason." + reason, locale=language),
        )
    if reason in {"target_busy", "idle_timeout"} and record.get("busy_targets"):
        busy_targets = list(dict.fromkeys(record["busy_targets"]))
        busy_names = [
            escape(str(names.get(name) or name)) for name in busy_targets[:6]
        ]
        if len(busy_targets) > 6:
            busy_names.append(
                ui_language.tr(
                    "reboot.more_targets",
                    locale=language,
                    count=len(busy_targets) - 6,
                )
            )
        text += "\n" + ui_language.tr(
            "reboot.busy_targets",
            locale=language,
            agents=", ".join(busy_names),
        )
    if sender and sender != record.get("source_agent"):
        text += "\n" + ui_language.tr(
            "reboot.sent_by",
            locale=language,
            agent=escape(str(sender_display or names.get(sender) or sender)),
        )
    return text


def operation_notice(record):
    """Plain FC text for API consumers, identical to the transport notice."""
    from orchestrator.frontend_projection import transport_text_component

    starting = (
        record.get("status") in {"accepted", "running"}
        and record.get("lifecycle_state", "accepted") == "accepted"
    )
    # API consumers read the receipt body next to the structured projection
    # (operation["remote"] and the warnings). The Remote catch-up line stays out
    # of this prose for the surfaces that render their own status bar.
    return transport_text_component(
        render_notice(record, starting=starting, surface="workbench"),
        "telegram-html",
    )["text"]


def render_restart_completion(message_key, args, *, locale=None):
    """Use the same plain text for delivery, retries and the status view."""
    instance = str(args.get("instance") or "HASHI").strip()
    ms = args.get("duration_ms")
    duration = ""
    if type(ms) in (int, float) and 0 <= ms < float("inf"):
        minutes, seconds = divmod(int(ms / 1000 + 0.5), 60)
        if minutes and not seconds:
            duration = ui_language.tr("api.restart.whole_minutes", locale=locale, minutes=minutes)
        else:
            duration = ui_language.tr(
                "status.duration.minutes" if minutes else "status.duration.seconds",
                locale=locale, minutes=minutes, seconds=seconds,
            )
    elapsed = ui_language.tr("api.restart.elapsed", locale=locale, duration=duration) if duration else ""
    ready = str(args.get("ready", "")).strip()
    total = str(args.get("total", "")).strip()
    failed = str(args.get("failed") or "").strip()
    if ready.isdecimal() and total.isdecimal() and total != "0":
        if message_key == "api.restart.completed_degraded" and failed:
            return ui_language.tr(
                message_key, locale=locale, instance=instance, elapsed=elapsed,
                ready=ready, total=total, failed=failed,
            )
        if message_key == "api.restart.completed" and ready == total:
            return ui_language.tr(
                "api.restart.completed_all", locale=locale, instance=instance,
                elapsed=elapsed, total=total,
            )
    # Older Remotes may have neither roster details nor a final measurement.
    return ui_language.tr(
        "api.restart.completed_timed" if duration else "api.restart.completed",
        locale=locale, instance=instance, duration=duration,
    )


def restart_notice(record, *, status):
    """Render an already verified Remote outcome without deriving new truth."""
    language = record.get("notify_locale")
    if status == "succeeded":
        from remote.restart_receipts import restart_completion_fields

        return render_restart_completion(*restart_completion_fields(record), locale=language)
    key = {
        "running": "api.restart.requested",
        "unconfirmed": "api.restart.ack_unknown",
    }.get(status, "api.restart.failed_notice")
    return ui_language.tr(key, locale=language, instance=str(record.get("target_instance") or "HASHI"))


def render_status(record, *, locale=None):
    if not record:
        return ui_language.tr("reboot.no_recent", locale=locale)
    text = render_notice(
        record,
        starting=(
            record["status"] in {"accepted", "running"}
            and record.get("lifecycle_state", "accepted") == "accepted"
        ),
        locale=locale,
    )
    text += "\n" + ui_language.tr(
        "reboot.delivery_status",
        locale=locale,
        status=ui_language.tr(
            "reboot.delivery." + record["delivery"]["status"], locale=locale
        ),
    )
    return text


def _receipt_time(value):
    try:
        return datetime.fromtimestamp(float(value), tz=timezone.utc).strftime(
            "%Y-%m-%d %H:%M:%S UTC"
        )
    except (OverflowError, TypeError, ValueError):
        return None


def _menu_target(record, *, locale=None):
    mode = str(record.get("mode") or "generic")
    if mode not in {"min", "number", "same", "max", "group"}:
        mode = "generic"
    scope = ui_language.tr("reboot.scope." + mode, locale=locale)
    targets = list(record.get("targets") or ())
    if mode == "max" or not targets:
        return ui_language.tr(
            "reboot.menu.target_count",
            locale=locale,
            scope=escape(scope),
            count=len(targets),
        )
    names = dict(record.get("display_names") or {})
    shown = [escape(str(names.get(name) or name)) for name in targets[:6]]
    if len(targets) > 6:
        shown.append(
            escape(
                ui_language.tr(
                    "reboot.more_targets", locale=locale, count=len(targets) - 6
                )
            )
        )
    return ui_language.tr(
        "reboot.menu.target_agents",
        locale=locale,
        scope=escape(scope),
        agents=", ".join(shown),
    )


def render_menu_status(record, *, locale=None):
    """Label a menu projection without changing proactive receipt notices."""

    if not record:
        return render_status(record, locale=locale)
    active = record.get("status") in {"accepted", "running"}
    heading_key = "reboot.menu.current" if active else "reboot.menu.previous"
    time_key = "reboot.menu.started_at" if active else "reboot.menu.completed_at"
    timestamp = _receipt_time(
        record.get("created_at") if active else record.get("finished_at")
    )
    lines = [f"<b>{escape(ui_language.tr(heading_key, locale=locale))}</b>"]
    if timestamp:
        lines.append(
            f"{escape(ui_language.tr(time_key, locale=locale))} · "
            f"<code>{escape(timestamp)}</code>"
        )
    lines.extend(
        [
            f"{escape(ui_language.tr('common.target', locale=locale))} · "
            f"{_menu_target(record, locale=locale)}",
            "",
            render_status(record, locale=locale),
        ]
    )
    return "\n".join(lines)
# HASHI-Fingerprint: hfp_206525d64e1b40b5ae12c6c86a5e772d
