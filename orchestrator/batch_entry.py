"""User-facing entry for the HERV3 asynchronous batch path.

The asynchronous path itself is `adapters.openrouter_batch` (PR #307): it owns
the provider client, the durable job store, submission claims, reconciliation
and result collection.  This module adds nothing to that machinery.  It is the
*user* side of it, and it exists so a person can submit a batch, ask about one
job id, and read the answers back without writing Python.

Three rules keep this layer honest:

* it never opens a second job store, client or credential path — every call
  reuses the Provider identity and credential the HERV3 manager already
  resolves.  A submission rides the realtime adapter's
  ``create_batch_service()``; a recorded job is read back through the manager's
  ``create_batch_service()``, because a ``:batch`` variant is refused by the
  realtime adapter by design and must stay refused;
* it never invents a state the service did not report.  ``submission_unconfirmed``
  is an unknown outcome, not a failure, so it keeps its own label instead of
  being folded into "failed";
* it never shows one party another party's work.  Every record carries the
  Agent and caller it belongs to and the Provider that paid for it, and lookups
  both filter on that ownership and query the Provider that is recorded on the
  job — not whichever Provider happens to be selected when the user asks.
"""

from __future__ import annotations

import contextlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from adapters.openrouter_batch import (
    BATCH_MODELS,
    BatchError,
    BatchJob,
    BatchJobNotFound,
    BatchJobStore,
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
    batch_store_root_from_global_config,
    is_batch_variant,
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
    credential_route: str | None = None


@dataclass(frozen=True)
class BatchResultPayload:
    """One ``/batch results`` answer: the record, its items and the artifact.

    ``artifact_error`` is empty when the whole record was written.  When the
    write failed the user is told so explicitly instead of being handed a
    preview that silently stands in for the full answer.
    """

    job: BatchJob
    note: str = ""
    items: list[dict[str, Any]] = field(default_factory=list)
    path: str = ""
    artifact_error: str = ""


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


def store_root(runtime: Any, *fallbacks: Any) -> Path:
    """The job directory this instance uses, resolved from a real config.

    One directory holds every Agent's jobs, so ownership is carried by the
    records themselves.  Resolving the path once, here, is what keeps the read
    side looking at the same store the Provider adapter writes to.
    """

    for source in (runtime, *fallbacks):
        if source is None:
            continue
        config = getattr(source, "global_config", None)
        if config is None:
            continue
        try:
            return batch_store_root_from_global_config(config)
        except BatchError:
            continue
    raise BatchEntryError("unavailable")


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


def _agent_name(runtime: Any) -> str:
    name = getattr(runtime, "name", None)
    if not name:
        name = getattr(getattr(runtime, "config", None), "name", None)
    return str(name or "").strip()


class BatchEntryService:
    """One command invocation's view of the batch service."""

    def __init__(self, runtime: Any, *, caller: str | None = None) -> None:
        self.runtime = runtime
        # The caller is the party the command speaks for, taken from the
        # command's trusted Session attribution rather than from a transport
        # address: Workbench hands every Session of one instance to the same
        # configured actor, so a chat id would merge two sessions into one
        # scope.  Two parties of one Agent must not read each other's batches,
        # so it is recorded and compared like the Agent name.  An empty caller
        # is not "everyone": it is "unattributable", and the service refuses.
        self.caller = str(caller or "").strip()

    # -- attribution ------------------------------------------------------

    @property
    def owner(self) -> str:
        return _agent_name(self.runtime)

    def _require_owner(self) -> str:
        """The Agent and party this command acts for, or the refusal that fits.

        Without a confirmed party there is nothing to scope a record to, so the
        write *and* the reads are closed instead of being served from a guess.
        """

        owner = self.owner
        if not owner or owner.casefold() == "unknown":
            raise BatchEntryError("no_owner")
        if not self.caller:
            raise BatchEntryError("no_caller")
        return owner

    def require_attribution(self) -> str:
        """Refuse early when this command has no confirmed party."""

        return self._require_owner()

    def visible(self, job: BatchJob) -> bool:
        """True only when this record demonstrably belongs to this caller.

        A record written before attribution existed has no owner; it is not
        shown to anyone rather than being shown to everybody.
        """

        recorded_owner = str(getattr(job, "owner", "") or "").strip()
        if not recorded_owner:
            return False
        if not self.owner or recorded_owner.casefold() != self.owner.casefold():
            return False
        return str(getattr(job, "caller", "") or "").strip() == self.caller

    # -- service lifecycle ------------------------------------------------

    def _injected(self) -> Any:
        return getattr(self.runtime, "injected_batch_service", None)

    def _store_root(self, backend: Any = None) -> Path:
        return store_root(
            self.runtime,
            backend,
            getattr(self.runtime, "backend_manager", None),
        )

    def store(self) -> Any:
        """The store every lookup goes through.

        The same directory the Provider adapter writes to, so a job submitted
        by a command is the job a later command reads.
        """

        injected = self._injected()
        if injected is not None:
            return injected.store
        return BatchJobStore(self._store_root())

    @contextlib.asynccontextmanager
    async def opened(self, *, need_model: bool = False, target: BatchTarget | None = None):
        """Yield ``(service, target)`` and release everything it created.

        ``target`` replays the Provider a job was submitted through, so a query
        or a retry never silently bills a different Provider than the one the
        work belongs to.

        ``runtime.injected_batch_service`` is the seam the tests use; production
        always builds the service from the running Provider, never from a
        second credential.
        """

        injected = self._injected()
        if injected is not None:
            yield injected, target or _current_target(self.runtime)
            return
        manager = getattr(self.runtime, "backend_manager", None)
        if manager is None:
            raise BatchEntryError("unavailable")
        chosen = target
        if chosen is None:
            chosen = _current_target(self.runtime)
        if chosen is None:
            raise BatchEntryError("no_target" if need_model else "unavailable")
        if (chosen.credential_route is not None or is_batch_variant(chosen.model)) and callable(
            getattr(manager, "create_batch_service", None)
        ):
            # A recorded job is read back under the ``:batch`` variant it was
            # admitted by.  Building that through the realtime adapter is what
            # used to fail: the adapter refuses a batch variant in its
            # constructor, and it must keep doing so, because the variant cannot
            # serve a live turn.  The batch service is therefore built from the
            # Provider's own identity and credential instead, and the adapter is
            # never constructed on this path at all.
            try:
                service = manager.create_batch_service(
                    chosen.provider,
                    target_model=chosen.model,
                    provider_id=chosen.provider_id,
                    credential_route=chosen.credential_route,
                    store_root=self._store_root(),
                )
            except BatchEntryError:
                raise
            except BatchError as error:
                raise BatchEntryError("no_key", chosen.provider) from error
            except Exception as error:
                raise BatchEntryError(
                    "provider_unavailable", f"{chosen.provider}|{error}"
                ) from error
            try:
                yield service, chosen
            finally:
                with contextlib.suppress(Exception):
                    await service.close()
            return
        backend = None
        service = None
        try:
            try:
                backend = _create_backend(manager, chosen)
            except BatchEntryError:
                raise
            except Exception as error:
                raise BatchEntryError(
                    "provider_unavailable", f"{chosen.provider}|{error}"
                ) from error
            factory = getattr(backend, "create_batch_service", None)
            if not callable(factory):
                raise BatchEntryError("provider_unsupported", chosen.provider)
            try:
                try:
                    service = factory(store_root=self._store_root(backend))
                except TypeError:
                    # An adapter that owns its store keeps working; the record
                    # still carries the Provider, so binding is unaffected.
                    service = factory()
            except BatchError as error:
                raise BatchEntryError("no_key", chosen.provider) from error
            yield service, chosen
        finally:
            if service is not None:
                with contextlib.suppress(Exception):
                    await service.close()
            if backend is not None:
                with contextlib.suppress(Exception):
                    await backend.shutdown()

    # -- policy -----------------------------------------------------------

    def _require_variant_allowed(
        self, spec: Any, target: BatchTarget | None
    ) -> None:
        """Refuse a batch variant the Agent/Provider policy did not open.

        The model that reaches the provider is the ``:batch`` variant from the
        batch catalogue, so that id — not the selected base model — is what the
        existing HERV3 policy has to accept.  Both entry points (a new
        submission and a retry) run this before anything is stored or sent.
        """

        variant = str(spec.batch_model_id)
        models = self._policy_models(target)
        if models is not None:
            if variant not in models:
                raise BatchEntryError(
                    "variant_not_allowed", f"{variant}|{', '.join(models) or '-'}"
                )
            return
        # No option list to read: fall back to the manager's own validation of
        # the Agent's current selection, which applies the same allowlist.
        manager = getattr(self.runtime, "backend_manager", None)
        policy = getattr(manager, "prepare_her_v3_model", None)
        if not callable(policy):
            return
        try:
            policy(variant)
        except Exception as error:
            raise BatchEntryError(
                "variant_not_allowed", f"{variant}|{error}"
            ) from error

    def _policy_models(self, target: BatchTarget | None) -> list[str] | None:
        """The models this Agent may send through ``target``'s Provider.

        ``None`` means the policy could not be read for that Provider, and the
        caller falls back to the manager's own validator instead of inventing
        an answer.
        """

        manager = getattr(self.runtime, "backend_manager", None)
        if manager is None or target is None:
            return None
        rows: list[Any] = []
        options = getattr(manager, "get_her_v3_provider_options", None)
        if callable(options):
            try:
                rows = list(options() or [])
            except Exception:
                rows = []
        wanted_id = str(target.provider_id or "").strip().casefold()
        engine = str(target.provider or "").strip().casefold()
        for row in rows:
            if not isinstance(row, dict):
                continue
            row_id = str(row.get("provider_id") or "").strip().casefold()
            if wanted_id:
                if row_id and row_id == wanted_id:
                    return [str(model) for model in (row.get("models") or [])]
                continue
            if str(row.get("engine") or "").strip().casefold() == engine:
                return [str(model) for model in (row.get("models") or [])]
        resolver = getattr(manager, "_her_v3_provider_option_for_target", None)
        if callable(resolver):
            try:
                option = resolver(target)
            except Exception:
                option = None
            if isinstance(option, dict):
                return [str(model) for model in (option.get("models") or [])]
        return None

    # -- jobs -------------------------------------------------------------

    @staticmethod
    def find(
        store: Any,
        token: str,
        *,
        visible: Callable[[BatchJob], bool] | None = None,
    ) -> BatchJob:
        """Resolve one job by full id or unambiguous prefix.

        ``visible`` is applied before an id is handed back *and* before
        ambiguity is decided, so an id that only collides with another party's
        jobs is "not found" rather than "ambiguous": neither a record nor its
        existence leaks.
        """

        text = str(token or "").strip()
        if not text:
            raise BatchEntryError("invalid_job")
        try:
            found = store.get(text)
        except BatchJobNotFound:
            found = None
        if found is not None:
            if visible is not None and not visible(found):
                raise BatchEntryError("not_found", text)
            return found
        matches = [job for job in store.list_jobs() if job.job_id.startswith(text)]
        if visible is not None:
            matches = [job for job in matches if visible(job)]
        if not matches:
            raise BatchEntryError("not_found", text)
        if len(matches) > 1:
            raise BatchEntryError("ambiguous", text)
        return matches[0]

    def lookup(self, store: Any, token: str) -> BatchJob:
        return self.find(store, token, visible=self.visible)

    def recent(self, store: Any, limit: int) -> list[BatchJob]:
        jobs = sorted(
            (job for job in store.list_jobs() if self.visible(job)),
            key=lambda job: str(job.created_at),
            reverse=True,
        )
        return jobs[: max(1, int(limit))]

    def total(self, store: Any) -> int:
        return len([job for job in store.list_jobs() if self.visible(job)])

    def _job_target(self, job: BatchJob) -> BatchTarget | None:
        """The Provider recorded on the job, never the current selection.

        The model presented to the Provider gate is the ``:batch`` variant the
        job was admitted under, not the base id stored on the record.  A card
        configuration that opens only the variant (leaving the base model
        unauthorized) is exactly what the batch entry exists for, and reading a
        finished job must not be refused for the id the adapter normalises away
        anyway: ``OpenRouterBatchClient.create_batch`` puts the base id on the
        wire.  A job can only exist because the variant was allowed at submit
        time, so this presents an id the Agent already holds.
        """

        provider = str(getattr(job, "provider", "") or "").strip()
        base_model = str(getattr(job, "base_model_id", "") or "").strip()
        if provider and base_model:
            try:
                model = resolve_batch_spec(base_model).batch_model_id
            except BatchModelNotSupported:
                # A record from a build that knew a model this one does not:
                # present what it stored rather than inventing a variant.
                model = base_model
            return BatchTarget(
                provider=provider,
                model=model,
                provider_id=str(getattr(job, "provider_id", "") or "").strip() or None,
                credential_route=job.credential_route,
            )
        # No Provider was recorded: only the injected test seam can produce
        # that for a record this caller owns.  Anything unattributable was
        # already refused by ``visible``.
        if not self.visible(job):
            raise BatchEntryError("owner_unknown", str(getattr(job, "job_id", "")))
        return _current_target(self.runtime)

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
        owner = self._require_owner()
        requested = str(model or "").strip()
        explicit = bool(requested)
        if not explicit:
            # Only the default needs a selected target; an explicit model is
            # enough on its own.
            requested = str(getattr(_require_target(self.runtime), "model", "") or "").strip()
        base_model = resolve_model_id(requested)
        async with self.opened(need_model=not explicit) as (service, target):
            spec = resolve_batch_spec(base_model)
            # The Agent/Provider policy decides what this Agent may send.  It
            # runs before the record is written and before any HTTP call.
            self._require_variant_allowed(spec, target)
            # Resolve the tier before any HTTP call: an unpublished tier is a
            # local typo, not a provider failure.
            try:
                messages = [{"role": "user", "content": text}]
                job, created = service.prepare(
                    messages,
                    model=base_model,
                    reasoning_effort=effort,
                    owner=owner,
                    caller=self.caller,
                    provider=str(getattr(target, "provider", "") or ""),
                    provider_id=str(getattr(target, "provider_id", "") or ""),
                )
            except BatchReasoningEffortError as error:
                raise BatchEntryError("effort", str(error)) from error
            except BatchModelNotSupported as error:  # pragma: no cover - pre-checked
                raise BatchEntryError("model_unsupported", str(error)) from error
            if not self.visible(job):
                # A deduplicated record that does not belong to this caller is
                # not handed over; the identity already scopes the key, so this
                # only guards records written by an older build.
                raise BatchEntryError("not_found", str(job.job_id))
            if not created and job.credential_route != getattr(service, "credential_route", ""):
                # Keep the existing submission key. Resuming an existing job
                # (including an unknown outcome) must use its original account.
                async with self.opened(target=self._job_target(job)) as (original, _target):
                    return await self._submit_prepared(original, job)
            return await self._submit_prepared(service, job)

    @staticmethod
    async def _submit_prepared(service: Any, job: BatchJob) -> tuple[BatchJob, str]:
        try:
            return await service.submit_job(job.job_id), ""
        except BatchSubmissionUnconfirmed:
            # Return the only handle that can be used to reconcile the outcome.
            return service.store.get(job.job_id), "unconfirmed"

    async def retry(self, token: str) -> tuple[BatchJob, str]:
        self._require_owner()
        job = self.lookup(self.store(), token)
        if not job.retryable:
            raise BatchEntryError("not_retryable", f"{job.job_id}|{job.state}")
        target = self._job_target(job)
        spec = resolve_batch_spec(job.base_model_id)
        # A retry is a submission too: the same policy has to accept it, and it
        # has to be sent to the Provider the job was recorded against.
        async with self.opened(target=target) as (service, _target):
            self._require_variant_allowed(spec, target)
            current = self.lookup(service.store, token)
            if not current.retryable:
                raise BatchEntryError("not_retryable", f"{current.job_id}|{current.state}")
            return await self._submit_prepared(service, current)

    # -- status / results -------------------------------------------------

    async def refresh(self, token: str) -> tuple[BatchJob, str]:
        """Refresh one job from the provider; never hide a failed refresh."""

        self._require_owner()
        job = self.lookup(self.store(), token)
        target = self._job_target(job)
        async with self.opened(target=target) as (service, _target):
            current = self.lookup(service.store, token)
            try:
                return await service.refresh(current.job_id), ""
            except (BatchRequestRejected, BatchOutcomeUnknown) as error:
                # The record on disk is still the truth we have; report it and
                # say why it could not be refreshed.
                return service.store.get(current.job_id), str(error)

    async def results(self, token: str) -> BatchResultPayload:
        """Return the job, its refresh note, every item and the artifact."""

        self._require_owner()
        job = self.lookup(self.store(), token)
        target = self._job_target(job)
        async with self.opened(target=target) as (service, _target):
            current = self.lookup(service.store, token)
            note = ""
            try:
                current = await service.refresh(current.job_id)
            except (BatchRequestRejected, BatchOutcomeUnknown) as error:
                current = service.store.get(current.job_id)
                note = str(error)
            path, artifact_error = self._write_artifact(service.store, current)
            return BatchResultPayload(
                job=current,
                note=note,
                items=list(current.results),
                path=path,
                artifact_error=artifact_error,
            )

    @staticmethod
    def _write_artifact(store: Any, job: BatchJob) -> tuple[str, str]:
        """Persist the whole job record and report a write failure.

        The file is a convenience, not the delivery: when it cannot be written
        the caller is told, and the answer itself still reaches the user.
        """

        root = Path(getattr(store, "root", Path(".")))
        target = root / "results" / f"{job.job_id}.json"
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(
                json.dumps(job.to_dict(), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except OSError as error:
            return "", f"{type(error).__name__}: {error}"
        return str(target), ""


def result_text(item: dict[str, Any]) -> str:
    """The complete answer text of one result item."""

    return str(item.get("text") or "")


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
    "BatchResultPayload",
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
    "store_root",
    "user_state",
]
# HASHI-Fingerprint: hfp_5ffa4c09863a4a14b93bec849ddbde31
