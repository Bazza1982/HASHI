"""User-facing entry for the HERV3 asynchronous batch path.

The asynchronous path itself is `adapters.openrouter_batch` (PR #307): it owns
the provider client, the durable job store, submission claims, reconciliation
and result collection.  This module adds nothing to that machinery.  It is the
*user* side of it, and it exists so a person can submit a batch, ask about one
job id, and read the answers back without writing Python.

Two rules keep this layer honest:

* it never opens a second job store, client or credential path — every call
  goes through ``OpenRouterAdapter.create_batch_service()``, which reuses the
  Provider credential the realtime adapter already resolved;
* it never invents a state the service did not report.  ``submission_unconfirmed``
  is an unknown outcome, not a failure, so it keeps its own label instead of
  being folded into "failed".
"""

from __future__ import annotations

import contextlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from adapters.openrouter_batch import (
    BATCH_MODELS,
    BatchError,
    BatchJob,
    BatchJobNotFound,
    BatchModelNotSupported,
    BatchOutcomeUnknown,
    BatchReasoningEffortError,
    BatchRequestRejected,
    BatchSubmissionUnconfirmed,
    JOB_STATE_ACCEPTED,
    JOB_STATE_CANCELLED,
    JOB_STATE_COMPLETED,
    JOB_STATE_COMPLETED_WITH_ERRORS,
    JOB_STATE_EXPIRED,
    JOB_STATE_FAILED,
    JOB_STATE_PREPARED,
    JOB_STATE_PROCESSING,
    JOB_STATE_SUBMITTING,
    JOB_STATE_UNCONFIRMED,
    OpenRouterBatchService,
    base_model_id,
    resolve_batch_spec,
)

#: User-visible buckets.  The card asks for four (queued / running / completed /
#: failed); ``unconfirmed`` is a fifth because an unknown submission outcome is
#: neither of them and saying otherwise would be a lie.
STATE_QUEUED = "queued"
STATE_RUNNING = "running"
STATE_COMPLETED = "completed"
STATE_FAILED = "failed"
STATE_UNCONFIRMED = "unconfirmed"

_STATE_BUCKETS: dict[str, str] = {
    JOB_STATE_PREPARED: STATE_QUEUED,
    JOB_STATE_SUBMITTING: STATE_QUEUED,
    JOB_STATE_ACCEPTED: STATE_QUEUED,
    JOB_STATE_PROCESSING: STATE_RUNNING,
    JOB_STATE_COMPLETED: STATE_COMPLETED,
    JOB_STATE_COMPLETED_WITH_ERRORS: STATE_COMPLETED,
    JOB_STATE_FAILED: STATE_FAILED,
    JOB_STATE_EXPIRED: STATE_FAILED,
    JOB_STATE_CANCELLED: STATE_FAILED,
    JOB_STATE_UNCONFIRMED: STATE_UNCONFIRMED,
}

#: Text kept per result item in the chat reply.  The whole record is written to
#: a file, so nothing is lost by trimming the message.
RESULT_TEXT_PREVIEW = 1200


class BatchEntryError(Exception):
    """A user-facing refusal with its own message key."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(detail or code)


def user_state(job: BatchJob) -> str:
    """Map the service's job state onto the four user-visible buckets."""

    return _STATE_BUCKETS.get(str(job.state), STATE_RUNNING)


def is_partial(job: BatchJob) -> bool:
    return str(job.state) == JOB_STATE_COMPLETED_WITH_ERRORS


@dataclass(frozen=True)
class BatchTarget:
    """The Provider/model pair a submission runs through."""

    provider: str
    model: str
    provider_id: str | None = None


def catalogue() -> list[dict[str, Any]]:
    """Every batch-capable model this build knows, in id order."""

    models = []
    for spec in sorted(BATCH_MODELS.values(), key=lambda item: item.base_model_id):
        models.append(
            {
                "base_model_id": spec.base_model_id,
                "batch_model_id": spec.batch_model_id,
                "reasoning_efforts": list(spec.reasoning_efforts),
                "default_reasoning_effort": spec.default_reasoning_effort,
                "reasoning_required": spec.reasoning_required,
            }
        )
    return models


def known_model_ids() -> list[str]:
    return [item["base_model_id"] for item in catalogue()]


def resolve_model_id(model: str) -> str:
    """Normalise a base or ``:batch`` id, refusing anything else locally."""

    text = str(model or "").strip()
    if not text:
        raise BatchEntryError("no_target")
    try:
        spec = resolve_batch_spec(text)
    except BatchModelNotSupported as error:
        raise BatchEntryError(
            "model_unsupported",
            f"{text}|{', '.join(known_model_ids())}",
        ) from error
    return spec.base_model_id


