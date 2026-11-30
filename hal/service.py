"""HAL v0.1 service: optional runtime loop and Workbench API handlers.

Owned by the existing Workbench API server process (Layer-2 Function). HAL adds
no new process, no supervisor, no scheduler and no forced dependency:

- zero enabled rules  -> no loop task at all (or the loop exits);
- enabled rules       -> one bounded feed check per <=5s (same precedent as the
                          existing HEA long-poll fallback), event-driven wake;
- every execution goes through the SAME authenticated prompt/command adapters
  a connected user uses. HAL never implements a second executor.

All persistence is synchronous SQLite behind ``asyncio.to_thread``.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import os
import re
import sqlite3
import tempfile
import time
from pathlib import Path
from typing import Any, Mapping, Sequence

from aiohttp import web

from hal import compile_hal
from hal.dispatch import DispatchAdapter, DispatchResult, resolve_agent_target, split_agent_spec
from hal.peer import RemoteTerminalUnavailable, handle_hal_peer_request
from hal.event_source import (
    EVENT_REWORK_EXHAUSTED,
    EVENT_WHITEBOARD_STAGE,
    SOURCE_WHITEBOARD,
    HalTrigger,
    feed_event_hal_event,
    whiteboard_event_trigger,
)
from hal.language import agent_base_name
from hal.runtime import (
    EXEC_ACTIVE,
    EXEC_COMPLETED,
    EXEC_UNVERIFIED,
    RECEIPT_DISPATCHED,
    RECEIPT_FAILED,
    exec_context,
    directive_for_exec_stage,
    program_from_json,
    plan_for_trigger,
    advancing_workflows_match,
    escalation_creates,
    escalation_rules_for,
    entry_rules_match,
    observer_workflows_for,
    halted_execs_for,
    rework_budget_exhausted,
    rework_budget_reason,
    rule_waits_for_whiteboard,
    stage_after_dispatch,
    unavailable_wait_detail,
    validate_script,
    whiteboard_halt_reason,
    whiteboard_stop_is_exceptional,
)
from hal.store import NOTICE_PENDING_PREFIX, HalStore, HalStoreError
from orchestrator.automation_events import hal_takeover_round
from orchestrator.message_context import SYSTEM_SOURCE_NAMESPACE

RECEIPT_PENDING = "pending_retry"
RECEIPT_UNKNOWN = "unknown"

POLL_INTERVAL_SECONDS = 5.0
MAX_SCRIPT_BYTES = 64 * 1024
MAX_PAGE_EVENTS = 100
# One card's own transition history is paged to answer "did it enter this stage
# again?". The bound keeps a pathological history from turning one dispatch
# check into a board sweep: past it HAL says so and falls back to the ledger it
# has already read.
MAX_CARD_ENTRY_PAGES = 5

# Board identities that ARE a person, authenticated by the board itself. Only
# these may reopen an exhausted rework budget. The shared LAN account
# (``lan-shared``) is written by every client, so the human behind it is only a
# self-declared display label and never counts; an Agent posting with its own
# key is not the owner either. Extend this set only with identities the board
# authenticates to a real person.
HUMAN_BOARD_ACTORS = frozenset({"human-owner"})

def trusted_human_run(event: Mapping[str, Any]) -> bool:
    """Use the frozen PAO sender and source facts to recognize human input."""
    source = str(event.get("message_source_id") or "")
    return (
        not event.get("automation_origin")
        and bool(source)
        and source != "unknown"
        and not source.startswith(SYSTEM_SOURCE_NAMESPACE)
        and event.get("sender_kind") in ("human", "human_or_client")
    )


# Bounded transient-prompt retry: a failed dispatch is deferred with an
# exponential backoff and never retried more than a small number of times, so a
# network error cannot become a continuous request storm while the loop waits.
RETRY_BASE_SECONDS = 2.0
RETRY_MAX_SECONDS = 60.0
MAX_RETRY_ATTEMPTS = 5

# A notice whose card comment never landed is retried on later passes against
# the SAME notice row (dedup is per gap, not per attempt). The interval keeps a
# board outage from becoming a request storm while the fast loop spins.
NOTICE_REDELIVER_SECONDS = 30.0


def _retry_backoff(attempts: int) -> float:
    """Exponential backoff in seconds for the Nth failed attempt (N >= 1)."""
    return min(RETRY_BASE_SECONDS * (2.0 ** max(0, attempts - 1)), RETRY_MAX_SECONDS)

SCHEMA_ID = "hashi.hal/v1"
# One Canvas document cannot exceed this many nodes; the activation node list
# is bounded the same way so a malformed request cannot inflate the transaction.
_MAX_CANVAS_NODES = 2000
_CANVAS_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,159}$")


def _canvas_ref(value: str | None, field: str) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    if not _CANVAS_REF.match(text):
        raise HalStoreError(f"{field} is invalid")
    return text


class HalService:
    def __init__(
        self,
        *,
        store: HalStore,
        session_store,
        dispatch: DispatchAdapter,
        logger: logging.Logger | None = None,
        clock: Any = None,
        peer: Any = None,
        whiteboard: Any = None,
    ):
        self.store = store
        self.session_store = session_store
        self.dispatch = dispatch
        self.peer = peer
        # Optional whiteboard stage-transition source. None means this instance
        # has no board: whiteboard rules then refuse to enable rather than
        # silently never firing.
        self.whiteboard = whiteboard
        self.logger = logger or logging.getLogger("hal.runtime")
        self._clock = clock if clock is not None else time.time
        self._loop_task: asyncio.Task | None = None
        self._stopping = False
        self._wake = asyncio.Event()
        # Next moment an undelivered notice comment may be retried, PER OWNER.
        # A single shared clock let the first owner's retry pass defer every
        # later owner's notices, so an owner whose queue was empty could stop
        # another owner's gap from ever being offered.
        self._notice_retry_at: dict[str, float] = {}

    # ------------------------------------------------------------------ API

    def status(self, owner_id: str | None = None) -> dict[str, Any]:
        enabled = self.store.enabled_rule_count()
        active_canvas = None
        canvases: list[dict[str, Any]] = []
        if owner_id:
            active_canvas = self.store.active_canvas_id(owner_id)
            canvases = self.store.list_canvases(owner_id)
        dispatchable = sum(
            int(canvas.get("enabled_count") or 0)
            for canvas in canvases
            if canvas.get("active") and str(canvas.get("state")) == "open"
        ) if owner_id else None
        return {
            "ok": True,
            "schema": SCHEMA_ID,
            "available": True,
            "instance_id": getattr(self.session_store, "instance_id", None),
            "enabled_rule_count": enabled,
            "active_canvas_id": active_canvas,
            "canvas_count": len(canvases) if owner_id else None,
            "dispatchable_rule_count": dispatchable,
            "runtime_loop_running": self._loop_task is not None and not self._loop_task.done(),
            "event_availability": {
                event: {
                    "available": available and self._event_source_enabled(event),
                    "source": (
                        reason
                        if self._event_source_enabled(event)
                        else "no whiteboard endpoint configured on this instance"
                    ),
                }
                for event, (available, reason) in _ALL_EVENT_AVAILABILITY.items()
            },
            "whiteboard": {
                "configured": self.whiteboard is not None,
                "url": getattr(self.whiteboard, "base_url", None),
            },
        }

    def validate(self, script: str) -> dict[str, Any]:
        return validate_script(script)

    def upsert_rule(
        self,
        *,
        owner_id: str,
        name: str,
        script: str,
        rule_id: str | None = None,
        expected_revision: int | None = None,
        migration_key: str | None = None,
        canvas_id: str | None = None,
        node_id: str | None = None,
        save_id: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        result = validate_script(script)
        if not result["ok"]:
            raise HalStoreError(result["error"] or "invalid HAL script")
        canvas_id = _canvas_ref(canvas_id, "canvas_id")
        node_id = _canvas_ref(node_id, "node_id")
        save_id = _canvas_ref(save_id, "save_id")
        if node_id and not canvas_id:
            bound = self.store.get_rule(owner_id, rule_id) if rule_id else None
            canvas_id = str(bound.get("canvas_id") or "").strip() if bound else None
            if not canvas_id:
                raise HalStoreError("canvas_id is required when node_id is given")
        if canvas_id:
            # The rule's canvas must exist in the lifecycle registry before a
            # rule can point at it; this does not change the active canvas.
            self.store.ensure_canvas(owner_id, canvas_id)
        # Idempotent migration create: a repeated create for the same source HEA
        # rule + target instance returns the SAME draft unchanged — it never
        # bumps revision, overwrites user edits, or disables an enabled rule.
        if rule_id is None and migration_key:
            existing = self.store.find_rule_by_migration_key(owner_id, migration_key)
            if existing is not None:
                # Idempotent migration must also repair a legacy draft with no
                # Canvas binding: the rule is visible on this Canvas, so bind it
                # here rather than leaving a draft that can never be enabled.
                if canvas_id and not str(existing.get("canvas_id") or "").strip():
                    existing = self.store.set_rule_canvas(
                        owner_id, str(existing["rule_id"]), canvas_id, node_id,
                    ) or existing
                return existing, False
        rule, created = self.store.upsert_rule(
            owner_id=owner_id,
            name=name,
            script=script,
            rule_id=rule_id,
            expected_revision=expected_revision,
            migration_key=migration_key,
            canvas_id=canvas_id,
            node_id=node_id,
            save_id=save_id,
        )
        if not created:
            # Saving a modification returns the rule to draft (disabled); settle
            # any in-flight executions so they don't resume under the new script.
            self.store.mark_rule_execs_disabled(
                owner_id, rule["rule_id"], "rule saved as a new draft; execution settled"
            )
        return rule, created

    def _canvas_binding_reason(self, rule: Mapping[str, Any]) -> str | None:
        """Why this rule may not run, or None when its canvas is eligible.

        The Canvas is the single source of truth: no rule runs unless it is
        bound to a canvas, that canvas is open, and it is the owner's active
        canvas. Only one canvas dispatches at a time, so switching canvases
        can never leave another canvas's automation running behind it.
        """
        canvas_id = str(rule.get("canvas_id") or "").strip()
        if not canvas_id:
            return "rule has no canvas binding; save it on a Canvas before enabling"
        # A Canvas is not enough on its own: the rule must still be attached to
        # a node the operator can see. Otherwise a node-less rule stays enabled
        # and dispatches invisibly (the Canvas is supposed to be the whole set).
        if not str(rule.get("node_id") or "").strip():
            return "rule is not bound to a Canvas node; save it on a node before enabling"
        # A node id is not proof the node exists: a legacy binding came from a
        # migration key, and that node may have been deleted before the
        # upgrade. Only a Canvas activation that reports its real node list can
        # confirm a binding; until then the rule may not run.
        if not int(rule.get("node_verified") or 0):
            return (
                "the rule's Canvas node is not confirmed yet; open the Canvas it "
                "belongs to once so HAL can verify the node still exists"
            )
        canvas = self.store.get_canvas(str(rule.get("owner_id") or ""), canvas_id)
        if canvas is None:
            return "the rule's canvas is not registered; reopen the Canvas before enabling"
        if str(canvas.get("state") or "") != "open":
            return "the rule's canvas is closed; reopen the Canvas before enabling"
        if not bool(canvas.get("active")):
            return "the rule's canvas is not the active Canvas; open that Canvas before enabling"
        return None

    async def enable_rule(
        self,
        *,
        owner_id: str,
        rule_id: str,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        """Enable a rule whose board baseline must be read live.

        The only network read on the enable path is awaited here, so the API
        request handler never blocks the event loop while a (possibly slow)
        board answers. The value is then handed to the atomic enable
        transaction, which keeps the cursor and the enabled state in ONE write.
        """
        rule = self.store.get_rule(owner_id, rule_id)
        if rule is None:
            raise HalStoreError("rule not found")
        # Converge the conflict check before the network read: a stale write
        # must never spend a board round-trip, and must never move a baseline.
        if expected_revision is not None and int(rule["revision"]) != expected_revision:
            raise HalStoreError("rule revision conflict; refresh before saving")
        reason = self._canvas_binding_reason(rule)
        if reason:
            raise HalStoreError(reason)
        wb_baseline: int | None = None
        if _script_has_whiteboard_entry(rule["script"]):
            if self.whiteboard is None:
                raise HalStoreError(
                    "this rule waits for whiteboard stage transitions, but no "
                    "whiteboard endpoint is configured"
                )
            try:
                wb_baseline = int(await self.whiteboard.head_seq())
            except Exception as exc:  # noqa: BLE001
                raise HalStoreError(
                    f"cannot establish whiteboard enable baseline: {exc}"
                ) from exc
        return self.set_enabled(
            owner_id=owner_id,
            rule_id=rule_id,
            enabled=True,
            expected_revision=expected_revision,
            wb_baseline=wb_baseline,
        )

    def set_enabled(
        self,
        *,
        owner_id: str,
        rule_id: str,
        enabled: bool,
        expected_revision: int | None = None,
        wb_baseline: int | None = None,
        canvas_binding: tuple[str, str] | None = None,
    ) -> dict[str, Any]:
        """Flip a rule's enabled state in one transaction (no network here).

        Enabling a whiteboard rule needs the board's CURRENT sequence as its
        baseline. That read is deliberately NOT done here: this method is
        synchronous and may be called from a running event loop, where a
        blocking HTTP read would stall every other task (the whole Workbench
        API). ``enable_rule`` awaits the read and passes it in; a sync caller
        without a baseline is refused instead of silently blocking.
        """
        rule = self.store.get_rule(owner_id, rule_id)
        if rule is None:
            raise HalStoreError("rule not found")
        # Converge the revision conflict check here, BEFORE any baseline or
        # enabled-state mutation: a stale write must never move an existing
        # rule's event baseline.
        if expected_revision is not None and int(rule["revision"]) != expected_revision:
            raise HalStoreError("rule revision conflict; refresh before saving")
        if not enabled:
            updated = self.store.set_enabled(
                owner_id, rule_id, enabled, expected_revision=expected_revision,
                canvas_binding=canvas_binding,
            )
            if updated is None:
                raise HalStoreError("rule binding not found")
            # Explicit, consistent settle for unfinished executions: disabling a
            # rule never leaves its in-flight workflows silently active.
            self.store.mark_rule_execs_disabled(
                owner_id, rule_id, "rule disabled while execution in progress"
            )
            self._note_rules_changed()
            return updated

        # --- enable path ---
        reason = self._canvas_binding_reason(rule)
        if reason:
            raise HalStoreError(reason)
        result = validate_script(rule["script"])
        if not result["ok"]:
            raise HalStoreError(f"stored script no longer compiles: {result['error']}")
        unavailable = [
            d["message"]
            for d in result["diagnostics"]
            if d["kind"] == "entry_event_unavailable"
        ]
        if unavailable:
            raise HalStoreError(
                "entry event has no real source yet; " + "; ".join(unavailable)
            )

        # Reading the latest feed cursor is REQUIRED, never best-effort: a stale
        # owner cursor must not be used as an unsafe fallback. If the feed is
        # unavailable, fail the enable and keep the rule disabled (its baseline
        # and the existing rules' cursors untouched).
        try:
            page = _feed_page(self.session_store, owner_id, -1, 1)
        except Exception as exc:  # noqa: BLE001
            raise HalStoreError(
                f"cannot establish enable baseline (feed unavailable): {exc}"
            ) from exc
        baseline = int(page["next_cursor"])
        if baseline < 0:
            baseline = 0

        # A rule that waits for whiteboard transitions needs the SAME guarantee
        # on the board sequence: the position at enable time, read live by
        # ``enable_rule`` and handed over here. If it could not be read, the
        # enable fails instead of replaying history.
        # Turning a rule OFF must never depend on the board being reachable:
        # during a board outage the operator still has to be able to stop
        # automation. Only an enable needs the live baseline.
        if enabled and _script_has_whiteboard_entry(rule["script"]):
            if self.whiteboard is None:
                raise HalStoreError(
                    "this rule waits for whiteboard stage transitions, but no "
                    "whiteboard endpoint is configured"
                )
            if wb_baseline is None:
                raise HalStoreError(
                    "enabling a whiteboard rule needs the board baseline; use "
                    "enable_rule() so the read never blocks the event loop"
                )
            if not isinstance(wb_baseline, int) or isinstance(wb_baseline, bool):
                raise HalStoreError("whiteboard enable baseline must be an integer")

        # Atomic enable: revision check, per-rule enable baseline, enabled-state
        # update and the initial owner-cursor anchor happen in ONE transaction.
        updated = self.store.enable_rule(
            owner_id=owner_id,
            rule_id=rule_id,
            expected_revision=expected_revision,
            baseline_cursor=baseline,
            wb_baseline_cursor=wb_baseline,
        )
        if updated is None:
            raise HalStoreError("rule not found")
        self._note_rules_changed()
        return updated

    def list_rules(self, owner_id: str) -> list[dict[str, Any]]:
        rows = []
        for rule in self.store.list_rules(owner_id):
            public = {
                "rule_id": rule["rule_id"],
                "name": rule["name"],
                "script": rule["script"],
                "revision": rule["revision"],
                "save_id": rule.get("save_id"),
                "enabled": bool(rule["enabled"]),
                "canvas_id": rule.get("canvas_id"),
                "node_id": rule.get("node_id"),
                # False means HAL has not confirmed this binding against the
                # Canvas's real node list, so the rule cannot run yet.
                "node_verified": bool(rule.get("node_verified")),
                "created_at": rule["created_at"],
                "updated_at": rule["updated_at"],
            }
            public["validation"] = {
                key: value for key, value in validate_script(rule["script"]).items()
            }
            rows.append(public)
        return rows

    def list_runs(
        self, owner_id: str, limit: int = 50, rule_id: str | None = None
    ) -> list[dict[str, Any]]:
        return [
            {
                "exec_id": row["exec_id"],
                "rule_id": row["rule_id"],
                "rule_name": row["rule_name"],
                "rule_revision": row["rule_revision"],
                "workflow_index": row["workflow_index"],
                "stage": row["stage"],
                "state": row["state"],
                "trigger_event_id": row["trigger_event_id"],
                "trigger_agent": row["trigger_agent"],
                "trigger_kind": row["trigger_kind"],
                "detail": row["detail"],
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }
            for row in self.store.list_execs(owner_id, limit=limit, rule_id=rule_id)
        ]

    def run_detail(self, owner_id: str, exec_id: str) -> dict[str, Any] | None:
        row = self.store.get_exec(owner_id, exec_id)
        if row is None:
            return None
        detail = dict(row)
        detail["receipts"] = self.store.list_receipts(exec_id)
        for receipt in detail["receipts"]:
            if receipt["kind"] == "prompt":
                _, target_instance = split_agent_spec(receipt.get("target"))
                receipt["target_instance"] = target_instance or self._current_instance_id()
        return detail

    # ------------------------------------------------------------------ loop

    def start_loop(self) -> None:
        if self._stopping:
            return
        if self._loop_task is not None and not self._loop_task.done():
            return
        self._loop_task = asyncio.get_running_loop().create_task(self._run_loop())

    def stop_loop(self) -> None:
        self._stopping = True
        self._wake.set()
        task = self._loop_task
        if task is not None and not task.done():
            task.cancel()

    # --- canvas lifecycle ------------------------------------------------

    def list_canvases(self, owner_id: str) -> list[dict[str, Any]]:
        return self.store.list_canvases(owner_id)

    def active_canvas(self, owner_id: str) -> str | None:
        return self.store.active_canvas_id(owner_id)

    def activate_canvas(
        self,
        owner_id: str,
        canvas_id: str,
        node_bindings: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        """Activate a Canvas and verify exact bindings when provided."""
        canvas_id = _canvas_ref(canvas_id, "canvas_id")
        if not canvas_id:
            raise HalStoreError("canvas_id is required")
        canvas = self.store.activate_canvas(owner_id, canvas_id, node_bindings=node_bindings)
        self._note_rules_changed()
        return canvas

    def open_canvas(self, owner_id: str, canvas_id: str) -> dict[str, Any]:
        """Reopen a closed Canvas without making it the active one."""
        canvas_id = _canvas_ref(canvas_id, "canvas_id")
        if not canvas_id:
            raise HalStoreError("canvas_id is required")
        return self.store.open_canvas(owner_id, canvas_id)

    def close_canvas(self, owner_id: str, canvas_id: str) -> dict[str, Any]:
        canvas_id = _canvas_ref(canvas_id, "canvas_id")
        if not canvas_id:
            raise HalStoreError("canvas_id is required")
        # Settle in-flight executions first: a closed canvas must not keep
        # dispatching through an already-created execution.
        for rule in self.store.list_rules(owner_id):
            if str(rule.get("canvas_id") or "").strip() == canvas_id:
                self.store.mark_rule_execs_disabled(
                    owner_id, str(rule["rule_id"]), "canvas closed; execution settled"
                )
        canvas = self.store.close_canvas(owner_id, canvas_id)
        self._note_rules_changed()
        return canvas

    def delete_canvas(self, owner_id: str, canvas_id: str) -> int:
        canvas_id = _canvas_ref(canvas_id, "canvas_id")
        if not canvas_id:
            raise HalStoreError("canvas_id is required")
        removed = self.store.delete_canvas(owner_id, canvas_id)
        self._note_rules_changed()
        return removed

    def delete_rule(
        self, owner_id: str, rule_id: str, canvas_id: str | None = None
    ) -> dict[str, Any]:
        rule = self.store.get_rule(owner_id, rule_id)
        if rule is None:
            raise HalStoreError("rule not found")
        expected_canvas = _canvas_ref(canvas_id, "canvas_id")
        if expected_canvas:
            bound = str(rule.get("canvas_id") or "").strip()
            if bound != expected_canvas:
                raise HalStoreError("rule does not belong to this canvas")
        self.store.delete_rule(owner_id, rule_id)
        self._note_rules_changed()
        return rule

    def _note_rules_changed(self) -> None:
        if self._stopping:
            return
        try:
            self._wake.set()
        except RuntimeError:
            pass
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return  # synchronous caller (tests): no loop to start
        if self.store.enabled_rule_count() > 0:
            self.start_loop()

    async def _run_loop(self) -> None:
        self.logger.info("HAL runtime loop started")
        try:
            while not self._stopping:
                owners = await asyncio.to_thread(self.store.enabled_owner_ids)
                if not owners:
                    self.logger.info("HAL runtime loop exiting: no enabled rules")
                    return
                activity = False
                for owner in owners:
                    if await self._process_owner(owner):
                        activity = True
                try:
                    if activity:
                        await asyncio.wait_for(self._wake.wait(), timeout=0.1)
                    else:
                        await asyncio.wait_for(self._wake.wait(), timeout=POLL_INTERVAL_SECONDS)
                except asyncio.TimeoutError:
                    pass
                finally:
                    self._wake.clear()
        except asyncio.CancelledError:
            raise
        finally:
            self._loop_task = None

    async def _process_owner(self, owner_id: str) -> bool:
        """One bounded pass over every configured source for this owner.

        The two sources are independent: a whiteboard outage cannot stall the
        Run feed and vice versa, and each keeps its own cursor.
        """
        # The API can listen before the shared Function generation commits its
        # Worker routes. Keep the cursor intact until those routes are ready.
        if not self.dispatch.ready_for_events():
            return False
        feed_activity = await self._process_feed(owner_id)
        try:
            board_activity = await self._process_whiteboard(owner_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — the board must never kill the loop
            self.logger.warning("HAL whiteboard pass failed for %s: %s", owner_id, exc)
            board_activity = False
        # A notice whose card comment failed is offered again here rather than
        # waiting for a new event that may never come.
        try:
            notice_activity = await self._redeliver_notices(owner_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — retrying never kills the loop
            self.logger.warning("HAL notice redelivery pass failed for %s: %s", owner_id, exc)
            notice_activity = False
        return feed_activity or board_activity or notice_activity

    async def _process_feed(self, owner_id: str) -> bool:
        """One bounded feed check + deterministic planning + idempotent apply."""
        activity = False
        try:
            cursor = await asyncio.to_thread(self.store.get_cursor, owner_id)
            page = await asyncio.to_thread(
                _feed_page, self.session_store, owner_id, cursor, MAX_PAGE_EVENTS
            )
            events = page.get("events") or []
            new_cursor = page.get("next_cursor", cursor)
            has_more = bool(page.get("has_more"))
            reset = bool(page.get("reset_required"))
        except Exception as exc:  # noqa: BLE001 — feed outage must never kill the loop
            self.logger.warning("HAL feed read failed for %s: %s", owner_id, exc)
            return False

        if cursor < 0 or reset:
            # Bootstrap: adopt the current feed position. Enabling HAL never
            # replays pre-enable history.
            await asyncio.to_thread(self.store.set_cursor, owner_id, new_cursor)
            return False

        rules = await self._load_enabled_rules(owner_id)
        if not rules:
            await asyncio.to_thread(self.store.set_cursor, owner_id, new_cursor)
            return False

        # A human instruction that reached an implementer outside HAL reopens a
        # card whose rework budget is closed. Judged BEFORE this page is
        # planned, so the same page's events already see the new baseline.
        await self._record_feed_interventions(owner_id, events)

        execs = await asyncio.to_thread(self.store.list_active_execs, owner_id)
        for row in execs:
            try:
                row["program"] = program_from_json(json.loads(row["program_blob"]))
            except (ValueError, KeyError, TypeError):
                row["program"] = None
        execs = [row for row in execs if row.get("program") is not None]
        # Canvas isolation also covers already-created executions: a workflow
        # belonging to a rule that is not on the active canvas must not resume.
        active_rule_ids = {str(rule["rule_id"]) for rule in rules}
        execs = [row for row in execs if str(row.get("rule_id")) in active_rule_ids]
        execs_by_id = {str(e["exec_id"]): e for e in execs}
        receipts = await self._load_receipts(execs)
        consumed: dict[str, set[str]] = {}

        if not events and not has_more:
            # No new evidence: recover pending/unfinished executions so a
            # transient failure (or a crash) is retried without waiting for the
            # next event. The cursor still advances past this empty page.
            # Returning the recovery result (True only when a dispatch was
            # actually attempted) keeps a normal "waiting for a correlated
            # event" state out of the 0.1s fast loop.
            await asyncio.to_thread(self.store.set_cursor, owner_id, new_cursor)
            return await self._recover_executions(owner_id, rules, execs_by_id, receipts)

        # Recover BEFORE matching any event. A crash between the receipt write
        # and the stage advance leaves a dispatched-but-not-advanced stage whose
        # correlated completion event may already be persisted in this feed page.
        # Repair the stage first so the event matches the correct (advanced)
        # stage — never the stale one — and a dispatched stage is never
        # re-executed. The cursor is advanced only after this repair.
        if await self._recover_executions(owner_id, rules, execs_by_id, receipts):
            activity = True
        # Reload so recovery's stage advances are visible to this page's
        # planning; the same page then sees one consistent execution snapshot.
        execs = await asyncio.to_thread(self.store.list_active_execs, owner_id)
        for row in execs:
            try:
                row["program"] = program_from_json(json.loads(row["program_blob"]))
            except (ValueError, KeyError, TypeError):
                row["program"] = None
        execs = [row for row in execs if row.get("program") is not None]
        execs = [row for row in execs if str(row.get("rule_id")) in active_rule_ids]
        execs_by_id = {str(e["exec_id"]): e for e in execs}
        receipts = await self._load_receipts(execs)

        for event in events:
            trigger = feed_event_hal_event(event)
            if trigger is not None and trigger.agent_identity:
                # Canonical HAL agent identity: @name@instance (spec 2.2).
                instance_id = getattr(self.session_store, "instance_id", "") or ""
                suffix = f"@{instance_id}" if instance_id else ""
                trigger = _with_agent_identity(trigger, f"@{trigger.agent_identity}{suffix}")
            if trigger is not None:
                if await self._apply_trigger(
                    owner_id, trigger, rules, execs_by_id, receipts, consumed
                ):
                    activity = True

        await asyncio.to_thread(self.store.set_cursor, owner_id, new_cursor)

        # Reload after applying this cycle's intents so freshly created
        # executions with pending dispatches are retried in the same cycle.
        fresh_execs = await asyncio.to_thread(self.store.list_active_execs, owner_id)
        fresh_by_id = {str(e["exec_id"]): e for e in fresh_execs}
        fresh_receipts = await self._load_receipts(fresh_execs)
        recovered = await self._recover_executions(owner_id, rules, fresh_by_id, fresh_receipts)
        # A reported feed backlog (has_more) keeps the loop consuming pages
        # immediately instead of idling POLL_INTERVAL between non-matching pages.
        return activity or recovered or has_more

    def _event_source_enabled(self, event: str) -> bool:
        """A board event is only available when this instance has a board."""
        if self.whiteboard is None and event in (
            EVENT_WHITEBOARD_STAGE,
            EVENT_REWORK_EXHAUSTED,
        ):
            return False
        return True

    async def _process_whiteboard(self, owner_id: str) -> bool:
        """One bounded board read per pass, with its own cursor."""
        if self.whiteboard is None:
            return False
        rules = await self._load_enabled_rules(owner_id)
        if not any(_rule_waits_for_whiteboard(rule["program"]) for rule in rules):
            return False
        try:
            cursor = await asyncio.to_thread(self.store.get_wb_cursor, owner_id)
            page = await self.whiteboard.fetch_events(cursor, MAX_PAGE_EVENTS)
        except Exception as exc:  # noqa: BLE001
            self.logger.warning("HAL whiteboard read failed for %s: %s", owner_id, exc)
            return False
        new_cursor = int(page["next_cursor"])
        if cursor < 0:
            # Bootstrap: adopt the board's current position. Enabling HAL never
            # replays transitions that happened before enablement.
            await asyncio.to_thread(self.store.set_wb_cursor, owner_id, new_cursor)
            return False
        if page.get("gap"):
            # The board pruned past this cursor. The skipped transitions cannot
            # be replayed, and one of them may have been a stop: recover from
            # the cards' own current state (the board's contract for a gap)
            # instead of trusting a feed that no longer holds the evidence.
            self.logger.warning(
                "HAL whiteboard cursor gap for %s: %s", owner_id, page["gap"]
            )
            await self._resync_after_gap(owner_id)
        # The board's own transition document is the identity of ONE entry into
        # a stage. Record the newest entry per (card, stage) for the WHOLE page
        # before any of them dispatches: a page that carries
        # "claimed -> working -> claimed" for one card would otherwise start that
        # card twice, because when the older claim is judged the newer one in the
        # same page has not been looked at yet.
        await self._record_stage_entries(owner_id, page["events"])
        activity = False
        for event in page["events"]:
            trigger = whiteboard_event_trigger(event)
            if trigger is None:
                continue
            if await self._apply_whiteboard_trigger(owner_id, trigger, rules):
                activity = True
        await asyncio.to_thread(self.store.set_wb_cursor, owner_id, new_cursor)
        return activity or bool(page["has_more"])

    async def _apply_whiteboard_trigger(
        self, owner_id: str, trigger: HalTrigger, rules: list[dict[str, Any]]
    ) -> bool:
        """Stop the chain when the board says so, otherwise plan normally."""
        context = dict(trigger.context or {})
        # A transition INTO a stage is the moment a card re-enters it. Only that
        # event clears the card's batch row: a plain content edit raises the
        # revision without a transition and must never re-count the card.
        await self._forget_stage_entry(owner_id, context)
        # A trusted human acting on this card reopens a closed budget BEFORE the
        # guard is judged, so the human's own push is never the move that trips
        # the fuse. It rewrites only HAL's baseline, never the board's round.
        await self._maybe_board_intervention(owner_id, context)
        # HAL's own takeover fact is read AFTER the intervention above (a human
        # push may just have spent the one-shot back) and BEFORE any rule is
        # judged, so ``escalated`` and the budget guard describe one moment.
        context = await self._card_escalation_state(owner_id, context)
        # The guard verdict is read from the board's own stage table. Its reason
        # is kept verbatim: "the table could not be read", "this stage is
        # human-gated" and "this rework is over budget" are different facts and
        # must not be merged into one.
        guard_kind, guard_reason, guard_exceptional = await self._board_guard(
            owner_id, context
        )
        # That guard may SETTLE a takeover before it answers: ``_card_rework_reason``
        # commits a receipt an older HAL left uncommitted, which moves the ledger.
        # The fact injected above is then stale, and a rule matched against it
        # would hand a card HAL has just taken over back to the Lane that lost
        # it — the takeover's own return would never reach the rescuer. Re-read
        # after the guard so the budget verdict and the rules describe the same
        # ledger, in the same event.
        context = await self._card_escalation_state(owner_id, context)
        if guard_kind == "gate":
            context["human_gate"] = True
        trigger = dataclasses.replace(trigger, context=context)

        active = await self._load_active_execs(owner_id)
        reason = guard_reason or whiteboard_halt_reason(trigger)
        if reason and guard_kind == "gate":
            # A human gate governs who may MOVE a card into the stage. A rule
            # that only counts the cards already standing there (``stage_count``)
            # advances nothing and therefore cannot jump the approval, so it runs
            # exactly as it does on an ungated stage — even when an ordinary rule
            # matches the same transition. That ordinary rule keeps the gate's
            # full stop; only the observer is evaluated independently.
            # The exemption is per WORKFLOW: one script may hold both an
            # advancing workflow and a counting one, and only the counting one
            # may pass the gate. Advancing workflows in the same script keep the
            # full stop (and must not be dispatched, then failed, as a side
            # effect of running the whole script through the observer path).
            observer_workflows = observer_workflows_for(
                trigger, rules, current_instance=self._current_instance_id() or None
            )
            observer_rules = [
                rule
                for rule in rules
                if str(rule.get("rule_id") or "") in observer_workflows
            ]
            other_matched = advancing_workflows_match(
                trigger,
                rules,
                observer_workflows,
                current_instance=self._current_instance_id() or None,
            )
            halts = halted_execs_for(trigger, list(active.values()), reason=reason)
            stopped = 0
            halted_ids: set[str] = set()
            for halt in halts:
                halted_ids.add(halt.exec_id)
                if await asyncio.to_thread(
                    self.store.fail_exec_if_active,
                    owner_id=owner_id,
                    exec_id=halt.exec_id,
                    detail=f"stopped by the board: {reason}",
                ):
                    stopped += 1
            if halts:
                await self._notify_stop(owner_id, context, reason)
                self.logger.info(
                    "HAL stopped %s execution(s) for card %s: %s",
                    stopped, context.get("card_id"), reason,
                )
            if other_matched:
                # The ordinary rule would MOVE this card into the gated stage:
                # it is blocked and recorded exactly as before, while the
                # observer below still gets its own dispatch.
                await self._notify_stop(owner_id, context, reason)
                self.logger.info(
                    "HAL gate blocked an advancing rule for card %s: %s",
                    context.get("card_id"), reason,
                )
            # The observer is judged INDEPENDENTLY of the stop above: a live
            # chain halted here proves the gate still stops advancing rules, and
            # says nothing about a rule that only counts the cards already
            # standing in the stage. Its batch must still start on this event,
            # otherwise the merged cards wait for some later board change.
            observer_activity = False
            if observer_rules:
                observer_execs = {
                    exec_id: row
                    for exec_id, row in active.items()
                    if exec_id not in halted_ids
                }
                observer_receipts = await self._load_receipts(
                    list(observer_execs.values())
                )
                observer_activity = await self._apply_trigger(
                    owner_id,
                    trigger,
                    list(observer_rules),
                    observer_execs,
                    observer_receipts,
                    {},
                    only_workflows=observer_workflows,
                )
            return observer_activity or bool(stopped) or other_matched
        if reason:
            # The resolved reason is authoritative: the budget and the stage
            # table are judged here, so a stop this helper cannot re-derive must
            # still settle the live executions instead of only being announced.
            halts = halted_execs_for(trigger, list(active.values()), reason=reason)
            would_start = entry_rules_match(
                trigger, rules, current_instance=self._current_instance_id() or None
            )
            if (
                not halts
                and not would_start
                and not guard_exceptional
                and not whiteboard_stop_is_exceptional(trigger)
            ):
                # Nothing was running, nothing would have started and the board
                # did not take a protective action: a human-gated move nobody
                # automated is ordinary traffic, not an automation stop.
                return False
            # A queued takeover is the ONE execution the closed budget is
            # holding the card for. Settling it here would strand the card with
            # a spent fuse and no rescuer, while the board still reported that a
            # receipt was awaited — the retry would simply never happen.
            queued_exec = ""
            if guard_kind == "budget":
                queued = await asyncio.to_thread(
                    self.store.get_card_escalation,
                    owner_id,
                    str(context.get("card_id") or ""),
                )
                queued_exec = str((queued or {}).get("exec_id") or "")
            stopped = 0
            for halt in halts:
                if queued_exec and halt.exec_id == queued_exec:
                    continue
                if await asyncio.to_thread(
                    self.store.fail_exec_if_active,
                    owner_id=owner_id,
                    exec_id=halt.exec_id,
                    detail=f"stopped by the board: {reason}",
                ):
                    stopped += 1
            # The takeover goes out AFTER the halts: a single stop must never
            # settle the very execution it just started.
            escalated = False
            if guard_kind == "budget":
                # Judged from the STORE's current activity, never from the
                # snapshot taken before the halts above: a takeover this pass
                # just settled would otherwise be reported as "awaiting a
                # receipt" forever.
                live = await self._load_active_execs(owner_id)
                note, escalated = await self._maybe_escalate(
                    owner_id, trigger, rules, live
                )
                if note:
                    reason = f"{reason}{note}"
            await self._notify_stop(owner_id, context, reason)
            self.logger.info(
                "HAL stopped %s execution(s) for card %s: %s",
                stopped, context.get("card_id"), reason,
            )
            return stopped > 0 or escalated

        receipts = await self._load_receipts(list(active.values()))
        consumed: dict[str, set[str]] = {}
        return await self._apply_trigger(
            owner_id, trigger, rules, active, receipts, consumed
        )

    async def _load_active_execs(self, owner_id: str) -> dict[str, dict[str, Any]]:
        execs = await asyncio.to_thread(self.store.list_active_execs, owner_id)
        for row in execs:
            try:
                row["program"] = program_from_json(json.loads(row["program_blob"]))
            except (ValueError, KeyError, TypeError):
                row["program"] = None
        return {
            str(row["exec_id"]): row
            for row in execs
            if row.get("program") is not None
        }

    async def _card_escalation_state(
        self, owner_id: str, context: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Inject HAL's own takeover fact for this card into the event context.

        The value comes from HAL's rework ledger, never from a board field and
        never from an Agent's claim: a rule can route on "this card is already
        under automatic takeover" without depending on the rescuer remembering
        to rewrite the card's implementer. That convention is exactly the
        silent failure this key removes — a missed edit used to hand the card
        back to the original Lane with no error at all.

        A ledger that cannot be read leaves the key ABSENT rather than False:
        an ``escalated`` condition then fails to match, which holds the card
        where it is instead of guessing that no takeover ever happened.
        """
        merged = dict(context)
        # Always answer from the ledger: a value already on the event is a
        # previous read of the same event, never an input. Dropping it first is
        # what makes an unreadable ledger mean "unknown" (absent) instead of
        # silently keeping the answer that has just gone stale.
        merged.pop("escalated", None)
        card_id = str(context.get("card_id") or "")
        if not card_id:
            return merged
        try:
            record = await asyncio.to_thread(
                self.store.get_card_rework, owner_id, card_id
            )
        except Exception as exc:  # noqa: BLE001 — an unreadable ledger is "unknown"
            self.logger.warning(
                "HAL could not read its rework ledger for card %s: %s", card_id, exc
            )
            return merged
        merged["escalated"] = bool((record or {}).get("escalated"))
        return merged

    async def _board_guard(
        self, owner_id: str, context: Mapping[str, Any]
    ) -> tuple[str | None, str | None, bool]:
        """Reasons the board's own stage table forbids continuing here.

        Returns ``(kind, reason, exceptional)``. The table decides two things
        HAL must not re-derive: whether the destination is human-gated, and
        whether this move spends a rework round the budget cannot afford. A
        forward move at the budget boundary is legal, so only rework
        destinations are checked.

        ``kind`` separates the two: a gate forbids MOVING a card here and leaves
        observation alone, while an exhausted budget or an unreadable table
        stops the chain outright.
        """
        project = str(context.get("project") or "")
        stage = str(context.get("to_stage") or "")
        if not stage:
            return None, None, False
        try:
            stages = await self.whiteboard.stages(project)
        except Exception as exc:  # noqa: BLE001
            # Firing work into a stage we cannot classify would bypass a gate we
            # simply failed to see, so an unreadable table stops the chain.
            return (
                "unavailable",
                f"whiteboard stage table unavailable ({exc}); refusing to auto-advance",
                True,
            )
        entry = stages.get(stage)
        if entry is None:
            return None, None, False
        if entry.get("human_gate"):
            return "gate", f"stage {stage} requires a human decision", False
        card_id = str(context.get("card_id") or "")
        budget = await self._card_rework_reason(
            owner_id, card_id, stage, entry, context.get("round"), context.get("max_rounds"),
        )
        if budget:
            return "budget", budget, True
        return None, None, False

    async def _card_rework_reason(
        self, owner_id: str, card_id: str, stage: str, entry: Mapping[str, Any] | None,
        round_no: Any, max_rounds: Any,
    ) -> str | None:
        record = await asyncio.to_thread(self.store.get_card_rework, owner_id, card_id)
        reason = rework_budget_reason(stage, entry, round_no, max_rounds, (record or {}).get("baseline"))
        if reason and not (record or {}).get("escalated"):
            # An older HAL may have settled the Run but left its takeover
            # queued because its receipt lacked a round. Repair before deciding
            # whether to continue this return or dispatch another takeover.
            queued = await asyncio.to_thread(self.store.get_card_escalation, owner_id, card_id)
            if queued:
                exec_row = await asyncio.to_thread(self.store.get_exec, owner_id, queued["exec_id"])
                if exec_row and await self._commit_escalation_if_queued(owner_id, exec_row):
                    record = await asyncio.to_thread(self.store.get_card_rework, owner_id, card_id)
                    return rework_budget_reason(
                        stage, entry, round_no, max_rounds, (record or {}).get("baseline"),
                    )
        return reason

    async def _reopen_rework_batch(
        self,
        owner_id: str,
        *,
        card_id: str,
        round_no: Any,
        max_rounds: Any,
        reason: str,
    ) -> bool:
        """A trusted human intervention reopens a budget the board has closed.

        The board's own historical ``round`` is never rewritten: HAL only moves
        its per-card baseline to the round the intervention happened at, which
        buys the card a fresh batch of ``max_rounds`` COMPLETE round trips and
        clears the one-shot escalation flag. A card still inside its budget is
        left alone: an intervention RECOVERS a stopped card, it does not hand
        out extra rounds to a card nobody rescued.
        """
        if not card_id:
            return False
        record = await asyncio.to_thread(self.store.get_card_rework, owner_id, card_id)
        if not rework_budget_exhausted(round_no, max_rounds, (record or {}).get("baseline")):
            return False
        # The queued takeover belonged to the CLOSED fuse. Reopening the batch
        # retires it in the same transaction: an old, already-scheduled rescue
        # must never take the card back or commit a baseline over the human's.
        retired = await asyncio.to_thread(
            self.store.reopen_rework_batch,
            owner_id=owner_id,
            card_id=card_id,
            baseline=int(round_no),
        )
        if retired:
            self.logger.info(
                "HAL retired the queued takeover %s of card %s: %s",
                retired, card_id, reason,
            )
        self.logger.info(
            "HAL reopened the rework budget of card %s at round %s: %s",
            card_id, round_no, reason,
        )
        return True

    async def _maybe_board_intervention(
        self, owner_id: str, context: Mapping[str, Any]
    ) -> bool:
        """A board move by the VERIFIED human owner reopens a closed budget.

        ``actor_source`` distinguishes the board's own authenticated human from
        the shared LAN account every client writes (whose ``actor_display`` is
        a self-declared label and therefore never grants anything). An Agent
        posting with its own key is not in ``HUMAN_BOARD_ACTORS`` either, so
        HAL's own traffic can never reopen a budget.
        """
        if context.get("actor_source") != "actor":
            return False
        if str(context.get("actor") or "").casefold() not in HUMAN_BOARD_ACTORS:
            return False
        return await self._reopen_rework_batch(
            owner_id,
            card_id=str(context.get("card_id") or ""),
            round_no=context.get("round"),
            max_rounds=context.get("max_rounds"),
            reason=(
                "the board's human owner moved the card "
                f"({context.get('from_stage') or '?'} -> {context.get('to_stage') or '?'})"
            ),
        )

    async def _record_feed_interventions(
        self, owner_id: str, events: Sequence[Mapping[str, Any]]
    ) -> bool:
        """A human instruction to the implementer reopens a closed budget.

        The Run feed carries no card reference, so the honest link is the Agent
        the instruction reached: the card's CURRENT implementer. ONLY a run that
        :func:`trusted_human_run` accepts counts — HAL's own traffic, a
        scheduler's recovery question and any Run whose provenance this runtime
        does not recognise are all excluded — and only a card whose budget is
        already closed, so an unrelated chat cannot inflate a healthy budget.
        """
        if self.whiteboard is None:
            return False
        agents = {
            agent_base_name(event.get("agent_id"))
            for event in events
            if trusted_human_run(event)
        }
        agents.discard("")
        if not agents:
            return False
        try:
            cards = await self.whiteboard.cards()
        except Exception as exc:  # noqa: BLE001 - a board outage never resets anything
            self.logger.warning(
                "HAL could not read cards for a human-intervention check: %s", exc
            )
            return False
        reopened = 0
        for card in cards.values():
            if agent_base_name(card.get("implementer")) not in agents:
                continue
            if await self._reopen_rework_batch(
                owner_id,
                card_id=str(card.get("id") or ""),
                round_no=card.get("round"),
                max_rounds=card.get("max_rounds"),
                reason="a human instruction reached the current implementer outside HAL",
            ):
                reopened += 1
        return reopened > 0

    async def _maybe_escalate(
        self,
        owner_id: str,
        trigger: HalTrigger,
        rules: list[dict[str, Any]],
        active: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> tuple[str | None, bool]:
        """One automatic takeover per card, and only while it is still unspent.

        Three states are kept apart on purpose:

        * QUEUED — this pass selected exactly ONE takeover workflow and wrote
          its execution id to the queue. Nothing about the budget changed yet;
          the queue row is what lets that one execution past the fuse.
        * ACCEPTED — the dispatcher took the prompt. Only THEN is the new batch
          opened and the one-shot spent (see ``_dispatch_stage``).
        * REFUSED — the prompt never landed: the queue row is dropped, the batch
          is untouched, and the fuse stays closed exactly as the board left it.

        A second exhaustion NEVER escalates again — it stops for a human.
        """
        if self.whiteboard is None:
            return None, False
        context = dict(trigger.context or {})
        card_id = str(context.get("card_id") or "")
        if not card_id:
            return None, False
        record = await asyncio.to_thread(self.store.get_card_rework, owner_id, card_id)
        if record and record.get("escalated"):
            return (
                "; the one automatic escalation was already used, so a human decision is required",
                False,
            )
        current = dict(active or {})
        queued = await asyncio.to_thread(self.store.get_card_escalation, owner_id, card_id)
        if queued is not None:
            queued_exec = str(queued.get("exec_id") or "")
            if queued_exec in current:
                return (
                    "; the automatic escalation is queued and still awaiting a receipt, "
                    "so the budget stays closed until it is accepted",
                    False,
                )
            receipt = await asyncio.to_thread(self.store.get_receipt, queued_exec, 0)
            if receipt and receipt["state"] == RECEIPT_DISPATCHED:
                return (
                    "; the automatic escalation was accepted, but neither the "
                    "receipt nor the trigger carried a usable round",
                    False,
                )
            # The queued attempt is gone without having been accepted. Nothing
            # was spent (no baseline move, ``escalated`` still 0), so drop the
            # dead queue row and let this exhaustion try again.
            await asyncio.to_thread(self.store.clear_card_escalation, owner_id, card_id)
        escalation_rules = escalation_rules_for(rules)
        if not escalation_rules:
            return None, False
        escalation_trigger = dataclasses.replace(trigger, event=EVENT_REWORK_EXHAUSTED)
        # The pre-check IS the planner. A separate matcher could disagree with
        # the dispatch about ``stage_count`` (or anything else) and either open
        # a batch for a takeover that never fires or fire two of them.
        cards, batch_receipts = await self._batch_inputs(
            owner_id, escalation_trigger, escalation_rules
        )
        creates = await asyncio.to_thread(
            escalation_creates,
            escalation_trigger,
            escalation_rules,
            current_instance=self._current_instance_id() or None,
            cards=cards,
            batch_receipts=batch_receipts,
            batch_reserved=_batch_reservations(current.values()),
        )
        if not creates:
            return None, False
        chosen = creates[0]
        if len(creates) > 1:
            self.logger.warning(
                "HAL takeover for card %s matches %s workflows; dispatching only "
                "rule %s workflow %s so the card has exactly one rescue",
                card_id,
                len(creates),
                chosen.rule_id,
                chosen.workflow_index,
            )
        await asyncio.to_thread(
            self.store.mark_card_escalation_pending,
            owner_id=owner_id,
            card_id=card_id,
            exec_id=chosen.exec_id,
        )
        receipts = await self._load_receipts(list(current.values()))
        await self._apply_trigger(
            owner_id,
            escalation_trigger,
            escalation_rules,
            current,
            receipts,
            {},
            only_workflows={chosen.rule_id: {chosen.workflow_index}},
        )
        committed = await asyncio.to_thread(self.store.get_card_rework, owner_id, card_id)
        if committed and committed.get("escalated"):
            self.logger.info("HAL escalated card %s after an exhausted rework budget", card_id)
            return "; one automatic escalation was dispatched", True
        receipt = await asyncio.to_thread(self.store.get_receipt, chosen.exec_id, 0)
        if receipt and receipt["state"] == RECEIPT_DISPATCHED:
            return (
                "; the automatic escalation was accepted, but no usable round was available",
                True,
            )
        execution = await asyncio.to_thread(self.store.get_exec, owner_id, chosen.exec_id)
        if execution and execution["state"] == EXEC_ACTIVE:
            return (
                "; the automatic escalation is awaiting acceptance and will be retried",
                False,
            )
        await asyncio.to_thread(self.store.clear_card_escalation, owner_id, card_id)
        self.logger.warning("HAL takeover dispatch failed for card %s; no retry remains", card_id)
        return (
            "; the automatic escalation dispatch failed and will not be retried; "
            "the budget stays closed",
            False,
        )

    async def _commit_escalation_if_queued(
        self, owner_id: str, exec_row: Mapping[str, Any]
    ) -> bool:
        """Spend the one shot for an ACCEPTED takeover, in one transaction.

        Called from every place that learns about the acceptance — the live
        dispatch response, a terminal Run receipt and the crash recovery that
        re-reads an already dispatched receipt — so the queue row, the new
        baseline and ``escalated`` can never disagree: a takeover that was
        never accepted leaves all three untouched, one accepted on a retry
        commits exactly like one accepted on the first attempt, and a crash
        between the receipt write and this commit is repaired by the next pass
        instead of surfacing as a second rescue.

        Old receipts may use the round frozen on the takeover trigger.
        """
        context = exec_context(exec_row) or {}
        card_id = str(context.get("card_id") or "")
        if not card_id:
            return False
        status = await asyncio.to_thread(
            self.store.commit_card_escalation,
            owner_id=owner_id,
            card_id=card_id,
            exec_id=str(exec_row.get("exec_id") or ""),
            fallback_round=hal_takeover_round(context.get("round")),
        )
        if status == "committed":
            self.logger.info("HAL opened the takeover batch for card %s", card_id)
        return status == "committed"

    async def _card_stop_state(
        self, owner_id: str, card: Mapping[str, Any], project: str
    ) -> tuple[str | None, str | None, bool]:
        """(kind, stop reason, confirmed) from the card's CURRENT projection.

        The card document already carries the board's own ``stage_category``,
        ``stage``, ``round`` and effective ``max_rounds``, projected with the
        project's definition at read time, so a fused card is visible without a
        second round-trip. Two facts are not carried by the card — the human
        gate flag and whether its current stage spends a rework round — so the
        stage table is read for them; when that read fails the answer is "not
        confirmed" and the caller HOLDS the chain instead of guessing.

        The budget is judged by the same ``rework_budget_reason`` rule the
        transition-event guard uses: a card the board moved into its last
        rework round (``changes_requested`` at ``round == max_rounds``) must
        not receive one more remediation, whether the stop is noticed by the
        event, by the pre-dispatch check or by the post-gap resync. A forward
        stage at the same round stays dispatchable — it spends no round.
        """
        stage = str(card.get("stage") or "")
        if not stage:
            return None, None, True
        if str(card.get("stage_category") or "") == "halted":
            return "halted", f"card is on halted stage {stage}", True
        try:
            stages = await self.whiteboard.stages(project)
        except Exception as exc:  # noqa: BLE001
            return "unavailable", f"whiteboard stage table unavailable ({exc})", False
        entry = stages.get(stage)
        if entry is not None and entry.get("human_gate"):
            return "gate", f"stage {stage} requires a human decision", True
        budget = await self._card_rework_reason(
            owner_id, str(card.get("id") or ""), stage, entry, card.get("round"), card.get("max_rounds"),
        )
        if budget:
            return "budget", budget, True
        return None, None, True

    async def _card_allows_dispatch(
        self, owner_id: str, exec_row: Mapping[str, Any]
    ) -> tuple[bool, Mapping[str, Any] | None]:
        """May this execution dispatch now? The card, not the feed, decides.

        The Run feed is processed before the board on every pass, so a reviewer
        finishing in the same pass in which the board fused the card would
        otherwise dispatch the remediation first and only then process the stop.
        Holding when the board cannot answer keeps the chain intact (its
        receipt/stage are untouched) and retries on a later pass.

        Returns ``(allowed, card)``. The card is the document this verdict was
        read from — the very same snapshot the caller records as a takeover's
        start line, so the veto and the evidence can never disagree.
        """
        if self.whiteboard is None:
            return True, None
        context = exec_context(exec_row) or {}
        card_id = str(context.get("card_id") or "")
        if not card_id:
            return (True, None)  # an independent Run rule owns no card
        try:
            card = await self.whiteboard.card(card_id)
        except Exception as exc:  # noqa: BLE001
            self.logger.warning(
                "HAL holding card %s chain: card state unreadable (%s)", card_id, exc
            )
            return False, None
        project = str(card.get("project") or context.get("project") or "")
        kind, reason, confirmed = await self._card_stop_state(owner_id, card, project)
        if reason is None:
            return True, card
        if kind == "budget":
            queued = await asyncio.to_thread(
                self.store.get_card_escalation, owner_id, card_id
            )
            if str((queued or {}).get("exec_id") or "") == str(exec_row.get("exec_id")):
                # The queued automatic takeover is precisely the dispatch the
                # closed fuse is holding the card for. Only IT may pass; every
                # other execution on this card is still stopped below.
                return True, card
        if kind == "gate" and context.get("gate_observer"):
            # This execution only observes the cards standing on the gate stage;
            # it advances nothing, so the gate has nothing to protect here. The
            # approval still governs every MOVE into that stage.
            return True, card
        if not confirmed:
            self.logger.warning("HAL holding card %s chain: %s", card_id, reason)
            return False, card
        await self._stop_card_chain(owner_id, card_id, reason, card=card)
        return False, card

    async def _stop_card_chain(
        self,
        owner_id: str,
        card_id: str,
        reason: str,
        *,
        card: Mapping[str, Any] | None = None,
    ) -> int:
        """Settle every active execution on this card and report the stop once.

        The card's CURRENT revision names the stop: the transition event for the
        same move carries that revision, so a stop first noticed by the
        pre-dispatch check (Run feed read before the board) and then seen again
        on the event is recorded and posted once, not twice.
        """
        active = await self._load_active_execs(owner_id)
        queued = await asyncio.to_thread(self.store.get_card_escalation, owner_id, card_id)
        queued_exec = str((queued or {}).get("exec_id") or "")
        stopped = 0
        context: Mapping[str, Any] = {}
        for exec_row in active.values():
            row_context = exec_context(exec_row) or {}
            if str(row_context.get("card_id") or "") != card_id:
                continue
            if not context:
                context = row_context
            if queued_exec and str(exec_row.get("exec_id")) == queued_exec:
                # The automatic takeover the closed budget is holding the card
                # for: stopping it here would strand the card with a spent fuse
                # and no rescuer.
                continue
            if await asyncio.to_thread(
                self.store.fail_exec_if_active,
                owner_id=owner_id,
                exec_id=str(exec_row["exec_id"]),
                detail=f"stopped by the board: {reason}",
            ):
                stopped += 1
        stop_context = {**dict(context), "card_id": card_id}
        if card is not None:
            # The notice quotes the card as it is NOW, not the stage that
            # dispatched this execution: the stop is about the card's current
            # round and stage.
            if card.get("revision") is not None:
                stop_context["revision"] = card["revision"]
            if card.get("stage"):
                stop_context["to_stage"] = card["stage"]
            if isinstance(card.get("round"), int):
                stop_context["round"] = card["round"]
            if isinstance(card.get("max_rounds"), int):
                stop_context["max_rounds"] = card["max_rounds"]
        await self._notify_stop(owner_id, stop_context, reason)
        self.logger.info(
            "HAL stopped %s execution(s) for card %s: %s", stopped, card_id, reason
        )
        return stopped

    async def _resync_after_gap(self, owner_id: str) -> None:
        """A pruned window may have hidden a stop: re-derive it from the cards.

        The board's own contract for a stale cursor is "read the current card
        state". If the board cannot be read the cursor still advances (the
        skipped window is unrecoverable), and every card chain is then held at
        dispatch time until the board answers again.
        """
        try:
            cards = await self.whiteboard.cards()
        except Exception as exc:  # noqa: BLE001
            self.logger.warning(
                "HAL whiteboard resync unreadable for %s: %s", owner_id, exc
            )
            return
        active = await self._load_active_execs(owner_id)
        seen: set[str] = set()
        for exec_row in active.values():
            context = exec_context(exec_row) or {}
            card_id = str(context.get("card_id") or "")
            card = cards.get(card_id) if card_id else None
            if card is None or card_id in seen:
                continue
            seen.add(card_id)
            project = str(card.get("project") or context.get("project") or "")
            _kind, reason, confirmed = await self._card_stop_state(owner_id, card, project)
            if reason is None or not confirmed:
                continue
            await self._stop_card_chain(owner_id, card_id, reason, card=card)

    async def _notify_stop(
        self, owner_id: str, context: Mapping[str, Any], reason: str
    ) -> None:
        """Record the stop once, then try to put it in front of the humans."""
        card_id = str(context.get("card_id") or "") or None
        revision = context.get("revision")
        detail = (
            f"自动接力已停止：{reason}。卡片 {card_id or '?'}"
            f"（{context.get('project') or '?'}，{context.get('from_stage') or '?'}"
            f" → {context.get('to_stage') or '?'}，"
            f"第 {context.get('round') or '?'}/{context.get('max_rounds') or '?'} 轮）"
        )
        notice_id = f"hal:{card_id}:rev:{revision}:halted" if card_id else None
        created = await asyncio.to_thread(
            self.store.add_notice,
            owner_id=owner_id,
            card_id=card_id,
            kind="halted",
            detail=detail,
            notice_id=notice_id,
        )
        if not created:
            return  # this exact stop was already reported
        await self._deliver_notice(owner_id, card_id, "halted", detail, notice_id)

    async def _notify_unroutable(
        self, owner_id: str, exec_row: Mapping[str, Any], directive
    ) -> None:
        """Say out loud that a matched transition cannot be routed.

        A rule that matched a real transition but takes its target from a card
        role field (implementer/reviewer/tester) which is empty used to end as
        one failed execution: recorded, but invisible to the people who own the
        card, so the card simply stopped with nobody told. The notice names the
        card and the empty field, and a card comment puts it where the work is.

        Recorded once per (card, revision, role): a recovery retry of the same
        stage must not post the same complaint twice.
        """
        context = exec_context(exec_row) or {}
        card_id = str(context.get("card_id") or "") or None
        role = getattr(directive, "unbound_role", None)
        if not card_id or not role:
            return
        revision = context.get("revision")
        rule_label = (
            str(exec_row.get("rule_name") or "")
            or str(exec_row.get("rule_id") or "")
            or "?"
        )
        detail = (
            f"卡片 {card_id} 无法路由：{role} 字段为空，"
            f"规则「{rule_label}」的派发被搁置"
            f"（{context.get('from_stage') or '?'} → {context.get('to_stage') or '?'}，"
            f"第 {context.get('round') or '?'}/{context.get('max_rounds') or '?'} 轮）"
        )
        notice_id = f"hal:{card_id}:rev:{revision}:unroutable:{role}"
        created = await asyncio.to_thread(
            self.store.add_notice,
            owner_id=owner_id,
            card_id=card_id,
            kind="unroutable",
            detail=detail,
            notice_id=notice_id,
        )
        if not created:
            # This exact gap was already recorded. Its delivery is owned by the
            # retry pass, so a replayed transition never posts a second comment.
            return
        await self._deliver_notice(owner_id, card_id, "unroutable", detail, notice_id)

    @staticmethod
    def _notice_comment(kind: str, detail: str) -> str:
        """The card comment for one notice. Pure, so a retry says the same thing."""
        if kind == "unroutable":
            return f"**HAL 无法路由**：{detail}。补齐该字段后重新触发该阶段即可。"
        if kind == "halted":
            return f"**HAL 停止自动接力**：{detail}"
        return f"**HAL 通知**：{detail}"

    async def _deliver_notice(
        self,
        owner_id: str,
        card_id: str | None,
        kind: str,
        detail: str,
        notice_id: str | None,
    ) -> bool:
        """Try to put one recorded notice on the card. Never raises.

        The notice row is written FIRST and is the only dedup key, so a delivery
        that fails leaves the row in the retryable state instead of a complaint
        nobody ever reads. A board that is missing or refuses the comment is not
        a dead end: :meth:`_redeliver_notices` offers the same row again later.
        """
        if not card_id:
            return False
        if self.whiteboard is None:
            await asyncio.to_thread(
                self.store.mark_notice_delivered,
                notice_id,
                f"{NOTICE_PENDING_PREFIX}no whiteboard configured",
            )
            return False
        try:
            posted, info = await self.whiteboard.post_comment(
                card_id,
                self._notice_comment(kind, detail),
                # The notice row IS the identity of this one comment. A delivery
                # that was written but whose answer was lost is retried with the
                # same key, so the board drops the duplicate instead of posting
                # the same paragraph twice.
                idempotency_key=f"hal-notice-{notice_id}" if notice_id else None,
            )
        except Exception as exc:  # noqa: BLE001 — a failed comment never hides the gap
            posted, info = False, f"{type(exc).__name__}: {exc}"
        await asyncio.to_thread(
            self.store.mark_notice_delivered,
            notice_id,
            info if posted else f"{NOTICE_PENDING_PREFIX}{info}",
        )
        if not posted:
            # Do not hammer a board that just refused: the row stays queued and
            # the interval bounds how often it is offered again — for THIS owner
            # only, so one owner's outage never mutes another's notices.
            self._notice_retry_at[owner_id] = self._clock() + NOTICE_REDELIVER_SECONDS
        return bool(posted)

    async def _redeliver_notices(self, owner_id: str) -> bool:
        """Offer every undelivered notice comment again, once per interval.

        A notice is the durable record that a person was NOT told. Retrying the
        comment on the row it already owns means the gap is delivered as soon as
        the board answers, and that the same gap is still reported exactly once.
        Returns True only when a comment was actually accepted, so a normal
        "still undeliverable" state never drives the fast loop.
        """
        if self.whiteboard is None:
            return False
        now = self._clock()
        # The clock is per owner: an owner with an empty queue must not spend
        # the interval that belongs to an owner whose notices are still waiting.
        if now < self._notice_retry_at.get(owner_id, 0.0):
            return False
        self._notice_retry_at[owner_id] = now + NOTICE_REDELIVER_SECONDS
        pending = await asyncio.to_thread(
            self.store.list_undelivered_notices, owner_id, 20
        )
        delivered = False
        for notice in pending:
            try:
                posted = await self._deliver_notice(
                    owner_id,
                    str(notice.get("card_id") or "") or None,
                    str(notice.get("kind") or ""),
                    str(notice.get("detail") or ""),
                    str(notice.get("notice_id") or "") or None,
                )
            except Exception as exc:  # noqa: BLE001 — retry never breaks the loop
                self.logger.warning(
                    "HAL notice redelivery failed for %s: %s",
                    notice.get("notice_id"),
                    exc,
                )
                continue
            delivered = delivered or posted
        return delivered

    async def _load_enabled_rules(self, owner_id: str) -> list[dict[str, Any]]:
        rows = await asyncio.to_thread(self.store.list_rules, owner_id)
        # Canvas isolation: only the owner's active, open canvas dispatches.
        # A closed or merely inactive canvas never contributes a rule, even
        # when its rules are still enabled in storage.
        active_canvas = await asyncio.to_thread(self.store.active_canvas_id, owner_id)
        if not active_canvas:
            return []
        loaded = []
        for row in rows:
            if not row["enabled"]:
                continue
            if str(row.get("canvas_id") or "").strip() != active_canvas:
                continue
            # An enabled rule with no Canvas node is invisible data: it must not
            # dispatch, even if a legacy row still says enabled. The atomic
            # admission below repeats this check inside the dispatch transaction.
            if not str(row.get("node_id") or "").strip():
                continue
            # An unconfirmed binding is a claim, not a node: it must never
            # dispatch, even while its Canvas is open and active.
            if not int(row.get("node_verified") or 0):
                continue
            try:
                program = compile_hal(row["script"])
            except Exception as exc:  # noqa: BLE001 — stored scripts must not crash the loop
                self.logger.error("HAL rule %s failed to compile: %s", row["rule_id"], exc)
                continue
            row["program"] = program
            loaded.append(row)
        return loaded

    async def _load_receipts(self, execs: list[dict[str, Any]]) -> dict[tuple[str, int], dict[str, Any]]:
        receipts: dict[tuple[str, int], dict[str, Any]] = {}
        for exec_row in execs:
            for receipt in await asyncio.to_thread(self.store.list_receipts, exec_row["exec_id"]):
                receipts[(str(receipt["exec_id"]), int(receipt["stage"]))] = receipt
        return receipts

    async def _apply_trigger(
        self,
        owner_id: str,
        trigger: HalTrigger,
        rules: list[dict[str, Any]],
        execs_by_id: dict[str, dict[str, Any]],
        receipts: dict[tuple[str, int], dict[str, Any]],
        consumed: dict[str, set[str]],
        only_workflows: dict[str, set[int]] | None = None,
    ) -> bool:
        activity = False
        cards, batch_receipts = await self._batch_inputs(owner_id, trigger, rules)
        creates, advances, hints = await asyncio.to_thread(
            plan_for_trigger,
            trigger,
            rules,
            list(execs_by_id.values()),
            list(receipts.values()),
            _flatten_consumed(consumed),
            current_instance=self._current_instance_id() or None,
            cards=cards,
            batch_receipts=batch_receipts,
            batch_reserved=_batch_reservations(execs_by_id.values()),
            only_workflows=only_workflows,
        )
        # A rule disabled concurrently (between the rule load and this dispatch)
        # must not fire again. Re-check the store's enabled state for exactly the
        # rules the planner touched; this closes the plan->dispatch race window.
        advance_rule_ids = {
            str(execs_by_id[a.exec_id]["rule_id"])
            for a in advances
            if a.exec_id in execs_by_id
        }
        intent_rule_ids = {c.rule_id for c in creates} | advance_rule_ids
        if intent_rule_ids:
            fresh_rows = await asyncio.to_thread(self.store.list_rules, owner_id)
            enabled_ids = {str(r["rule_id"]) for r in fresh_rows if r["enabled"]}
            creates = [c for c in creates if c.rule_id in enabled_ids]
            advances = [
                a for a in advances
                if a.exec_id in execs_by_id
                and str(execs_by_id[a.exec_id]["rule_id"]) in enabled_ids
            ]
        for hint in hints:
            await asyncio.to_thread(
                self.store.update_exec, hint.exec_id, detail=hint.detail
            )
        for intent in creates:
            # Idempotent per (rule, event): a replay after crash reuses the row.
            created = await asyncio.to_thread(
                self.store.create_exec,
                owner_id=owner_id,
                rule_id=intent.rule_id,
                rule_revision=intent.rule_revision,
                rule_name=intent.rule_name,
                workflow_index=intent.workflow_index,
                exec_id=intent.exec_id,
                trigger_event_id=intent.trigger_event_id,
                trigger_agent=intent.trigger_agent,
                trigger_kind=intent.trigger_kind,
                program_blob=_program_for_rule(rules, intent.rule_id),
                detail=None,
                context_blob=_exec_context_blob(intent),
            )
            exec_row = await asyncio.to_thread(self.store.get_exec, owner_id, intent.exec_id)
            if exec_row is None:
                continue
            if created is False:
                # Replayed create (idempotency hit): never blindly re-dispatch.
                # Reconcile from the PERSISTED execution state and receipt so a
                # completed/failed/disabled/unverified run is never re-run and
                # its state/receipt is never overwritten.
                await self._reconcile(owner_id, exec_row, rules, receipts)
                continue
            if await self._dispatch_stage(owner_id, exec_row, intent.directive, rules, receipts):
                activity = True
        for intent in advances:
            if intent.exec_id not in execs_by_id:
                continue
            exec_row = execs_by_id[intent.exec_id]
            if int(exec_row["stage"]) != intent.stage:
                continue
            # Dispatch FIRST (writes the pre-state receipt) and only then mark the
            # event consumed. A crash between the two leaves the receipt behind, so
            # re-delivery of the event re-dispatches idempotently (prompt) or fails
            # honestly (command) instead of silently dropping the stage.
            if await self._dispatch_stage(owner_id, exec_row, intent.directive, rules, receipts):
                activity = True
            await asyncio.to_thread(
                self.store.mark_exec_event_consumed, intent.exec_id, intent.trigger_event_id
            )
        return activity

    def _current_instance_id(self) -> str:
        return str(getattr(self.session_store, "instance_id", "") or "")

    async def _record_stage_entries(
        self, owner_id: str, events: Sequence[Mapping[str, Any]]
    ) -> None:
        """Remember which entry of a stage each card currently stands on.

        One board transition per move, and its ``revision`` is the identity of
        that entry. The newest entry per (card, stage) in this page is written
        first, so an older entry of the SAME claim round is already superseded
        by the time its own dispatch is judged. Nothing is invented: only
        transitions the board actually emitted are recorded.
        """
        newest: dict[tuple[str, str], int] = {}
        for event in events:
            card_id = str(event.get("card_id") or "")
            stage = str(event.get("to_stage") or "")
            if not card_id or not stage:
                continue
            try:
                revision = int(event.get("revision"))
            except (TypeError, ValueError):
                continue
            key = (card_id, stage)
            if key not in newest or revision > newest[key]:
                newest[key] = revision
        for (card_id, stage), revision in newest.items():
            try:
                await asyncio.to_thread(
                    self.store.record_stage_entry, owner_id, card_id, stage, revision
                )
            except Exception as exc:  # noqa: BLE001 — a ledger write never kills the pass
                self.logger.warning(
                    "HAL could not record the stage entry of card %s into %s: %s",
                    card_id, stage, exc,
                )

    async def _superseded_stage_entry(
        self,
        owner_id: str,
        exec_row: Mapping[str, Any],
        directive,
        card: Mapping[str, Any] | None = None,
    ) -> tuple[str | None, str | None]:
        """Judge this ENTRY dispatch against the claim round the card holds.

        An entry dispatch (stage 0) does the work of one arrival in a stage. If
        the card has since entered the SAME stage again — "claimed -> working ->
        claimed", same implementer — the earlier arrival is superseded: mailing
        it would order the same start-work twice for one card. The newest entry
        is the one that owns the stage now; an ordinary field edit never creates
        an entry, so the entry it belongs to stays dispatchable.

        Returns ``(supersede_reason, unverified_reason)``. Exactly one is ever
        set. A supersession is a CONFIRMED verdict and settles the execution;
        ``unverified_reason`` means the evidence needed to reach a verdict was
        not available — the entry is neither confirmed current nor known stale,
        so the caller holds it pending instead of dispatching on a guess.
        """
        if int(getattr(directive, "stage", 0)) != 0:
            return None, None  # a dependent stage legitimately happens later
        context = exec_context(exec_row) or {}
        card_id = str(context.get("card_id") or "")
        stage = str(context.get("to_stage") or "")
        if not card_id or not stage:
            return None, None
        # A QUEUED takeover is HAL's own rescue, not the claim work of one
        # arrival: its identity is the queue row, and a later return on the same
        # card must never strand it. Suppressing it here would leave the fused
        # budget waiting for a retry that can no longer come.
        try:
            queued = await asyncio.to_thread(
                self.store.get_card_escalation, owner_id, card_id
            )
        except Exception as exc:  # noqa: BLE001 — unreadable queue is not evidence
            self.logger.warning(
                "HAL could not read the queued takeover of card %s: %s", card_id, exc
            )
            queued = None
        if queued is not None and str(queued.get("exec_id") or "") == str(
            getattr(directive, "exec_id", "")
        ):
            return None, None
        try:
            entered_revision = int(context.get("revision"))
        except (TypeError, ValueError):
            return None, None  # identity unknown: never guess a supersession
        # The board's own history for THIS card outranks the ledger. The ledger
        # only knows the transitions this process has already read: a queued
        # execution is resumed by the Run-feed pass BEFORE the board page is
        # consumed, and one page carries MAX_PAGE_EVENTS transitions, so the
        # newest claim of a card can sit on the page after the one being judged.
        # Asking the board, filtered by the card, answers the same question from
        # the source instead of from what HAL happens to have read.
        from_board, confirmed = await self._board_superseded_entry(
            card_id, stage, entered_revision, context.get("seq")
        )
        if from_board:
            return from_board, None
        # The ledger is positive evidence in its own right: an entry it has
        # already recorded is a verdict even when the board is unreadable.
        current = None
        try:
            current = await asyncio.to_thread(
                self.store.get_stage_entry, owner_id, card_id, stage
            )
        except Exception as exc:  # noqa: BLE001 — unreadable ledger is not evidence
            self.logger.warning(
                "HAL could not read the stage entry of card %s in %s: %s",
                card_id, stage, exc,
            )
        if current is not None and int(current) > entered_revision:
            return (
                f"card {card_id} entered stage {stage} again at revision "
                f"{int(current)}; this revision {entered_revision} entry is "
                f"superseded, nothing was dispatched"
            ), None
        if not confirmed:
            # Neither source could confirm that this entry still owns the stage.
            # A card that has NOT moved past the entry is provably untouched, so
            # the dispatch stands; a card that HAS moved cannot be told apart
            # from here (an ordinary edit and a re-claim look identical), so the
            # entry is held pending rather than dispatched or closed on a guess.
            card_revision = (card or {}).get("revision")
            if isinstance(card_revision, int) and card_revision > entered_revision:
                return None, (
                    f"card {card_id} moved past revision {entered_revision} "
                    f"(now {card_revision}) and its transition history could not "
                    f"be read; holding this {stage} entry until the verdict can "
                    f"be reached"
                )
        return None, None

    async def _board_superseded_entry(
        self,
        card_id: str,
        stage: str,
        entered_revision: int,
        entered_seq: Any,
    ) -> tuple[str | None, bool]:
        """Ask the board whether this card has entered ``stage`` again.

        Read from the board's own per-card history, paged from the transition
        that opened this entry: any later transition of the SAME card into the
        SAME stage is a newer arrival, so the one being dispatched no longer
        owns the stage. The global cursor plays no part, which is what makes a
        resume that runs ahead of the board page, and a re-claim that landed on
        the next page, reach the same verdict.

        Returns ``(supersede_reason, confirmed)``. ``confirmed`` says whether a
        verdict was actually reached: an unanswered question is reported as
        such instead of being rounded down to "nothing newer", because the two
        mean different things to the caller. A card that never entered the stage
        again is confirmed current; a history that could not be read (or that
        outran the page bound) is not.

        An ordinary field edit emits no transition, so the entry it belongs to
        stays dispatchable.
        """
        if self.whiteboard is None:
            return None, True  # no board: the ledger is the whole evidence
        if not isinstance(entered_seq, int):
            # The entry has no board position to page from, so this question was
            # never askable for it (a legacy row). Refusing to dispatch on an
            # identity we never had would strand it; the card-role re-check and
            # the ledger still guard it.
            return None, True
        cursor = int(entered_seq)
        try:
            for _ in range(MAX_CARD_ENTRY_PAGES):
                page = await self.whiteboard.fetch_events(
                    cursor, MAX_PAGE_EVENTS, card_id=card_id
                )
                for event in page.get("events") or []:
                    if str(event.get("to_stage") or "") != stage:
                        continue
                    revision = event.get("revision")
                    if isinstance(revision, int) and revision > entered_revision:
                        return (
                            f"card {card_id} entered stage {stage} again at revision "
                            f"{revision}; this revision {entered_revision} entry is "
                            f"superseded, nothing was dispatched"
                        ), True
                if not page.get("has_more"):
                    return None, True
                next_cursor = int(page.get("next_cursor"))
                if next_cursor <= cursor:
                    return None, True
                cursor = next_cursor
        except Exception as exc:  # noqa: BLE001 — an unanswered question is not a no
            self.logger.warning(
                "HAL could not read the transitions of card %s: %s", card_id, exc
            )
            return None, False
        self.logger.warning(
            "HAL stopped paging the transitions of card %s after %d pages",
            card_id,
            MAX_CARD_ENTRY_PAGES,
        )
        return None, False

    async def _forget_stage_entry(
        self, owner_id: str, context: Mapping[str, Any]
    ) -> None:
        """Let a card that ENTERS a stage again count into a new batch.

        The board emits one transition document per move, so this is the only
        honest evidence of a re-entry. An ordinary edit (a new next_step or a
        comment) raises the card revision with no transition, never reaches
        here, and therefore never re-counts the card.
        """
        card_id = str(context.get("card_id") or "")
        stage = str(context.get("to_stage") or "")
        if not card_id or not stage:
            return
        # The entry's own revision is the identity of THIS entry. A page can
        # deliver four transitions after the board already shows all four cards
        # in the stage, so the rows written by the batch carry those same
        # revisions; comparing them keeps the older events in the page from
        # deleting the ledger the batch just wrote (only a strictly newer entry
        # is a re-entry).
        try:
            entered_revision = int(context.get("revision"))
        except (TypeError, ValueError):
            entered_revision = None
        await asyncio.to_thread(
            self.store.clear_batch_receipts_for_card_stage,
            owner_id,
            card_id,
            stage,
            entered_revision=entered_revision,
        )

    async def _batch_inputs(
        self,
        owner_id: str,
        trigger,
        rules: list[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]] | None, list[dict[str, Any]]]:
        """Live board cards + this rule family's batch ledger, when needed.

        Read once per trigger. Only ``stage_count`` rules need it, so a normal
        rule never pays for a board sweep. An unreadable board yields
        ``cards=None`` and the planner then refuses to guess a batch.
        """
        from hal.language import COUNT_CONDITION_KEYS, _as_conditions

        if trigger.source != SOURCE_WHITEBOARD:
            return None, []
        uses_batch = False
        for rule in rules:
            program = rule.get("program")
            if program is None:
                continue
            for workflow in program.workflows:
                if any(
                    condition.key in COUNT_CONDITION_KEYS
                    for stage_rule in workflow
                    for condition in _as_conditions(stage_rule.conditions)
                ):
                    uses_batch = True
                    break
            if uses_batch:
                break
        if not uses_batch:
            return None, []
        cards: list[dict[str, Any]] | None = None
        if self.whiteboard is not None:
            try:
                board = await self.whiteboard.cards()
                cards = [card for card in board.values() if isinstance(card, dict)]
            except Exception as exc:  # noqa: BLE001 — a batch count is never guessed
                self.logger.warning("HAL could not read the board for a batch count: %s", exc)
                cards = None
        if cards is None:
            return None, []
        batch_receipts: list[dict[str, Any]] = []
        for rule in rules:
            program = rule.get("program")
            if program is None or not rule.get("enabled"):
                continue
            for workflow_index in range(len(program.workflows)):
                batch_receipts.extend(
                    await asyncio.to_thread(
                        self.store.list_batch_receipts,
                        owner_id,
                        str(rule["rule_id"]),
                        workflow_index,
                    )
                )
        return cards, batch_receipts

    def _resolve_idle_target(self, members: Sequence[str]) -> str | None:
        """Pick the first idle, locally observable member of an idle pool."""
        current = self._current_instance_id().casefold()
        local: list[str] = []
        for spec in members:
            name, instance = split_agent_spec(spec)
            if not name:
                continue
            if instance and instance != current:
                # A remote Agent's busy state is not observable from here; never
                # claim it is idle and never substitute someone outside the pool.
                continue
            local.append(name)
        if not local:
            return None
        pick = getattr(self.dispatch, "pick_idle_member", None)
        if pick is None:
            return None
        chosen = pick(tuple(local))
        return f"@{chosen}" if chosen else None

    async def _prompt_result(
        self, owner_id: str, exec_row: Mapping[str, Any], directive, exec_id: str, stage: int,
        *, takeover_round: int | None = None,
    ) -> DispatchResult:
        target = directive.target
        idle_members = tuple(getattr(directive, "idle_members", ()) or ())
        if idle_members:
            target = self._resolve_idle_target(idle_members)
            if target is None:
                # Safe queueing: the stage is deferred and retried with the same
                # idempotency key. Work never leaks to an Agent outside the pool
                # and is never silently dropped.
                return DispatchResult(
                    accepted=False,
                    transient=True,
                    detail=(
                        "idle pool "
                        + ", ".join(idle_members)
                        + " has no member that is live and idle; queued for a later retry"
                    ),
                )
        if target == "@agent_trigger":
            target = exec_row.get("trigger_agent") or None
            if not target:
                return DispatchResult(
                    accepted=False,
                    transient=False,
                    detail="prompt target @agent_trigger has no Agent for this system event",
                )
        target_name, instance = split_agent_spec(target)
        current = self._current_instance_id().casefold()
        takeover = {"takeover_round": takeover_round} if takeover_round is not None else {}
        if target_name and instance and instance != current and self.peer is not None:
            if owner_id.startswith("enterprise:"):
                return DispatchResult(False, False, "cross-instance HAL requires the instance owner")
            return await self.peer.dispatch_prompt(
                instance, target_name, directive.payload, directive.idempotency_key, **takeover,
            )
        name, error = resolve_agent_target(target, current)
        if error:
            return DispatchResult(accepted=False, transient=False, detail=error)
        return await self.dispatch.dispatch_prompt(
            target_agent=name,
            text=directive.payload,
            idempotency_key=directive.idempotency_key,
            exec_id=exec_id,
            stage=stage,
            **takeover,
        )

    async def _command_result(
        self, exec_row: Mapping[str, Any], directive
    ) -> DispatchResult:
        trigger_agent = exec_row.get("trigger_agent")
        trigger_name = None
        if trigger_agent:
            name, error = resolve_agent_target(trigger_agent, self._current_instance_id())
            if error:
                return DispatchResult(
                    accepted=False,
                    transient=False,
                    detail=f"cannot resolve command runtime: {error}",
                )
            trigger_name = name
        return await self.dispatch.dispatch_command(
            command_text=directive.payload,
            trigger_agent=trigger_name,
        )

    async def _exec_still_active(self, owner_id: str, exec_id: str) -> bool:
        """Re-read persisted execution state (single source of truth)."""
        fresh = await asyncio.to_thread(self.store.get_exec, owner_id, exec_id)
        return fresh is not None and str(fresh.get("state")) == EXEC_ACTIVE

    async def _rule_enabled(self, owner_id: str, rule_id: str) -> bool:
        rule = await asyncio.to_thread(self.store.get_rule, owner_id, rule_id)
        return rule is not None and bool(rule.get("enabled"))

    def _stale_role_dispatch(
        self, exec_row: Mapping[str, Any], directive, card: Mapping[str, Any] | None
    ) -> str | None:
        """Why a card-role dispatch must NOT be sent to its frozen target.

        ``@{implementer}`` is quoted from the transition SNAPSHOT. Between the
        event and the dispatch (a busy queue, a retry, a crash recovery) the
        card can move on or be handed to another person, and mailing the frozen
        name then orders work nobody asked for: the card's new owner gets a
        second copy of a start-work prompt it never claimed. The card is read
        fresh by the caller, so a mismatch is either "already advanced" (entry
        stage only) or "another person owns it now" (any stage).

        Nothing is guessed in the other direction: an absent field or an
        unreadable card is not evidence of a change.
        """
        role = getattr(directive, "role_target", None)
        if not role or card is None:
            return None
        context = exec_context(exec_row) or {}
        card_label = str(context.get("card_id") or "") or "?"
        # The entry stage of a card transition is the stage the event moved the
        # card INTO; a dependent stage legitimately happens later.
        if int(directive.stage) == 0:
            expected_stage = str(context.get("to_stage") or "")
            current_stage = str(card.get("stage") or "")
            if expected_stage and current_stage and current_stage != expected_stage:
                return (
                    f"card {card_label} moved on to stage {current_stage}; the "
                    f"{expected_stage} transition is stale, nothing was dispatched"
                )
        current = card.get(role)
        if current is None:
            return None  # not carried by this projection: no evidence of change
        frozen_name, frozen_instance = split_agent_spec(str(directive.target or ""))
        current_name, current_instance = split_agent_spec(str(current))
        if not frozen_name or not current_name:
            if str(current).strip() == "" and frozen_name:
                return (
                    f"card {card_label} has no {role} any more; the frozen target "
                    f"@{frozen_name} is stale, nothing was dispatched"
                )
            return None
        if frozen_name != current_name:
            return (
                f"card {card_label} now names {current} as {role}; the frozen "
                f"target @{frozen_name} is stale, nothing was dispatched"
            )
        if frozen_instance and current_instance and frozen_instance != current_instance:
            return (
                f"card {card_label} now names {current} as {role}; the frozen "
                f"target @{frozen_name}@{frozen_instance} is stale, nothing was "
                f"dispatched"
            )
        return None

    def _role_target_busy(self, directive) -> bool:
        """Is the single Agent a card-role target names busy right now?

        A pool target has always been checked before mailing; a role target
        went straight into the Agent's request queue, so a card claimed by an
        Agent in the middle of another turn was handed a second turn on top of
        it. Busy means "queued, retried later with the same idempotency key" —
        the execution stays active and nothing is sent. Unobservable (another
        instance, no live runtime) is not busy: the adapter reports the truth.
        """
        if not getattr(directive, "role_target", None):
            return False
        name, instance = split_agent_spec(directive.target)
        if not name:
            return False
        if instance and instance != self._current_instance_id().casefold():
            return False
        probe = getattr(self.dispatch, "is_agent_busy", None)
        if probe is None:
            return False
        try:
            busy = probe(name)
        except Exception as exc:  # noqa: BLE001 — unknown is not busy
            self.logger.warning("HAL busy check failed for @%s: %s", name, exc)
            return False
        return bool(busy)

    async def _settle_stale_role_dispatch(
        self,
        owner_id: str,
        exec_row: Mapping[str, Any],
        directive,
        detail: str,
    ) -> None:
        """Close an execution whose transition the card has already moved past."""
        exec_id = directive.exec_id
        self.logger.info(
            "HAL suppressed a stale dispatch exec=%s target=%s: %s",
            exec_id,
            directive.target,
            detail,
        )
        await asyncio.to_thread(
            self.store.upsert_receipt,
            exec_id=exec_id,
            stage=directive.stage,
            idempotency_key=directive.idempotency_key,
            kind=directive.kind,
            target=directive.target,
            payload=directive.payload,
            state=RECEIPT_FAILED,
            detail=detail,
        )
        await asyncio.to_thread(
            self.store.fail_exec_if_active,
            owner_id=owner_id,
            exec_id=exec_id,
            detail=detail,
        )

    async def _dispatch_stage(
        self,
        owner_id: str,
        exec_row: Mapping[str, Any],
        directive,
        rules: list[dict[str, Any]],
        receipts: dict[tuple[str, int], dict[str, Any]],
    ) -> bool:
        """Dispatch one stage once; crash-safe and never double-executing."""
        # One choke point for the board's veto: creates, dependent advances and
        # every recovery retry all pass through here, so a card the board has
        # already stopped can never receive one more prompt — regardless of
        # whether the Run feed or the board pass happens to run first.
        allowed, card = await self._card_allows_dispatch(owner_id, exec_row)
        if not allowed:
            return False
        exec_id = directive.exec_id
        stage = directive.stage
        rule_id = str(exec_row["rule_id"])
        existing = receipts.get((exec_id, stage))
        if existing is not None and existing["state"] in (RECEIPT_DISPATCHED, RECEIPT_FAILED):
            return False
        if existing is not None and existing["state"] == RECEIPT_UNKNOWN and directive.kind == "native_command":
            # Ambiguous after an interruption: never re-run a command.
            await asyncio.to_thread(
                self.store.upsert_receipt,
                exec_id=exec_id,
                stage=stage,
                idempotency_key=existing["idempotency_key"],
                kind=directive.kind,
                target=existing["target"],
                payload=existing["payload"],
                state=RECEIPT_FAILED,
                detail="command outcome unknown after interruption; manual verification advised",
            )
            await asyncio.to_thread(
                self.store.fail_exec_if_active, owner_id=owner_id, exec_id=exec_id,
                detail="native command outcome unknown after interruption",
            )
            return False

        if directive.unbound_reason:
            # An empty card role is a person's gap, not a runtime fault: report
            # it where the card lives before failing the stage.
            if getattr(directive, "unbound_role", None):
                await self._notify_unroutable(owner_id, exec_row, directive)
            await asyncio.to_thread(
                self.store.upsert_receipt,
                exec_id=exec_id,
                stage=stage,
                idempotency_key=directive.idempotency_key,
                kind=directive.kind,
                target=directive.target,
                payload=directive.payload,
                state=RECEIPT_FAILED,
                detail=directive.unbound_reason,
            )
            await asyncio.to_thread(
                self.store.fail_exec_if_active, owner_id=owner_id, exec_id=exec_id,
                detail=directive.unbound_reason,
            )
            return False

        # The card, re-read above, decides whether a card-role dispatch still
        # has a recipient: a late replay of a transition the card has left, or
        # one whose owner changed, is closed here instead of ordering work from
        # the snapshot.
        stale = self._stale_role_dispatch(exec_row, directive, card)
        if stale:
            await self._settle_stale_role_dispatch(owner_id, exec_row, directive, stale)
            return False

        # One claim round, one start-work. An entry event the card has already
        # entered past (same stage, newer revision, SAME person, so the role
        # check above cannot see it) is closed here instead of ordering the
        # work a second time.
        superseded, unverified = await self._superseded_stage_entry(
            owner_id, exec_row, directive, card
        )
        if superseded:
            await self._settle_stale_role_dispatch(owner_id, exec_row, directive, superseded)
            return False
        if unverified:
            # Evidence, not absence of evidence, closes an entry. The card has
            # moved past this arrival and the board could not say whether that
            # move was an ordinary edit or a re-claim, so the execution keeps
            # its receiptless pending state and a later pass decides — the same
            # hold a busy recipient gets, never a settle on a guess.
            self.logger.info(
                "HAL held dispatch exec=%s: %s", directive.exec_id, unverified
            )
            return False

        # A busy recipient is queued, not stacked: the execution stays active
        # with no receipt, so an existing recovery pass retries it (same
        # idempotency key) once the Agent is free again.
        if self._role_target_busy(directive):
            self.logger.info(
                "HAL queued dispatch exec=%s to busy target %s; retried on a later pass",
                directive.exec_id,
                directive.target,
            )
            return False

        # Send the round from the card snapshot that authorized this attempt.
        # The target Run freezes it only if this attempt is the first accepted.
        takeover_round = None
        context = exec_context(exec_row) or {}
        evidence_card_id = str(context.get("card_id") or "")
        if evidence_card_id and stage == 0:
            queued = await asyncio.to_thread(
                self.store.get_card_escalation, owner_id, evidence_card_id
            )
            if queued is not None and str(queued.get("exec_id") or "") == str(exec_id):
                takeover_round = hal_takeover_round((card or {}).get("round"))
                if takeover_round is None:
                    takeover_round = hal_takeover_round(context.get("round"))

        # Atomic admission: rule-enabled + exec-active + pre-state receipt in
        # ONE transaction. A concurrent disable can no longer land between the
        # state check and the receipt write, so "disable returned" implies "no
        # new side effect will be admitted".
        pre_state = RECEIPT_PENDING if directive.kind == "prompt" else RECEIPT_UNKNOWN
        admission = await asyncio.to_thread(
            self.store.admit_stage_dispatch,
            owner_id=owner_id,
            rule_id=rule_id,
            exec_id=exec_id,
            stage=stage,
            idempotency_key=directive.idempotency_key,
            kind=directive.kind,
            target=directive.target,
            payload=directive.payload,
            pre_state=pre_state,
        )
        if admission != "admitted":
            return False

        if directive.kind == "prompt":
            result = await self._prompt_result(
                owner_id, exec_row, directive, exec_id, stage, takeover_round=takeover_round,
            )
        else:
            result = await self._command_result(exec_row, directive)

        if result.accepted:
            accepted_round = hal_takeover_round((result.evidence or {}).get("hal_takeover_round"))
            # A first dispatch has a known board round. For a legacy replay
            # without evidence, keep the trigger round rather than dating a
            # previously accepted Run to the latest retry.
            if accepted_round is None and existing is None:
                accepted_round = takeover_round
            if stage == 0:
                # Count the batch only now that the dispatch was ACCEPTED, and
                # at this single choke point so a batch accepted on a recovery
                # retry is recorded exactly like one accepted on first try. A
                # failed dispatch still burns nothing.
                await self._record_batch_receipts(owner_id, exec_row)
            # Preserve the true dispatch receipt even if a concurrent disable
            # settled the execution while the adapter was in flight.
            await asyncio.to_thread(
                self.store.upsert_receipt,
                exec_id=exec_id,
                stage=stage,
                idempotency_key=directive.idempotency_key,
                kind=directive.kind,
                target=directive.target,
                payload=directive.payload,
                state=RECEIPT_DISPATCHED,
                detail=result.detail,
                accepted_round=accepted_round,
            )
            await self._commit_escalation_if_queued(owner_id, exec_row)
            program = program_from_json(json.loads(exec_row["program_blob"]))
            workflow = program.workflows[int(exec_row["workflow_index"])]
            next_stage, state = stage_after_dispatch(stage, len(workflow))
            detail = None
            if directive.kind == "native_command" and state == EXEC_COMPLETED:
                # A native command being accepted is NOT proof that its effect
                # (a reboot or deploy) finished. v0.1 has no reliable completion
                # event source for these, so report the honest terminal state
                # instead of claiming "completed".
                state = EXEC_UNVERIFIED
                detail = "command accepted; completion not verified"
            elif state == EXEC_ACTIVE and next_stage < len(workflow):
                detail = unavailable_wait_detail(workflow[next_stage].event)
            # Advance only if STILL active; never overwrite a concurrent settle.
            await asyncio.to_thread(
                self.store.advance_exec_if_active,
                owner_id=owner_id,
                exec_id=exec_id,
                stage=next_stage,
                state=state,
                detail=detail,
            )
            return True

        # Failure: transient (prompt only) keeps the same idempotency key for
        # retry; permanent failures stop the workflow honestly.
        final_state = RECEIPT_PENDING if result.transient else RECEIPT_FAILED
        existing_attempts = 0
        if existing is not None:
            existing_attempts = int(existing.get("attempts") or 0)
        attempt_number = existing_attempts + 1
        attempts = None
        next_retry_at = None
        if result.transient:
            attempts = attempt_number
            next_retry_at = self._clock() + _retry_backoff(attempts)
        # Every failed dispatch is logged with enough context to diagnose it
        # later even if the persisted receipt is overwritten.
        self.logger.warning(
            "HAL dispatch failed exec=%s stage=%s kind=%s target=%s attempt=%s "
            "retryable=%s exception_type=%s detail=%s",
            exec_id,
            stage,
            directive.kind,
            directive.target,
            attempt_number,
            result.transient,
            (result.evidence or {}).get("exception_type"),
            result.detail,
        )
        await asyncio.to_thread(
            self.store.upsert_receipt,
            exec_id=exec_id,
            stage=stage,
            idempotency_key=directive.idempotency_key,
            kind=directive.kind,
            target=directive.target,
            payload=directive.payload,
            state=final_state,
            detail=result.detail,
            attempts=attempts,
            next_retry_at=next_retry_at,
        )
        if not result.transient:
            await asyncio.to_thread(
                self.store.fail_exec_if_active, owner_id=owner_id, exec_id=exec_id,
                detail=result.detail,
            )
        return False

    async def _record_batch_receipts(
        self, owner_id: str, exec_row: Mapping[str, Any]
    ) -> int:
        """Write this execution's batch into the ledger (after acceptance)."""
        context = exec_context(exec_row) or {}
        batch = context.get("batch")
        stage = str(context.get("to_stage") or "")
        if not isinstance(batch, list) or not batch or not stage:
            return 0
        cards: list[tuple[str, int | None]] = []
        for pair in batch:
            if not isinstance(pair, (list, tuple)) or not pair:
                continue
            revision = pair[1] if len(pair) > 1 else None
            cards.append((str(pair[0]), revision if isinstance(revision, int) else None))
        if not cards:
            return 0
        return await asyncio.to_thread(
            self.store.record_batch,
            owner_id=owner_id,
            rule_id=str(exec_row["rule_id"]),
            workflow_index=int(exec_row["workflow_index"]),
            stage=stage,
            batch_id=str(exec_row["exec_id"]),
            cards=cards,
        )

    async def _reconcile(
        self,
        owner_id: str,
        exec_row: Mapping[str, Any],
        rules: list[dict[str, Any]],
        receipts: dict[tuple[str, int], dict[str, Any]],
    ) -> None:
        """Repair stage/state divergence after a crash between writes."""
        if str(exec_row.get("state")) != EXEC_ACTIVE:
            # Terminal/settled executions (completed, failed, disabled,
            # unverified) must never be re-run or have their state overwritten
            # by a replayed trigger.
            return
        # Re-read persisted state: a concurrent disable/settle must never be
        # overwritten by a stale 'active' snapshot.
        if not await self._exec_still_active(owner_id, exec_row["exec_id"]):
            return
        stage = int(exec_row["stage"])
        program = program_from_json(json.loads(exec_row["program_blob"]))
        workflow = program.workflows[int(exec_row["workflow_index"])]
        if stage >= len(workflow):
            return
        receipt = await asyncio.to_thread(self.store.get_receipt, exec_row["exec_id"], stage)
        if receipt is None or receipt["state"] == RECEIPT_PENDING:
            return  # retry pass handles the dispatch
        if receipt["state"] == RECEIPT_FAILED:
            await asyncio.to_thread(
                self.store.fail_exec_if_active,
                owner_id=owner_id,
                exec_id=exec_row["exec_id"],
                detail=receipt.get("detail") or "dispatch failed",
            )
            return
        if receipt["state"] == RECEIPT_DISPATCHED:
            # A dispatched receipt PROVES the prompt was accepted; for a
            # takeover that proof is its acceptance. The batch and the
            # one-shot must be committed BEFORE the stage advances, or a crash
            # between the receipt write and the commit strands a dispatched
            # receipt beside a live queue row and an unspent one-shot — and the
            # rescuer's first return then orders a SECOND takeover. The commit
            # is idempotent (no queue row, no effect), so the live path and
            # this crash-recovery path can both run it.
            await self._commit_escalation_if_queued(owner_id, exec_row)
            next_stage, state = stage_after_dispatch(stage, len(workflow))
            detail = None
            if receipt.get("kind") == "native_command" and state == EXEC_COMPLETED:
                state = EXEC_UNVERIFIED
                detail = "command accepted; completion not verified"
            elif state == EXEC_ACTIVE and next_stage < len(workflow):
                detail = unavailable_wait_detail(workflow[next_stage].event)
            await asyncio.to_thread(
                self.store.advance_exec_if_active,
                owner_id=owner_id,
                exec_id=exec_row["exec_id"],
                stage=next_stage,
                state=state,
                detail=detail,
            )

    async def _recover_executions(
        self,
        owner_id: str,
        rules: list[dict[str, Any]],
        execs_by_id: dict[str, dict[str, Any]],
        receipts: dict[tuple[str, int], dict[str, Any]],
    ) -> bool:
        """Recover active executions after a crash or between event pages.

        Covers every crash position in the dispatch write order:
        - no receipt yet           -> reconstruct the directive and dispatch once;
        - receipt pending (prompt) -> retry with the SAME idempotency key (bounded);
        - receipt unknown (cmd)    -> fail honestly (never re-run a command);
        - receipt dispatched       -> advance the exec stage;
        - receipt failed           -> mark the exec failed.

        Returns True only when a dispatch was actually attempted. A normal
        "waiting for a correlated event" (or a pending retry still inside its
        backoff window) returns False so the run loop uses the slow poll
        instead of the 0.1s fast loop.
        """
        from hal.runtime import DispatchDirective

        # Only executions of rules loaded for the active canvas may recover;
        # an execution on another canvas is paused, not silently resumed.
        active_rule_ids = {str(rule["rule_id"]) for rule in rules}
        execs_by_id = {
            exec_id: row for exec_id, row in execs_by_id.items()
            if str(row.get("rule_id")) in active_rule_ids
        }
        did_work = False
        now = self._clock()
        for exec_row in execs_by_id.values():
            if exec_row.get("state") != EXEC_ACTIVE:
                continue
            # Re-read persisted state so a concurrent disable (which settles the
            # exec to 'disabled') is honored and never overwritten by recovery.
            if not await self._exec_still_active(owner_id, exec_row["exec_id"]):
                continue
            stage = int(exec_row["stage"])
            receipt = receipts.get((exec_row["exec_id"], stage))
            if receipt is None:
                if stage != 0:
                    # Dependent stages legitimately wait for a correlated event;
                    # a missing receipt here is normal, not a crash to repair.
                    continue
                directive = directive_for_exec_stage(exec_row)
                if directive is None:
                    await asyncio.to_thread(
                        self.store.fail_exec_if_active,
                        owner_id=owner_id,
                        exec_id=exec_row["exec_id"],
                        detail="cannot reconstruct dispatch for current stage",
                    )
                    continue
                if getattr(directive, "unbound_reason", None):
                    # Recovery of a stage whose dispatch died before it was ever
                    # admitted: the same missing role field is still a person's
                    # gap, so it is reported once (never twice) on this path too.
                    if getattr(directive, "unbound_role", None):
                        await self._notify_unroutable(owner_id, exec_row, directive)
                    await asyncio.to_thread(
                        self.store.fail_exec_if_active,
                        owner_id=owner_id,
                        exec_id=exec_row["exec_id"],
                        detail=directive.unbound_reason,
                    )
                    continue
                await self._dispatch_stage(owner_id, exec_row, directive, rules, receipts)
                did_work = True
                continue
            if receipt["state"] == RECEIPT_DISPATCHED:
                await self._reconcile(owner_id, exec_row, rules, receipts)
                continue
            if receipt["state"] == RECEIPT_FAILED:
                await self._reconcile(owner_id, exec_row, rules, receipts)
                continue
            if receipt["state"] == RECEIPT_UNKNOWN and receipt["kind"] == "native_command":
                await asyncio.to_thread(
                    self.store.upsert_receipt,
                    exec_id=exec_row["exec_id"],
                    stage=stage,
                    idempotency_key=receipt["idempotency_key"],
                    kind=receipt["kind"],
                    target=receipt["target"],
                    payload=receipt["payload"],
                    state=RECEIPT_FAILED,
                    detail="command outcome unknown after interruption; manual verification advised",
                )
                await asyncio.to_thread(
                    self.store.fail_exec_if_active, owner_id=owner_id,
                    exec_id=exec_row["exec_id"],
                    detail="native command outcome unknown after interruption",
                )
                continue
            # RECEIPT_PENDING (prompt). Before retrying, check the durable feed
            # for a terminal Run carrying this idempotency key: if the prompt
            # was already accepted and its Run finished (crash between accept
            # and the 'dispatched' write), retrying would risk a duplicate side
            # effect. Honour the persisted completion instead.
            try:
                terminal, _instance = await self._terminal_for_receipt(owner_id, receipt)
                # An unavailable peer can still be safely retried with the same key.
            except RemoteTerminalUnavailable:
                terminal = None
            except Exception as exc:  # noqa: BLE001
                # A transient terminal-evidence read failure must neither kill
                # the runtime loop nor be treated as "no related Run" (which
                # would risk a duplicate re-dispatch of an already-accepted
                # prompt). Leave the receipt pending and retry on a later cycle.
                self.logger.warning(
                    "HAL terminal evidence read failed for exec %s stage %s: %s",
                    exec_row["exec_id"], stage, exc,
                )
                continue
            if terminal is not None:
                await self._settle_pending_from_terminal(
                    owner_id, exec_row, receipt, terminal
                )
                continue
            # Otherwise re-dispatch with the same idempotency key, but with a
            # bounded retry count and exponential backoff so a network failure
            # cannot become a continuous request storm.
            attempts = int(receipt.get("attempts") or 0)
            if attempts >= MAX_RETRY_ATTEMPTS:
                # Never destroy the last real error: the retry cap is context,
                # not the cause. Both the receipt and the execution keep it.
                limit_detail = "prompt retry limit exceeded"
                last_error = " ".join(str(receipt.get("detail") or "").split())
                if last_error and last_error != limit_detail:
                    limit_detail = f"{limit_detail} (last error: {last_error})"
                self.logger.error(
                    "HAL prompt dispatch gave up exec=%s stage=%s target=%s "
                    "attempts=%s last_error=%s",
                    exec_row["exec_id"],
                    stage,
                    receipt["target"],
                    attempts,
                    last_error or "unknown",
                )
                await asyncio.to_thread(
                    self.store.upsert_receipt,
                    exec_id=exec_row["exec_id"],
                    stage=stage,
                    idempotency_key=receipt["idempotency_key"],
                    kind=receipt["kind"],
                    target=receipt["target"],
                    payload=receipt["payload"],
                    state=RECEIPT_FAILED,
                    detail=limit_detail,
                )
                await asyncio.to_thread(
                    self.store.fail_exec_if_active, owner_id=owner_id,
                    exec_id=exec_row["exec_id"],
                    detail=limit_detail,
                )
                continue
            next_retry_at = receipt.get("next_retry_at")
            if next_retry_at is not None and float(next_retry_at) > now:
                continue
            # Rebuild from the FROZEN program, not from the receipt alone: the
            # receipt stores the raw target (``@idle(@@team)``), and a directive
            # made only of receipt fields loses the pool's candidate list, so
            # the retry could never route once a member went idle — it would
            # fail trying to mail a literal "idle" target. The reconstruction is
            # deterministic per (exec, stage), so the idempotency key still
            # matches and no accepted side effect can be repeated.
            directive = directive_for_exec_stage(exec_row)
            if directive is None or directive.idempotency_key != receipt["idempotency_key"]:
                directive = DispatchDirective(
                    exec_id=exec_row["exec_id"],
                    stage=stage,
                    kind=receipt["kind"],
                    target=receipt["target"],
                    payload=receipt["payload"],
                    idempotency_key=receipt["idempotency_key"],
                )
            await self._dispatch_stage(owner_id, exec_row, directive, rules, receipts)
            did_work = True
        if await self._recover_dependent_stages(owner_id, rules):
            did_work = True
        return did_work

    async def _recover_dependent_stages(
        self,
        owner_id: str,
        rules: list[dict[str, Any]],
    ) -> bool:
        """Durably drive dependent stages whose correlated terminal event is
        already BEHIND the owner feed cursor.

        Recovery writes the prior receipt as ``dispatched`` and advances the
        execution to the next stage, then the correlated terminal event must
        drive the dependent stage. A crash can land between that durable settle
        and the re-application of the recovered trigger, or a transient
        terminal-evidence read failure can advance the feed cursor past the
        correlated event before it is re-applied. In both cases any in-memory
        trigger is gone, so re-derive it from the only facts that survive a
        restart: the prior stage's durable receipt idempotency key plus the
        persisted terminal Run evidence (``terminal_event_for_key``).

        This adds no event queue, no executor, no background worker and no new
        polling cadence: it runs inside the existing recovery pass at the
        existing <=5s interval, does at most one indexed point lookup per
        waiting dependent stage, and returns True only when a dispatch was
        actually attempted (so a normal "still waiting" state never enters the
        0.1s fast loop).
        """
        execs = await asyncio.to_thread(self.store.list_active_execs, owner_id)
        active_rule_ids = {str(rule["rule_id"]) for rule in rules}
        loaded: list[dict[str, Any]] = []
        for e in execs:
            if str(e.get("rule_id")) not in active_rule_ids:
                continue
            try:
                e["program"] = program_from_json(json.loads(e["program_blob"]))
            except (ValueError, KeyError, TypeError):
                e["program"] = None
            if e.get("program") is not None:
                loaded.append(e)
        execs_by_id = {str(e["exec_id"]): e for e in loaded}
        receipts = await self._load_receipts(loaded)

        did_work = False
        consumed: dict[str, set[str]] = {}
        for exec_row in execs_by_id.values():
            if str(exec_row.get("state")) != EXEC_ACTIVE:
                continue
            stage = int(exec_row["stage"])
            if stage <= 0:
                continue  # the entry stage is never "dependent"
            if receipts.get((exec_row["exec_id"], stage)) is not None:
                continue  # already dispatched / pending retry / failed
            prior = receipts.get((exec_row["exec_id"], stage - 1))
            if prior is None or prior.get("state") != RECEIPT_DISPATCHED:
                continue
            if prior.get("kind") != "prompt":
                # Native commands carry no durable Run terminal evidence and
                # must never be blindly replayed; their acceptance is already
                # recorded as 'unverified'. Leave such a stage to normal matching.
                continue
            try:
                terminal, instance = await self._terminal_for_receipt(owner_id, prior)
            except RemoteTerminalUnavailable as exc:
                if exec_row.get("detail") != str(exc):
                    await asyncio.to_thread(
                        self.store.advance_exec_if_active,
                        owner_id=owner_id, exec_id=exec_row["exec_id"], stage=stage,
                        state=EXEC_ACTIVE, detail=str(exc),
                    )
                continue
            except Exception as exc:  # noqa: BLE001
                self.logger.warning(
                    "HAL dependent-stage evidence read failed for exec %s stage %s: %s",
                    exec_row["exec_id"], stage, exc,
                )
                continue
            if terminal is None:
                if instance:
                    detail = f"waiting for Run completion on @{instance}"
                    if exec_row.get("detail") != detail:
                        await asyncio.to_thread(
                            self.store.advance_exec_if_active,
                            owner_id=owner_id, exec_id=exec_row["exec_id"], stage=stage,
                            state=EXEC_ACTIVE, detail=detail,
                        )
                continue
            trigger = self._terminal_trigger(terminal, instance)
            if trigger is None:
                continue
            if await self._apply_trigger(
                owner_id, trigger, rules, execs_by_id, receipts, consumed
            ):
                did_work = True
        return did_work

    async def _terminal_for_receipt(self, owner_id: str, receipt: Mapping[str, Any]):
        from orchestrator.automation_events import terminal_event_for_key

        agent, instance = split_agent_spec(receipt.get("target"))
        key = receipt["idempotency_key"]
        if instance and instance != self._current_instance_id().casefold():
            if self.peer is None or owner_id.startswith("enterprise:"):
                raise RemoteTerminalUnavailable(f"HAL peer @{instance} unavailable")
            return await self.peer.terminal_event(instance, agent, key), instance
        terminal = await asyncio.to_thread(
            terminal_event_for_key, self.session_store, owner_id=owner_id,
            run_idempotency_key=key,
        )
        return terminal, None

    def _terminal_trigger(
        self, terminal: Mapping[str, Any], instance: str | None = None,
    ) -> HalTrigger | None:
        """Convert a durable terminal Run event into a canonical HAL trigger.

        Mirrors the feed-event loop's identity canonicalisation so the recovered
        trigger matches dependent stages declared with ``@name@instance``.
        """
        trigger = feed_event_hal_event(terminal)
        if trigger is None:
            return None
        if trigger.agent_identity:
            instance_id = instance.upper() if instance else self._current_instance_id()
            suffix = f"@{instance_id}" if instance_id else ""
            trigger = _with_agent_identity(trigger, f"@{trigger.agent_identity}{suffix}")
        return trigger

    async def _settle_pending_from_terminal(
        self,
        owner_id: str,
        exec_row: Mapping[str, Any],
        receipt: Mapping[str, Any],
        terminal: Mapping[str, Any],
    ) -> None:
        """Settle a ``pending_retry`` prompt whose Run already terminated.

        The dispatch side effect already happened (proven by the Run's
        idempotency key), so we must not re-send it. The Run's outcome
        (completed vs failed) is a SEPARATE signal handled by the normal event
        matching logic as ``#turn_finish`` / ``#turn_error``; here we only
        record the dispatch receipt and advance the stage, exactly as the
        accepted path would. A failed Run still proves the prompt was accepted,
        so a legal dependent ``#turn_error`` stage must still fire rather than
        being swallowed by prematurely failing the whole execution. The
        dependent stage is driven durably by ``_recover_dependent_stages``
        (re-derived from the prior receipt, never an in-memory trigger).
        """
        stage = int(exec_row["stage"])
        outcome = "failed" if terminal["type"] == "agent.run.failed" else "completed"
        await asyncio.to_thread(
            self.store.upsert_receipt,
            exec_id=exec_row["exec_id"],
            stage=stage,
            idempotency_key=receipt["idempotency_key"],
            kind=receipt["kind"],
            target=receipt["target"],
            payload=receipt["payload"],
            state=RECEIPT_DISPATCHED,
            detail=f"prompt accepted ({outcome} run observed)",
            accepted_round=terminal.get("hal_takeover_round"),
        )
        # A proven acceptance is a proven acceptance, however it was learned:
        # the live response and this durable terminal receipt go through the
        # SAME idempotent commit, so a takeover that timed out on the wire still
        # opens its batch and spends its one shot exactly once. Skipping it here
        # left the queue row alive with the one-shot unspent, and the rescuer's
        # very first return then dispatched a SECOND takeover.
        await self._commit_escalation_if_queued(owner_id, exec_row)
        program = program_from_json(json.loads(exec_row["program_blob"]))
        workflow = program.workflows[int(exec_row["workflow_index"])]
        next_stage, state = stage_after_dispatch(stage, len(workflow))
        detail = None
        if state == EXEC_ACTIVE and next_stage < len(workflow):
            detail = unavailable_wait_detail(workflow[next_stage].event)
        await asyncio.to_thread(
            self.store.advance_exec_if_active,
            owner_id=owner_id,
            exec_id=exec_row["exec_id"],
            stage=next_stage,
            state=state,
            detail=detail,
        )


