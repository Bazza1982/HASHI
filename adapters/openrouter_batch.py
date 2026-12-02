"""OpenRouter asynchronous Batch API path for HERV3.

Realtime conversation stays on Chat Completions.  This module owns the separate
``/api/v1/batches`` path:

* the batch-capable catalogue (base model id -> ``:batch`` variant, reasoning
  tiers, defaults and whether reasoning is mandatory);
* request assembly that always submits the **base** model id and lets the
  Batch API pick the ``:batch`` variant;
* a durable job store so a submission is never repeated by accident;
* submission, reconciliation, polling and per-item result inspection.

Two hard rules are enforced here rather than by convention:

1. A ``:batch`` variant is never eligible for the realtime path
   (``assert_realtime_model_allowed``); the adapter calls it on construction and
   on every payload build.
2. A submission whose outcome is unknown is never silently re-sent.  The job is
   parked in ``submission_unconfirmed`` and may only be resolved by
   reconciling against the provider's batch list (or by an explicit operator
   release).  Resubmitting an unknown outcome risks billing the same work
   twice.

Job states::

    prepared -> submitting -> accepted -> processing -> completed
                                                  \\-> completed_with_errors
         |          |            |             |-> failed
         |          |            |             |-> expired
         |          |            |             \\-> cancelled
         |          |            \\-> failed (definite rejection, safe to retry)
         |          \\-> submission_unconfirmed (outcome unknown, do NOT retry)
         \\-> failed:no_attempt (rejected before any HTTP attempt)
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import socket
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, Sequence
from uuid import uuid4

import httpx


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class BatchError(RuntimeError):
    """Base class for batch-path failures."""


class BatchModelNotSupported(BatchError):
    """The model is not in the batch-capable catalogue."""


class BatchReasoningEffortError(BatchError, ValueError):
    """The requested reasoning effort is not published for this model."""


class RealtimeBatchModelError(BatchError, ValueError):
    """A batch-only variant was offered to the realtime Chat Completions path."""


class BatchRequestRejected(BatchError):
    """The provider answered with a definite rejection (4xx)."""

    def __init__(self, status_code: int, body: Any):
        self.status_code = status_code
        self.body = body
        super().__init__(f"provider rejected the batch request (HTTP {status_code})")


class BatchOutcomeUnknown(BatchError):
    """The submission may or may not have been accepted (transport/5xx)."""


class BatchSubmissionUnconfirmed(BatchError):
    """A previous submission outcome is unknown; retrying could double-bill."""


class BatchResultsNotReady(BatchError):
    """The provider answered the result read with 409: keep polling."""


class BatchJobNotFound(BatchError):
    """No such job in the local store."""


# ---------------------------------------------------------------------------
# Catalogue
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BatchModelSpec:
    """One batch-capable model family."""

    base_model_id: str
    batch_model_id: str
    reasoning_efforts: tuple[str, ...]
    default_reasoning_effort: str | None
    reasoning_required: bool

    def normalise_effort(self, effort: Any) -> str | None:
        """Return a validated effort, defaulting when none was supplied."""

        raw = "" if effort is None else str(effort).strip().casefold()
        if not raw:
            return self.default_reasoning_effort
        if raw not in self.reasoning_efforts:
            raise BatchReasoningEffortError(
                f"{self.base_model_id} publishes reasoning efforts "
                f"{', '.join(self.reasoning_efforts)}; got {effort!r}"
            )
        # ``reasoning_required`` models publish no "none" tier, so every
        # published tier keeps reasoning enabled; no tier can disable it.
        return raw


BATCH_MODELS: dict[str, BatchModelSpec] = {
    "deepseek/deepseek-v4.1-flash-1017": BatchModelSpec(
        base_model_id="deepseek/deepseek-v4.1-flash-1017",
        batch_model_id="deepseek/deepseek-v4.1-flash-1017:batch",
        reasoning_efforts=("none", "low", "high", "max"),
        default_reasoning_effort="high",
        reasoning_required=False,
    ),
    "google/gemini-4-neon": BatchModelSpec(
        base_model_id="google/gemini-4-neon",
        batch_model_id="google/gemini-4-neon:batch",
        reasoning_efforts=("low", "medium", "high", "xhigh"),
        default_reasoning_effort="medium",
        reasoning_required=True,
    ),
}

BATCH_VARIANT_SUFFIX = ":batch"

#: The completion route a batch drives; the provider requires it on the outer
#: batch envelope (the per-request ``model`` does not replace it).
BATCH_ENDPOINT = "/v1/chat/completions"

#: Upper bound on result pages read for one batch, so a provider that keeps
#: handing out cursors cannot loop forever.
_MAX_RESULT_PAGES = 200

#: A submission claimed by another instance stops being "live" after this.
_CLAIM_STALE_SECONDS = 900.0


def _model_text(model: Any) -> str:
    return str(model or "").strip()


def is_batch_variant(model: Any) -> bool:
    """True when the id names the asynchronous ``:batch`` variant."""

    return _model_text(model).casefold().endswith(BATCH_VARIANT_SUFFIX)


def base_model_id(model: Any) -> str:
    """Strip a ``:batch`` suffix so the submitted id is always the base id."""

    text = _model_text(model)
    if text.casefold().endswith(BATCH_VARIANT_SUFFIX):
        return text[: -len(BATCH_VARIANT_SUFFIX)]
    return text


def resolve_batch_spec(model: Any) -> BatchModelSpec:
    """Resolve a base id or a ``:batch`` id to its catalogue entry."""

    base = base_model_id(model)
    spec = BATCH_MODELS.get(base.casefold())
    if spec is None:
        known = ", ".join(sorted(spec.base_model_id for spec in BATCH_MODELS.values()))
        raise BatchModelNotSupported(
            f"{model!r} is not batch-capable; known batch models: {known}"
        )
    return spec


def assert_realtime_model_allowed(model: Any) -> None:
    """Reject batch-only variants on the realtime Chat Completions path."""

    if is_batch_variant(model):
        raise RealtimeBatchModelError(
            f"{model!r} is the asynchronous batch variant and cannot serve "
            "realtime chat; use the base model id for Chat Completions and "
            "OpenRouterBatchService for /api/v1/batches"
        )


def reasoning_payload(spec: BatchModelSpec, effort: Any) -> dict[str, Any]:
    """Reasoning object for one batch request body."""

    resolved = spec.normalise_effort(effort)
    if resolved is None:
        # Only reachable for a model without a default; keep the provider
        # default rather than inventing a tier.
        return {}
    if resolved in {"none", "off", "disabled"}:
        return {"enabled": False}
    return {"enabled": True, "effort": resolved, "exclude": False}


# ---------------------------------------------------------------------------
# Requests
# ---------------------------------------------------------------------------


def build_batch_item(
    messages: Sequence[Mapping[str, Any]],
    *,
    model: Any,
    reasoning_effort: Any = None,
    custom_id: str | None = None,
    max_tokens: int | None = None,
    temperature: float | None = None,
    response_format: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build one ``requests[]`` entry for ``POST /batches``."""

    spec = resolve_batch_spec(model)
    body: dict[str, Any] = {
        "model": spec.base_model_id,
        "messages": [dict(message) for message in messages],
    }
    reasoning = reasoning_payload(spec, reasoning_effort)
    if reasoning:
        body["reasoning"] = reasoning
    if max_tokens is not None:
        body["max_tokens"] = int(max_tokens)
    if temperature is not None:
        body["temperature"] = float(temperature)
    if response_format is not None:
        body["response_format"] = dict(response_format)
    # A placeholder only: this id identifies an item inside one batch, not the
    # submission it belongs to.  The service replaces it with a namespaced id
    # (see ``submission_item_id``) because a bare ``item-1`` is shared by every
    # batch and therefore proves nothing about ownership.
    return {
        "custom_id": custom_id or "item-1",
        "body": body,
    }


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def idempotency_key(
    items: Sequence[Mapping[str, Any]], *, base_model: str, scope: str = ""
) -> str:
    """Deterministic identity of one intended batch submission.

    ``scope`` names the party and the Provider the work belongs to.  Two
    parties submitting the same content must not be folded into one record, and
    neither may the same party's content when it is sent through a different
    Provider: the scope is part of the identity, not merely a field.  A shared
    store still deduplicates exactly one party's repeated submission through
    one Provider, and nothing else.

    An empty scope keeps the original identity byte for byte, so a caller that
    does not name a party (the low-level adapter entry) deduplicates against
    the records it wrote before scopes existed instead of duplicating them.
    """

    digest = hashlib.sha256()
    digest.update(base_model.casefold().encode("utf-8"))
    digest.update(b"\0")
    text = str(scope or "")
    if text:
        digest.update(text.casefold().encode("utf-8"))
        digest.update(b"\0")
    digest.update(_canonical(list(items)).encode("utf-8"))
    return "batch-" + digest.hexdigest()