def _current_target(runtime: Any) -> BatchTarget | None:
    """The model the user has selected in HERV3, when it can serve a batch."""

    manager = getattr(runtime, "backend_manager", None)
    getter = getattr(manager, "get_her_v3_target", None)
    if not callable(getter):
        return None
    try:
        target = getter()
    except Exception:
        return None
    provider = str(getattr(target, "provider", "") or "").strip()
    model = str(getattr(target, "model", "") or "").strip()
    if not provider or not model:
        return None
    return BatchTarget(
        provider=provider,
        model=model,
        provider_id=str(getattr(target, "provider_id", "") or "").strip() or None,
    )


def _require_target(runtime: Any) -> BatchTarget:
    """The selected target, or the refusal that actually applies.

    "This Agent has no Provider at all" and "no batch-capable model is
    selected" are different problems with different fixes, so they keep
    different messages.
    """

    target = _current_target(runtime)
    if target is not None:
        return target
    if getattr(runtime, "backend_manager", None) is None and getattr(
        runtime, "injected_batch_service", None
    ) is None:
        raise BatchEntryError("unavailable")
    raise BatchEntryError("no_target")


def _create_backend(manager: Any, target: BatchTarget) -> Any:
    """Build the Provider the batch will bill, through the HERV3 gate.

    Level 2 keeps its qualified-provider requirement: a batch submission is
    outbound content like any other, so it must not take a quieter path to the
    provider than a realtime turn does.
    """

    if int(getattr(manager, "privacy_level", 1)) == 2:
        create = getattr(manager, "create_herv3_provider_backend", None)
        if not callable(create):
            raise BatchEntryError("privacy_gate_unavailable")
    else:
        create = getattr(manager, "create_ephemeral_backend", None)
        if not callable(create):
            raise BatchEntryError("unavailable")
    return create(target.provider, target_model=target.model, provider_id=target.provider_id)