# ----------------------------------------------------------------- module APIs


def _with_agent_identity(trigger: HalTrigger, identity: str) -> HalTrigger:
    import dataclasses

    return dataclasses.replace(trigger, agent_identity=identity)


def _feed_page(session_store, owner_id: str, after: int, limit: int) -> dict[str, Any]:
    from orchestrator.automation_events import terminal_events_page

    return terminal_events_page(
        session_store, owner_id=owner_id, after=after, limit=limit, include_message_source=True,
    )


def _event_run_id(event: Mapping[str, Any]) -> str:
    return str(event.get("run_id") or event.get("event_id") or "")


def _flatten_consumed(consumed: dict[str, set[str]]) -> set[tuple[str, str]]:
    out: set[tuple[str, str]] = set()
    for exec_id, event_ids in consumed.items():
        for event_id in event_ids:
            out.add((exec_id, event_id))
    return out


def _batch_reservations(execs: Any) -> list[dict[str, Any]]:
    """Cards held by batches that are still waiting, in ledger-row shape.

    A queued batch (idle pool busy) has an ACTIVE execution whose frozen context
    carries the cards it selected, but no ledger rows yet — rows are written
    only once the dispatch is accepted. Without this, the fifth card would
    build a second overlapping batch while the first still waited, and both
    would dispatch when the pool freed up.

    Reservations are derived, never stored: an accepted batch becomes ledger
    rows, and a batch that settles (fails) simply stops being active, which
    releases its cards.
    """
    reserved: list[dict[str, Any]] = []
    for exec_row in execs:
        if str(exec_row.get("state") or "") != "active":
            continue
        context = exec_context(exec_row) or {}
        batch = context.get("batch")
        stage = str(context.get("to_stage") or "")
        if not isinstance(batch, list) or not stage:
            continue
        for pair in batch:
            if not isinstance(pair, (list, tuple)) or not pair:
                continue
            reserved.append(
                {
                    "rule_id": str(exec_row.get("rule_id") or ""),
                    "workflow_index": int(exec_row.get("workflow_index") or 0),
                    "stage": stage,
                    "card_id": str(pair[0]),
                }
            )
    return reserved