def submission_identity(
    items: Sequence[Mapping[str, Any]], *, base_model: str, scope: str = ""
) -> str:
    """Content identity of one intended submission, ignoring wire item ids.

    The wire ids are derived from this value, so they must not take part in it.
    """

    stripped = [
        {key: value for key, value in dict(item).items() if key != "custom_id"}
        for item in items
    ]
    return idempotency_key(stripped, base_model=base_model, scope=scope)


ITEM_ID_PREFIX = "hashi-"


def submission_item_id(identity: str, *, index: int, label: str | None = None) -> str:
    """A custom id that belongs to exactly one intended submission.

    The provider echoes ``custom_id`` back on a batch record, so it is the only
    correlation evidence available.  Namespacing it with the submission
    identity is what turns "some batch used item-1" into "this is *our* batch".
    A caller-supplied label is kept as a readable suffix.
    """

    short = identity[6:22] if identity.startswith("batch-") else identity[:16]
    item_id = f"{ITEM_ID_PREFIX}{short}-{int(index)}"
    if label:
        cleaned = "".join(
            character if character.isalnum() or character in "-_." else "_"
            for character in str(label)
        )[:48]
        if cleaned:
            return f"{item_id}-{cleaned}"
    return item_id


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# Durable job store
# ---------------------------------------------------------------------------


JOB_STATE_PREPARED = "prepared"
JOB_STATE_SUBMITTING = "submitting"
JOB_STATE_UNCONFIRMED = "submission_unconfirmed"
JOB_STATE_ACCEPTED = "accepted"
JOB_STATE_PROCESSING = "processing"
JOB_STATE_COMPLETED = "completed"
JOB_STATE_COMPLETED_WITH_ERRORS = "completed_with_errors"
JOB_STATE_FAILED = "failed"
JOB_STATE_EXPIRED = "expired"
JOB_STATE_CANCELLED = "cancelled"

TERMINAL_STATES = frozenset(
    {
        JOB_STATE_COMPLETED,
        JOB_STATE_COMPLETED_WITH_ERRORS,
        JOB_STATE_FAILED,
        JOB_STATE_EXPIRED,
        JOB_STATE_CANCELLED,
    }
)

_TRANSIENT_STATES = frozenset({JOB_STATE_ACCEPTED, JOB_STATE_PROCESSING})

# A job reaches a success state only after every submitted custom_id has a
# result for a confirmed batch, so it describes a fact that cannot un-happen.
_SUCCESS_STATES = frozenset({JOB_STATE_COMPLETED, JOB_STATE_COMPLETED_WITH_ERRORS})
_FAILURE_STATES = frozenset({JOB_STATE_FAILED, JOB_STATE_EXPIRED, JOB_STATE_CANCELLED})

# Result-page statuses that mean "ask again later", not "this job failed":
# 429 is the provider throttling the read, 408 is its own read timeout.
_RESULT_READ_RETRYABLE_STATUSES = frozenset({408, 429})

# How far one job has travelled.  Writes may move it forward; a late answer
# that raced a newer one may never move it back past this order.
_STATE_ORDER = {
    JOB_STATE_PREPARED: 0,
    JOB_STATE_SUBMITTING: 1,
    JOB_STATE_UNCONFIRMED: 1,
    JOB_STATE_ACCEPTED: 2,
    JOB_STATE_PROCESSING: 3,
    JOB_STATE_COMPLETED: 4,
    JOB_STATE_COMPLETED_WITH_ERRORS: 4,
    JOB_STATE_FAILED: 4,
    JOB_STATE_EXPIRED: 4,
    JOB_STATE_CANCELLED: 4,
}