class BatchEntryService:
    """One command invocation's view of the batch service."""

    def __init__(self, runtime: Any) -> None:
        self.runtime = runtime
        self._closed = False

    # -- service lifecycle ------------------------------------------------

    @contextlib.asynccontextmanager
    async def opened(self, *, need_model: bool = False):
        """Yield ``(service, target)`` and release everything it created.

        ``runtime.injected_batch_service`` is the seam the tests use; production
        always builds the service from the running Provider, never from a
        second credential.
        """

        injected = getattr(self.runtime, "injected_batch_service", None)
        if injected is not None:
            yield injected, _current_target(self.runtime)
            return
        manager = getattr(self.runtime, "backend_manager", None)
        if manager is None:
            raise BatchEntryError("unavailable")
        target = _current_target(self.runtime)
        if target is None:
            if need_model:
                raise BatchEntryError("no_target")
            raise BatchEntryError("unavailable")
        backend = None
        service = None
        try:
            backend = _create_backend(manager, target)
            factory = getattr(backend, "create_batch_service", None)
            if not callable(factory):
                raise BatchEntryError("provider_unsupported", target.provider)
            try:
                service = factory()
            except BatchError as error:
                raise BatchEntryError("no_key", target.provider) from error
            yield service, target
        finally:
            if service is not None:
                with contextlib.suppress(Exception):
                    await service.close()
            if backend is not None:
                with contextlib.suppress(Exception):
                    await backend.shutdown()

    # -- jobs -------------------------------------------------------------

    @staticmethod
    def find(service: OpenRouterBatchService, token: str) -> BatchJob:
        """Resolve one job by full id or unambiguous prefix."""

        text = str(token or "").strip()
        if not text:
            raise BatchEntryError("invalid_job")
        try:
            return service.store.get(text)
        except BatchJobNotFound:
            pass
        matches = [
            job for job in service.store.list_jobs() if job.job_id.startswith(text)
        ]
        if not matches:
            raise BatchEntryError("not_found", text)
        if len(matches) > 1:
            raise BatchEntryError("ambiguous", text)
        return matches[0]

    @staticmethod
    def recent(service: OpenRouterBatchService, limit: int) -> list[BatchJob]:
        jobs = sorted(
            service.store.list_jobs(), key=lambda job: str(job.created_at), reverse=True
        )
        return jobs[: max(1, int(limit))]

    @staticmethod
    def total(service: OpenRouterBatchService) -> int:
        return len(service.store.list_jobs())

    # -- submit -----------------------------------------------------------

    async def submit(
        self,
        prompt: str,
        *,
        model: str | None = None,
        effort: str | None = None,
    ) -> tuple[BatchJob, str]:
        """Submit one prompt and come back with a trackable job id.

        Returns the stored job and a note key (``""`` when the provider
        confirmed the submission).
        """

        text = str(prompt or "").strip()
        if not text:
            raise BatchEntryError("invalid_prompt")
        requested = str(model or "").strip()
        if not requested:
            # Only the default needs a selected target; an explicit model is
            # enough on its own.
            requested = str(getattr(_require_target(self.runtime), "model", "") or "").strip()
        base_model = resolve_model_id(requested)
        async with self.opened(need_model=True) as (service, target):
            del target
            # Resolve the tier before any HTTP call: an unpublished tier is a
            # local typo, not a provider failure.
            try:
                messages = [{"role": "user", "content": text}]
                job, _created = service.prepare(
                    messages, model=base_model, reasoning_effort=effort
                )
            except BatchReasoningEffortError as error:
                raise BatchEntryError("effort", str(error)) from error
            except BatchModelNotSupported as error:  # pragma: no cover - pre-checked
                raise BatchEntryError("model_unsupported", str(error)) from error
            note = ""
            try:
                job = await service.submit_job(job.job_id)
            except BatchSubmissionUnconfirmed:
                # The provider outcome is unknown.  The job id still exists and
                # must reach the user: it is the only handle to the parked job.
                job = service.store.get(job.job_id)
                note = "unconfirmed"
            return job, note

    async def retry(self, token: str) -> tuple[BatchJob, str]:
        async with self.opened(need_model=True) as (service, _target):
            job = self.find(service, token)
            if not job.retryable:
                raise BatchEntryError("not_retryable", f"{job.job_id}|{job.state}")
            note = ""
            try:
                job = await service.submit_job(job.job_id)
            except BatchSubmissionUnconfirmed:
                job = service.store.get(job.job_id)
                note = "unconfirmed"
            return job, note

    # -- status / results -------------------------------------------------

    async def refresh(self, token: str) -> tuple[BatchJob, str]:
        """Refresh one job from the provider; never hide a failed refresh."""

        async with self.opened() as (service, _target):
            job = self.find(service, token)
            try:
                return await service.refresh(job.job_id), ""
            except (BatchRequestRejected, BatchOutcomeUnknown) as error:
                # The record on disk is still the truth we have; report it and
                # say why it could not be refreshed.
                return service.store.get(job.job_id), str(error)

    async def results(self, token: str) -> tuple[BatchJob, str, list[dict], str]:
        """Return the job, its refresh note, its item summaries and the file."""

        async with self.opened() as (service, _target):
            job = self.find(service, token)
            note = ""
            try:
                job = await service.refresh(job.job_id)
            except (BatchRequestRejected, BatchOutcomeUnknown) as error:
                job = service.store.get(job.job_id)
                note = str(error)
            path = self._write_artifact(service, job)
            return job, note, list(job.results), path

    @staticmethod
    def _write_artifact(service: OpenRouterBatchService, job: BatchJob) -> str:
        """Persist the whole job record next to the store and return its path."""

        root = Path(getattr(service.store, "root", Path(".")))
        target = root / "results" / f"{job.job_id}.json"
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(
                json.dumps(job.to_dict(), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except OSError:
            return ""
        return str(target)


def result_text(item: dict[str, Any]) -> str:
    """The answer text of one result item, bounded for a chat message."""

    text = str(item.get("text") or "")
    if len(text) <= RESULT_TEXT_PREVIEW:
        return text
    return text[:RESULT_TEXT_PREVIEW].rstrip() + "..."


def result_error(item: dict[str, Any]) -> str:
    error = item.get("error")
    if isinstance(error, dict):
        return str(error.get("message") or error.get("code") or "")
    if error:
        return str(error)
    return ""


__all__ = [
    "BATCH_MODELS",
    "BatchEntryError",
    "BatchEntryService",
    "BatchTarget",
    "STATE_COMPLETED",
    "STATE_FAILED",
    "STATE_QUEUED",
    "STATE_RUNNING",
    "STATE_UNCONFIRMED",
    "base_model_id",
    "catalogue",
    "is_partial",
    "known_model_ids",
    "resolve_model_id",
    "result_error",
    "result_text",
    "user_state",
]
# HASHI-Fingerprint: hfp_5ffa4c09863a4a14b93bec849ddbde31