def _program_for_rule(rules: list[dict[str, Any]], rule_id: str):
    for rule in rules:
        if str(rule["rule_id"]) == str(rule_id):
            return rule["program"]
    return None


def _exec_context_blob(intent) -> str | None:
    """The frozen card context, with the batch membership persisted on it.

    The ledger must be written when the dispatch is finally ACCEPTED, which can
    happen on a retry pass long after the intent was planned, so the batch
    travels with the execution instead of living only in memory.
    """
    context = intent.context
    batch = tuple(getattr(intent, "batch", ()) or ())
    if context is None and not batch:
        return None
    blob = dict(context or {})
    if batch:
        blob["batch"] = [[str(card_id), revision] for card_id, revision in batch]
    return json.dumps(blob, ensure_ascii=False)


def _rule_waits_for_whiteboard(program) -> bool:
    return rule_waits_for_whiteboard(program)


def _script_has_whiteboard_entry(script: str) -> bool:
    """Compile-and-check, used before enabling a rule."""
    try:
        return rule_waits_for_whiteboard(compile_hal(script))
    except Exception:  # noqa: BLE001 — an uncompilable script is rejected earlier
        return False


_ALL_EVENT_AVAILABILITY = {
    "#turn_finish": (True, "real durable run-terminal feed event (run.completed)"),
    "#turn_error": (True, "real durable run-terminal feed event (run.failed)"),
    "#whiteboard_stage": (
        True,
        "whiteboard stage-transition feed (requires a configured board endpoint)",
    ),
    "#rework_exhausted": (
        True,
        "derived from the whiteboard rework budget on the exhausting stage "
        "transition (requires a configured board endpoint)",
    ),
    "#system_idle": (False, "no reliable active-to-idle transition event source in v0.1"),
    "#turn_commentary": (False, "no commentary event source exists in the durable event feed"),
    "#hashideploy_finish": (False, "no deployment-completion event source exists"),
    "#reboot_ok": (False, "no reboot-completion event source exists"),
}


