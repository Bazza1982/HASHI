"""HASHI compatibility facade for the modular HERV3 runtime."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import os
import time
import uuid
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Mapping

from adapters import her_persona
from adapters.base import BackendCapabilities, BackendResponse, BaseBackend
from adapters.her_habits import HabitMeditationConfig
from adapters.her_v2_provider import (
    HashiStageProvider,
    _AdapterDelivery,
    _backend_response_error,
    _ConfiguredFinalStyleRenderer,
    _ConfiguredPersonaPackager,
    _manager_authorises_profile,
    _provider_authorisation_error,
    _provider_exception_error,
    _UnboundedToolRegistry,
)
from adapters.stream_events import StreamCallback
from orchestrator.her_v2.audit import AuditPersistenceError, DurableAuditLog
from orchestrator.her_v2.backend_session import (
    HER_FIXED_ENVELOPE_PREFIX,
    AcceptedHerTurn,
    HerBackendSessionCoordinator,
    HerFixedProtocolError,
)
from orchestrator.her_v2.commentary import (
    COMMENTARY_STAGES,
    NullCommentaryPort,
    PersonaCommentaryPipeline,
)
from orchestrator.her_v2.config import (
    HERv2Config,
    HERv2ConfigurationError,
    ProviderProfile,
)
from orchestrator.her_v2.interfaces import (
    ProviderFailureCode,
    StageInvocationError,
    StageProvider,
)
from orchestrator.her_v2.learning import HERv2Learning
from orchestrator.her_v2.ledger import LedgerStore
from orchestrator.her_v2.models import (
    Effort,
    Route,
    Stage,
    StageRequest,
    StageResponse,
    TerminalState,
)
from orchestrator.her_v2.progress import ProviderActivityTracker
from orchestrator.her_v2.recovery_projection import bounded_prompt_projection
from orchestrator.her_v2.request_policy import resolve_request_effort
from orchestrator.her_v2.retry import (
    DEFAULT_PROVIDER_RETRY_POLICY,
    ProviderRetryPolicy,
)
from orchestrator.her_v2.session_store import HerSessionStoreError
from orchestrator.her_v2.turn_budget import resolve_task_turn_budget
from orchestrator.her_v2.runtime import HERv2Runtime
from orchestrator.her_v2.v3_config import normalise_v3_config
from orchestrator import final_style_policy
from orchestrator.privacy_levels import require_herv3_provider_compatibility
from orchestrator.her_v2.wip_journal import WIPJournal
from orchestrator.her_v2.visual_fallback import (
    configured_same_provider_models,
    lan_vision_configured,
)
from orchestrator.multimodal_contract import (
    media_failure_code,
    native_media_failure_reason,
    request_content_is_voice_origin,
    resolve_input_capability,
)
from orchestrator.runtime_effort_options import configured_model_efforts

HER_V2_DISPLAY_NAME = "HASHI Engine Runtime v2"
HER_V2_VERSION = "2.0.0-alpha.1"
_HER_INTERNAL_CODEX_ENGINES = frozenset({"codex", "codex-cli", "codex-app-server"})


def _turn_tool_evidence(
    result: Any,
    provider: Any,
    primary_failure: Mapping[str, Any],
) -> tuple[int, int, bool]:
    """Merge the Tool evidence the Provider and the Turn itself report.

    A Turn stopped by its task budget ends without any provider failure, and
    CLI-backed Providers report no Tool counters, so both older sources read
    zero for a Turn that already ran dozens of Tool calls. The Turn's own
    counter is the third source: ``max`` of the three keeps the highest real
    number, and any counted call means side effects are possible -- a Turn
    stopped on its budget is never replay-safe.
    """

    details = (
        dict(primary_failure.get("details") or {})
        if isinstance(primary_failure.get("details"), Mapping)
        else {}
    )
    turn_tool_calls = max(0, int(getattr(result, "tool_call_count", 0) or 0))
    tool_call_count = max(
        max(0, int(getattr(provider, "tool_call_count", 0) or 0)),
        max(0, int(details.get("tool_call_count") or 0)),
        turn_tool_calls,
    )
    tool_loop_count = max(
        max(0, int(getattr(provider, "tool_loop_count", 0) or 0)),
        max(0, int(details.get("tool_loop_count") or 0)),
    )
    return (
        tool_call_count,
        tool_loop_count,
        bool(primary_failure.get("side_effects_possible")) or turn_tool_calls > 0,
    )


__all__ = [
    "HER_V2_DISPLAY_NAME",
    "HER_V2_VERSION",
    "HERv2Adapter",
    "HashiStageProvider",
    "_AdapterDelivery",
    "_ConfiguredFinalStyleRenderer",
    "_ConfiguredPersonaPackager",
    "_UnboundedToolRegistry",
    "_backend_response_error",
]


class _ExecutionStageCompactionProvider:
    """Fire one detached Compact trigger when main Execution first starts."""

    def __init__(self, base: StageProvider, on_execution: Callable[[], Any]) -> None:
        self._base = base
        self._on_execution = on_execution
        self._scheduled = False

    def __getattr__(self, name: str) -> Any:
        """Preserve optional provider capabilities through this narrow wrapper."""

        return getattr(self._base, name)

    def tool_catalogue(
        self,
        *,
        allow_side_effects: bool,
        delegated_tools=None,
    ):
        resolver = getattr(self._base, "tool_catalogue", None)
        if not callable(resolver):
            return ()
        return resolver(
            allow_side_effects=allow_side_effects,
            delegated_tools=delegated_tools,
        )

    async def invoke(
        self,
        profile: ProviderProfile,
        request: StageRequest,
    ) -> StageResponse:
        if (
            not self._scheduled
            and request.stage is Stage.EXECUTION
            and not request.role.startswith("sub_agent:")
        ):
            self._scheduled = True
            # The callback only creates a background maintenance task.  Never
            # await it or couple its outcome to Execution.
            try:
                self._on_execution()
            except Exception:
                # Even a bug in trigger setup must not delay or fail Execution.
                pass
        return await self._base.invoke(profile, request)


class _HChatDraftToolProvider:
    """Expose only attachment selection during a runtime-owned HChat draft."""

    _ALLOWED_TOOL = "frontend_send_attachments"
    _TOOL_STAGES = frozenset(
        {Stage.DIRECT, Stage.EXECUTION, Stage.IMMEDIATE_RESPONSE}
    )

    def __init__(self, base: StageProvider) -> None:
        self._base = base

    def __getattr__(self, name: str) -> Any:
        return getattr(self._base, name)

    def tool_catalogue(self, *, allow_side_effects: bool, delegated_tools=None):
        del allow_side_effects, delegated_tools
        resolver = getattr(self._base, "tool_catalogue", None)
        if not callable(resolver):
            return ()
        catalogue = resolver(
            allow_side_effects=True,
            delegated_tools=[self._ALLOWED_TOOL],
        )
        return tuple(
            item
            for item in catalogue
            if str((item.get("function") or {}).get("name") or "")
            == self._ALLOWED_TOOL
        )

    async def invoke(
        self,
        profile: ProviderProfile,
        request: StageRequest,
    ) -> StageResponse:
        if request.stage in self._TOOL_STAGES:
            context = dict(request.context)
            context["delegated_tools"] = [self._ALLOWED_TOOL]
            return await self._base.invoke(
                profile,
                replace(
                    request,
                    allow_tools=True,
                    allow_side_effects=True,
                    context=context,
                ),
            )
        return await self._base.invoke(
            profile,
            replace(request, allow_tools=False, allow_side_effects=False),
        )


class HERv2Adapter(BaseBackend):
    """HASHI facade for the provider-neutral, pure-Python HERV3 runtime."""

    DEFAULT_IDLE_TIMEOUT_SEC = 30 * 60
    habit_pipeline_owner = "her_v2_runtime"

    def _define_capabilities(self) -> BackendCapabilities:
        return BackendCapabilities(
            supports_sessions=True,
            supports_files=True,
            supports_tool_use=True,
            supports_thinking_stream=True,
            supports_headless_mode=True,
            supports_commentary_stream=True,
            supports_progress_stream=True,
            supports_tool_stream=True,
            supports_answer_stream=False,
            continuation_mode="native",
            tool_request_mode="native",
            recovery_mode="reconstruct_safe",
            reasoning_transport="absent",
            voice_input_mode="canonical",
        )

    def __init__(self, agent_config, global_config, api_key: str = None):
        super().__init__(agent_config, global_config, api_key)
        self.logger = logging.getLogger(f"Backend.HERv2.{self.config.name}")
        self.tool_registry = None
        self._v2_config: HERv2Config | None = None
        self._ledger_store: LedgerStore | None = None
        self._audit_log: DurableAuditLog | None = None
        self._wip_journal: WIPJournal | None = None
        self._wip_active_journals: dict[str, WIPJournal] = {}
        # Requests whose fixed-session binding was adopted from a /steer
        # continuation receipt. Their interrupted pending Tool batch is closed
        # with synthetic results instead of being resumed.
        self._steer_continuation_requests: set[str] = set()
        # Verified canonical PAO source Run claims for adopted /steer
        # requests; popped when the successor consumes its recovery context.
        self._steer_source_run_claims: dict[str, dict[str, Any]] = {}
        self._wip_journal_cache: dict[str, WIPJournal] = {}
        self._learning: HERv2Learning | None = None
        self._active_runtimes: dict[str, HERv2Runtime] = {}
        self._pending_delivery_receipts: dict[str, dict[str, Any]] = {}
        self._recorded_delivery_ids: set[str] = set()
        self._initialized = False
        # The manager turns this into the failure receipt an ordinary request
        # receives; an empty value reduces every cause to
        # "initialize() returned false".
        self.last_initialize_error = ""
        self.effort = "medium"
        self._session_id: str | None = None
        self._session_coordinator: HerBackendSessionCoordinator | None = None
        self._fixed_transport_audit: dict[str, dict[str, Any]] = {}
        self._canonical_active_turns: dict[str, AcceptedHerTurn] = {}
        self._maintenance_accounting_sessions: dict[str, str] = {}

    @property
    def _extra(self) -> dict[str, Any]:
        raw = getattr(self.config, "extra", None) or {}
        return dict(raw) if isinstance(raw, Mapping) else {}

    def _runtime_context(self) -> Any:
        return getattr(self.config, "_hashi_runtime", None)

    def _compute_services_config_path(self) -> Path | None:
        root = getattr(self.global_config, "bridge_home", None) or getattr(
            self.global_config,
            "project_root",
            None,
        )
        return Path(root) / "compute_services.json" if root else None

    def _final_style_settings(self) -> final_style_policy.FinalStyleSettings:
        """Resolve the whole workspace policy at turn start.

        Reading the switch, the chosen rewrite model and the style preferences
        together keeps them consistent for the turn and makes an in-session
        change effective without a restart.
        """

        try:
            return final_style_policy.read_settings(self._runtime_context() or self)
        except Exception as exc:  # noqa: BLE001 - keep the configured fallback
            self.logger.warning(
                "HERV3 final style preference unavailable: %s", type(exc).__name__
            )
            return final_style_policy.DISABLED

    def _final_style_provider_option(self, choice: Any) -> Mapping[str, Any] | None:
        """Resolve the configured Provider entry for one saved model choice."""

        try:
            manager = self._backend_manager()
        except Exception:  # noqa: BLE001 - no manager means no extra catalogue
            return None
        provider_id = str(getattr(choice, "provider_id", "") or "").strip()
        engine = str(getattr(choice, "engine", "") or "").strip()
        try:
            exact = getattr(manager, "_her_v3_provider_option_by_id", None)
            if provider_id:
                # An identified choice resolves by its Provider id or not at
                # all: a same-named adapter entry is a different endpoint.
                if callable(exact):
                    return exact(provider_id)
                lookup = getattr(manager, "_her_v3_provider_option", None)
                if not callable(lookup):
                    return None
                option = lookup(provider_id)
                resolved_id = str((option or {}).get("provider_id") or "").strip()
                if resolved_id and resolved_id.casefold() == provider_id.casefold():
                    return option
                return None
            lookup = getattr(manager, "_her_v3_provider_option", None)
            if callable(lookup):
                return lookup(engine)
        except Exception:  # noqa: BLE001 - configuration drift is not a turn failure
            return None
        return None

    def _final_style_profile(
        self,
        runtime_config: HERv2Config,
        settings: final_style_policy.FinalStyleSettings,
    ) -> ProviderProfile:
        """Resolve the configured rewrite model, else fall back to the main one.

        A saved choice outlives its Provider, so an unavailable model must
        never block the final answer: the main model performs the check and the
        fallback is named in the log.
        """

        main_profile = runtime_config.profile_for(Stage.IMMEDIATE_RESPONSE)
        choice = settings.model
        if not choice.is_fixed:
            return main_profile
        # The Provider catalogue decides first: it knows the exact Provider the
        # user picked and whether that Provider can run right now. A disabled
        # entry is not a usable choice, even though the routing slots still
        # name the same model, and its failure would only lose the rewrite.
        option = self._final_style_provider_option(choice)
        if option is not None:
            if option.get("available") and choice.model in tuple(
                option.get("models") or ()
            ):
                provider_id = str(
                    option.get("provider_id") or choice.provider_id or ""
                ).strip()
                return ProviderProfile(
                    name="final_style",
                    engine=str(option.get("engine") or choice.engine),
                    model=choice.model,
                    options={"provider_id": provider_id} if provider_id else {},
                )
            reason = str(option.get("reason") or "").strip()
            self.logger.warning(
                "HERV3 final style model %s is not available%s; the main model "
                "%s/%s performs the presentation check instead",
                choice.identity,
                f" ({reason})" if reason else "",
                main_profile.engine,
                main_profile.model,
            )
            return main_profile
        if choice.provider_id:
            # The saved Provider is gone.  A routing slot may still carry the
            # same model without naming a Provider, and the backend would then
            # bind it to whichever Provider runs that adapter: a different
            # endpoint, and a different bill, from the one the user selected.
            self.logger.warning(
                "HERV3 final style model %s is no longer configured; the main "
                "model %s/%s performs the presentation check instead",
                choice.identity,
                main_profile.engine,
                main_profile.model,
            )
            return main_profile
        # A legacy engine-only choice keeps the routing-slot lookup: such a
        # selection never named a Provider, so the slots are all it can mean.
        wanted_engine = choice.engine.strip().casefold()
        for candidate in runtime_config.all_provider_profiles():
            if candidate.model != choice.model:
                continue
            if wanted_engine and candidate.engine.strip().casefold() != wanted_engine:
                continue
            return candidate
        self.logger.warning(
            "HERV3 final style model %s is not configured; the main model %s/%s "
            "performs the presentation check instead",
            choice.identity,
            main_profile.engine,
            main_profile.model,
        )
        return main_profile

    def _execution_owner(self) -> dict[str, Any]:
        runtime = self._runtime_context()
        metadata = dict(getattr(runtime, "_worker_version_metadata", None) or {})
        pid = max(1, int(metadata.get("pid") or os.getpid()))
        started_at = str(metadata.get("started_at") or time.time_ns())
        facts = {
            "instance_id": str(getattr(self.global_config, "instance_id", "") or ""),
            "agent": str(getattr(self.config, "name", "") or ""),
            "pid": pid,
            "generation_id": str(metadata.get("generation_id") or "direct"),
            "started_at": started_at,
        }
        digest = hashlib.sha256(
            json.dumps(
                facts,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        return {
            "owner_id": f"hashi-function-worker:{digest}",
            "pid": pid,
            "started_at": started_at,
        }

    def _backend_manager(self) -> Any:
        runtime = self._runtime_context()
        return getattr(runtime, "backend_manager", None)

    def _observe_wip_audit(self, record: Mapping[str, Any]) -> None:
        request_ref = str(record.get("request_ref") or "")
        journal = self._wip_active_journals.get(request_ref)
        if journal is not None:
            journal.append_audit(record)

    def _observe_canonical_audit(self, record: Mapping[str, Any]) -> None:
        """Required pre-audit write into the canonical Session event store."""

        request_ref = str(record.get("request_ref") or "")
        accepted = self._canonical_active_turns.get(request_ref)
        if accepted is None or self._session_coordinator is None:
            # Maintenance jobs and legacy non-fixed requests have no fixed
            # Session authority to project into.
            return
        self._session_coordinator.record_runtime_event(accepted, record)

    def _wip_journal_for_request(
        self,
        request_meta: Mapping[str, Any],
    ) -> WIPJournal | None:
        """Resolve new WIP state to the owning HASHI Session workspace."""

        value = str(request_meta.get("session_workspace") or "").strip()
        request_metadata = request_meta.get("request_metadata")
        if not value and isinstance(request_metadata, Mapping):
            value = str(request_metadata.get("session_workspace") or "").strip()
        if not value:
            return self._wip_journal
        path = Path(value) / "backend_state" / "her_v2" / "wip_journal.jsonl"
        key = str(path.resolve())
        journal = self._wip_journal_cache.get(key)
        if journal is None:
            journal = WIPJournal(path)
            self._wip_journal_cache[key] = journal
        # A pre-session WIP Journal cannot be attributed more precisely. Let
        # the first explicit current Session recover it, then all new state is
        # written only to the Session-scoped Journal above.
        if (
            not journal.snapshot().active
            and self._wip_journal is not None
            and self._wip_journal.snapshot().active
        ):
            journal.adopt_from(self._wip_journal)
        return journal

    def _record_wip_lifecycle(
        self,
        event: str,
        *,
        request_id: str,
        turn_id: str | None = None,
        payload: Mapping[str, Any] | None = None,
    ) -> None:
        """Persist content-free WIP Journal lifecycle evidence."""
        if self._audit_log is None:
            return
        resolved_turn_id = str(turn_id or request_id)
        self._audit_log.append(
            event_id=f"{resolved_turn_id}:wip-journal:{event}",
            turn_id=resolved_turn_id,
            request_ref=f"hashi-request:{request_id}",
            stage="wip_journal",
            role="hashi_process",
            event=event,
            payload=dict(payload or {}),
        )

    def _persist_fixed_provider_usage(
        self,
        *,
        accepted: AcceptedHerTurn | None,
        provider: Any,
        turn_config: HERv2Config,
    ) -> int:
        if accepted is None or self._session_coordinator is None:
            return 0
        durable_line_items: list[dict[str, Any]] = []
        for item in getattr(provider, "usage_line_items", None) or []:
            payload = item.to_dict()
            payload.update(
                {
                    "routing_revision": turn_config.routing_revision,
                    "capability_revision": turn_config.capability_revision,
                    "pricing_revision": turn_config.pricing_revision,
                }
            )
            durable_line_items.append(payload)
        if not durable_line_items:
            return 0
        return self._session_coordinator.store.record_provider_requests(
            session_id=accepted.session_id,
            turn_id=accepted.turn_id,
            line_items=durable_line_items,
        )

    def _fixed_provider_usage_observer(
        self,
        *,
        accepted: AcceptedHerTurn,
        turn_config: HERv2Config,
    ) -> Callable[[Any], None]:
        """Return a Turn-bound callback that writes each request immediately."""

        def observe(item: Any) -> None:
            if self._session_coordinator is None:
                raise RuntimeError("HER fixed-session coordinator is unavailable")
            payload = item.to_dict()
            payload.update(
                {
                    "routing_revision": turn_config.routing_revision,
                    "capability_revision": turn_config.capability_revision,
                    "pricing_revision": turn_config.pricing_revision,
                }
            )
            self._session_coordinator.store.record_provider_requests(
                session_id=accepted.session_id,
                turn_id=accepted.turn_id,
                line_items=[payload],
            )

        return observe

    def _close_accepted_turn_after_failure(
        self,
        accepted: AcceptedHerTurn | None,
        operation: str,
        error: BaseException | None = None,
    ) -> None:
        """Durably close an accepted Turn that failed before its own closeout.

        ``complete_turn`` is idempotent for an already settled Turn, so this is
        safe on every abnormal exit of an accepted request.  Nothing here may
        escape: closing the Turn is the last chance to keep the Session usable.
        """

        if accepted is None or self._session_coordinator is None:
            return
        error_text = (
            f"Canonical {operation} failed before Provider execution: "
            f"{type(error).__name__}"
            if error is not None
            else (
                "Post-turn finalisation failed before the fixed Turn was "
                "closed; the safety guard settled it."
            )
        )
        try:
            self._session_coordinator.complete(
                accepted,
                assistant_text="",
                error_text=error_text,
            )
        except Exception as close_error:
            self.logger.error(
                "HERV3 fixed-turn safety close failed operation=%s error=%s",
                operation,
                type(close_error).__name__,
            )

    def _fixed_control_failure_response(
        self,
        *,
        accepted: AcceptedHerTurn,
        started: float,
        operation: str,
        error: BaseException,
    ) -> BackendResponse:
        """Terminate an accepted Turn when canonical setup cannot be persisted."""

        self.logger.error(
            "HERV3 fixed control-plane setup failed operation=%s error=%s",
            operation,
            type(error).__name__,
        )
        self._close_accepted_turn_after_failure(accepted, operation, error)
        return BackendResponse(
            text="",
            duration_ms=round((time.perf_counter() - started) * 1000, 2),
            error=(
                f"HER fixed-session {operation} could not be durably persisted."
            ),
            is_success=False,
            error_code=ProviderFailureCode.AUDIT_PERSISTENCE_FAILURE.value,
            error_retryable=False,
            stream_metadata={
                "her_v2": {
                    "fixed_backend": {
                        "session_id": accepted.session_id,
                        "turn_id": accepted.turn_id,
                        "control_plane_failure": operation,
                    }
                }
            },
        )

    def accepts_media_input(self, modality: str) -> bool:
        """Prove ingress support from configured stage provider/model pairs.

        HER is an orchestrator, so its outer ``supports_files`` flag cannot
        establish what any foreground stage can actually consume.  This
        ingress check stays fail-closed and only admits a modality when at
        least one configured stage has an exact native transport.  Local tool
        fallbacks are evaluated separately by the runtime.
        """

        return bool(self.media_input_diagnostic(modality)["accepted"])

    def media_input_diagnostic(self, modality: str) -> Mapping[str, Any]:
        """Return exact stage-model evidence for an ingress rejection."""

        normalized_modality = str(modality or "").strip().casefold()
        resolved = self._v2_config
        if resolved is None:
            raw = self._extra.get("her_v2")
            if not isinstance(raw, Mapping):
                return {
                    "accepted": False,
                    "reason": "model_capability_unknown",
                    "code": "MODEL_CAPABILITY_UNKNOWN",
                    "model": "HERV3",
                }
            try:
                resolved = HERv2Config.from_mapping(raw)
            except HERv2ConfigurationError:
                return {
                    "accepted": False,
                    "reason": "model_capability_unknown",
                    "code": "MODEL_CAPABILITY_UNKNOWN",
                    "model": "HERV3",
                }

        if normalized_modality == "audio":
            runtime = self._runtime_context()
            voice_manager = getattr(runtime, "voice_manager", None)
            native_enabled = getattr(voice_manager, "native_audio_enabled", None)
            if not callable(native_enabled) or not native_enabled():
                return {
                    "accepted": False,
                    "reason": "media_policy_blocked",
                    "code": "MEDIA_POLICY_BLOCKED",
                    "model": "HERV3",
                }
            policy = getattr(voice_manager, "native_policy", None)
            try:
                resolved = resolved.activate_voice_origin(
                    policy if isinstance(policy, Mapping) else None
                )
            except HERv2ConfigurationError:
                return {
                    "accepted": False,
                    "reason": "media_policy_blocked",
                    "code": "MEDIA_POLICY_BLOCKED",
                    "model": "HERV3",
                }

        manager = self._backend_manager()
        select_backend = getattr(manager, "_select_backend_cfg", None)
        profiles = tuple(resolved.all_provider_profiles())

        def capability_for(
            profile: ProviderProfile,
            *,
            model: str | None = None,
        ):
            target_model = str(model or profile.model)
            capability_config: dict[str, Any] = {}
            if callable(select_backend):
                try:
                    configured = select_backend(
                        profile.engine,
                        target_model=target_model,
                    )
                except (TypeError, ValueError):
                    configured = None
                if isinstance(configured, Mapping):
                    nested_extra = configured.get("extra")
                    if isinstance(nested_extra, Mapping):
                        capability_config.update(dict(nested_extra))
                    capability_config.update(dict(configured))
            capability_config.update(dict(profile.options))
            return resolve_input_capability(
                profile.engine,
                target_model,
                config=capability_config,
                capability_cache_path=self._model_capability_cache_path(),
            )

        rejected: list[tuple[str, str]] = []
        for profile in profiles:
            capability = capability_for(profile)
            transports = capability.input_transports.get(
                normalized_modality,
                (),
            )
            if any(
                capability.supports(normalized_modality, transport)
                for transport in transports
            ):
                return {
                    "accepted": True,
                    "reason": "native_capability_available",
                    "code": "",
                    "model": profile.model,
                }
            rejected.append(
                (
                    profile.model,
                    native_media_failure_reason(
                        capability,
                        normalized_modality,
                    ),
                )
            )

        if normalized_modality == "image":
            checked_candidates: set[tuple[str, str]] = set()
            for profile in profiles:
                for candidate_model in configured_same_provider_models(
                    manager,
                    profile,
                ):
                    candidate_key = (profile.engine, candidate_model)
                    if (
                        candidate_model == profile.model
                        or candidate_key in checked_candidates
                    ):
                        continue
                    checked_candidates.add(candidate_key)
                    capability = capability_for(
                        profile,
                        model=candidate_model,
                    )
                    transports = capability.input_transports.get("image", ())
                    if any(
                        capability.supports("image", transport)
                        for transport in transports
                    ):
                        return {
                            "accepted": True,
                            "reason": "same_provider_visual_fallback_available",
                            "code": "",
                            "model": candidate_model,
                            "fallback_type": "same_provider_visual_model",
                            "provider": profile.engine,
                            "failed_model": profile.model,
                        }
            try:
                compute_config_path = self._compute_services_config_path()
            except (AttributeError, OSError, TypeError, ValueError):
                compute_config_path = None
            if lan_vision_configured(compute_config_path):
                return {
                    "accepted": True,
                    "reason": "lan_compute_vision_fallback_configured",
                    "code": "",
                    "model": "HASHI Compute",
                    "fallback_type": "lan_compute_vision",
                }

        priorities = (
            "model_capability_unknown",
            "adapter_transport_unimplemented",
            "media_policy_blocked",
            "model_modality_unsupported",
        )
        reason = next(
            (
                candidate
                for candidate in priorities
                if any(item_reason == candidate for _model, item_reason in rejected)
            ),
            "media_fallback_unavailable",
        )
        models = ", ".join(
            dict.fromkeys(
                model for model, item_reason in rejected if item_reason == reason
            )
        )
        return {
            "accepted": False,
            "reason": reason,
            "code": media_failure_code(reason),
            "model": models or "HERV3",
        }

    def supports_media_output(self, modality: str) -> bool:
        """Resolve explicit Direct/Immediate output capability by exact profile."""

        resolved = self._v2_config
        if resolved is None:
            raw = self._extra.get("her_v2")
            if not isinstance(raw, Mapping):
                return False
            try:
                resolved = HERv2Config.from_mapping(raw)
            except HERv2ConfigurationError:
                return False
        normalized = str(modality or "").strip().casefold()
        runtime = self._runtime_context()
        manager = getattr(runtime, "voice_manager", None)
        native_enabled = getattr(manager, "native_audio_enabled", None)
        if not callable(native_enabled) or not native_enabled():
            return False
        policy = getattr(manager, "native_policy", None)
        try:
            resolved = resolved.activate_voice_origin(
                policy if isinstance(policy, Mapping) else None
            )
        except HERv2ConfigurationError:
            return False
        manager = self._backend_manager()
        select_backend = getattr(manager, "_select_backend_cfg", None)
        for stage in (Stage.DIRECT, Stage.IMMEDIATE_RESPONSE):
            profile = resolved.profile_for(stage)
            options: dict[str, Any] = {}
            if callable(select_backend):
                try:
                    configured = select_backend(
                        profile.engine, target_model=profile.model
                    )
                except (TypeError, ValueError):
                    configured = None
                if isinstance(configured, Mapping):
                    nested_extra = configured.get("extra")
                    if isinstance(nested_extra, Mapping):
                        options.update(dict(nested_extra))
                    options.update(dict(configured))
            options.update(dict(profile.options))
            values = options.get("output_modalities")
            if isinstance(values, str):
                values = [values]
            modalities = (
                {
                    str(item or "").strip().casefold()
                    for item in values
                }
                if isinstance(values, (list, tuple, set, frozenset))
                else set()
            )
            if normalized not in modalities:
                continue
            if normalized != "audio":
                return True
            formats = options.get("output_formats")
            audio_formats = (
                formats.get("audio") if isinstance(formats, Mapping) else ()
            )
            if isinstance(audio_formats, str):
                audio_formats = [audio_formats]
            verified_formats = {
                str(item or "").strip().casefold()
                for item in audio_formats or ()
            }
            requested_format = str(
                options.get("native_audio_format") or ""
            ).strip().casefold()
            stream = str(options.get("output_streaming") or "none").strip().casefold()
            surface = str(options.get("api_surface") or "unknown").strip().casefold()
            voices = options.get("supported_voices") or options.get(
                "native_audio_voices"
            )
            if isinstance(voices, str):
                voices = [voices]
            has_voice = bool(
                str(options.get("native_audio_voice") or "").strip()
                or [item for item in voices or () if str(item or "").strip()]
            )
            if (
                verified_formats
                and (not requested_format or requested_format in verified_formats)
                and stream not in {"", "none", "unknown"}
                and surface not in {"", "none", "unknown"}
                and has_voice
            ):
                return True
        return False

    def _habit_meditation_config(self) -> HabitMeditationConfig:
        """Resolve V2 learning controls with the existing persisted override."""

        extra = self._extra
        raw_v2 = extra.get("her_v2")
        raw_v2 = dict(raw_v2) if isinstance(raw_v2, Mapping) else {}
        resolved_extra = dict(extra)
        nested = raw_v2.get("habit_meditation")
        if isinstance(nested, Mapping):
            resolved_extra["habit_meditation"] = dict(nested)
        if "meditation_enabled" in raw_v2:
            resolved_extra["habit_meditation_enabled"] = raw_v2["meditation_enabled"]
        # FlexibleBackendManager writes this top-level value for an explicit
        # agent-local /habit override. It must win over backend defaults.
        if "habit_meditation_enabled" in extra:
            resolved_extra["habit_meditation_enabled"] = extra[
                "habit_meditation_enabled"
            ]
        return HabitMeditationConfig.resolve(
            self.global_config,
            resolved_extra,
        )

    def _habit_request_eligible(self, request_id: str) -> bool:
        """Preserve the old HER request-scoped learning exclusion contract."""

        extra = self._extra
        if (
            bool(extra.get("ephemeral_session"))
            or extra.get("habit_learning_eligible") is False
        ):
            return False
        meta = self._runtime_request_meta(request_id)
        if not meta or "habit_learning_eligible" not in meta:
            return True
        return bool(meta.get("habit_learning_eligible"))

    def _direct_skill_catalogue(self) -> tuple[dict[str, Any], ...]:
        """Expose enabled task Skills as a bounded Direct-route index."""

        runtime = self._runtime_context()
        manager = getattr(runtime, "skill_manager", None)
        list_skills = getattr(manager, "list_skills", None)
        is_enabled = getattr(manager, "is_skill_enabled", None)
        if not callable(list_skills):
            return ()
        runtime_toggle_ids = set(getattr(manager, "RUNTIME_TOGGLE_IDS", ()))
        rows: list[dict[str, Any]] = []
        try:
            skills = list_skills()
        except Exception as exc:
            self.logger.warning(
                "HERV3 Skill catalogue unavailable: %s", type(exc).__name__
            )
            return ()
        for skill in skills:
            skill_id = str(getattr(skill, "id", "") or "").strip()
            if not skill_id or skill_id in runtime_toggle_ids:
                continue
            if callable(is_enabled) and not is_enabled(
                Path(self.config.workspace_dir), skill_id
            ):
                continue
            skill_dir = Path(getattr(skill, "skill_dir", ""))
            rows.append(
                {
                    "id": skill_id,
                    "name": str(getattr(skill, "name", "") or skill_id),
                    "description": str(getattr(skill, "description", "") or ""),
                    "skill_md": str(skill_dir / "SKILL.md"),
                    "allowed_tools": getattr(skill, "allowed_tools", None),
                }
            )
        return tuple(rows)

    def _runtime_request_meta(self, request_id: str) -> dict[str, Any]:
        runtime = self._runtime_context()
        registry = getattr(runtime, "_request_meta_by_id", None)
        if isinstance(registry, Mapping):
            value = registry.get(str(request_id or ""))
            if isinstance(value, Mapping):
                return dict(value)
        current = getattr(runtime, "current_request_meta", None)
        if isinstance(current, Mapping) and str(current.get("request_id") or "") == str(
            request_id or ""
        ):
            return dict(current)
        return {}

    def _canonical_pao_run_claim(
        self, request_meta: Mapping[str, Any] | None
    ) -> dict[str, Any] | None:
        """Read one current PAO Run attempt as continuation authority."""

        meta = dict(request_meta or {})
        run_id = str(meta.get("hashi_run_id") or "")
        request_id = str(meta.get("request_id") or "")
        owner_id = str(meta.get("owner_id") or "")
        expected_fence = meta.get("hashi_fencing_token")
        runtime = self._runtime_context()
        store = getattr(runtime, "session_store", None)
        lookup = getattr(store, "get_run", None)
        if (
            not run_id
            or not request_id
            or type(expected_fence) is not int
            or expected_fence <= 0
            or not callable(lookup)
        ):
            return None
        try:
            row = lookup(run_id, owner_id=owner_id or None)
        except Exception as exc:
            self.logger.warning(
                "HERV3 PAO Run claim unavailable request=%s run=%s error=%s",
                request_id,
                run_id,
                type(exc).__name__,
            )
            return None
        if not isinstance(row, Mapping):
            return None
        attempt = row.get("attempt")
        state_revision = row.get("fencing_token")
        if (
            str(row.get("run_id") or "") != run_id
            or str(row.get("request_id") or "") != request_id
            or (
                str(row.get("agent_id") or "")
                and str(row.get("agent_id") or "").casefold()
                != str(self.config.name).casefold()
            )
            or type(attempt) is not int
            or attempt <= 0
            or type(state_revision) is not int
            or state_revision <= 0
            or state_revision != expected_fence
            or not str(row.get("request_digest") or "")
            or not str(row.get("state") or "")
        ):
            return None
        return {
            "run_id": run_id,
            "request_id": request_id,
            "attempt": attempt,
            "attempt_id": f"{run_id}:attempt:{attempt}",
            "state_revision": state_revision,
            "input_digest": str(row.get("request_digest") or ""),
            "state": str(row.get("state") or ""),
            "parent_run_id": str(row.get("parent_run_id") or "") or None,
        }

    def _close_interrupted_fixed_turn(
        self,
        accepted: AcceptedHerTurn,
        *,
        request_id: str,
        fallback_reason: str,
    ) -> dict[str, Any]:
        """Close a fixed Turn according to the typed user interruption."""

        if self._session_coordinator is None:
            return {}
        try:
            from orchestrator.runtime_control import peek_user_interrupt

            interrupt_reason = peek_user_interrupt(
                self._runtime_context(), str(request_id or "") or None
            )
        except Exception:
            interrupt_reason = None
        if interrupt_reason in {"user_steer", "user_focus"}:
            return self._session_coordinator.steer(
                accepted,
                reason=(
                    "HASHI /steer preserved the active HER turn for continuation."
                ),
            )
        return self._session_coordinator.cancel(
            accepted,
            reason=str(fallback_reason or "HASHI cancelled the active HER turn."),
        )

    def _schedule_execution_stage_compaction(self, request_id: str) -> bool:
        runtime = self._runtime_context()
        if runtime is None:
            return False
        request_tokens = getattr(runtime, "_context_compaction_prompt_tokens", None)
        prompt_tokens = (
            int(request_tokens.get(request_id) or 0)
            if isinstance(request_tokens, Mapping)
            else 0
        )
        if prompt_tokens <= 0:
            return False
        meta = self._runtime_request_meta(request_id)
        try:
            from orchestrator.context_compaction import schedule_execution_stage

            return schedule_execution_stage(
                runtime,
                request_ref=request_id,
                prompt_tokens=prompt_tokens,
                chat_id=meta.get("chat_id"),
                deliver_to_telegram=bool(meta.get("deliver_to_telegram")),
            )
        except Exception as exc:  # scheduling must never enter HER control flow
            self.logger.warning(
                "Execution-stage Compact trigger failed safely request=%s error=%s",
                request_id,
                type(exc).__name__,
            )
            try:
                from orchestrator import runtime_pipeline

                runtime_pipeline.surface_context_compaction_warnings(
                    runtime,
                    SimpleNamespace(
                        request_id=request_id,
                        chat_id=meta.get("chat_id"),
                        deliver_to_telegram=bool(meta.get("deliver_to_telegram")),
                    ),
                    (
                        "⚠️ <b>HERV3 context compaction warning</b>\n\n"
                        "Automatic Compact could not be started, but Execution "
                        "continued without waiting for it.\n"
                        f"<b>Error type</b> · <code>{type(exc).__name__}</code>",
                    ),
                )
            except Exception:
                pass
            return False

    def _habit_notification_context(
        self, request_id: str, *, silent: bool
    ) -> dict[str, Any]:
        meta = self._runtime_request_meta(request_id)
        return {
            "chat_id": meta.get("chat_id"),
            "verbose_at_start": bool(meta.get("verbose_at_start")),
            "meter_at_start": bool(meta.get("meter_at_start")),
            "ui_locale_at_start": meta.get("ui_locale_at_start"),
            "silent": bool(meta.get("silent", silent)),
            "deliver_to_telegram": bool(meta.get("deliver_to_telegram")),
            "request_source": meta.get("source"),
            "request_summary": meta.get("summary"),
        }

    async def _deliver_habit_notification(self, job: dict[str, Any]) -> bool | None:
        runtime = self._runtime_context()
        if runtime is None or not bool(getattr(runtime, "telegram_connected", False)):
            return None
        sender = getattr(runtime, "_deliver_her_habit_notification", None)
        if not callable(sender):
            return None
        return await sender(job)

    async def _deliver_meditation_cost_tail(self, job: dict[str, Any]) -> bool | None:
        """Forward the async Meditation cost tail to the HASHI runtime.

        Only the runtime knows the frozen ``meter_at_start`` and the per-turn
        foreground receipt, so the tail is rendered and sent there.
        """
        runtime = self._runtime_context()
        if runtime is None or not bool(getattr(runtime, "telegram_connected", False)):
            return None
        sender = getattr(runtime, "_send_meditation_cost_tail", None)
        if callable(sender):
            return await sender(job)
        return None

    async def initialize(self) -> bool:
        self.last_initialize_error = ""
        try:
            raw = self._extra.get("her_v2")
            if not isinstance(raw, Mapping):
                raise HERv2ConfigurationError(
                    "HERV3 requires a her_v2 compatibility object containing provider profiles"
                )
            # HERV3 persists one concrete Provider/model target.  Function
            # Workers must be able to bootstrap directly from that public
            # shape even when an older manager did not pre-expand the internal
            # compatibility profiles before constructing this adapter.
            profiles = raw.get("profiles")
            if (
                (not isinstance(profiles, Mapping) or not profiles)
                and isinstance(raw.get("main"), Mapping)
            ):
                raw = normalise_v3_config(raw)
                self._extra["her_v2"] = raw
            self._v2_config = HERv2Config.from_mapping(raw)
            if int(getattr(self, "privacy_level", 1)) == 2:
                for profile in self._v2_config.all_provider_profiles():
                    require_herv3_provider_compatibility(profile.engine, 2)
            requested_effort = (
                str(self._extra.get("effort") or raw.get("effort") or "medium")
                .strip()
                .lower()
            )
            effort_resolution = resolve_request_effort(requested_effort, None)
            self.effort = (
                "enabled"
                if effort_resolution.model_reasoning == "enabled"
                else effort_resolution.configured.value
            )
            injected = getattr(self.config, "_her_v2_stage_provider", None)
            if injected is None and self._backend_manager() is None:
                raise HERv2ConfigurationError(
                    "HERV3 requires a HASHI backend manager for Provider invocation"
                )
            if injected is None:
                manager = self._backend_manager()
                for profile in self._v2_config.all_provider_profiles():
                    if str(profile.engine or "").strip().casefold() in (
                        _HER_INTERNAL_CODEX_ENGINES
                    ):
                        raise HERv2ConfigurationError(
                            "Codex is a separate HASHI backend and cannot be selected "
                            "as an internal HERV3 Provider; use hashi-api for GPT models"
                        )
                    if not _manager_authorises_profile(manager, profile):
                        # Name the Provider and the recovery step: a saved
                        # selection outlives a deleted Provider, so a generic
                        # "not configured" text left ordinary requests with
                        # nothing to act on.
                        raise HERv2ConfigurationError(
                            _provider_authorisation_error(manager, profile)
                        )

            services = getattr(self.config, "_her_v3_session_services", None)
            if services is not None:
                # A Session handle is an execution owner, not a Worker startup.
                # Reconciliation and learning lifecycle remain with the owner.
                for name in (
                    "_wip_active_journals", "_canonical_active_turns",
                    "_session_coordinator", "_ledger_store", "_wip_journal", "_audit_log", "_learning",
                    "_habit_execution_lock", "_habit_meditation_execution_lock",
                    "_habit_dream_execution_lock", "_habit_dream_run_lock",
                    "_habit_meditation_tasks", "_habit_notification_tasks",
                    "_meter_notification_tasks", "_habit_dream_tasks",
                ):
                    setattr(self, name, getattr(services, name))
                self._owns_session_services = False
                self._wip_journal_cache[str(self._wip_journal.path.resolve())] = self._wip_journal
                self._initialized = True
                return True

            state_root = Path(self.config.workspace_dir) / "backend_state" / "her_v2"
            self._session_coordinator = HerBackendSessionCoordinator(
                state_root,
                execution_owner=self._execution_owner(),
            )
            reconciled_turns = (
                self._session_coordinator.reconcile_interrupted_turns()
            )
            reconciled_sessions = len(reconciled_turns)
            if reconciled_sessions:
                self.logger.warning(
                    "HERV3 retained %s session(s) while failing interrupted turns safely.",
                    reconciled_sessions,
                )
            self._ledger_store = LedgerStore(state_root / "ledgers")
            self._wip_journal = WIPJournal(state_root / "wip_journal.jsonl")
            self._wip_journal_cache[str(self._wip_journal.path.resolve())] = (
                self._wip_journal
            )
            base_logs = getattr(self.global_config, "base_logs_dir", None)
            primary_root = (
                Path(base_logs) / str(self.config.name) if base_logs else state_root
            )
            self._audit_log = DurableAuditLog(
                primary_root / "her_v2_audit.jsonl",
                state_root / "audit_fallback.jsonl",
                observer=self._observe_wip_audit,
                canonical_observer=self._observe_canonical_audit,
            )
            self._audit_log.replay_fallback()
            # The ledger is a shadow of the canonical Turn owner.  Reconcile
            # only request refs whose canonical owner was confirmed dead;
            # another live Worker's ledgers remain immutable to this candidate.
            reconciled_request_refs = {
                f"hashi-request:{row['request_id']}"
                for row in reconciled_turns
                if str(row.get("request_id") or "")
            }
            reconciled = self._ledger_store.reconcile_interrupted(
                request_refs=reconciled_request_refs,
            )
            for ledger in reconciled:
                self._audit_log.append(
                    event_id=f"{ledger.turn_id}:restart-reconciliation",
                    turn_id=ledger.turn_id,
                    request_ref=ledger.request_ref,
                    stage="recovery",
                    role="hashi_process",
                    event="interrupted_turn_reconciled",
                    payload={
                        "terminal_state": TerminalState.ERROR.value,
                        "reason": "unexpected_process_interruption",
                        "execution_resumed": False,
                    },
                )
            self._learning = HERv2Learning(
                workspace_dir=Path(self.config.workspace_dir),
                agent_name=str(self.config.name),
                config_getter=self._habit_meditation_config,
                invoke_model=self._invoke_maintenance_model,
                audit_log=self._audit_log,
                notification_sender=self._deliver_habit_notification,
                meditation_cost_sender=self._deliver_meditation_cost_tail,
                logger=self.logger,
            )
            # Compatibility attributes are used by the existing /habit and
            # /dream HASHI command surfaces. Their owner is now HERV3.
            self._habit_execution_lock = self._learning.habit_execution_lock
            self._habit_meditation_execution_lock = (
                self._learning.meditation_execution_lock
            )
            self._habit_dream_execution_lock = self._learning.dream_execution_lock
            self._habit_dream_run_lock = self._learning.dream_run_lock
            self._habit_meditation_tasks = self._learning.meditation_tasks
            self._habit_notification_tasks = self._learning.notification_tasks
            self._meter_notification_tasks = self._learning.meter_notification_tasks
            self._habit_dream_tasks = self._learning.dream_tasks
            recovery = self._learning.recover()
            if any(
                (
                    recovery.interrupted_meditations,
                    recovery.resumed_meditations,
                    recovery.recovered_dreams,
                    recovery.resumed_notifications,
                    recovery.resumed_meter_notifications,
                )
            ):
                self.logger.info("HERV3 learning recovery: %s", recovery)
            self._initialized = True
            return True
        except (
            HERv2ConfigurationError,
            AuditPersistenceError,
            OSError,
            ValueError,
        ) as exc:
            self.logger.error("HERV3 initialization failed: %s", exc)
            self._initialized = False
            # Keep the reason for the caller: the manager reads it back and
            # composes the receipt the requesting Session actually sees.
            self.last_initialize_error = str(exc).strip() or type(exc).__name__
            return False

    def commentary_effective_mode(self, mode: str) -> str:
        """Effective commentary mode for the active HERV3 Provider Profile.

        Reuses the same resolution the adapter applies when it builds the
        commentary pipeline, so a saved ORIGINAL or PACKAGED preference on a
        local provider is honestly reported as RAW. The saved value itself is
        never overwritten.
        """

        from adapters.her_v2_provider import effective_commentary_mode

        try:
            profile = self._v2_config.profile_for(Stage.IMMEDIATE_RESPONSE)
        except Exception:
            profile = None
        return effective_commentary_mode(mode, profile)

    def prepare_fixed_turn_input(
        self,
        *,
        prompt_payload: Mapping[str, Any],
        user_message: str,
        request_id: str,
        request_meta: Mapping[str, Any],
        pcm_profile: str = "cloud",
    ) -> tuple[str, dict[str, Any]]:
        """Create one full-open or incremental fixed-backend transport envelope.

        HASHI calls this after assembling its authoritative current PCM view but
        before invoking HER.  Only the first call carries every section.  Later
        calls are diffed against HER's durable acknowledgement and carry the new
        user message plus changed/revoked sections.
        """

        if self._session_coordinator is None:
            raise HerFixedProtocolError(
                "session_core_unavailable", "HER fixed-session core is not initialized."
            )
        self._adopt_verified_steer_session(request_meta)
        if not self._session_id:
            self._session_id = f"her-{uuid.uuid4().hex}"
        snapshot = prompt_payload.get("transport_snapshot")
        if not isinstance(snapshot, Mapping):
            raise HerFixedProtocolError(
                "invalid_pcm_snapshot", "HASHI did not provide a typed PCM snapshot."
            )
        sections = snapshot.get("sections")
        if not isinstance(sections, list):
            raise HerFixedProtocolError(
                "invalid_pcm_snapshot", "HASHI PCM snapshot sections are missing."
            )
        removed_sections = snapshot.get("removed_section_keys", [])
        if not isinstance(removed_sections, (list, tuple)) or any(
            not isinstance(key, str) or not key.strip() for key in removed_sections
        ):
            raise HerFixedProtocolError(
                "invalid_pcm_snapshot",
                "PCM removed_section_keys must be a sequence of non-empty strings.",
            )
        manifest = request_meta.get("attachment_manifest")
        resources = manifest if isinstance(manifest, list) else []
        revoked_resources = request_meta.get("revoked_attachment_ids")
        if not isinstance(revoked_resources, (list, tuple, set, frozenset)):
            revoked_resources = ()
        binding = self._fixed_session_binding(request_meta)
        encoded, audit = self._session_coordinator.prepare_transport(
            session_id=self._session_id,
            sections=sections,
            resources=resources,
            user_message=str(user_message),
            request_id=str(request_id),
            message_id=str(request_meta.get("hashi_message_id") or request_id),
            conversation_at=str(request_meta.get("conversation_at") or ""),
            pcm_profile=str(pcm_profile),
            **binding,
            removed_section_keys=removed_sections,
            revoked_resource_ids=[str(item) for item in revoked_resources],
        )
        self._fixed_transport_audit[str(request_id)] = dict(audit)
        return encoded, audit

    def _fixed_session_binding(
        self, request_meta: Mapping[str, Any]
    ) -> dict[str, Any]:
        return {
            "instance_id": str(
                getattr(self.global_config, "instance_id", "") or ""
            ),
            "agent_id": str(self.config.name),
            "owner_id": str(request_meta.get("owner_id") or ""),
            "hashi_conversation_id": str(
                request_meta.get("hashi_session_id")
                or f"legacy:{self.config.name}"
            ),
            "context_generation": int(
                request_meta.get("context_generation") or 1
            ),
            "workzone_identity": str(
                request_meta.get("session_workspace")
                or self.config.workspace_dir
            ),
        }

    def _steer_continuation_tracking(self) -> set[str]:
        """Request IDs whose fixed-session binding came from a /steer receipt.

        Materialised lazily because HCC and runtime integration tests build
        partial adapters with ``__new__`` without ``__init__`` and those
        instances must stay usable. The set is per-instance request-scoped
        tracking, never shared state.
        """

        tracking = getattr(self, "_steer_continuation_requests", None)
        if tracking is None:
            tracking = set()
            self._steer_continuation_requests = tracking
        return tracking

    def _steer_source_run_claims_map(self) -> dict[str, dict[str, Any]]:
        """Per-request verified canonical PAO source Run claims for /steer
        adoptions. Lazily materialised for partial adapters built with
        ``__new__`` without ``__init__``."""

        claims = getattr(self, "_steer_source_run_claims", None)
        if claims is None:
            claims = {}
            self._steer_source_run_claims = claims
        return claims

    def _adopt_verified_steer_session(
        self, request_meta: Mapping[str, Any]
    ) -> None:
        """Restore the interrupted HER Session before opening a successor Turn."""

        self._steer_continuation_tracking().discard(
            str(request_meta.get("request_id") or "")
        )
        request_metadata = request_meta.get("request_metadata")
        if not isinstance(request_metadata, Mapping):
            return
        evidence = request_metadata.get("steer_continuation_evidence")
        if not isinstance(evidence, Mapping):
            return
        if str(evidence.get("kind") or "") != "herv3_active_turn_recovery":
            return
        if self._session_coordinator is None:
            raise HerFixedProtocolError(
                "session_core_unavailable",
                "HER fixed-session core is not initialized.",
            )
        source = str(request_meta.get("source") or "").strip().casefold()
        source_request_id = str(evidence.get("source_request_id") or "")
        source_meta = self._runtime_request_meta(source_request_id)
        if not source_meta:
            # The predecessor's request-local registry entry need not survive
            # a Function process restart.  Its durable evidence identifies the
            # Run/fence to re-read; PAO remains the authority for whether that
            # exact claim is still current.
            source_meta = {
                "request_id": source_request_id,
                "owner_id": request_meta.get("owner_id"),
                "hashi_run_id": evidence.get("run_id"),
                "hashi_fencing_token": evidence.get("state_revision"),
            }
        source_run = self._canonical_pao_run_claim(source_meta)
        successor_run = self._canonical_pao_run_claim(request_meta)
        parent_run_id = str(request_metadata.get("parent_run_id") or "")
        parent_request_id = str(
            request_metadata.get("steer_parent_request_id") or ""
        )
        old_run_id = str(evidence.get("old_run_id") or "")
        invalid_reason = ""
        if source not in {"steer", "focus"}:
            invalid_reason = "request source is not steer/focus"
        elif source_run is None or successor_run is None:
            invalid_reason = "canonical PAO Run claim is unavailable"
        elif parent_request_id != source_request_id:
            invalid_reason = "parent request does not match the evidence"
        elif parent_run_id != source_run["run_id"]:
            invalid_reason = "parent Run does not match the evidence source"
        elif old_run_id != source_run["run_id"]:
            invalid_reason = "receipt old Run does not match canonical source"
        elif str(evidence.get("relationship") or "") != "linked_successor":
            invalid_reason = "receipt is not a linked successor"
        elif source_run["state"] != "superseded":
            invalid_reason = "source Run is not superseded"
        elif successor_run["state"] != "running":
            invalid_reason = "successor Run is not running"
        elif successor_run["parent_run_id"] != source_run["run_id"]:
            invalid_reason = "successor Run has a different canonical parent"
        if invalid_reason:
            self.logger.warning(
                "HERV3 rejected stale continuation request=%s reason=%s",
                str(request_meta.get("request_id") or ""),
                invalid_reason,
            )
            raise HerFixedProtocolError(
                "invalid_steer_continuation",
                "The /steer continuation receipt is stale or is not authoritative.",
            )
        try:
            session_id = (
                self._session_coordinator.store.verified_steer_session_id(
                    evidence,
                    source_run_claim=source_run,
                    successor_run_claim=successor_run,
                    **self._fixed_session_binding(request_meta),
                )
            )
        except HerSessionStoreError as exc:
            raise HerFixedProtocolError(exc.code, str(exc)) from exc
        if not session_id:
            raise HerFixedProtocolError(
                "invalid_steer_continuation",
                "The /steer continuation receipt does not resolve to a "
                "steerable terminated HERV3 Turn under this binding.",
            )
        self._session_id = session_id
        self._steer_continuation_tracking().add(
            str(request_meta.get("request_id") or "")
        )
        self._steer_source_run_claims_map()[
            str(request_meta.get("request_id") or "")
        ] = dict(source_run)

    def can_resume_fixed_session(self) -> bool:
        """Confirm that an outer HASHI binding has durable HER state behind it."""

        if self._session_coordinator is None or not self._session_id:
            return False
        current = self._session_coordinator.store.session(self._session_id)
        if current is None:
            # Retain the opaque ID so a full open snapshot can recreate the
            # missing local materialisation without changing HASHI's binding.
            return False
        if str(current.get("status") or "") == "open":
            return True
        if str(current.get("status") or "") == "accounting":
            # A pre-Turn accounting shell must retain its opaque ID so the
            # first Fixed envelope can promote it without orphaning usage.
            return False
        # A closed epoch is never resumed under the old ID.
        self._session_id = None
        return False

    def current_pcm_section_keys(self) -> tuple[str, ...]:
        """Expose section identities for exact, typed PCM tombstones."""

        if self._session_coordinator is None or not self._session_id:
            return ()
        current = self._session_coordinator.store.session(self._session_id)
        pcm = current.get("pcm") if isinstance(current, Mapping) else None
        if not isinstance(pcm, Mapping):
            return ()
        return tuple(sorted(str(key) for key in pcm if str(key)))

    def current_pcm_sections(
        self, section_keys: tuple[str, ...]
    ) -> dict[str, dict[str, Any]]:
        """Expose copied typed PCM sections selected for verified migration."""

        if self._session_coordinator is None or not self._session_id:
            return {}
        requested = {str(key) for key in section_keys if str(key)}
        current = self._session_coordinator.store.session(self._session_id)
        pcm = current.get("pcm") if isinstance(current, Mapping) else None
        if not isinstance(pcm, Mapping):
            return {}
        return {
            str(key): dict(value)
            for key, value in pcm.items()
            if str(key) in requested and isinstance(value, Mapping)
        }

    def steer_continuation_evidence(
        self, request_id: str
    ) -> dict[str, Any] | None:
        """Expose only the durable continuation receipt, never provider reasoning."""

        if self._session_coordinator is None:
            return None
        request_meta = self._runtime_request_meta(str(request_id or ""))
        run_claim = self._canonical_pao_run_claim(request_meta)
        if run_claim is None:
            self.logger.warning(
                "HERV3 continuation evidence omitted because PAO Run authority "
                "is unavailable request=%s",
                str(request_id or ""),
            )
            return None
        return self._session_coordinator.store.interruption_evidence_for_request(
            str(request_id or ""),
            run_claim=run_claim,
        )


    def _new_stage_provider(
        self,
        *,
        on_stream_event: StreamCallback,
        silent: bool,
        usage_observer: Callable[[Any], None] | None = None,
        default_recovery_kind: str = "none",
    ) -> StageProvider:
        injected = getattr(self.config, "_her_v2_stage_provider", None)
        if injected is not None:
            return injected
        return HashiStageProvider(
            backend_manager=self._backend_manager(),
            tool_registry=self.tool_registry,
            on_stream_event=on_stream_event,
            silent=silent,
            retry_policy=self._provider_retry_policy(),
            audit_log=self._audit_log,
            workzone_ref=str(self.effective_workdir.resolve()),
            runtime_context=self._runtime_context(),
            usage_observer=usage_observer,
            default_recovery_kind=default_recovery_kind,
            capability_cache_path=self._model_capability_cache_path(),
            compute_services_config_path=self._compute_services_config_path(),
        )

    def _provider_retry_policy(self) -> ProviderRetryPolicy:
        injected = getattr(self.config, "_her_v2_retry_policy", None)
        return (
            injected
            if isinstance(injected, ProviderRetryPolicy)
            else DEFAULT_PROVIDER_RETRY_POLICY
        )

    async def _invoke_maintenance_model(
        self,
        stage: Stage,
        prompt: str,
        turn_id: str,
        request_id: str,
        timeout_s: float | None,
        json_repair_source_stage: Stage | None = None,
    ) -> StageResponse:
        # ``timeout_s`` remains in the legacy callback signature. HERV3 does
        # not turn it into a provider-attempt or maintenance-stage deadline.
        del timeout_s
        if self._v2_config is None:
            raise StageInvocationError(
                "HERV3 is not initialized",
                retryable=False,
                code=ProviderFailureCode.PROVIDER_CONFIGURATION_ERROR,
                human_description="HERV3 learning services are not initialized.",
            )
        routing_stage = (
            json_repair_source_stage or Stage.MEDITATION
            if stage is Stage.JSON_REPAIR
            else stage
        )
        profile = self._v2_config.profile_for(routing_stage)
        if routing_stage is Stage.MEDITATION and self._learning is not None:
            job_id = str(request_id).split(":attempt:", 1)[0]
            job = (
                self._learning.meditation_journal.get(job_id)
                if len(job_id) == 32
                and all(char in "0123456789abcdef" for char in job_id)
                else None
            )
            frozen = job.get("routing_target") if isinstance(job, Mapping) else None
            if isinstance(frozen, Mapping):
                profile = ProviderProfile(
                    name=profile.name,
                    engine=str(frozen.get("provider") or "").strip(),
                    model=str(frozen.get("model") or "").strip(),
                    reasoning=(
                        str(frozen.get("reasoning")).strip()
                        if frozen.get("reasoning") is not None
                        else None
                    ),
                    options=profile.options,
                )
        policy = self._provider_retry_policy()
        context = {
            "authority": "background_advisory_maintenance",
            "may_contact_user": False,
            "may_enter_live_lifecycle": False,
        }
        if stage is Stage.MEDITATION:
            context["meditation_input"] = prompt
        elif stage is Stage.JSON_REPAIR:
            context = {
                "json_repair_input": prompt,
                "source_stage": routing_stage.value,
            }
        elif stage is Stage.DREAM:
            context["dream_input"] = prompt
            try:
                dream_payload = json.loads(prompt)
            except (TypeError, ValueError, json.JSONDecodeError):
                dream_payload = {}
            context["dream_role"] = (
                "report"
                if isinstance(dream_payload, Mapping)
                and dream_payload.get("mode") == "persona_report"
                else "maintenance"
            )
        invariant_hash = (
            "sha256:"
            + hashlib.sha256(
                json.dumps(
                    {
                        "provider": profile.engine,
                        "model": profile.model,
                        "goal": "Agent-local background learning maintenance",
                        "classification": None,
                        "allow_tools": False,
                        "allow_side_effects": False,
                        "workzone": str(self.config.workspace_dir.resolve()),
                        "prompt_sha256": hashlib.sha256(
                            prompt.encode("utf-8")
                        ).hexdigest(),
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()
        )
        role = (
            "json_repair_specialist"
            if stage is Stage.JSON_REPAIR
            else self._v2_config.stage_roles.get(stage, profile.name)
        )
        last_error: StageInvocationError | None = None
        for attempt in range(1, policy.max_provider_retries + 2):
            activity = ProviderActivityTracker()
            provider = self._new_stage_provider(on_stream_event=None, silent=True)
            invocation_id = f"{turn_id}:{stage.value}:maintenance:{request_id}"
            request = StageRequest(
                turn_id=turn_id,
                request_ref=f"hashi-background:{request_id}",
                stage=stage,
                role=role,
                attempt=attempt,
                goal=(
                    prompt
                    if stage is Stage.JSON_REPAIR
                    else "Agent-local background learning maintenance"
                ),
                classification=None,
                effort=Effort.LOW,
                context=copy.deepcopy(context),
                allow_tools=False,
                allow_side_effects=False,
                invocation_id=invocation_id,
                retry_invariant_hash=invariant_hash,
                provider_activity_callback=activity.record,
            )
            try:
                response = await provider.invoke(profile, request)
                return replace(response, provider_attempt=attempt)
            except asyncio.CancelledError:
                raise
            except StageInvocationError as exc:
                last_error = exc
            except Exception as exc:
                last_error = _provider_exception_error(
                    exc,
                    label=f"{stage.value} maintenance provider failed",
                )

            assert last_error is not None
            will_retry = bool(
                last_error.retryable and attempt <= policy.max_provider_retries
            )
            retry_reason = (
                "eligible"
                if will_retry
                else (
                    "failure_non_retryable"
                    if not last_error.retryable
                    else "provider_recovery_already_used"
                )
            )
            retry_delay = (
                last_error.retry_after_s
                if last_error.retry_after_s is not None
                else 0.25
            )
            self._audit_log.append(
                event_id=f"{invocation_id}:attempt:{attempt}:failed",
                turn_id=turn_id,
                request_ref=f"hashi-background:{request_id}",
                stage=stage.value,
                role=role,
                event="maintenance_provider_attempt_failed",
                provider=profile.engine,
                model=profile.model,
                attempt=attempt,
                payload={
                    **last_error.audit_payload(),
                    "provider_activity": activity.snapshot(),
                    "will_retry": will_retry,
                    "retry_reason": retry_reason,
                    "retry_delay_s": retry_delay if will_retry else None,
                    "fresh_connection_on_retry": will_retry,
                    "retry_invariant_hash": invariant_hash,
                },
            )
            if not will_retry:
                raise last_error.terminal_copy(
                    f"{stage.value} maintenance failed after {attempt} attempt(s): "
                    f"{last_error}",
                    attempts=attempt,
                ) from last_error
            self._audit_log.append(
                event_id=f"{invocation_id}:attempt:{attempt}:retry-scheduled",
                turn_id=turn_id,
                request_ref=f"hashi-background:{request_id}",
                stage=stage.value,
                role=role,
                event="maintenance_provider_retry_scheduled",
                provider=profile.engine,
                model=profile.model,
                attempt=attempt,
                payload={
                    "retry_delay_s": retry_delay,
                    "next_attempt": attempt + 1,
                    "fresh_connection": True,
                    "same_provider": True,
                    "same_model": True,
                    "same_goal": True,
                    "same_classification": True,
                    "same_permissions": True,
                    "same_workzone": True,
                    "retry_invariant_hash": invariant_hash,
                },
            )
            await asyncio.sleep(retry_delay)
        raise AssertionError("unreachable maintenance retry state")

    def _her_habit_store(self):
        if self._learning is None:
            raise RuntimeError("HERV3 learning services are not initialized")
        return self._learning.store

    def _her_meditation_journal(self):
        if self._learning is None:
            raise RuntimeError("HERV3 learning services are not initialized")
        return self._learning.meditation_journal

    def _her_dream_journal(self):
        if self._learning is None:
            raise RuntimeError("HERV3 learning services are not initialized")
        return self._learning.dream_journal

    def _record_learning_audit(
        self,
        event: str,
        *,
        identity: str | None = None,
        stage: str = "habit_command",
        payload: Mapping[str, Any] | None = None,
    ) -> str:
        if self._audit_log is None:
            raise AuditPersistenceError("HERV3 audit log is unavailable")
        correlation = str(identity or uuid.uuid4().hex)
        turn_id = f"learning:{correlation}"
        return self._audit_log.append(
            event_id=f"{turn_id}:{stage}:{event}",
            turn_id=turn_id,
            request_ref=f"hashi-learning:{correlation}",
            stage=stage,
            role="her_v2_learning",
            event=event,
            payload=dict(payload or {}),
        )

    def _resume_pending_habit_meditations(self) -> int:
        if self._learning is None or not self._habit_meditation_config().enabled:
            return 0
        return sum(
            self._learning.spawn_meditation(job["job_id"])
            for job in self._learning.meditation_journal.pending_jobs(limit=16)
        )

    def _resume_pending_habit_notifications(self) -> int:
        if self._learning is None:
            return 0
        return (
            self._learning.resume_notifications()
            + self._learning.resume_meter_notifications()
        )

    async def _run_habit_meditation(
        self, *, job_id: str, config: HabitMeditationConfig
    ) -> None:
        if self._learning is None:
            raise RuntimeError("HERV3 learning services are not initialized")
        await self._learning._run_meditation(job_id, config)

    async def _run_habit_notification(self, job_id: str) -> None:
        if self._learning is None:
            raise RuntimeError("HERV3 learning services are not initialized")
        await self._learning._run_notification(job_id)

    async def run_habit_dream_model(
        self,
        prompt: str,
        *,
        request_id: str,
    ) -> StageResponse:
        return await self._run_habit_dream_stage(
            Stage.DREAM,
            prompt,
            request_id=request_id,
        )

    async def run_habit_dream_json_repair_model(
        self,
        prompt: str,
        *,
        request_id: str,
    ) -> StageResponse:
        """Repair rejected Dream JSON without rerunning Dream maintenance."""

        return await self._run_habit_dream_stage(
            Stage.JSON_REPAIR,
            prompt,
            request_id=request_id,
        )

    async def _run_habit_dream_stage(
        self,
        stage: Stage,
        prompt: str,
        *,
        request_id: str,
    ) -> StageResponse:
        if self._learning is None or self._audit_log is None or self._v2_config is None:
            raise RuntimeError("HERV3 Dream services are not initialized")
        turn_id = f"dream:{request_id}"
        profile = self._v2_config.profile_for(Stage.DREAM)
        role = (
            "json_repair_specialist"
            if stage is Stage.JSON_REPAIR
            else self._v2_config.stage_roles.get(Stage.DREAM, profile.name)
        )
        self._audit_log.append(
            event_id=f"{turn_id}:start",
            turn_id=turn_id,
            request_ref=f"hashi-background:{request_id}",
            stage=stage.value,
            role=role,
            event="stage_started",
            provider=profile.engine,
            model=profile.model,
            payload={"allow_tools": False, "allow_side_effects": False},
        )
        async with self._learning.dream_execution_lock:
            response = await self._invoke_maintenance_model(
                stage,
                prompt,
                turn_id,
                request_id,
                None,
                Stage.DREAM if stage is Stage.JSON_REPAIR else None,
            )
        self._audit_log.record_reasoning(
            event_id=f"{turn_id}:reasoning",
            turn_id=turn_id,
            request_ref=f"hashi-background:{request_id}",
            stage=stage.value,
            role=role,
            provider=response.provider or profile.engine,
            model=response.model or profile.model,
            attempt=response.provider_attempt,
            plan_id=None,
            trace=response.reasoning_trace,
        )
        self._audit_log.append(
            event_id=f"{turn_id}:complete",
            turn_id=turn_id,
            request_ref=f"hashi-background:{request_id}",
            stage=stage.value,
            role=role,
            event="stage_completed",
            provider=response.provider or profile.engine,
            model=response.model or profile.model,
            payload={"output": response.text},
        )
        return response

    async def generate_response(
        self,
        prompt: str,
        request_id: str,
        is_retry: bool = False,
        silent: bool = False,
        on_stream_event: StreamCallback = None,
        request_content: Mapping[str, Any] | None = None,
    ) -> BackendResponse:
        del is_retry
        started = time.perf_counter()
        original_request = str(prompt or "")
        fixed_turn: AcceptedHerTurn | None = None
        frozen_route: dict[str, Any] = {}
        wip_parity: dict[str, Any] = {}
        canonical_recovery_context: dict[str, Any] | None = None
        private_provider_context: dict[str, Any] | None = None
        permission_execution = None
        permission_exact_continuation = False
        pcm_runtime_context: dict[str, Any] = {}
        recovery_pcm_delta: list[dict[str, Any]] = []
        if (
            not self._initialized
            or not self._v2_config
            or not self._ledger_store
            or not self._audit_log
        ):
            return BackendResponse(
                text="",
                duration_ms=0,
                error="HERV3 is not initialized",
                is_success=False,
                error_code=ProviderFailureCode.PROVIDER_CONFIGURATION_ERROR.value,
                error_retryable=False,
                stream_metadata={
                    "provider_failure_description": "HERV3 is not initialized."
                },
            )
        # Freeze the complete immutable routing/capability snapshot at Turn
        # ingress. A concurrent /provider or /model change updates only the
        # adapter default used by the next call to generate_response.
        turn_config = self._v2_config
        request_meta = self._runtime_request_meta(request_id)
        try:
            effort_resolution = resolve_request_effort(
                self.effort,
                request_meta,
            )
        except ValueError as exc:
            return BackendResponse(
                text="",
                duration_ms=round((time.perf_counter() - started) * 1000, 2),
                error=f"Invalid HERV3 request effort policy: {exc}",
                is_success=False,
                error_code=ProviderFailureCode.PROVIDER_BAD_REQUEST.value,
                error_retryable=False,
                stream_metadata={
                    "provider_failure_description": (
                        "The request selected an invalid HERV3 effort policy."
                    )
                },
            )
        self.logger.info(
            "HERV3 effort resolved request=%s configured=%s effective=%s "
            "reason=%s scheduler_kind=%s scheduler_task_id=%s trigger=%s",
            request_id,
            effort_resolution.configured.value,
            effort_resolution.effective.value,
            effort_resolution.reason,
            effort_resolution.scheduler_kind or "none",
            effort_resolution.scheduler_task_id or "none",
            effort_resolution.scheduler_trigger or "none",
        )
        # A model explicitly configured with no reasoning choices must receive
        # no reasoning field, including the inherited main-profile default.
        # An absent declaration leaves existing Provider behavior unchanged.
        direct_profile = turn_config.profile_for_route(Route.DIRECT)
        manager_config = getattr(self._backend_manager(), "config", None)
        allowed_backends = getattr(manager_config, "allowed_backends", ()) or ()
        explicitly_without_reasoning = any(
            row.get("engine") == direct_profile.engine
            and configured_model_efforts(row, direct_profile.model) == []
            for row in allowed_backends
        )
        if not explicitly_without_reasoning:
            # Zero remains the wire value for the user-facing `none` level.
            turn_reasoning = effort_resolution.model_reasoning
            turn_config = replace(
                turn_config,
                stage_reasoning={
                    **dict(turn_config.stage_reasoning),
                    Stage.DIRECT: turn_reasoning,
                },
                route_reasoning={
                    **dict(turn_config.route_reasoning),
                    Route.DIRECT: turn_reasoning,
                },
            )
        else:
            direct_role = turn_config.stage_roles[Stage.DIRECT]
            profiles = dict(turn_config.profiles)
            profiles[direct_role] = replace(profiles[direct_role], reasoning=None)
            stage_reasoning = dict(turn_config.stage_reasoning)
            route_reasoning = dict(turn_config.route_reasoning)
            stage_reasoning.pop(Stage.DIRECT, None)
            route_reasoning.pop(Route.DIRECT, None)
            turn_config = replace(
                turn_config,
                profiles=profiles,
                stage_reasoning=stage_reasoning,
                route_reasoning=route_reasoning,
            )
        if str(prompt or "").startswith(HER_FIXED_ENVELOPE_PREFIX):
            if self._session_coordinator is None:
                return BackendResponse(
                    text="",
                    duration_ms=round((time.perf_counter() - started) * 1000, 2),
                    error="HER fixed-session core is not initialized",
                    is_success=False,
                    error_code="session_core_unavailable",
                    error_retryable=False,
                )
            try:
                fixed_turn = self._session_coordinator.accept(prompt)
            except HerFixedProtocolError as exc:
                return BackendResponse(
                    text="",
                    duration_ms=round((time.perf_counter() - started) * 1000, 2),
                    error=str(exc),
                    is_success=False,
                    error_code=exc.code,
                    error_retryable=False,
                    stream_metadata={
                        "her_v2": {
                            "version": HER_V2_VERSION,
                            "fixed_backend": {"protocol_error": exc.code},
                        }
                    },
                )
            self._session_id = fixed_turn.session_id
            permission_owner = getattr(self._runtime_context(), "permission_runs", None)
            if permission_owner is not None and not fixed_turn.duplicate_text:
                try:
                    permission_execution = await permission_owner.open_turn(
                        self, fixed_turn, request_id
                    )
                except BaseException as open_error:
                    # Park and start-wait signals keep the Turn durable so the
                    # permission continuation can resume it; any other binding
                    # failure must not leave the Turn this request accepted
                    # active.  A duplicate Turn still belongs to the request
                    # that created it, so a refused continuation must leave
                    # that Turn and its recovery state untouched - only a Turn
                    # whose continuation execution this request actually
                    # obtained may enter the closeout guard.
                    if not permission_owner.is_park(open_error) and not fixed_turn.duplicate:
                        self._close_accepted_turn_after_failure(
                            fixed_turn, "permission binding", open_error
                        )
                    raise
                if permission_execution.recovery is not None or permission_execution.resumed_unstarted:
                    permission_exact_continuation = permission_execution.recovery is not None
                    private_provider_context = permission_execution.recovery
                    fixed_turn = replace(self._session_coordinator.accept(prompt), duplicate=False)
            if fixed_turn.duplicate:
                if fixed_turn.duplicate_text:
                    return BackendResponse(
                        text=fixed_turn.duplicate_text,
                        duration_ms=round(
                            (time.perf_counter() - started) * 1000, 2
                        ),
                        is_success=True,
                        stop_reason="idempotent_replay",
                        stream_metadata={
                            "her_v2": {
                                "version": HER_V2_VERSION,
                                "fixed_backend": {
                                    "session_id": fixed_turn.session_id,
                                    "turn_id": fixed_turn.turn_id,
                                    "idempotent_replay": True,
                                },
                            }
                        },
                    )
                return BackendResponse(
                    text="",
                    duration_ms=round((time.perf_counter() - started) * 1000, 2),
                    error="HER fixed-session turn is already active",
                    is_success=False,
                    error_code="turn_already_active",
                    error_retryable=False,
                )
            # The accepted fixed envelope supplies typed PCM changes. They
            # let legacy checkpoints receive genuinely new reference data
            # without re-injecting the complete PCM snapshot.
            fixed_envelope = self._session_coordinator.decode(original_request) or {}
            delta = fixed_envelope.get("pcm_delta")
            if isinstance(delta, Mapping) and isinstance(delta.get("operations"), list):
                recovery_pcm_delta = [
                    dict(item) for item in delta["operations"] if isinstance(item, Mapping)
                ]
            prompt = fixed_turn.materialized_prompt
            steer_source_run_claim = None
            if str(request_id or "") in self._steer_continuation_tracking():
                steer_source_run_claim = self._steer_source_run_claims_map().pop(
                    str(request_id or ""), None
                )
            try:
                canonical_recovery_context = (
                    self._session_coordinator.store.consume_recovery_context(
                        session_id=fixed_turn.session_id,
                        current_turn_id=fixed_turn.turn_id,
                        source_run_claim=steer_source_run_claim,
                    )
                )
            except Exception as exc:
                return self._fixed_control_failure_response(
                    accepted=fixed_turn,
                    started=started,
                    operation="recovery binding",
                    error=exc,
                )
            if canonical_recovery_context:
                try:
                    private_provider_context = (
                        self._session_coordinator.store.provider_context_for_turn(
                            fixed_turn.session_id,
                            fixed_turn.turn_id,
                        )
                    )
                except Exception as exc:
                    return self._fixed_control_failure_response(
                        accepted=fixed_turn,
                        started=started,
                        operation="private provider recovery readback",
                        error=exc,
                    )
                recovery_view = bounded_prompt_projection(canonical_recovery_context)
                pcm_runtime_context["active_turn_recovery"] = recovery_view
                prompt += (
                    "\n\n--- HER CANONICAL ACTIVE-TURN RECOVERY — CONTEXT ONLY ---\n\n"
                    "This state survived a process interruption. Investigate unresolved "
                    "side effects before continuing; do not replay them automatically.\n\n"
                    + json.dumps(
                        recovery_view,
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    )
                )
        # This request now owns the accepted Turn.  Every exit below -
        # preparation, Provider execution, post-run bookkeeping and async
        # cleanup - must leave her_turns durably closed, unless the Turn is
        # parked for permission recovery.
        turn_closed = False
        turn_parked = False
        try:
            request_ref = f"hashi-request:{request_id}"
            wip_journal = self._wip_journal_for_request(request_meta)
            prior_wip_summary = (
                wip_journal.activity_summary()
                if wip_journal is not None
                else {"record_count": 0, "size_bytes": 0}
            )
            prior_wip = (
                wip_journal.begin_turn(
                    request_id=request_id,
                    prompt=prompt,
                    request_summary=(
                        str(fixed_turn.pcm_input.get("current_request") or "")
                        if fixed_turn is not None
                        else str(request_meta.get("summary") or "")
                    ),
                    session_id=str(request_meta.get("hashi_session_id") or ""),
                    context_generation=int(
                        request_meta.get("context_generation") or 0
                    )
                    or None,
                )
                if wip_journal is not None
                else ""
            )
            self._record_wip_lifecycle(
                "wip_journal_turn_started",
                request_id=request_id,
                payload={
                    **prior_wip_summary,
                    "context_injected": bool(prior_wip),
                },
            )
            if prior_wip and canonical_recovery_context is None:
                pcm_runtime_context["prior_wip"] = prior_wip
                prompt = f"{prompt}\n\n{prior_wip}"
                self._record_wip_lifecycle(
                    "wip_journal_context_injected",
                    request_id=request_id,
                    payload=prior_wip_summary,
                )
            elif prior_wip and canonical_recovery_context is not None:
                self._record_wip_lifecycle(
                    "wip_journal_shadow_context_suppressed",
                    request_id=request_id,
                    payload=prior_wip_summary,
                )
            habit_config = self._habit_meditation_config()
            habit_request_eligible = self._habit_request_eligible(request_id)
            if habit_config.enabled and not habit_request_eligible:
                self.logger.info(
                    "HERV3 Habit pipeline skipped by request eligibility: request=%s",
                    request_id,
                )
            runtime_context = self._runtime_context()
            voice_manager = getattr(runtime_context, "voice_manager", None)
            native_enabled = getattr(voice_manager, "native_audio_enabled", None)
            request_metadata = request_meta.get("request_metadata")
            terminal = str(
                request_meta.get("session_surface")
                or (
                    request_metadata.get("session_surface")
                    if isinstance(request_metadata, Mapping)
                    else ""
                )
                or ""
            ).strip().casefold()
            policy_resolver = getattr(
                voice_manager, "native_policy_for_terminal", None
            )
            native_policy = (
                policy_resolver(terminal)
                if callable(policy_resolver)
                else getattr(voice_manager, "native_policy", None)
            )
            voice_enabled = False
            if callable(native_enabled):
                try:
                    voice_enabled = bool(native_enabled(terminal))
                except TypeError:
                    voice_enabled = bool(native_enabled())
            # Preserve the effective text main route before a voice-only override.
            # Voice transport changes do not themselves replace the main model.
            main_route_profile = None
            if fixed_turn is not None and self._session_coordinator is not None:
                try:
                    main_route_profile = turn_config.profile_for_route(Route.DIRECT)
                except Exception as exc:
                    turn_closed = True
                    return self._fixed_control_failure_response(
                        accepted=fixed_turn, started=started,
                        operation="main route resolution", error=exc,
                    )
            if (
                request_content_is_voice_origin(request_content)
                and voice_enabled
            ):
                try:
                    turn_config = turn_config.activate_voice_origin(
                        native_policy if isinstance(native_policy, Mapping) else None
                    )
                except HERv2ConfigurationError as exc:
                    if fixed_turn is not None and self._session_coordinator is not None:
                        self._session_coordinator.complete(
                            fixed_turn,
                            assistant_text="",
                            error_text=f"Invalid native voice route: {exc}",
                        )
                        turn_closed = True
                    return BackendResponse(
                        text="",
                        duration_ms=round((time.perf_counter() - started) * 1000, 2),
                        error=f"Invalid native voice route: {exc}",
                        is_success=False,
                        error_code=ProviderFailureCode.PROVIDER_CONFIGURATION_ERROR.value,
                        error_retryable=False,
                    )
            if fixed_turn is not None and self._session_coordinator is not None:
                try:
                    route_snapshot = {
                        "routing_mode": turn_config.routing_mode,
                        "effort": effort_resolution.effective.value,
                        "main_route": {
                            "provider": main_route_profile.engine,
                            "model": main_route_profile.model,
                        },
                        "profiles": [
                            {
                                "name": profile.name,
                                "provider": profile.engine,
                                "model": profile.model,
                                "reasoning": profile.reasoning,
                            }
                            for profile in turn_config.all_provider_profiles()
                        ],
                        "routes": {
                            route.value: {
                                "provider": profile.engine,
                                "model": profile.model,
                                "reasoning": profile.reasoning,
                            }
                            for route in Route
                            for profile in (turn_config.profile_for_route(route),)
                        },
                        "voice_origin_active": bool(turn_config.voice_origin_active),
                    }
                    frozen_route = self._session_coordinator.store.freeze_turn_routing(
                        session_id=fixed_turn.session_id,
                        turn_id=fixed_turn.turn_id,
                        routing_revision=turn_config.routing_revision,
                        capability_revision=turn_config.capability_revision,
                        pricing_revision=turn_config.pricing_revision,
                        route_snapshot=route_snapshot,
                    )
                except Exception as exc:
                    turn_closed = True
                    return self._fixed_control_failure_response(
                        accepted=fixed_turn,
                        started=started,
                        operation="route freeze",
                        error=exc,
                    )
                if frozen_route.get("rebuild_from_checkpoint"):
                    checkpoint = dict(frozen_route.get("checkpoint") or {})
                    checkpoint.pop("recent_settled_exchanges", None)
                    checkpoint_view = bounded_prompt_projection(checkpoint)
                    pcm_runtime_context["settled_checkpoint"] = checkpoint_view
                    prompt += (
                        "\n\n--- HER PROVIDER CONTEXT REBUILD — SETTLED CHECKPOINT ---\n\n"
                        "The provider/model route changed for this Turn. Continue the same "
                        "HER Session from this settled checkpoint; the recent settled "
                        "exchanges are already materialised above. This checkpoint is "
                        "context, not a new user request.\n\n"
                        + json.dumps(
                            checkpoint_view,
                            ensure_ascii=False,
                            sort_keys=True,
                            separators=(",", ":"),
                        )
                    )
            try:
                provider = self._new_stage_provider(
                    on_stream_event=on_stream_event,
                    silent=silent,
                    usage_observer=(
                        self._fixed_provider_usage_observer(
                            accepted=fixed_turn,
                            turn_config=turn_config,
                        )
                        if fixed_turn is not None
                        else None
                    ),
                    default_recovery_kind=(
                        "active_turn_recovery:"
                        + str(
                            canonical_recovery_context.get("recovery_disposition")
                            or "unknown"
                        ).casefold()
                        if canonical_recovery_context is not None
                        else "none"
                    ),
                )
            except Exception as exc:
                if fixed_turn is not None:
                    turn_closed = True
                    return self._fixed_control_failure_response(
                        accepted=fixed_turn,
                        started=started,
                        operation="Provider construction",
                        error=exc,
                    )
                raise
            if (
                isinstance(provider, HashiStageProvider)
                and fixed_turn is not None
                and self._session_coordinator is not None
            ):
                producer_run_claim = self._canonical_pao_run_claim(
                    self._runtime_request_meta(str(request_id or ""))
                )
                if producer_run_claim is None:
                    self.logger.warning(
                        "HERV3 provider checkpoint producer authority is unavailable "
                        "request=%s; continuation evidence will remain unavailable",
                        str(request_id or ""),
                    )
                steer_adopted = (
                    str(request_id or "") in self._steer_continuation_tracking()
                )
                self._steer_continuation_tracking().discard(str(request_id or ""))
                successor_turn = canonical_recovery_context is not None and not permission_exact_continuation
                provider.bind_provider_context(
                    observer=lambda checkpoint: (
                        self._session_coordinator.record_provider_context_checkpoint(
                            fixed_turn,
                            {
                                **dict(checkpoint),
                                "effort": effort_resolution.effective.value,
                                "producer_run_claim": producer_run_claim,
                            },
                        )
                    ),
                    recovery=private_provider_context,
                    resume_pending_tools=not steer_adopted and not successor_turn,
                    successor_turn=successor_turn,
                    pcm_delta=recovery_pcm_delta,
                    sent_observer=lambda sent: (
                        self._session_coordinator.record_provider_context_sent(
                            fixed_turn,
                            dict(sent),
                        )
                    ),
                )
                successor_binder = getattr(permission_execution, "bind_successor_provider_context", None)
                if (
                    canonical_recovery_context is not None
                    and not permission_exact_continuation
                    and private_provider_context is not None
                    and callable(successor_binder)
                ):
                    successor_binder(
                        private_provider_context,
                        resume_pending_tools=not steer_adopted and not successor_turn,
                        pcm_delta=recovery_pcm_delta,
                    )
            if permission_execution is not None:
                permission_execution.bind_provider(provider)
            runtime_config = replace(
                turn_config,
                # The shared /timeout command is idle-only.  Bind its live value
                # into the actual HERV3 runtime instead of leaving an unrelated
                # outer adapter setting that cannot affect execution.
                user_idle_timeout_s=float(self.IDLE_TIMEOUT_SEC),
                meditation_enabled=(
                    habit_config.enabled
                    and habit_request_eligible
                    and not self._v2_config.shadow_mode
                ),
            )
            meditation_routing_target: dict[str, str | None] = {}
            if runtime_config.meditation_enabled:
                meditation_profile = runtime_config.profile_for(Stage.MEDITATION)
                meditation_routing_target = {
                    "provider": meditation_profile.engine,
                    "model": meditation_profile.model,
                    "reasoning": meditation_profile.reasoning,
                }
            turn_learning = (
                self._learning.bind_turn(
                    learning_eligible=habit_request_eligible,
                    notification_context=self._habit_notification_context(
                        request_id, silent=silent
                    ),
                    routing_target=meditation_routing_target or None,
                )
                if self._learning is not None
                else None
            )
            delivery = _AdapterDelivery(
                on_stream_event,
                allow_immediate_response=(
                    not silent
                    # HERV3 owns presentation in both of its supported foreground
                    # modes. Wrapper/audit/dual-brain modes retain their separate
                    # final-presentation owners.
                    and str(getattr(self._backend_manager(), "agent_mode", "flex"))
                    .strip()
                    .lower()
                    in {"flex", "fixed"}
                    # A callback must explicitly prove it can promote, replace, or
                    # discard the provisional message after authoritative Triage.
                    # Ordinary Telegram callbacks therefore stay on the single
                    # final-response path and cannot duplicate a direct answer.
                    and bool(
                        getattr(
                            on_stream_event,
                            "supports_initial_resolution",
                            False,
                        )
                    )
                ),
            )
            configured_packager = None
            persona_source = None
            if isinstance(provider, HashiStageProvider):
                persona_source = her_persona.load_persona_packaging_source(
                    self.config.system_md,
                    display_name=(self._extra.get("display_name") or self.config.name),
                )
                configured_packager = _ConfiguredPersonaPackager(
                    provider=provider,
                    profile=runtime_config.profile_for(Stage.IMMEDIATE_RESPONSE),
                    source=persona_source,
                    request_id=request_id,
                    logger=self.logger,
                )

            final_style = None
            final_style_settings = self._final_style_settings()
            if final_style_settings.enabled:
                final_style = getattr(
                    self.config, "_her_v2_final_style_renderer", None
                )
                if (
                    final_style is None
                    and isinstance(provider, HashiStageProvider)
                    and persona_source is not None
                ):
                    final_style = _ConfiguredFinalStyleRenderer(
                        provider=provider,
                        profile=self._final_style_profile(
                            runtime_config, final_style_settings
                        ),
                        source=persona_source,
                        request_id=request_id,
                        logger=self.logger,
                        preferences=final_style_policy.style_guidance(
                            final_style_settings
                        ),
                    )

            commentary = getattr(self.config, "_her_v2_commentary_port", None)
            commentary_packager = getattr(self.config, "_her_v2_persona_packager", None)
            if commentary_packager is None:
                commentary_packager = configured_packager
            from orchestrator import telegram_stream_policy

            commentary_mode = telegram_stream_policy.get_commentary_mode(self.config)
            # Local-inference providers present only the PCM prompt; the Persona
            # modes degrade to objective raw for the actual Provider Profile.
            from adapters.her_v2_provider import effective_commentary_mode

            try:
                primary_profile = runtime_config.profile_for(Stage.IMMEDIATE_RESPONSE)
            except Exception:
                primary_profile = None
            commentary_mode = effective_commentary_mode(commentary_mode, primary_profile)
            if isinstance(provider, HashiStageProvider):
                provider._commentary_mode = commentary_mode
            if commentary is None and commentary_packager is not None:
                if commentary_mode == "off":
                    # Truly end-to-end off: no pipeline, so no Persona packager call
                    # and no provider-authored commentary delivery.
                    commentary = NullCommentaryPort()
                elif commentary_mode in {"raw", "original"}:
                    # The main model already authored its own progress text (raw =
                    # objective, original = Persona-styled); never re-package it.
                    commentary = PersonaCommentaryPipeline(
                        packager=commentary_packager,
                        delivery=delivery,
                        stage_authored_persona_stages=frozenset(COMMENTARY_STAGES),
                    )
                else:  # packaged
                    commentary = PersonaCommentaryPipeline(
                        packager=commentary_packager,
                        delivery=delivery,
                        stage_authored_persona_stages=frozenset(),
                    )
            turn_services = None
            if isinstance(provider, HashiStageProvider):
                from orchestrator.her_v2.turn_services import TurnServices

                turn_services = TurnServices(
                    turn_id=(fixed_turn.turn_id if fixed_turn is not None else request_id),
                    downstream=commentary,
                    commentary_interval_s=runtime_config.commentary_interval_s,
                )
                provider.bind_commentary_port(turn_services)
                provider.bind_turn_services(turn_services)

            required_persona = getattr(
                self.config, "_her_v2_required_persona_renderer", None
            )
            if required_persona is None and callable(
                getattr(commentary_packager, "render", None)
            ):
                required_persona = commentary_packager
            if required_persona is None:
                required_persona = configured_packager
            execution_provider = _ExecutionStageCompactionProvider(
                provider,
                lambda: self._schedule_execution_stage_compaction(request_id),
            )
            if str(request_meta.get("source") or "").strip().casefold() == "bridge:hchat-draft":
                execution_provider = _HChatDraftToolProvider(execution_provider)
            habit_advisor = (
                turn_learning
                if not habit_request_eligible
                else (getattr(self.config, "_her_v2_habit_advisor", None) or turn_learning)
            )
            from orchestrator.fresh_context import habit_context_suppressed

            if habit_context_suppressed(self._runtime_context()):
                habit_advisor = None
            runtime = HERv2Runtime(
                config=runtime_config,
                provider=execution_provider,
                ledger_store=self._ledger_store,
                audit_log=self._audit_log,
                delivery=delivery,
                commentary=(turn_services or commentary),
                required_persona=required_persona,
                final_style=final_style,
                habits=habit_advisor,
                meditation=(
                    turn_learning
                    if not habit_request_eligible
                    else (
                        getattr(self.config, "_her_v2_meditation_runner", None)
                        or turn_learning
                    )
                ),
                dream=getattr(self.config, "_her_v2_dream_maintainer", None),
                logger=self.logger,
                retry_policy=self._provider_retry_policy(),
                workzone_ref=str(self.effective_workdir.resolve()),
                skills_catalogue=self._direct_skill_catalogue(),
                capability_cache_path=self._model_capability_cache_path(),
                pcm_input={
                    **(
                        dict(fixed_turn.pcm_input)
                        if fixed_turn is not None
                        else {
                            "sections": [],
                            "history": [],
                            "current_request": original_request,
                        }
                    ),
                    "runtime_context": pcm_runtime_context,
                },
                turn_services=turn_services,
            )
            if wip_journal is not None:
                self._wip_active_journals[request_ref] = wip_journal
            if fixed_turn is not None:
                self._canonical_active_turns[request_ref] = fixed_turn
            self._active_runtimes[request_id] = runtime
            # A scheduled job carries a convergence budget from the task layer;
            # an ordinary turn resolves to None and keeps no ceiling.
            turn_budget = resolve_task_turn_budget(request_meta)
            try:
                if permission_execution is not None:
                    result = await permission_execution.run(
                        runtime, prompt, request_id, effort=effort_resolution.effective,
                        request_content=request_content,
                        request_mode=str(request_meta.get("request_mode") or "text"),
                        turn_budget=turn_budget,
                    )
                else:
                    result = await runtime.run_turn(
                        prompt,
                        request_id,
                        effort=effort_resolution.effective,
                        request_content=request_content,
                        request_mode=str(request_meta.get("request_mode") or "text"),
                        turn_budget=turn_budget,
                    )
            except asyncio.CancelledError:
                try:
                    self._persist_fixed_provider_usage(
                        accepted=fixed_turn,
                        provider=provider,
                        turn_config=turn_config,
                    )
                except Exception as usage_error:
                    self.logger.error(
                        "HERV3 cancellation usage persistence failed: %s",
                        type(usage_error).__name__,
                    )
                finally:
                    if fixed_turn is not None and self._session_coordinator is not None:
                        self._close_interrupted_fixed_turn(
                            fixed_turn,
                            request_id=request_id,
                            fallback_reason="HASHI cancelled the active HER turn.",
                        )
                        turn_closed = True
                raise
            except BaseException as exc:
                if permission_execution is not None and permission_execution.owner.is_park(exc):
                    self._persist_fixed_provider_usage(
                        accepted=fixed_turn, provider=provider, turn_config=turn_config,
                    )
                    permission_execution.owner.capture(
                        request_id, exc, self._session_coordinator, fixed_turn,
                    )
                    # A parked Turn keeps its durable row on purpose so the
                    # permission continuation can resume it.
                    turn_parked = True
                    raise
                usage_error_text = ""
                try:
                    self._persist_fixed_provider_usage(
                        accepted=fixed_turn,
                        provider=provider,
                        turn_config=turn_config,
                    )
                except Exception as usage_error:
                    usage_error_text = (
                        f"; provider usage persistence failed: "
                        f"{type(usage_error).__name__}"
                    )
                finally:
                    if fixed_turn is not None and self._session_coordinator is not None:
                        self._session_coordinator.complete(
                            fixed_turn,
                            assistant_text="",
                            error_text=(
                                f"{type(exc).__name__}: {exc}{usage_error_text}"
                            ),
                        )
                        turn_closed = True
                raise
            finally:
                # Async cleanup may itself be cancelled or fail; the request
                # bookkeeping below must still run, and the accepted Turn is
                # settled by the guard that wraps this whole request.
                try:
                    if turn_services is not None:
                        await turn_services.close()
                finally:
                    self._retire_runtime(request_id)
                    self._wip_active_journals.pop(request_ref, None)
                    self._canonical_active_turns.pop(request_ref, None)
            ledger_status = str(result.ledger.get("status") or "").upper()
            if wip_journal is not None:
                final_wip_summary = wip_journal.activity_summary()
                if fixed_turn is not None and self._session_coordinator is not None:
                    # Shadow parity is a diagnostic: it must never be able to
                    # discard the real turn result (for example the original
                    # AUDIT_PERSISTENCE_FAILURE) or block turn closeout.
                    try:
                        snapshot = wip_journal.snapshot()
                        wip_parity = (
                            self._session_coordinator.store.compare_wip_shadow(
                                session_id=fixed_turn.session_id,
                                turn_id=fixed_turn.turn_id,
                                wip_event_ids=[
                                    str(record.get("event_id") or "")
                                    for record in snapshot.records
                                    if record.get("kind") == "her_v2_audit"
                                    and str(record.get("request_ref") or "")
                                    == request_ref
                                ],
                            )
                        )
                    except Exception as shadow_error:
                        self.logger.warning(
                            "HERV3 WIP shadow parity comparison skipped: "
                            "%s: %s",
                            type(shadow_error).__name__,
                            shadow_error,
                        )
                if ledger_status == "COMPLETED":
                    wip_journal.clear_completed()
                    self._record_wip_lifecycle(
                        "wip_journal_cleared",
                        request_id=request_id,
                        turn_id=result.turn_id,
                        payload={
                            **final_wip_summary,
                            "ledger_status": ledger_status,
                            "reason": "completed_ledger_durable",
                        },
                    )
                else:
                    self._record_wip_lifecycle(
                        "wip_journal_preserved",
                        request_id=request_id,
                        turn_id=result.turn_id,
                        payload={
                            **final_wip_summary,
                            "ledger_status": ledger_status,
                            "reason": "ledger_not_completed",
                        },
                    )
            duration_ms = round((time.perf_counter() - started) * 1000, 2)
            metadata = {
                "her_v2": {
                    "version": HER_V2_VERSION,
                    "turn_id": result.turn_id,
                    "classification": (
                        result.classification.value if result.classification else None
                    ),
                    # Direct/zero turns intentionally bypass Triage.  Preserve
                    # that authoritative execution route so presentation never
                    # has to turn a missing classification into UNKNOWN.
                    "execution_route": (
                        "DIRECT" if effort_resolution.effective is Effort.ZERO else None
                    ),
                    "terminal_state": result.terminal_state.value,
                    "plan_id": result.ledger.get("plan_id"),
                    "review_count": result.review_count,
                    "replan_count": result.replan_count,
                    "checkpoint_count": result.checkpoint_count,
                    "final_was_immediate": result.final_was_immediate,
                    "final_already_delivered": result.final_already_delivered,
                    "delivery": {
                        "delivery_id": result.delivery_id,
                        "kind": result.delivery_kind,
                        "event_id": result.delivery_event_id,
                    },
                    "evidence_refs": list(result.evidence_refs),
                    "limitations": list(result.limitations),
                    "task_state": dict(result.task_state) if result.task_state else None,
                    "stage_timings_s": {
                        str(stage): float(elapsed_s)
                        for stage, elapsed_s in dict(
                            getattr(result, "stage_timings_s", {}) or {}
                        ).items()
                    },
                    "strategy_cards": [
                        str(card.get("id") or card.get("title") or "")
                        for card in (
                            (
                                result.strategy_handoff.get("selected_strategy_cards")
                                if isinstance(getattr(result, "strategy_handoff", None), Mapping)
                                else []
                            )
                            or []
                        )
                        if isinstance(card, Mapping)
                    ],
                    "strategy_card_details": [
                        {
                            "id": str(card.get("id") or ""),
                            "title": str(card.get("title") or ""),
                        }
                        for card in (
                            (
                                result.strategy_handoff.get("selected_strategy_cards")
                                if isinstance(getattr(result, "strategy_handoff", None), Mapping)
                                else []
                            )
                            or []
                        )
                        if isinstance(card, Mapping)
                    ],
                    "strategy_brief": (
                        dict(result.strategy_handoff.get("execution_brief"))
                        if isinstance(getattr(result, "strategy_handoff", None), Mapping)
                        and isinstance(result.strategy_handoff.get("execution_brief"), Mapping)
                        else {}
                    ),
                    "slot_models": (
                        dict(self._v2_config.slot_models)
                        if hasattr(self, "_v2_config") and hasattr(self._v2_config, "slot_models")
                        else {}
                    ),
                    "route_model_slots": (
                        {
                            (r.value if hasattr(r, "value") else str(r)): str(s)
                            for r, s in self._v2_config.route_model_slots.items()
                        }
                        if hasattr(self, "_v2_config") and hasattr(self._v2_config, "route_model_slots")
                        else {}
                    ),
                    "shadow_mode": self._v2_config.shadow_mode,
                    "effort": effort_resolution.metadata(),
                }
            }
            fallback_accounting = getattr(provider, "fallback_accounting", None)
            if callable(fallback_accounting):
                metadata["her_v2"]["fallback_accounting"] = dict(
                    fallback_accounting(request_ref)
                )
            if result.foreground_cleanup:
                metadata["her_v2"]["foreground_cleanup"] = dict(result.foreground_cleanup)
            if result.primary_failure:
                metadata["her_v2"]["failure_chain"] = {
                    "primary_failure": dict(result.primary_failure),
                    "recovery_decision": (
                        dict(result.recovery_decision) if result.recovery_decision else None
                    ),
                    "foreground_cleanup": (
                        dict(result.foreground_cleanup)
                        if result.foreground_cleanup
                        else None
                    ),
                    "turn_id": result.turn_id,
                }
            if result.delivery_id:
                self._pending_delivery_receipts[result.delivery_id] = {
                    "request_id": str(request_id),
                    "turn_id": result.turn_id,
                    "request_ref": str(result.ledger.get("request_ref") or ""),
                    "kind": result.delivery_kind,
                    "event_id": result.delivery_event_id,
                    "text_sha256": "sha256:"
                    + hashlib.sha256(result.text.encode("utf-8")).hexdigest(),
                }
            technical_error = result.terminal_state is TerminalState.ERROR
            stopped = result.terminal_state is TerminalState.STOPPED
            error = result.error
            terminal_error_code = str(result.primary_failure.get("code") or "")
            if error.startswith("[") and "]" in error:
                terminal_error_code = (
                    terminal_error_code or error[1 : error.index("]")].strip()
                )
            if terminal_error_code:
                metadata["her_v2"]["error"] = {
                    "code": terminal_error_code,
                    "description": str(
                        result.primary_failure.get("description")
                        or (
                            error[error.index("]") + 1 :].strip() if "]" in error else error
                        )
                    ),
                }
            if stopped and not error:
                error = "HERV3 turn was stopped by an authorised control path."
            if fixed_turn is not None and self._session_coordinator is not None:
                closed_turn: dict[str, Any] = {}
                try:
                    self._persist_fixed_provider_usage(
                        accepted=fixed_turn,
                        provider=provider,
                        turn_config=turn_config,
                    )
                except Exception as usage_error:
                    technical_error = True
                    terminal_error_code = (
                        ProviderFailureCode.AUDIT_PERSISTENCE_FAILURE.value
                    )
                    error = (
                        "[AUDIT_PERSISTENCE_FAILURE] Provider usage could not be "
                        "durably reconciled: "
                        f"{type(usage_error).__name__}"
                    )
                    metadata["her_v2"]["provider_usage_persistence_error"] = {
                        "error_type": type(usage_error).__name__,
                        "replay_blocked": True,
                    }
                    metadata["her_v2"]["error"] = {
                        "code": terminal_error_code,
                        "description": (
                            "Provider usage could not be durably reconciled; "
                            "automatic replay was blocked."
                        ),
                    }
                if stopped:
                    closed_turn = self._close_interrupted_fixed_turn(
                        fixed_turn,
                        request_id=request_id,
                        fallback_reason=error,
                    )
                else:
                    closed_turn = self._session_coordinator.complete(
                        fixed_turn,
                        assistant_text=result.text,
                        error_text=error if technical_error else "",
                    )
                turn_closed = True
                recovery_state = self._session_coordinator.store.active_turn_recovery(
                    fixed_turn.session_id,
                    fixed_turn.turn_id,
                ) or {}
                recovery_disposition = str(
                    recovery_state.get("recovery_disposition") or ""
                )
                unresolved_side_effects = (
                    self._session_coordinator.store.unresolved_side_effects_for_turn(
                        fixed_turn.session_id,
                        fixed_turn.turn_id,
                    )
                )
                if unresolved_side_effects:
                    technical_error = True
                    terminal_error_code = "UNKNOWN_SIDE_EFFECT"
                    error = (
                        "[UNKNOWN_SIDE_EFFECT] A non-read-only tool operation did "
                        "not receive an unambiguous successful receipt. Investigate "
                        "the durable recovery evidence before retrying."
                    )
                    metadata["her_v2"]["error"] = {
                        "code": terminal_error_code,
                        "description": error[error.index("]") + 1 :].strip(),
                    }
                    recovery_disposition = "UNKNOWN_SIDE_EFFECT"
                durable = self._session_coordinator.store.session(
                    fixed_turn.session_id
                ) or {}
                transport_audit = self._fixed_transport_audit.pop(
                    str(request_id), {}
                )
                metadata["her_v2"]["fixed_backend"] = {
                    "protocol": "hashi.her-fixed-backend.v1",
                    "session_id": fixed_turn.session_id,
                    "session_epoch": fixed_turn.epoch,
                    "turn_id": fixed_turn.turn_id,
                    "message_id": fixed_turn.message_id,
                    "state_version": int(
                        durable.get("state_version") or fixed_turn.state_version
                    ),
                    "pcm_revision": int(
                        durable.get("pcm_revision") or fixed_turn.pcm_revision
                    ),
                    "resource_revision": int(
                        durable.get("resource_revision")
                        or fixed_turn.resource_revision
                    ),
                    "canonical_sequence": int(
                        durable.get("canonical_sequence")
                        or fixed_turn.canonical_sequence
                    ),
                    "transport": transport_audit,
                    "routing": {
                        key: value
                        for key, value in frozen_route.items()
                        if key != "checkpoint"
                    },
                    "turn_status": str(closed_turn.get("status") or ""),
                    "recovery_disposition": recovery_disposition or None,
                    "wip_shadow": wip_parity,
                    "reasoning_required": False,
                }
            # Expose per-stage cost line items for the /meter tail.  ``metadata``
            # is already a plain dict carried on ``stream_metadata``.
            line_items = getattr(provider, "usage_line_items", None) or []
            if line_items:
                serialized_line_items = []
                for item in line_items:
                    payload = item.to_dict()
                    # Preserve new observability fields even when /reboot min
                    # retained an older tools.meter_cost module in memory.
                    payload["prompt_cache_hit_tokens"] = getattr(
                        item, "prompt_cache_hit_tokens", None
                    )
                    payload["prompt_cache_miss_tokens"] = getattr(
                        item, "prompt_cache_miss_tokens", None
                    )
                    payload["provider_call_latency_ms"] = getattr(
                        item, "provider_call_latency_ms", None
                    )
                    serialized_line_items.append(payload)
                metadata.setdefault("meter", {})["line_items"] = serialized_line_items
            primary_failure = (
                dict(result.primary_failure)
                if isinstance(result.primary_failure, Mapping)
                else {}
            )
            (
                tool_call_count,
                tool_loop_count,
                side_effects_possible,
            ) = _turn_tool_evidence(result, provider, primary_failure)
            raw_http_status = primary_failure.get("http_status")
            http_status = (
                int(raw_http_status) if raw_http_status is not None else None
            )
            raw_retry_after = primary_failure.get("retry_after_s")
            retry_after_s = (
                float(raw_retry_after) if raw_retry_after is not None else None
            )
            return BackendResponse(
                text=result.text,
                duration_ms=duration_ms,
                error=error or None,
                is_success=not (technical_error or stopped),
                stop_reason=result.terminal_state.value.lower(),
                usage=getattr(provider, "usage", None),
                cost_usd=(float(getattr(provider, "cost_usd", 0.0) or 0.0) or None),
                tool_call_count=tool_call_count,
                tool_loop_count=tool_loop_count,
                stream_metadata=metadata,
                error_code=terminal_error_code or None,
                error_retryable=False if technical_error else None,
                http_status=http_status,
                provider_request_id=(
                    str(primary_failure.get("provider_request_id") or "") or None
                ),
                retry_after_s=retry_after_s,
                side_effects_possible=side_effects_possible,
                content=tuple(result.content),
            )
        finally:
            # Safety net: whatever failed above, an accepted Turn must never
            # stay durably active.  Parked Turns keep their durable row on
            # purpose, and duplicated requests never reach this guard.
            if not turn_closed and not turn_parked:
                self._close_accepted_turn_after_failure(
                    fixed_turn,
                    "post-turn finalisation",
                )

    def record_transport_delivery_receipt(
        self,
        *,
        request_id: str,
        delivery_id: str,
        delivered: bool,
        disposition: str,
        transport: str = "telegram",
        chunk_count: int = 0,
        completion_path: str = "foreground",
        error_type: str = "",
    ) -> bool:
        """Correlate the ordinary HASHI send result with the HERV3 audit trail."""

        identifier = str(delivery_id or "").strip()
        if not identifier or self._audit_log is None:
            return False
        if identifier in self._recorded_delivery_ids:
            return True
        pending = self._pending_delivery_receipts.get(identifier)
        if not isinstance(pending, Mapping):
            return False
        if str(pending.get("request_id") or "") != str(request_id or ""):
            return False
        self._audit_log.append(
            event_id=f"{identifier}:transport-receipt",
            turn_id=str(pending.get("turn_id") or ""),
            request_ref=str(pending.get("request_ref") or ""),
            stage="delivery",
            role="hashi_transport",
            event="transport_delivery_receipt",
            payload={
                "delivery_id": identifier,
                "message_event_id": str(pending.get("event_id") or ""),
                "kind": str(pending.get("kind") or ""),
                "transport": str(transport or "unknown"),
                "delivered": bool(delivered),
                "disposition": str(disposition or "unknown"),
                "chunk_count": max(0, int(chunk_count or 0)),
                "completion_path": str(completion_path or "foreground"),
                "text_sha256": str(pending.get("text_sha256") or ""),
                "error_type": str(error_type or "") or None,
            },
        )
        self._pending_delivery_receipts.pop(identifier, None)
        self._recorded_delivery_ids.add(identifier)
        return True

    def record_maintenance_provider_requests(
        self, line_items: list[Mapping[str, Any]]
    ) -> int:
        """Attach non-Turn usage to its preflight-bound HER Session."""

        if self._session_coordinator is None:
            return 0
        items = [dict(item) for item in line_items]
        parent_refs = {
            str(item.get("parent_request_id") or "").strip()
            for item in items
            if str(item.get("parent_request_id") or "").strip()
        }
        mapped_session_ids = {
            self._maintenance_accounting_sessions[request_ref]
            for request_ref in parent_refs
            if request_ref in self._maintenance_accounting_sessions
        }
        mapped_parent_refs = parent_refs.intersection(
            self._maintenance_accounting_sessions
        )
        if mapped_session_ids and mapped_parent_refs != parent_refs:
            raise RuntimeError(
                "Maintenance provider batch mixes bound and unbound requests"
            )
        if len(mapped_session_ids) > 1:
            raise RuntimeError(
                "Maintenance provider batch spans more than one HER Session"
            )
        target_session_id = (
            next(iter(mapped_session_ids))
            if mapped_session_ids
            else self._session_id
        )
        if not target_session_id:
            return 0
        return self._session_coordinator.store.record_provider_requests(
            session_id=target_session_id,
            turn_id="",
            line_items=items,
        )

    def ensure_maintenance_provider_accounting(self, request_ref: str) -> bool:
        """Bind Compact usage durably before any maintenance Provider call."""

        if self._session_coordinator is None:
            return False
        request_id = str(request_ref or "").strip()
        request_meta = self._runtime_request_meta(request_id)
        if not request_meta:
            # A provider call without an authoritative outer Session binding
            # must remain blocked rather than being charged to guessed state.
            return False
        if not self._session_id:
            self._session_id = f"her-{uuid.uuid4().hex}"
        self._session_coordinator.store.ensure_accounting_session(
            session_id=self._session_id,
            **self._fixed_session_binding(request_meta),
        )
        # Persist HASHI conversation -> HER shell before Compact reaches its
        # Provider.  A process replacement can then recover the same ledger.
        runtime = self._runtime_context()
        if runtime is None:
            return False
        from orchestrator import runtime_session

        runtime_session.capture_backend_binding(runtime, request_id=request_id)
        runtime_config = getattr(runtime, "config", None)
        backend_id = str(
            getattr(runtime_config, "active_backend", None)
            or getattr(runtime_config, "engine", None)
            or "her-v2"
        )
        outer_binding = runtime_session.ensure_store(runtime).backend_binding(
            agent_id=str(self.config.name),
            session_id=str(request_meta.get("hashi_session_id") or ""),
            context_generation=int(request_meta.get("context_generation") or 1),
            backend_id=backend_id,
        )
        if str(outer_binding or "") != str(self._session_id):
            raise RuntimeError(
                "HASHI conversation did not durably retain the HER accounting binding"
            )
        self._maintenance_accounting_sessions[request_id] = self._session_id
        return self.can_record_maintenance_provider_requests()

    def can_record_maintenance_provider_requests(self) -> bool:
        if not self._session_id or self._session_coordinator is None:
            return False
        current = self._session_coordinator.store.session(self._session_id)
        return bool(
            current
            and str(current.get("status") or "") in {"accounting", "open"}
        )

    def durable_meter_summary(self, *, turn_only: bool = False) -> dict[str, Any]:
        if not self._session_id or self._session_coordinator is None:
            return {}
        session = self._session_coordinator.store.session(self._session_id) or {}
        turn_id = str(session.get("last_turn_id") or "") if turn_only else None
        return self._session_coordinator.store.usage_summary(
            self._session_id,
            turn_id=turn_id,
        )

    def _retire_runtime(self, request_id: str) -> None:
        """Drop a request's live runtime, but never while it still unwinds.

        A budget-limited Turn returns inside its grace while its Provider
        teardown is still cancelling. ``interrupt_nowait`` and ``shutdown``
        reach executions only through this map, so the entry is handed back
        when the last unwinding stage really finishes.
        """

        runtime = self._active_runtimes.get(request_id)
        if runtime is None:
            return

        def _release() -> None:
            if self._active_runtimes.get(request_id) is runtime:
                self._active_runtimes.pop(request_id, None)

        runtime.retire_when_idle(_release)

    def interrupt_nowait(self, reason: str = "USER_STOP") -> int:
        """Interrupt active HER turns without depending on their asyncio loop."""

        try:
            active = tuple(self._active_runtimes.values())
        except RuntimeError:
            active = tuple(
                runtime
                for key in tuple(self._active_runtimes)
                if (runtime := self._active_runtimes.get(key)) is not None
            )
        interrupted = 0
        for runtime in active:
            interrupt = getattr(runtime, "interrupt_nowait", None)
            if callable(interrupt):
                interrupted += int(interrupt(reason) or 0)
        return interrupted

    async def shutdown(self):
        runtime_context = self._runtime_context()
        interrupt = getattr(runtime_context, "_user_interrupt", None)
        raw_reason = (
            str(interrupt.get("reason") or "") if isinstance(interrupt, Mapping) else ""
        )
        reason = {
            "user_steer": "STEERED",
            "user_focus": "STEERED",
            "user_stop": "USER_STOP",
            "user_retry": "USER_STOP",
        }.get(raw_reason, "RUNTIME_SHUTDOWN")
        if reason in {"USER_STOP", "STEERED"} and self._session_coordinator is not None:
            # /stop must release the durable fixed-session turn before the
            # outer request task can be cancelled. Otherwise cancellation
            # during request-local service cleanup can leave this row active
            # even though the HASHI Run is already durably stopped.
            for request_ref, accepted in tuple(
                self._canonical_active_turns.items()
            ):
                try:
                    self._close_interrupted_fixed_turn(
                        accepted,
                        request_id=str(request_ref).removeprefix(
                            "hashi-request:"
                        ),
                        fallback_reason=(
                            "HASHI /stop cancelled the active HER turn."
                            if reason == "USER_STOP"
                            else "HASHI /steer preserved the active HER turn "
                            "for continuation."
                        ),
                    )
                except HerFixedProtocolError as exc:
                    self.logger.warning(
                        "HERV3 fixed-turn interruption close failed: %s",
                        exc.code,
                    )
        active = tuple(self._active_runtimes.values())
        if active:
            await asyncio.gather(
                *(runtime.shutdown(reason=reason) for runtime in active),
                return_exceptions=True,
            )
        if self._learning is not None and getattr(self, "_owns_session_services", True):
            await self._learning.shutdown()

    async def handle_new_session(self) -> bool:
        # HASHI owns the explicit conversation/context-generation switch. Close
        # the old epoch durably, then clear the live binding so the next request
        # opens a new logical thread. Ordinary process replacement calls
        # ``shutdown`` instead and therefore retains the session.
        if self._session_id and self._session_coordinator is not None:
            self._session_coordinator.store.close_session(self._session_id)
        self._session_id = None
        return True
# HASHI-Fingerprint: hfp_096db0162453449c93b9e09131c90742