@dataclass
class BatchJob:
    job_id: str
    idempotency_key: str
    base_model_id: str
    reasoning_effort: str | None
    items: list[dict[str, Any]] = field(default_factory=list)
    state: str = JOB_STATE_PREPARED
    batch_id: str | None = None
    provider_status: str | None = None
    attempts: int = 0
    created_at: str = field(default_factory=_now)
    updated_at: str = field(default_factory=_now)
    submitted_at: str | None = None
    completed_at: str | None = None
    last_http_status: int | None = None
    # True only when the failure happened before the provider could accept the
    # batch (definite 4xx or a pre-attempt refusal).  Terminal-but-retryable
    # jobs may be sent again; an unknown outcome never sets this flag.
    retryable: bool = False
    error: str | None = None
    results: list[dict[str, Any]] = field(default_factory=list)
    result_counts: dict[str, int] = field(default_factory=dict)
    raw_status: dict[str, Any] = field(default_factory=dict)
    # Identifies the service instance that owns the current submission attempt
    # (``host:pid:token``).  A stored claim from another instance means that
    # instance may still be talking to the provider; the claim is only taken
    # over once it is stale.
    claim_owner: str | None = None
    # Who the work belongs to, and which Provider paid for it.  One store is
    # shared by every Agent on the instance, so these fields — not the job id —
    # are what decides who may see a record.  An empty ``owner`` means the
    # record predates attribution and is visible to nobody.
    owner: str = ""
    caller: str = ""
    provider: str = ""
    provider_id: str = ""
    credential_route: str = ""

    @property
    def is_terminal(self) -> bool:
        return self.state in TERMINAL_STATES

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "idempotency_key": self.idempotency_key,
            "base_model_id": self.base_model_id,
            "reasoning_effort": self.reasoning_effort,
            "items": self.items,
            "state": self.state,
            "batch_id": self.batch_id,
            "provider_status": self.provider_status,
            "attempts": self.attempts,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "submitted_at": self.submitted_at,
            "completed_at": self.completed_at,
            "last_http_status": self.last_http_status,
            "retryable": self.retryable,
            "error": self.error,
            "results": self.results,
            "result_counts": self.result_counts,
            "raw_status": self.raw_status,
            "claim_owner": self.claim_owner,
            "owner": self.owner,
            "caller": self.caller,
            "provider": self.provider,
            "provider_id": self.provider_id,
            "credential_route": self.credential_route,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "BatchJob":
        return cls(
            job_id=str(data["job_id"]),
            idempotency_key=str(data.get("idempotency_key") or ""),
            base_model_id=str(data.get("base_model_id") or ""),
            reasoning_effort=data.get("reasoning_effort"),
            items=list(data.get("items") or []),
            state=str(data.get("state") or JOB_STATE_PREPARED),
            batch_id=data.get("batch_id"),
            provider_status=data.get("provider_status"),
            attempts=int(data.get("attempts") or 0),
            created_at=str(data.get("created_at") or _now()),
            updated_at=str(data.get("updated_at") or _now()),
            submitted_at=data.get("submitted_at"),
            completed_at=data.get("completed_at"),
            last_http_status=data.get("last_http_status"),
            retryable=bool(data.get("retryable")),
            error=data.get("error"),
            results=list(data.get("results") or []),
            result_counts=dict(data.get("result_counts") or {}),
            raw_status=dict(data.get("raw_status") or {}),
            claim_owner=data.get("claim_owner"),
            owner=str(data.get("owner") or ""),
            caller=str(data.get("caller") or ""),
            provider=str(data.get("provider") or ""),
            provider_id=str(data.get("provider_id") or ""),
            credential_route=str(data.get("credential_route") or ""),
        )


def _settled_success(job: BatchJob) -> bool:
    """True only when a success state carries a verified result for every item.

    ``completed`` on its own proves nothing: a provider status (or an older
    build that adopted one) can say the batch finished while not a single
    result has been read.  That record is not a finished job, so it must stay
    healable instead of being protected as a settled fact.
    """

    if job.state not in _SUCCESS_STATES:
        return False
    expected = [str(item.get("custom_id") or "") for item in job.items]
    expected = [custom for custom in expected if custom]
    if not expected:
        return False
    observed = {str(result.get("custom_id") or "") for result in job.results}
    return all(custom in observed for custom in expected)


def _merge_jobs(current: BatchJob, incoming: BatchJob) -> BatchJob:
    """Fold a possibly stale snapshot into the record already on disk.

    Polling, reconciliation and recovery all read a job, talk to the provider,
    then write the answer back.  Two instances doing that on one job can finish
    out of order, so the later write is a merge and not an overwrite: a
    confirmed batch id, a terminal state, and results that were already
    collected are never undone by an answer that describes an older moment.
    """

    merged = BatchJob.from_dict(incoming.to_dict())
    if current.batch_id:
        # A confirmed batch id is the one fact that must never drift.
        merged.batch_id = current.batch_id
    # A write that calls the job finished without holding the results has not
    # finished anything: normalise it back to "still being read" before ranks
    # are compared, so neither an old record nor a racing builder can settle a
    # job that never read a result.
    if merged.state in _SUCCESS_STATES and not _settled_success(merged):
        merged.state = JOB_STATE_PROCESSING
        merged.completed_at = None
        if not merged.error:
            merged.error = "results not verified yet; continuing to read"
    current_unverified_success = (
        current.state in _SUCCESS_STATES and not _settled_success(current)
    )
    current_rank = _STATE_ORDER.get(current.state, 0)
    incoming_rank = _STATE_ORDER.get(merged.state, 0)
    settled_success = current.state in _SUCCESS_STATES and not current_unverified_success
    # A stored success is final: the whole result set was read for a confirmed
    # batch, and a finished batch does not un-finish.  A read that lost a race
    # (a 429 or a timeout on the result page) or a status snapshot from an
    # earlier moment may therefore not relabel it as failed, and may not
    # replace a fuller result set with a shorter one.
    late_failure = settled_success and merged.state in _FAILURE_STATES
    thinner_success = (
        settled_success
        and merged.state in _SUCCESS_STATES
        and len(merged.results) < len(current.results)
    )
    # An unverified "success" on disk may be walked back: it is the record that
    # has to be healed, not the one that gets to stay.
    rewinds = incoming_rank < current_rank and not current_unverified_success
    if rewinds or late_failure or thinner_success:
        # Late answer describing an earlier moment: keep the committed state
        # and everything that belongs to it.
        merged.state = current.state
        merged.provider_status = current.provider_status
        merged.raw_status = current.raw_status
        merged.error = current.error
        merged.completed_at = current.completed_at
        merged.last_http_status = current.last_http_status
    if len(merged.results) < len(current.results):
        merged.results = current.results
        merged.result_counts = current.result_counts
    if (
        current.completed_at
        and not merged.completed_at
        and merged.state in TERMINAL_STATES
    ):
        # A job that is being read again is not finished, so it carries no
        # completion time over from the record it is healing.
        merged.completed_at = current.completed_at
    merged.attempts = max(current.attempts, merged.attempts)
    if current.claim_owner and not merged.claim_owner:
        merged.claim_owner = current.claim_owner
    # A later write describes the same work, so it may not drop the identity
    # that decides who may read the record.  Only an empty incoming value is
    # filled in; a recorded owner is never replaced.
    for field_name in ("owner", "caller", "provider", "provider_id"):
        if not getattr(merged, field_name) and getattr(current, field_name):
            setattr(merged, field_name, getattr(current, field_name))
    if current.credential_route:
        merged.credential_route = current.credential_route
    return merged


_STORE_LOCK_REGISTRY: dict[str, threading.RLock] = {}
_STORE_LOCK_REGISTRY_GUARD = threading.Lock()


def _process_lock_for(path: Path) -> threading.RLock:
    """One in-process lock per job directory, shared by every store on it."""

    key = os.path.normcase(os.path.abspath(str(path)))
    with _STORE_LOCK_REGISTRY_GUARD:
        lock = _STORE_LOCK_REGISTRY.get(key)
        if lock is None:
            lock = threading.RLock()
            _STORE_LOCK_REGISTRY[key] = lock
        return lock


def _try_os_lock(handle: Any) -> None:
    if os.name == "nt":  # pragma: no cover - exercised on Windows hosts
        import msvcrt

        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    else:  # pragma: no cover - exercised on POSIX hosts
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _release_os_lock(handle: Any) -> None:
    try:
        if os.name == "nt":  # pragma: no cover - exercised on Windows hosts
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:  # pragma: no cover - exercised on POSIX hosts
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass


@contextmanager
def _exclusive_file_lock(path: Path, *, timeout: float = 30.0) -> Iterator[None]:
    """Cross-process exclusive lock on one byte of ``path``."""

    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+b")
    try:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
        deadline = time.monotonic() + float(timeout)
        delay = 0.01
        while True:
            try:
                _try_os_lock(handle)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise BatchError(
                        f"timed out waiting for the batch job store lock at {path}"
                    ) from None
                time.sleep(delay)
                delay = min(delay * 2, 0.25)
        try:
            yield
        finally:
            _release_os_lock(handle)
    finally:
        handle.close()


class BatchJobStore:
    """Crash-safe JSON job store shared by every service on one directory.

    Every read and write takes one exclusive lock per job directory (an
    in-process lock plus a cross-process file lock) and re-reads the document
    from disk inside it.  Nothing is cached between operations, so one instance
    can never overwrite a record another instance just committed, and
    "find by idempotency key" plus "claim the submission" happen in one atomic
    step (:meth:`claim_or_get`, :meth:`begin_submission`).

    Writes go to a temporary file in the same directory and are swapped in with
    ``os.replace``, so a crash mid-write leaves the previous snapshot intact.
    """

    def __init__(self, root: Path | str, *, claim_stale_seconds: float = _CLAIM_STALE_SECONDS):
        self.root = Path(root)
        self.path = self.root / "jobs.json"
        self.lock_path = self.root / "jobs.lock"
        self.claim_stale_seconds = float(claim_stale_seconds)
        self._lock = _process_lock_for(self.path)

    # -- persistence ------------------------------------------------------

    @contextmanager
    def _locked(self) -> Iterator[dict[str, BatchJob]]:
        with self._lock:
            with _exclusive_file_lock(self.lock_path):
                yield self._read_document()

    def _read_document(self) -> dict[str, BatchJob]:
        self.root.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            return {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8") or "{}")
        except (OSError, ValueError) as error:
            raise BatchError(
                f"batch job store at {self.path} is unreadable: {error}"
            ) from error
        jobs: dict[str, BatchJob] = {}
        for job_id, record in (raw.get("jobs") or {}).items():
            jobs[str(job_id)] = BatchJob.from_dict(record)
        return jobs

    def _write_document(self, jobs: Mapping[str, BatchJob]) -> None:
        document = {
            "version": 1,
            "jobs": {key: job.to_dict() for key, job in jobs.items()},
        }
        self.root.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(f".tmp-{os.getpid()}-{uuid4().hex[:8]}")
        tmp.write_text(json.dumps(document, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)

    # -- public API -------------------------------------------------------

    def get(self, job_id: str) -> BatchJob:
        with self._locked() as jobs:
            job = jobs.get(str(job_id))
            if job is None:
                raise BatchJobNotFound(job_id)
            return job

    def find_by_key(self, key: str) -> BatchJob | None:
        with self._locked() as jobs:
            for job in jobs.values():
                if job.idempotency_key == key:
                    return job
            return None

    def save(self, job: BatchJob) -> BatchJob:
        """Commit ``job`` without undoing newer facts already on disk.

        The merge happens inside the directory lock against the record that is
        current at that moment, so a response that arrives late cannot roll a
        job back to ``processing`` or drop results another instance already
        stored.
        """

        with self._locked() as jobs:
            current = jobs.get(job.job_id)
            if current is not None:
                job = _merge_jobs(current, job)
            job.updated_at = _now()
            jobs[job.job_id] = job
            self._write_document(jobs)
            return job

    def list_jobs(self) -> list[BatchJob]:
        with self._locked() as jobs:
            return list(jobs.values())

    # -- atomic transitions ------------------------------------------------

    def claim_or_get(self, job: BatchJob) -> tuple[BatchJob, bool]:
        """Atomically create ``job`` or return the job with its idempotency key.

        Two instances submitting the same content therefore share one record
        even when both looked before either wrote.
        """

        with self._locked() as jobs:
            for existing in jobs.values():
                if existing.idempotency_key == job.idempotency_key:
                    return existing, False
            job.updated_at = _now()
            jobs[job.job_id] = job
            self._write_document(jobs)
            return job, True

    def claim_is_stale(self, job: BatchJob) -> bool:
        """True when a ``submitting`` record is old enough to be abandoned."""

        if job.state != JOB_STATE_SUBMITTING:
            return False
        started = _parse_time(job.submitted_at)
        if started is None:
            return True
        age = (datetime.now(timezone.utc) - started).total_seconds()
        return age >= self.claim_stale_seconds

    def begin_submission(self, job_id: str, *, owner: str) -> tuple[BatchJob, bool]:
        """Atomically claim one submission attempt.

        Returns ``(job, started)``.  ``started`` is true only for the caller
        that moved the record to ``submitting``; every other caller gets the
        current record and must not send.  A ``submitting`` record owned by
        another live instance is left alone, while a stale or own-process claim
        is parked as ``submission_unconfirmed`` (never resent).
        """

        with self._locked() as jobs:
            job = jobs.get(str(job_id))
            if job is None:
                raise BatchJobNotFound(job_id)
            if job.batch_id or job.state in _TRANSIENT_STATES:
                return job, False
            if job.state in TERMINAL_STATES and not job.retryable:
                return job, False
            if job.state == JOB_STATE_UNCONFIRMED:
                return job, False
            if job.state == JOB_STATE_SUBMITTING:
                foreign = bool(job.claim_owner) and job.claim_owner != owner
                if foreign and not self.claim_is_stale(job):
                    return job, False
                job.state = JOB_STATE_UNCONFIRMED
                job.error = "previous submission attempt did not record an outcome"
                job.updated_at = _now()
                jobs[job.job_id] = job
                self._write_document(jobs)
                return job, False
            job.state = JOB_STATE_SUBMITTING
            job.attempts += 1
            job.submitted_at = _now()
            job.claim_owner = owner
            job.updated_at = _now()
            jobs[job.job_id] = job
            self._write_document(jobs)
            return job, True


def batch_store_root_from_global_config(global_config: Any) -> Path:
    """Reuse the instance state directory used by other persisted assets."""

    override = os.environ.get("HASHI_OPENROUTER_BATCH_DIR")
    if override and override.strip():
        return Path(override.strip())
    bridge_home = getattr(global_config, "bridge_home", None)
    if bridge_home:
        return Path(bridge_home) / "state" / "openrouter_batches"
    base_logs = getattr(global_config, "base_logs_dir", None)
    if base_logs:
        return Path(base_logs) / "openrouter_batches"
    project_root = getattr(global_config, "project_root", None)
    if project_root:
        return Path(project_root) / "state" / "openrouter_batches"
    raise BatchError("no state directory configured for OpenRouter batch jobs")


# ---------------------------------------------------------------------------
# HTTP client
# ---------------------------------------------------------------------------


def batch_api_root(chat_completions_url: str) -> str:
    """Derive ``https://openrouter.ai/api/v1`` from the configured chat URL."""

    text = str(chat_completions_url or "").strip().rstrip("/")
    for suffix in ("/chat/completions", "/chat"):
        if text.casefold().endswith(suffix):
            return text[: -len(suffix)]
    return text


class OpenRouterBatchClient:
    """Thin async client for ``/api/v1/batches``.

    Errors are classified by whether the provider *definitely* rejected the
    request (4xx -> :class:`BatchRequestRejected`), whether the outcome is
    unknown (transport failure or 5xx -> :class:`BatchOutcomeUnknown`), or the
    request simply succeeded.
    """

    def __init__(
        self,
        *,
        api_key: str | None,
        chat_completions_url: str,
        headers: Mapping[str, str] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 60.0,
        client: httpx.AsyncClient | None = None,
    ):
        if not api_key and client is None:
            raise BatchError("OpenRouter batch path requires a Provider API key")
        self.root = batch_api_root(chat_completions_url)
        self._headers = {
            "Authorization": f"Bearer {api_key}",
            "HTTP-Referer": "https://github.com/Bazza1982/HASHI",
            "X-Title": "Bridge-U Orchestrator",
        }
        if headers:
            self._headers.update({str(k): str(v) for k, v in headers.items()})
        if not self.root:
            raise BatchError("OpenRouter batch path has no API base URL")
        self._client = client or httpx.AsyncClient(
            timeout=timeout, transport=transport, headers=self._headers
        )
        self._owns_client = client is None

    # -- transport --------------------------------------------------------

    async def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        url = f"{self.root}{path}"
        try:
            response = await self._client.request(method, url, **kwargs)
        except (httpx.TransportError, httpx.TimeoutException) as error:
            raise BatchOutcomeUnknown(f"{method} {path} outcome unknown: {error}") from error
        if 400 <= response.status_code < 500:
            raise BatchRequestRejected(response.status_code, _safe_json(response))
        if response.status_code >= 500:
            raise BatchOutcomeUnknown(
                f"{method} {path} answered HTTP {response.status_code}"
            )
        return _safe_json(response)

    async def create_batch(
        self, items: Sequence[Mapping[str, Any]], *, model: str
    ) -> dict[str, Any]:
        """``POST /batches`` with the provider's required outer envelope.

        The submitted model id is the *base* id (the provider picks the
        ``:batch`` variant) and ``endpoint`` names the completion route the
        batch drives; ``requests`` comes last, exactly as documented.
        """

        payload: dict[str, Any] = {
            "model": base_model_id(model),
            "endpoint": BATCH_ENDPOINT,
            "requests": list(items),
        }
        return await self._request("POST", "/batches", json=payload)

    async def get_batch(self, batch_id: str) -> dict[str, Any]:
        return await self._request("GET", f"/batches/{batch_id}")

    async def list_batches(self, limit: int = 100) -> list[dict[str, Any]]:
        payload = await self._request("GET", "/batches", params={"limit": int(limit)})
        return _as_batch_list(payload)

    async def get_batch_results(
        self, batch_id: str, *, limit: int = 500, cursor: str | None = None
    ) -> "BatchResultPage":
        """One page of ``GET /batches/{id}/results``.

        Paging is cursor based: the answer carries ``next_cursor`` and an empty
        or absent cursor means the results are exhausted.  A 409 means the
        results are not ready yet and is surfaced as
        :class:`BatchResultsNotReady`, never as a terminal failure.
        """

        params: dict[str, Any] = {"limit": int(limit)}
        if cursor:
            params["cursor"] = str(cursor)
        try:
            payload = await self._request(
                "GET", f"/batches/{batch_id}/results", params=params
            )
        except BatchRequestRejected as error:
            if error.status_code == 409:
                raise BatchResultsNotReady(
                    f"batch {batch_id} results are not ready yet"
                ) from error
            raise
        return _result_page(payload)

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()


def _safe_json(response: httpx.Response) -> Any:
    try:
        return response.json()
    except Exception:
        text = response.text or ""
        return {"text": text[:2000]}


def _as_batch_list(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, Mapping):
        for key in ("data", "batches", "results", "items"):
            value = payload.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
    return []


@dataclass(frozen=True)
class BatchResultPage:
    """One page of per-item results plus the cursor for the next page."""

    items: list[dict[str, Any]]
    next_cursor: str | None = None


def _result_page(payload: Any) -> BatchResultPage:
    items = _as_batch_list(payload)
    cursor: str | None = None
    if isinstance(payload, Mapping):
        for key in ("next_cursor", "nextCursor", "next"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                cursor = value.strip()
                break
    return BatchResultPage(items=items, next_cursor=cursor)


# ---------------------------------------------------------------------------
# Status mapping
# ---------------------------------------------------------------------------


_PROVIDER_ACCEPTED = frozenset(
    {"validating", "validated", "queued", "pending", "accepted", "created", "submitted"}
)
_PROVIDER_PROCESSING = frozenset(
    {"in_progress", "in-progress", "running", "processing", "finalizing", "cancelling"}
)
_PROVIDER_COMPLETED = frozenset({"completed", "complete", "finished", "succeeded"})
_PROVIDER_FAILED = frozenset({"failed", "failure", "error"})
_PROVIDER_CANCELLED = frozenset({"cancelled", "canceled"})
_PROVIDER_EXPIRED = frozenset({"expired", "timed_out", "timeout"})


def map_provider_status(raw_status: Any) -> str:
    """Map an OpenRouter batch status onto a local job state.

    Unknown statuses stay in ``processing`` and the raw value is kept on the
    job, so a new provider state never looks like a final result.
    """

    text = str(raw_status or "").strip().casefold()
    if text in _PROVIDER_ACCEPTED:
        return JOB_STATE_ACCEPTED
    if text in _PROVIDER_COMPLETED:
        return JOB_STATE_COMPLETED
    if text in _PROVIDER_FAILED:
        return JOB_STATE_FAILED
    if text in _PROVIDER_CANCELLED:
        return JOB_STATE_CANCELLED
    if text in _PROVIDER_EXPIRED:
        return JOB_STATE_EXPIRED
    if text in _PROVIDER_PROCESSING:
        return JOB_STATE_PROCESSING
    return JOB_STATE_PROCESSING


def _batch_id_of(record: Mapping[str, Any]) -> str | None:
    for key in ("id", "batch_id"):
        value = record.get(key)
        if value:
            return str(value)
    return None


def _status_of(record: Mapping[str, Any]) -> str | None:
    for key in ("status", "state"):
        value = record.get(key)
        if value:
            return str(value)
    return None


def _record_custom_ids(record: Mapping[str, Any]) -> list[str] | None:
    """Custom ids the provider publishes for a batch, when it publishes any."""

    raw = record.get("requests")
    if isinstance(raw, list):
        ids: list[str] = []
        for entry in raw:
            if not isinstance(entry, Mapping):
                return None
            value = str(entry.get("custom_id") or "").strip()
            if not value:
                return None
            ids.append(value)
        return ids or None
    for key in ("custom_ids", "customIds"):
        value = record.get(key)
        if isinstance(value, list):
            ids = [str(entry or "").strip() for entry in value]
            if not ids or not all(ids):
                return None
            return ids
    return None


def _carries_this_submission(record: Mapping[str, Any], job: BatchJob) -> bool:
    """True only when the provider record proves it *is* this submission.

    Model and creation time only put a batch in the right neighbourhood; the
    custom ids of the submitted items are what tie it to one intended
    submission.  A record that does not publish them cannot be verified, and an
    unverifiable batch is never adopted automatically.
    """

    expected = [str(item.get("custom_id") or "") for item in job.items]
    if not expected or not all(expected):
        return False
    observed = _record_custom_ids(record)
    if observed is None:
        return False
    return sorted(observed) == sorted(expected)


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


def _summarise_result_item(item: Mapping[str, Any]) -> dict[str, Any]:
    """Keep the whole successful answer.

    Collection used to keep the first 2000 characters of each item.  That cap
    is invisible downstream: the record said "completed", and the card, the
    artifact and every later read agreed on a truncated answer with no notice
    that anything was missing.  The answer is stored whole; the size of one
    batch item is already bounded by the request's ``max_tokens``, and delivery
    is what splits a long answer, not storage.
    """

    custom_id = str(item.get("custom_id") or item.get("id") or "")
    error = item.get("error")
    response = item.get("response")
    summary: dict[str, Any] = {"custom_id": custom_id, "ok": error is None}
    body: Any = None
    if isinstance(response, Mapping):
        body = response.get("body", response)
    elif response is not None:
        body = response
    if isinstance(body, Mapping):
        choices = body.get("choices") or []
        text = ""
        if choices and isinstance(choices[0], Mapping):
            message = choices[0].get("message") or {}
            if isinstance(message, Mapping):
                text = str(message.get("content") or "")
            summary["finish_reason"] = choices[0].get("finish_reason")
        summary["text"] = text
        usage = body.get("usage")
        if isinstance(usage, Mapping):
            summary["usage"] = {
                key: usage.get(key)
                for key in ("prompt_tokens", "completion_tokens", "total_tokens", "cost")
                if usage.get(key) is not None
            }
    if error is not None:
        if isinstance(error, Mapping):
            summary["error"] = {
                "code": error.get("code"),
                "message": str(error.get("message") or "")[:500],
            }
        else:
            summary["error"] = {"code": None, "message": str(error)[:500]}
    return summary


class OpenRouterBatchService:
    """Submit, reconcile, poll and read OpenRouter batches.

    The service is the HERV3 entry point for asynchronous work.  It never
    re-sends a submission whose outcome is unknown; :meth:`reconcile` looks the
    batch up on the provider instead.
    """

    def __init__(
        self,
        client: OpenRouterBatchClient,
        store: BatchJobStore,
        *,
        logger: logging.Logger | None = None,
        credential_route: str = "",
    ):
        self.client = client
        self.store = store
        self.credential_route = credential_route
        self.logger = logger or logging.getLogger("Backend.OpenRouterBatch")
        # Recorded on a submission claim so a second instance sharing the job
        # directory can tell "someone else is mid-submit" from "that process
        # died leaving the claim behind".
        self.owner = f"{socket.gethostname()}:{os.getpid()}:{uuid4().hex[:8]}"

    # -- submission -------------------------------------------------------

    def prepare(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        model: Any,
        reasoning_effort: Any = None,
        custom_id: str | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
        response_format: Mapping[str, Any] | None = None,
        owner: str = "",
        caller: str = "",
        provider: str = "",
        provider_id: str = "",
    ) -> tuple[BatchJob, bool]:
        """Create (or find) the local job for one intended submission.

        ``owner``/``caller`` are recorded on the new record and take part in the
        deduplication identity, so one shared store can hold every Agent's jobs
        without ever folding two parties' work together.  ``provider`` is the
        Provider that will pay for the submission; it is part of the identity
        too, and queries and retries bind to it instead of to whoever happens to
        be selected later.  Sending the same content through a different
        Provider is a different submission, not a repeat of the first one.
        """

        spec = resolve_batch_spec(model)
        # Resolve the tier once so the job record matches the wire body, even
        # when the caller relied on the model's default.
        resolved_effort = spec.normalise_effort(reasoning_effort)
        item = build_batch_item(
            messages,
            model=model,
            reasoning_effort=resolved_effort,
            custom_id=custom_id,
            max_tokens=max_tokens,
            temperature=temperature,
            response_format=response_format,
        )
        # The key identifies the *content*, so the same work is recognised as
        # the same intended submission across retries and instances.  The wire
        # custom id is then namespaced with it: the provider echoes custom ids
        # back on a batch record, and that echo is the only thing that can tie
        # a remote batch to this submission.  Two different contents must never
        # share one id, which is exactly what a default ``item-1`` did.
        # The party and the Provider that pays for it are one scope: the same
        # words from the same person through another Provider must be a new
        # submission, never a deduplication hit on the first Provider's record.
        provider_key = str(provider_id or "").strip() or str(provider or "").strip()
        scope = f"{owner}\0{caller}\0{provider_key}" if (owner or caller) else ""
        key = submission_identity([item], base_model=spec.base_model_id, scope=scope)
        item["custom_id"] = submission_item_id(key, index=0, label=custom_id)
        job = BatchJob(
            job_id=uuid4().hex,
            idempotency_key=key,
            base_model_id=spec.base_model_id,
            reasoning_effort=resolved_effort,
            items=[item],
            owner=str(owner or ""),
            caller=str(caller or ""),
            provider=str(provider or ""),
            provider_id=str(provider_id or ""),
            credential_route=self.credential_route if owner or caller else "",
        )
        # Look-up and insert are one atomic step on the shared store: two
        # instances cannot both decide "no such job yet" and both submit.
        return self.store.claim_or_get(job)

    async def submit(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        model: Any,
        reasoning_effort: Any = None,
        custom_id: str | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
        response_format: Mapping[str, Any] | None = None,
        owner: str = "",
        caller: str = "",
        provider: str = "",
        provider_id: str = "",
    ) -> BatchJob:
        job, _ = self.prepare(
            messages,
            model=model,
            reasoning_effort=reasoning_effort,
            custom_id=custom_id,
            max_tokens=max_tokens,
            temperature=temperature,
            response_format=response_format,
            owner=owner,
            caller=caller,
            provider=provider,
            provider_id=provider_id,
        )
        return await self.submit_job(job.job_id)

    async def submit_job(self, job_id: str) -> BatchJob:
        """Send one prepared job, at most once per outcome and per store."""

        job = self.store.get(job_id)
        if job.batch_id:
            if job.state in _SUCCESS_STATES and not _settled_success(job):
                # An older build adopted a "completed" provider status without
                # reading a single result.  Keep the confirmed batch id and
                # read the results now instead of handing back a finished job.
                return await self.refresh(job.job_id)
            return job
        if job.state in _TRANSIENT_STATES:
            return job
        if job.state in TERMINAL_STATES and not job.retryable:
            return job
        if job.state == JOB_STATE_UNCONFIRMED:
            return await self._resolve_unconfirmed(job.job_id)

        # Claim the attempt atomically.  When another instance already owns a
        # live claim we get the record back with ``started`` false and must not
        # send: two providers batches for one intended submission would bill
        # the work twice.
        job, started = self.store.begin_submission(job.job_id, owner=self.owner)
        if not started:
            if job.state == JOB_STATE_UNCONFIRMED:
                return await self._resolve_unconfirmed(job.job_id)
            return job
        try:
            answer = await self.client.create_batch(job.items, model=job.base_model_id)
        except BatchRequestRejected as error:
            job.state = JOB_STATE_FAILED
            job.last_http_status = error.status_code
            job.error = f"rejected: {_canonical(error.body)[:800]}"
            # A 4xx proves the provider did not create a batch, so an explicit
            # retry of the same content cannot double-bill.
            job.retryable = True
            return self.store.save(job)
        except BatchOutcomeUnknown as error:
            return await self._mark_unconfirmed(job, str(error))

        batch_id = _batch_id_of(answer)
        if not batch_id:
            return await self._mark_unconfirmed(
                job, "provider accepted the request without a batch id"
            )
        job.batch_id = batch_id
        job.state = map_provider_status(_status_of(answer))
        job.provider_status = _status_of(answer)
        job.raw_status = dict(answer) if isinstance(answer, Mapping) else {}
        job.error = None
        job.retryable = False
        return self.store.save(job)

    def release_unconfirmed(self, job_id: str, *, reason: str) -> BatchJob:
        """Operator decision: the provider has no such batch; allow one retry.

        Only call this after checking the provider.  It is deliberately a
        manual, recorded action: the machine never turns an unknown outcome
        into a second billable submission on its own.
        """

        job = self.store.get(job_id)
        if job.state != JOB_STATE_UNCONFIRMED:
            raise BatchError(
                f"job {job_id} is {job.state!r}; only submission_unconfirmed "
                "jobs can be released"
            )
        job.state = JOB_STATE_FAILED
        job.retryable = True
        job.error = f"released by operator: {reason}"
        return self.store.save(job)

    async def _mark_unconfirmed(self, job: BatchJob, reason: str) -> BatchJob:
        job.state = JOB_STATE_UNCONFIRMED
        job.error = reason
        self.logger.warning("OpenRouter batch job %s unconfirmed: %s", job.job_id, reason)
        saved = self.store.save(job)
        return await self.reconcile(saved.job_id)

    async def _resolve_unconfirmed(self, job_id: str) -> BatchJob:
        """Reconcile an unknown outcome; refuse to resend it silently."""

        reconciled = await self.reconcile(job_id)
        if reconciled.state == JOB_STATE_UNCONFIRMED:
            raise BatchSubmissionUnconfirmed(
                f"job {reconciled.job_id} has an unknown submission outcome; "
                "reconcile it against the provider instead of resubmitting"
            )
        return reconciled

    # -- reconciliation ---------------------------------------------------

    async def reconcile(self, job_id: str, *, window_seconds: int = 900) -> BatchJob:
        """Adopt a provider batch that matches this job, without resubmitting."""

        job = self.store.get(job_id)
        if job.batch_id:
            try:
                await self.refresh(job.job_id)
            except (BatchRequestRejected, BatchOutcomeUnknown) as error:
                job.error = str(error)
                self.store.save(job)
            return self.store.get(job_id)
        try:
            remote = await self.client.list_batches()
        except (BatchRequestRejected, BatchOutcomeUnknown) as error:
            job.error = f"reconcile unavailable: {error}"
            self.store.save(job)
            return self.store.get(job_id)

        near: list[dict[str, Any]] = []
        candidates: list[dict[str, Any]] = []
        for record in remote:
            model = str(record.get("model") or "").strip().casefold()
            if model not in {job.base_model_id.casefold(), f"{job.base_model_id.casefold()}:batch"}:
                continue
            created = _parse_time(record.get("created_at") or record.get("created"))
            submitted = _parse_time(job.submitted_at) if job.submitted_at else None
            if created is None or submitted is None:
                # No verifiable timing evidence: never a candidate.
                continue
            if not (
                submitted - timedelta(seconds=window_seconds)
                <= created
                <= submitted + timedelta(seconds=window_seconds)
            ):
                continue
            near.append(record)
            if _carries_this_submission(record, job):
                candidates.append(record)

        if len(candidates) == 1:
            batch_id = _batch_id_of(candidates[0])
            if batch_id:
                job.batch_id = batch_id
                job.provider_status = _status_of(candidates[0])
                job.raw_status = dict(candidates[0])
                job.error = None
                self.logger.info(
                    "OpenRouter batch job %s reconciled to batch %s", job.job_id, batch_id
                )
                # Adopting the batch is not the same as finishing it.  A listing
                # that already says "completed" proves the provider accepted the
                # work, not that a single result was read, so the confirmed id
                # is kept and the job is polled to completion from there.
                self.store.save(job)
                try:
                    return await self.refresh(job.job_id)
                except (BatchRequestRejected, BatchOutcomeUnknown) as error:
                    healed = self.store.get(job.job_id)
                    healed.error = str(error)
                    return self.store.save(healed)

        unverifiable = len(near) - len(candidates)
        job.error = (
            "submission outcome still unknown; "
            f"{len(candidates)} verifiable matching provider batches found"
            + (f" ({unverifiable} candidate(s) carried no matching custom ids)" if unverifiable else "")
        )
        return self.store.save(job)

    # -- polling ----------------------------------------------------------

    async def refresh(self, job_id: str) -> BatchJob:
        """Refresh one job from the provider and collect results when final."""

        job = self.store.get(job_id)
        if not job.batch_id:
            if job.state in TERMINAL_STATES:
                return job
            return await self.reconcile(job_id)
        answer = await self.client.get_batch(job.batch_id)
        raw_status = _status_of(answer)
        job.provider_status = raw_status
        job.raw_status = dict(answer) if isinstance(answer, Mapping) else {}
        state = map_provider_status(raw_status)
        job.state = state
        if state == JOB_STATE_EXPIRED:
            job.error = "batch expired before all items produced a result"
            job.completed_at = _now()
            return self.store.save(job)
        if state == JOB_STATE_CANCELLED:
            job.error = job.error or "batch was cancelled"
            job.completed_at = _now()
            return self.store.save(job)
        if state == JOB_STATE_FAILED:
            job.error = job.error or f"provider reported status {raw_status!r}"
            job.completed_at = _now()
            return self.store.save(job)
        if state == JOB_STATE_COMPLETED:
            return await self._collect_results(job)
        return self.store.save(job)

    async def _collect_results(self, job: BatchJob) -> BatchJob:
        expected = [str(item.get("custom_id") or "") for item in job.items]
        if not expected or not all(expected):
            # Nothing was recorded to verify a result against, so no read can
            # prove this job finished.  Never report a completed batch here.
            job.state = JOB_STATE_FAILED
            job.completed_at = _now()
            job.error = (
                "job carries no verifiable submitted item; refusing to report "
                "a completed batch without a result set"
            )
            return self.store.save(job)
        collected: dict[str, dict[str, Any]] = {}
        cursor: str | None = None
        seen: set[str] = set()
        pages = 0
        try:
            while True:
                page = await self.client.get_batch_results(job.batch_id or "", cursor=cursor)
                pages += 1
                for item in page.items:
                    summary = _summarise_result_item(item)
                    key = str(summary.get("custom_id") or f"__unidentified_{pages}_{len(collected)}")
                    collected.setdefault(key, summary)
                cursor = page.next_cursor
                if not cursor or cursor in seen or pages >= _MAX_RESULT_PAGES:
                    break
                seen.add(cursor)
        except BatchResultsNotReady:
            # 409 is "not ready yet", not a failure: keep polling the same job.
            job.state = JOB_STATE_PROCESSING
            job.completed_at = None
            job.error = "results not ready; polling again"
            return self.store.save(job)
        except BatchRequestRejected as error:
            job.last_http_status = error.status_code
            if error.status_code in _RESULT_READ_RETRYABLE_STATUSES:
                # A throttle or a provider-side timeout on the result page says
                # nothing about the batch: the results are not absent, the read
                # was pushed back.  Keep polling the same job.
                job.state = JOB_STATE_PROCESSING
                job.completed_at = None
                job.error = (
                    f"result read deferred (HTTP {error.status_code}); polling again"
                )
                return self.store.save(job)
            job.state = JOB_STATE_FAILED
            job.error = f"result fetch rejected: {_canonical(error.body)[:800]}"
            return self.store.save(job)
        except BatchOutcomeUnknown as error:
            # Status is final but the result fetch failed: keep the job open so
            # the next poll retries the read, not the submission.
            job.error = f"result fetch deferred: {error}"
            job.state = JOB_STATE_PROCESSING
            job.completed_at = None
            return self.store.save(job)

        summaries = list(collected.values())
        ok = sum(1 for item in summaries if item.get("ok"))
        missing = [custom for custom in expected if custom and custom not in collected]
        job.results = summaries
        job.result_counts = {
            "total": len(summaries),
            "ok": ok,
            "failed": len(summaries) - ok,
        }
        if missing:
            # A page boundary or a still-filling result set must never look
            # like a finished batch.
            job.state = JOB_STATE_PROCESSING
            job.completed_at = None
            job.error = (
                f"results incomplete: {len(missing)} of {len(expected)} submitted "
                "items have no result yet"
            )
            return self.store.save(job)

        job.completed_at = _now()
        failed = len(summaries) - ok
        if failed:
            job.state = JOB_STATE_COMPLETED_WITH_ERRORS
            job.error = f"{failed} of {len(summaries)} items failed"
        else:
            job.state = JOB_STATE_COMPLETED
            job.error = None
        return self.store.save(job)

    # -- recovery ---------------------------------------------------------

    def recover_inflight(self) -> list[BatchJob]:
        """Park jobs a crash left in flight as unconfirmed (no resubmission).

        A claim held by another live instance is left alone: that instance may
        still be talking to the provider, and parking it here would race its
        own answer into "unknown".
        """

        recovered: list[BatchJob] = []
        for job in self.store.list_jobs():
            if job.state != JOB_STATE_SUBMITTING:
                continue
            if job.claim_owner and job.claim_owner != self.owner and not self.store.claim_is_stale(job):
                continue
            job.state = JOB_STATE_UNCONFIRMED
            job.error = "process restart during submission; outcome unknown"
            self.store.save(job)
            recovered.append(job)
        return recovered

    async def recover(self) -> list[BatchJob]:
        """Restart recovery: park in-flight jobs, then reconcile them."""

        recovered = self.recover_inflight()
        reconciled: list[BatchJob] = []
        for job in recovered:
            reconciled.append(await self.reconcile(job.job_id))
        return reconciled

    async def close(self) -> None:
        await self.client.close()


def _parse_time(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def batch_service_for_credential(
    *,
    api_key: str | None,
    chat_completions_url: str,
    store_root: Path | str,
    transport: httpx.AsyncBaseTransport | None = None,
    credential_route: str = "",
) -> OpenRouterBatchService:
    """Build a batch service from a resolved Provider credential.

    The batch path needs three things from a Provider: its key, its endpoint and
    a job store.  It does not need a realtime adapter, and asking for one is what
    used to fail: ``OpenRouterAdapter.__init__`` refuses a ``:batch`` variant by
    design (that variant cannot serve a realtime turn), so a job admitted by a
    card that authorises only the variant could not be read back.  The caller
    resolves the credential through the same Provider profile and secret lookup
    the adapter uses, so there is still exactly one credential path.
    """

    client = OpenRouterBatchClient(
        api_key=api_key,
        chat_completions_url=chat_completions_url,
        transport=transport,
    )
    return OpenRouterBatchService(
        client, BatchJobStore(store_root), credential_route=credential_route
    )


def batch_service_for_backend(
    backend: Any,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    store_root: Path | str | None = None,
) -> OpenRouterBatchService:
    """Build a batch service from an existing provider adapter.

    This is the HERV3 entry point: the adapter already resolved the Provider
    configuration and credential, so the batch path reuses exactly that key and
    exactly that configured OpenRouter base URL without a second credential
    store.
    """

    api_key = getattr(backend, "api_key", None)
    chat_url = getattr(backend, "_chat_completions_url", None)
    url = chat_url() if callable(chat_url) else getattr(backend, "openrouter_url", "")
    headers_fn = getattr(backend, "_request_headers", None)
    headers = headers_fn() if callable(headers_fn) else None
    client = OpenRouterBatchClient(
        api_key=api_key,
        chat_completions_url=url,
        headers=headers,
        transport=transport,
    )
    root = store_root or batch_store_root_from_global_config(backend.global_config)
    return OpenRouterBatchService(
        client, BatchJobStore(root),
        credential_route=getattr(backend, "_batch_credential_route", ""),
    )


__all__ = [
    "BATCH_ENDPOINT",
    "BATCH_MODELS",
    "BATCH_VARIANT_SUFFIX",
    "BatchError",
    "BatchJob",
    "BatchJobNotFound",
    "BatchJobStore",
    "BatchModelNotSupported",
    "BatchModelSpec",
    "BatchOutcomeUnknown",
    "BatchReasoningEffortError",
    "BatchRequestRejected",
    "BatchResultPage",
    "BatchResultsNotReady",
    "BatchSubmissionUnconfirmed",
    "JOB_STATE_ACCEPTED",
    "JOB_STATE_CANCELLED",
    "JOB_STATE_COMPLETED",
    "JOB_STATE_COMPLETED_WITH_ERRORS",
    "JOB_STATE_EXPIRED",
    "JOB_STATE_FAILED",
    "JOB_STATE_PREPARED",
    "JOB_STATE_PROCESSING",
    "JOB_STATE_SUBMITTING",
    "JOB_STATE_UNCONFIRMED",
    "OpenRouterBatchClient",
    "OpenRouterBatchService",
    "RealtimeBatchModelError",
    "assert_realtime_model_allowed",
    "base_model_id",
    "batch_api_root",
    "batch_service_for_backend",
    "batch_service_for_credential",
    "batch_store_root_from_global_config",
    "build_batch_item",
    "idempotency_key",
    "is_batch_variant",
    "map_provider_status",
    "reasoning_payload",
    "resolve_batch_spec",
]
# HASHI-Fingerprint: hfp_490756d3e4924d86869933336d22e5ea