def _bridge_home(server) -> Path:
    return Path(
        getattr(getattr(server, "global_config", None), "bridge_home", None)
        or getattr(server, "config_path", Path(".")).parent
    )


def _default_store_path(server) -> Path:
    """Runtime state belongs under <bridge_home>/state, never in the source tree.

    The v0.1 default used to be ``<bridge_home>/hal/hal_v1.sqlite``, which put a
    database of user automation rules inside the checked-out repository. That
    risked committing private scripts and left every checkout permanently
    dirty, which also blocks deploy's clean-checkout gate.
    """
    return _bridge_home(server) / "state" / "hal" / "hal_v1.sqlite"


def _legacy_store_path(server) -> Path:
    return _bridge_home(server) / "hal" / "hal_v1.sqlite"


def _migrate_legacy_store(legacy: Path, target: Path, logger) -> Path:
    """Return the store path the service must open.

    A database created by the old in-tree default is copied into the state dir
    with ``sqlite3.Connection.backup()``, which yields one consistent file with
    every committed frame (including frames that only live in the source
    ``-wal``). The finished copy is published with ``os.replace``; HAL's store
    is single-process, so no cross-process publication guard is needed.

    On any failure the legacy database is kept and returned, so the service
    keeps serving the existing rules and execution records instead of starting
    from an empty state database.
    """
    if target.exists() or not legacy.is_file():
        return target
    temp: Path | None = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(
            prefix=target.name + ".migrating-", suffix=".tmp", dir=target.parent
        )
        os.close(fd)
        temp = Path(temp_name)
        temp.unlink()  # sqlite3.connect must create the file itself
        source = sqlite3.connect(str(legacy))
        try:
            destination = sqlite3.connect(str(temp))
            try:
                source.backup(destination)
            finally:
                destination.close()
        finally:
            source.close()
        if target.exists():  # a valid state database is never replaced
            return target
        os.replace(temp, target)
        temp = None
    except Exception as exc:  # noqa: BLE001 — migration must never disable HAL
        if logger is not None:
            logger.warning(
                "HAL store migration failed (%s: %s); keeping legacy store at %s",
                type(exc).__name__,
                exc,
                legacy,
            )
        return legacy
    finally:
        if temp is not None:
            try:
                temp.unlink()
            except OSError:
                pass
    for suffix in ("", "-wal", "-shm"):
        leftover = legacy.with_name(legacy.name + suffix)
        try:
            leftover.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:  # e.g. still open in another process
            if logger is not None:
                logger.info("HAL store legacy file kept: %s (%s)", leftover, exc)
    if logger is not None:
        logger.info("HAL store migrated from %s to %s", legacy, target)
    return target


