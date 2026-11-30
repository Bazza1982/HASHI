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
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence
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
    # A stable default id keeps the idempotency key stable for the same
    # content, so a retry after a definite rejection is recognised as the same
    # intended submission rather than a new billable batch.
    return {
        "custom_id": custom_id or "item-1",
        "body": body,
    }


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def idempotency_key(items: Sequence[Mapping[str, Any]], *, base_model: str) -> str:
    """Deterministic identity of one intended batch submission."""

    digest = hashlib.sha256()
    digest.update(base_model.casefold().encode("utf-8"))
    digest.update(b"\0")
    digest.update(_canonical(list(items)).encode("utf-8"))
    return "batch-" + digest.hexdigest()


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
        )


class BatchJobStore:
    """Crash-safe JSON job store.

    Writes go to a temporary file in the same directory and are swapped in with
    ``os.replace``, so a crash mid-write leaves the previous snapshot intact.
    Readers always see a complete document.  The store is process-local: one
    instance per process is expected, guarded by a lock.
    """

    def __init__(self, root: Path | str):
        self.root = Path(root)
        self.path = self.root / "jobs.json"
        self._lock = threading.RLock()
        self._jobs: dict[str, BatchJob] | None = None

    # -- persistence ------------------------------------------------------

    def _ensure_loaded(self) -> dict[str, BatchJob]:
        if self._jobs is not None:
            return self._jobs
        self.root.mkdir(parents=True, exist_ok=True)
        jobs: dict[str, BatchJob] = {}
        if self.path.exists():
            raw = json.loads(self.path.read_text(encoding="utf-8") or "{}")
            for job_id, record in (raw.get("jobs") or {}).items():
                jobs[str(job_id)] = BatchJob.from_dict(record)
        self._jobs = jobs
        return jobs

    def _flush(self) -> None:
        jobs = self._ensure_loaded()
        document = {"version": 1, "jobs": {key: job.to_dict() for key, job in jobs.items()}}
        self.root.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(f".tmp-{os.getpid()}-{uuid4().hex[:8]}")
        tmp.write_text(json.dumps(document, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)

    # -- public API -------------------------------------------------------

    def get(self, job_id: str) -> BatchJob:
        with self._lock:
            jobs = self._ensure_loaded()
            job = jobs.get(str(job_id))
            if job is None:
                raise BatchJobNotFound(job_id)
            return job

    def find_by_key(self, key: str) -> BatchJob | None:
        with self._lock:
            for job in self._ensure_loaded().values():
                if job.idempotency_key == key:
                    return job
            return None

    def save(self, job: BatchJob) -> BatchJob:
        with self._lock:
            jobs = self._ensure_loaded()
            job.updated_at = _now()
            jobs[job.job_id] = job
            self._flush()
            return job

    def list_jobs(self) -> list[BatchJob]:
        with self._lock:
            return list(self._ensure_loaded().values())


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

    async def create_batch(self, items: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        return await self._request("POST", "/batches", json={"requests": list(items)})

    async def get_batch(self, batch_id: str) -> dict[str, Any]:
        return await self._request("GET", f"/batches/{batch_id}")

    async def list_batches(self, limit: int = 100) -> list[dict[str, Any]]:
        payload = await self._request("GET", "/batches", params={"limit": int(limit)})
        return _as_batch_list(payload)

    async def get_batch_results(
        self, batch_id: str, *, limit: int = 500, offset: int = 0
    ) -> list[dict[str, Any]]:
        payload = await self._request(
            "GET", f"/batches/{batch_id}/results", params={"limit": int(limit), "offset": int(offset)}
        )
        return _as_result_list(payload)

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


def _as_result_list(payload: Any) -> list[dict[str, Any]]:
    return _as_batch_list(payload)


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


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


def _summarise_result_item(item: Mapping[str, Any]) -> dict[str, Any]:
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
        summary["text"] = text[:2000]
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
    ):
        self.client = client
        self.store = store
        self.logger = logger or logging.getLogger("Backend.OpenRouterBatch")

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
    ) -> tuple[BatchJob, bool]:
        """Create (or find) the local job for one intended submission."""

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
        key = idempotency_key([item], base_model=spec.base_model_id)
        existing = self.store.find_by_key(key)
        if existing is not None:
            return existing, False
        job = BatchJob(
            job_id=uuid4().hex,
            idempotency_key=key,
            base_model_id=spec.base_model_id,
            reasoning_effort=resolved_effort,
            items=[item],
        )
        return self.store.save(job), True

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
    ) -> BatchJob:
        job, _ = self.prepare(
            messages,
            model=model,
            reasoning_effort=reasoning_effort,
            custom_id=custom_id,
            max_tokens=max_tokens,
            temperature=temperature,
            response_format=response_format,
        )
        return await self.submit_job(job.job_id)

    async def submit_job(self, job_id: str) -> BatchJob:
        """Send one prepared job, at most once per outcome."""

        job = self.store.get(job_id)
        if job.batch_id:
            return job
        if job.state in _TRANSIENT_STATES:
            return job
        if job.state in TERMINAL_STATES and not job.retryable:
            return job
        if job.state == JOB_STATE_SUBMITTING:
            # A crash left the request in flight.  Do not guess.
            return await self._mark_unconfirmed(
                job, "previous submission attempt did not record an outcome"
            )
        if job.state == JOB_STATE_UNCONFIRMED:
            reconciled = await self.reconcile(job.job_id)
            if reconciled.state == JOB_STATE_UNCONFIRMED:
                raise BatchSubmissionUnconfirmed(
                    f"job {job.job_id} has an unknown submission outcome; "
                    "reconcile it against the provider instead of resubmitting"
                )
            return reconciled

        job.state = JOB_STATE_SUBMITTING
        job.attempts += 1
        job.submitted_at = _now()
        self.store.save(job)
        try:
            answer = await self.client.create_batch(job.items)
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

        candidates: list[dict[str, Any]] = []
        for record in remote:
            model = str(record.get("model") or "").strip().casefold()
            if model not in {job.base_model_id.casefold(), f"{job.base_model_id.casefold()}:batch"}:
                continue
            created = _parse_time(record.get("created_at") or record.get("created"))
            if created is None or not job.submitted_at:
                candidates.append(record)
                continue
            submitted = _parse_time(job.submitted_at)
            if submitted is None:
                candidates.append(record)
                continue
            if created >= submitted - timedelta(seconds=window_seconds) and created <= submitted + timedelta(
                seconds=window_seconds
            ):
                candidates.append(record)

        if len(candidates) == 1:
            batch_id = _batch_id_of(candidates[0])
            if batch_id:
                job.batch_id = batch_id
                job.state = map_provider_status(_status_of(candidates[0]))
                job.provider_status = _status_of(candidates[0])
                job.raw_status = dict(candidates[0])
                job.error = None
                self.logger.info(
                    "OpenRouter batch job %s reconciled to batch %s", job.job_id, batch_id
                )
                return self.store.save(job)

        job.error = (
            "submission outcome still unknown; "
            f"{len(candidates)} matching provider batches found"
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
        try:
            raw_results = await self.client.get_batch_results(job.batch_id or "")
        except BatchRequestRejected as error:
            job.state = JOB_STATE_FAILED
            job.error = f"result fetch rejected: {_canonical(error.body)[:800]}"
            job.last_http_status = error.status_code
            return self.store.save(job)
        except BatchOutcomeUnknown as error:
            # Status is final but the result fetch failed: keep the job open so
            # the next poll retries the read, not the submission.
            job.error = f"result fetch deferred: {error}"
            job.state = JOB_STATE_PROCESSING
            return self.store.save(job)

        summaries = [_summarise_result_item(item) for item in raw_results]
        ok = sum(1 for item in summaries if item.get("ok"))
        failed = len(summaries) - ok
        job.results = summaries
        job.result_counts = {"total": len(summaries), "ok": ok, "failed": failed}
        job.completed_at = _now()
        if failed:
            job.state = JOB_STATE_COMPLETED_WITH_ERRORS
            job.error = f"{failed} of {len(summaries)} items failed"
        else:
            job.state = JOB_STATE_COMPLETED
            job.error = None
        return self.store.save(job)

    # -- recovery ---------------------------------------------------------

    def recover_inflight(self) -> list[BatchJob]:
        """Park jobs a crash left in flight as unconfirmed (no resubmission)."""

        recovered: list[BatchJob] = []
        for job in self.store.list_jobs():
            if job.state == JOB_STATE_SUBMITTING:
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
    return OpenRouterBatchService(client, BatchJobStore(root))


__all__ = [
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
    "batch_store_root_from_global_config",
    "build_batch_item",
    "idempotency_key",
    "is_batch_variant",
    "map_provider_status",
    "reasoning_payload",
    "resolve_batch_spec",
]
# HASHI-Fingerprint: hfp_490756d3e4924d86869933336d22e5ea