def ensure_service(server) -> HalService | None:
    """Build the service once per Workbench API server process."""
    service = getattr(server, "_hal_service", None)
    if service is not None:
        return service
    try:
        from hal.store import HalStore
        from hal.dispatch import GatewayDispatchAdapter
        from hal.peer import HalPeerClient

        logger = getattr(server, "logger", None) or logging.getLogger("hal.service")
        store_path = _migrate_legacy_store(
            _legacy_store_path(server), _default_store_path(server), logger
        )
        store = HalStore(store_path)
        from hal.whiteboard import WhiteboardClient, DEFAULT_BASE_URL

        board_url = (os.environ.get("HASHI_HAL_WHITEBOARD_URL") or "").strip() or None
        board_token = (os.environ.get("HASHI_HAL_WHITEBOARD_TOKEN") or "").strip() or None
        service = HalService(
            store=store,
            session_store=server.session_store,
            dispatch=GatewayDispatchAdapter(server, logger=logger),
            peer=HalPeerClient(
                Path(server.config_path).parent, server.session_store.instance_id,
            ),
            # Default to the LAN board so a stock install can use whiteboard
            # rules without new configuration; HASHI_HAL_WHITEBOARD_URL=""
            # disables the source explicitly.
            whiteboard=(
                WhiteboardClient(board_url or DEFAULT_BASE_URL, token=board_token)
                if os.environ.get("HASHI_HAL_WHITEBOARD_URL") != ""
                else None
            ),
            logger=logger,
        )
        server._hal_service = service
    except Exception as exc:  # noqa: BLE001 — HAL must never break the gateway
        logger = getattr(server, "logger", None) or logging.getLogger("hal.service")
        logger.warning("HAL service unavailable: %s: %s", type(exc).__name__, exc)
        server._hal_service = None
        return None
    return service


def _require_auth(server, request):
    owner_id = server._v1_owner_id(request)
    if owner_id is None or not server._check_admin_auth(request):
        return None, web.json_response(
            {"ok": False, "error_code": "auth_required"}, status=401
        )
    return owner_id, None


async def _read_bounded_body(request: web.Request, max_bytes: int) -> tuple[bytes | None, web.Response | None]:
    if request.content_length is not None and request.content_length > max_bytes:
        return None, web.json_response(
            {"ok": False, "error_code": "body_too_large"}, status=413
        )
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await request.content.read(4096)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            return None, web.json_response(
                {"ok": False, "error_code": "body_too_large"}, status=413
            )
        chunks.append(chunk)
    return b"".join(chunks), None


def _service_or_503(server):
    service = ensure_service(server)
    if service is None:
        return None, web.json_response(
            {"ok": False, "error_code": "hal_unavailable"}, status=503
        )
    return service, None


async def handle_hal_peer(server, request):
    owner_id, error = _require_auth(server, request)
    if error is not None:
        return error
    body, error = await _read_bounded_body(request, MAX_SCRIPT_BYTES * 2)
    if error is not None:
        return error
    return await handle_hal_peer_request(server, owner_id, body)


async def handle_hal_status(server, request):
    owner_id, error = _require_auth(server, request)
    if error is not None:
        return error
    service, error = _service_or_503(server)
    if error is not None:
        return error
    return web.json_response(service.status(owner_id), headers={"Cache-Control": "no-store"})


async def handle_hal_notices(server, request):
    owner_id, error = _require_auth(server, request)
    if error is not None:
        return error
    service, error = _service_or_503(server)
    if error is not None:
        return error
    try:
        limit = int(request.query.get("limit", "50"))
    except (TypeError, ValueError):
        return web.json_response(
            {"ok": False, "error_code": "invalid_limit"}, status=400
        )
    return web.json_response(
        {
            "ok": True,
            "schema": SCHEMA_ID,
            "notices": service.store.list_notices(owner_id, limit=limit),
        },
        headers={"Cache-Control": "no-store"},
    )


async def handle_hal_validate(server, request):
    _owner_id, error = _require_auth(server, request)
    if error is not None:
        return error
    service, error = _service_or_503(server)
    if error is not None:
        return error
    body, error = await _read_bounded_body(request, MAX_SCRIPT_BYTES)
    if error is not None:
        return error
    try:
        payload = json.loads(body.decode("utf-8") or "{}")
        script = payload.get("script")
        if not isinstance(script, str) or not script.strip():
            return web.json_response(
                {"ok": False, "error_code": "script_required"}, status=400
            )
    except (ValueError, UnicodeDecodeError):
        return web.json_response(
            {"ok": False, "error_code": "invalid_json"}, status=400
        )
    result = service.validate(script)
    return web.json_response(
        {"ok": result["ok"], "schema": SCHEMA_ID, **result},
        headers={"Cache-Control": "no-store"},
    )


async def handle_hal_rules_get(server, request):
    owner_id, error = _require_auth(server, request)
    if error is not None:
        return error
    service, error = _service_or_503(server)
    if error is not None:
        return error
    return web.json_response(
        {"ok": True, "schema": SCHEMA_ID, "rules": service.list_rules(owner_id)},
        headers={"Cache-Control": "no-store"},
    )


async def handle_hal_rules_post(server, request):
    owner_id, error = _require_auth(server, request)
    if error is not None:
        return error
    service, error = _service_or_503(server)
    if error is not None:
        return error
    body, error = await _read_bounded_body(request, MAX_SCRIPT_BYTES)
    if error is not None:
        return error
    try:
        payload = json.loads(body.decode("utf-8") or "{}")
        name = payload.get("name")
        script = payload.get("script")
        rule_id = payload.get("rule_id")
        expected_revision = payload.get("expected_revision")
        migration_key = payload.get("migration_key")
        canvas_id = payload.get("canvas_id")
        node_id = payload.get("node_id")
        save_id = payload.get("save_id")
        enable = bool(payload.get("enabled"))
        if not isinstance(name, str) or not isinstance(script, str):
            return web.json_response(
                {"ok": False, "error_code": "name_and_script_required"}, status=400
            )
        if rule_id is not None and not isinstance(rule_id, str):
            return web.json_response(
                {"ok": False, "error_code": "invalid_rule_id"}, status=400
            )
        for value, field in ((canvas_id, "canvas_id"), (node_id, "node_id"), (save_id, "save_id")):
            if value is not None and not isinstance(value, str):
                return web.json_response(
                    {"ok": False, "error_code": f"invalid_{field}"}, status=400
                )
        if migration_key is not None:
            if not isinstance(migration_key, str) or not migration_key.strip():
                return web.json_response(
                    {"ok": False, "error_code": "invalid_migration_key"}, status=400
                )
            migration_key = migration_key.strip()
            if len(migration_key) > 256:
                return web.json_response(
                    {"ok": False, "error_code": "migration_key_too_long"}, status=400
                )
    except (ValueError, UnicodeDecodeError):
        return web.json_response(
            {"ok": False, "error_code": "invalid_json"}, status=400
        )

    try:
        rule, created = service.upsert_rule(
            owner_id=owner_id,
            name=name,
            script=script,
            rule_id=rule_id,
            expected_revision=expected_revision,
            migration_key=migration_key if rule_id is None else None,
            canvas_id=canvas_id,
            node_id=node_id,
            save_id=save_id,
        )
        if enable:
            await service.enable_rule(owner_id=owner_id, rule_id=rule["rule_id"])
            rule = service.store.get_rule(owner_id, rule["rule_id"])
    except HalStoreError as exc:
        return web.json_response(
            {"ok": False, "error_code": "hal_store_error", "detail": str(exc)},
            status=409 if "revision" in str(exc) else 400,
        )

    return web.json_response(
        {
            "ok": True,
            "schema": SCHEMA_ID,
            "rule": {
                "rule_id": rule["rule_id"],
                "name": rule["name"],
                "script": rule["script"],
                "revision": rule["revision"],
                "enabled": bool(rule["enabled"]),
                "canvas_id": rule.get("canvas_id"),
                "node_id": rule.get("node_id"),
                "node_verified": bool(rule.get("node_verified")),
                "save_id": rule.get("save_id"),
                "created_at": rule["created_at"],
                "updated_at": rule["updated_at"],
            },
            "created": created,
        },
        status=201 if created else 200,
    )


async def handle_hal_rule_enable(server, request):
    return await _handle_hal_rule_toggle(server, request, True)


async def handle_hal_rule_disable(server, request):
    return await _handle_hal_rule_toggle(server, request, False)


async def _handle_hal_rule_toggle(server, request, enabled: bool):
    owner_id, error = _require_auth(server, request)
    if error is not None:
        return error
    service, error = _service_or_503(server)
    if error is not None:
        return error
    rule_id = request.match_info.get("rule_id")
    body, error = await _read_bounded_body(request, MAX_SCRIPT_BYTES)
    if error is not None:
        return error
    expected_revision = None
    if body:
        try:
            payload = json.loads(body.decode("utf-8") or "{}")
            expected_revision = payload.get("expected_revision")
        except (ValueError, UnicodeDecodeError):
            return web.json_response(
                {"ok": False, "error_code": "invalid_json"}, status=400
            )
    try:
        if enabled:
            # The board baseline read is awaited inside enable_rule: the event
            # loop keeps serving the API while a slow board answers.
            rule = await service.enable_rule(
                owner_id=owner_id,
                rule_id=rule_id,
                expected_revision=expected_revision,
            )
        else:
            canvas_id = (request.query.get("canvas_id") or "").strip()
            node_id = (request.query.get("node_id") or "").strip()
            if bool(canvas_id) != bool(node_id):
                return web.json_response({"ok": False, "error_code": "canvas_binding_invalid"}, status=400)
            # Disabling never reads the board: an outage must not pin
            # automation on.
            rule = service.set_enabled(
                owner_id=owner_id,
                rule_id=rule_id,
                enabled=False,
                expected_revision=expected_revision,
                canvas_binding=(canvas_id, node_id) if canvas_id else None,
            )
    except HalStoreError as exc:
        status = 404 if "not found" in str(exc) else (409 if "revision" in str(exc) else 409)
        return web.json_response(
            {"ok": False, "error_code": "hal_store_error", "detail": str(exc)},
            status=status,
        )
    if rule is None:
        return web.json_response(
            {"ok": False, "error_code": "rule_not_found"}, status=404
        )
    return web.json_response(
        {
            "ok": True,
            "schema": SCHEMA_ID,
            "rule": {
                "rule_id": rule["rule_id"],
                "name": rule["name"],
                "revision": rule["revision"],
                "enabled": bool(rule["enabled"]),
            },
        }
    )


async def handle_hal_rule_delete(server, request):
    """Delete one rule together with its Canvas node binding.

    Deleting the Canvas node must call this endpoint: the rule is settled and
    removed, so no automation keeps running after its visible node is gone.
    A supplied canvas_id is a hard guard against deleting a rule that belongs
    to a different Canvas.
    """
    owner_id, error = _require_auth(server, request)
    if error is not None:
        return error
    service, error = _service_or_503(server)
    if error is not None:
        return error
    rule_id = request.match_info.get("rule_id")
    canvas_id = (request.query.get("canvas_id") or "").strip() or None
    try:
        rule = service.delete_rule(owner_id, rule_id, canvas_id)
    except HalStoreError as exc:
        status = 404 if "not found" in str(exc) else 409
        return web.json_response(
            {"ok": False, "error_code": "hal_store_error", "detail": str(exc)},
            status=status,
        )
    return web.json_response(
        {
            "ok": True,
            "schema": SCHEMA_ID,
            "deleted": True,
            "rule_id": rule["rule_id"],
            "name": rule["name"],
        },
        headers={"Cache-Control": "no-store"},
    )


async def handle_hal_canvases_get(server, request):
    owner_id, error = _require_auth(server, request)
    if error is not None:
        return error
    service, error = _service_or_503(server)
    if error is not None:
        return error
    return web.json_response(
        {
            "ok": True,
            "schema": SCHEMA_ID,
            "active_canvas_id": service.active_canvas(owner_id),
            "canvases": service.list_canvases(owner_id),
        },
        headers={"Cache-Control": "no-store"},
    )


async def _handle_hal_canvas_action(server, request, action: str):
    owner_id, error = _require_auth(server, request)
    if error is not None:
        return error
    service, error = _service_or_503(server)
    if error is not None:
        return error
    canvas_id = request.match_info.get("canvas_id")
    try:
        # Activation has its own handler: it also settles rule bindings against
        # the Canvas's real node list, so it must not share this path.
        if action == "open":
            canvas = service.open_canvas(owner_id, canvas_id)
        elif action == "close":
            canvas = service.close_canvas(owner_id, canvas_id)
        else:  # pragma: no cover - routes only register the two actions
            return web.json_response(
                {"ok": False, "error_code": "unknown_canvas_action"}, status=404
            )
    except HalStoreError as exc:
        return web.json_response(
            {"ok": False, "error_code": "hal_store_error", "detail": str(exc)},
            status=400,
        )
    return web.json_response(
        {
            "ok": True,
            "schema": SCHEMA_ID,
            "canvas": canvas,
            "active_canvas_id": service.active_canvas(owner_id),
        },
        headers={"Cache-Control": "no-store"},
    )


async def handle_hal_canvas_activate(server, request):
    """Activate a Canvas; a legacy list of node IDs alone proves no binding."""
    owner_id, error = _require_auth(server, request)
    if error is not None:
        return error
    service, error = _service_or_503(server)
    if error is not None:
        return error
    canvas_id = request.match_info.get("canvas_id")
    node_bindings: dict[str, str] | None = None
    if request.can_read_body:
        try:
            payload = await request.json()
        except Exception:  # noqa: BLE001 - an empty activation body is supported
            payload = None
        if isinstance(payload, dict) and "bindings" in payload:
            raw = payload["bindings"]
            if not isinstance(raw, dict) or len(raw) > _MAX_CANVAS_NODES or any(
                not node_id.strip() or len(node_id) > 160
                or not isinstance(rule_id, str) or not rule_id.strip() or len(rule_id) > 160
                for node_id, rule_id in raw.items()
            ):
                return web.json_response(
                    {"ok": False, "error_code": "canvas_bindings_invalid"}, status=400,
                )
            node_bindings = raw
    try:
        canvas = service.activate_canvas(owner_id, canvas_id, node_bindings=node_bindings)
    except HalStoreError as exc:
        return web.json_response(
            {"ok": False, "error_code": "hal_store_error", "detail": str(exc)},
            status=400,
        )
    return web.json_response(
        {
            "ok": True,
            "schema": SCHEMA_ID,
            "canvas": canvas,
            "active_canvas_id": service.active_canvas(owner_id),
        },
        headers={"Cache-Control": "no-store"},
    )


async def handle_hal_canvas_open(server, request):
    return await _handle_hal_canvas_action(server, request, "open")


async def handle_hal_canvas_close(server, request):
    return await _handle_hal_canvas_action(server, request, "close")


async def handle_hal_canvas_delete(server, request):
    """Delete a Canvas and every rule bound to it (explicit destruction)."""
    owner_id, error = _require_auth(server, request)
    if error is not None:
        return error
    service, error = _service_or_503(server)
    if error is not None:
        return error
    canvas_id = request.match_info.get("canvas_id")
    try:
        removed = service.delete_canvas(owner_id, canvas_id)
    except HalStoreError as exc:
        return web.json_response(
            {"ok": False, "error_code": "hal_store_error", "detail": str(exc)},
            status=400,
        )
    return web.json_response(
        {
            "ok": True,
            "schema": SCHEMA_ID,
            "canvas_id": canvas_id,
            "deleted_rule_count": removed,
        },
        headers={"Cache-Control": "no-store"},
    )


async def handle_hal_runs_get(server, request):
    owner_id, error = _require_auth(server, request)
    if error is not None:
        return error
    service, error = _service_or_503(server)
    if error is not None:
        return error
    try:
        limit = int(request.query.get("limit", "50"))
    except (TypeError, ValueError):
        limit = 50
    # Optional filter so a caller inspecting one rule sees that rule's latest
    # runs. Absent or blank keeps the previous "all rules" behaviour.
    rule_id = (request.query.get("rule_id") or "").strip() or None
    return web.json_response(
        {
            "ok": True,
            "schema": SCHEMA_ID,
            "runs": service.list_runs(owner_id, limit, rule_id=rule_id),
        },
        headers={"Cache-Control": "no-store"},
    )


async def handle_hal_run_get(server, request):
    owner_id, error = _require_auth(server, request)
    if error is not None:
        return error
    service, error = _service_or_503(server)
    if error is not None:
        return error
    exec_id = request.match_info.get("exec_id")
    detail = service.run_detail(owner_id, exec_id)
    if detail is None:
        return web.json_response(
            {"ok": False, "error_code": "run_not_found"}, status=404
        )
    return web.json_response(
        {"ok": True, "schema": SCHEMA_ID, "run": detail},
        headers={"Cache-Control": "no-store"},
    )
# HASHI-Fingerprint: hfp_ae365f75babe440f8247fb1d9ba7c5a2
