"""Targeted regression: /batch is the user entry for HERV3 async batches.

The asynchronous path itself landed in PR #307.  Until this command existed a
person could only use it from Python, so the card asks for a real user entry:
submit, one job id, status, results.  These tests drive the command exactly the
way the frontends do (``runtime._reply_text``) on top of the *real* batch
service, store and client; only the provider is a local stub.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest

from adapters.openrouter_batch import (
    BatchJob,
    BatchJobStore,
    OpenRouterBatchClient,
    OpenRouterBatchService,
)
from orchestrator.batch_entry import (
    STATE_COMPLETED,
    STATE_FAILED,
    STATE_QUEUED,
    STATE_RUNNING,
    STATE_UNCONFIRMED,
    BatchEntryError,
    BatchEntryService,
    user_state,
)

DEEPSEEK = "deepseek/deepseek-v4.1-flash-1017"
GEMINI = "google/gemini-4-neon"
CHAT_URL = "https://openrouter.ai/api/v1/chat/completions"

from orchestrator.commands import batch as batch_module  # noqa: E402  (after adapters)


# ---------------------------------------------------------------------------
# A local provider stub: documented shapes only, scripted status progression
# ---------------------------------------------------------------------------


class Provider:
    """A scripted provider: real shapes, echoed custom ids, no network."""

    def __init__(
        self,
        *,
        statuses: list[str] | None = None,
        result_texts: list[str] | None = None,
        reject_create: bool = False,
        transport_error: bool = False,
    ) -> None:
        self.calls: list[httpx.Request] = []
        self.submissions: list[dict] = []
        self.statuses = list(statuses or ["validating"])
        self.result_texts = list(result_texts or [])
        self.reject_create = reject_create
        self.transport_error = transport_error
        self.index = 0
        self.custom_ids: list[str] = []

    def _results(self) -> list[dict]:
        items: list[dict] = []
        for index, custom_id in enumerate(self.custom_ids):
            if self.result_texts:
                text = self.result_texts[min(index, len(self.result_texts) - 1)]
            else:
                text = f"answer {index}"
            items.append(
                {
                    "custom_id": custom_id,
                    "response": {
                        "body": {
                            "choices": [{"message": {"content": text}}],
                            "usage": {"total_tokens": 42},
                        }
                    },
                }
            )
        return items

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        if request.method == "POST":
            if self.transport_error:
                raise httpx.ConnectError("no route to provider", request=request)
            if self.reject_create:
                return httpx.Response(
                    400,
                    json={"error": {"message": "model is not available for batch"}},
                    request=request,
                )
            body = json.loads(request.content)
            self.submissions.append(body)
            self.custom_ids = [str(entry["custom_id"]) for entry in body["requests"]]
            return httpx.Response(
                200,
                json={"id": "batch-1", "status": "validating"},
                request=request,
            )
        url = str(request.url)
        if "/results" in url:
            return httpx.Response(200, json={"data": self._results()}, request=request)
        if url.rstrip("/").endswith("/batches"):
            # Reconciliation asks for a list; this stub never owns an orphan.
            return httpx.Response(200, json={"data": []}, request=request)
        status = self.statuses[min(self.index, len(self.statuses) - 1)]
        self.index += 1
        return httpx.Response(
            200, json={"id": "batch-1", "status": status}, request=request
        )

    def posts(self) -> list[httpx.Request]:
        return [call for call in self.calls if call.method == "POST"]


def _service(tmp_path, provider: Provider) -> OpenRouterBatchService:
    client = OpenRouterBatchClient(
        api_key="test-key",
        chat_completions_url=CHAT_URL,
        transport=httpx.MockTransport(provider),
    )
    return OpenRouterBatchService(client, BatchJobStore(tmp_path))


class Backend:
    """Stands in for the Provider adapter the manager would hand out."""

    def __init__(self, service: OpenRouterBatchService) -> None:
        self.service = service
        self.shutdown_called = False

    def create_batch_service(self) -> OpenRouterBatchService:
        return self.service

    async def shutdown(self) -> None:
        self.shutdown_called = True


class Manager:
    def __init__(self, backend=None, *, model: str = DEEPSEEK, provider: str = "openrouter-api"):
        self.backend = backend
        self.model = model
        self.provider = provider
        self.privacy_level = 1
        self.calls: list[tuple] = []

    def get_her_v3_target(self):
        return SimpleNamespace(provider=self.provider, model=self.model, provider_id=None)

    def create_ephemeral_backend(self, engine, target_model=None, provider_id=None):
        self.calls.append((engine, target_model, provider_id))
        return self.backend

    def create_herv3_provider_backend(self, engine, target_model=None, provider_id=None):
        self.calls.append(("qualified", engine, target_model))
        return self.backend


def _runtime(*, service=None, manager=None):
    replies: list[str] = []

    async def reply_text(_update, text, **_kwargs):
        replies.append(text)

    runtime = SimpleNamespace(
        name="may",
        _reply_text=reply_text,
        injected_batch_service=service,
        backend_manager=manager,
    )
    return runtime, replies


def _update(text: str):
    return SimpleNamespace(
        effective_message=SimpleNamespace(text=text),
        message=SimpleNamespace(text=text),
    )


# ---------------------------------------------------------------------------
# Catalogue
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_models_lists_the_batch_capable_models_and_their_tiers(tmp_path):
    provider = Provider()
    runtime, replies = _runtime(service=_service(tmp_path, provider))

    await batch_module.batch_command(runtime, _update("/batch models"), SimpleNamespace(args=[]))

    text = replies[-1]
    assert DEEPSEEK in text and f"{DEEPSEEK}:batch" in text
    assert GEMINI in text
    assert "none, low, high, max" in text
    assert not provider.calls, "listing the catalogue must not touch the provider"


# ---------------------------------------------------------------------------
# Submit → job id → status → results
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_submit_returns_a_job_id_the_user_can_track(tmp_path):
    provider = Provider()
    store = BatchJobStore(tmp_path)
    service = OpenRouterBatchService(
        OpenRouterBatchClient(
            api_key="test-key",
            chat_completions_url=CHAT_URL,
            transport=httpx.MockTransport(provider),
        ),
        store,
    )
    runtime, replies = _runtime(service=service)

    await batch_module.batch_command(
        runtime,
        _update(f"/batch submit --model {DEEPSEEK} write a haiku about rain"),
        SimpleNamespace(args=[]),
    )

    text = replies[-1]
    job = store.list_jobs()[0]
    assert job.job_id in text
    assert "queued" in text
    # The provider got the documented envelope with the base id (not :batch).
    assert provider.submissions[0]["model"] == DEEPSEEK
    assert provider.submissions[0]["endpoint"] == "/v1/chat/completions"
    # The prompt travelled as the user message.
    request_body = provider.submissions[0]["requests"][0]["body"]
    assert request_body["messages"][0]["content"] == "write a haiku about rain"


@pytest.mark.asyncio
async def test_status_walks_queued_then_running_then_completed(tmp_path):
    provider = Provider(
        statuses=["in_progress", "completed"],
        result_texts=["rain on the roof"],
    )
    store = BatchJobStore(tmp_path)
    service = OpenRouterBatchService(
        OpenRouterBatchClient(
            api_key="test-key",
            chat_completions_url=CHAT_URL,
            transport=httpx.MockTransport(provider),
        ),
        store,
    )
    runtime, replies = _runtime(service=service)

    await batch_module.batch_command(
        runtime,
        _update(f"/batch submit --model {DEEPSEEK} write a haiku"),
        SimpleNamespace(args=[]),
    )
    job_id = store.list_jobs()[0].job_id
    assert "queued" in replies[-1]

    await batch_module.batch_command(
        runtime, _update(f"/batch status {job_id}"), SimpleNamespace(args=[])
    )
    assert "running" in replies[-1]

    await batch_module.batch_command(
        runtime, _update(f"/batch status {job_id}"), SimpleNamespace(args=[])
    )
    assert "completed" in replies[-1]

    await batch_module.batch_command(
        runtime, _update(f"/batch results {job_id}"), SimpleNamespace(args=[])
    )
    text = replies[-1]
    assert "rain on the roof" in text
    # The whole record is on disk, so trimming the chat reply loses nothing.
    artifact = tmp_path / "results" / f"{job_id}.json"
    assert artifact.exists()
    assert str(artifact) in text
    assert json.loads(artifact.read_text(encoding="utf-8"))["job_id"] == job_id


@pytest.mark.asyncio
async def test_results_before_completion_says_so_instead_of_inventing_output(tmp_path):
    provider = Provider(statuses=["in_progress"])
    store = BatchJobStore(tmp_path)
    service = OpenRouterBatchService(
        OpenRouterBatchClient(
            api_key="test-key",
            chat_completions_url=CHAT_URL,
            transport=httpx.MockTransport(provider),
        ),
        store,
    )
    runtime, replies = _runtime(service=service)

    await batch_module.batch_command(
        runtime,
        _update(f"/batch submit --model {DEEPSEEK} write a haiku"),
        SimpleNamespace(args=[]),
    )
    job_id = store.list_jobs()[0].job_id
    await batch_module.batch_command(
        runtime, _update(f"/batch results {job_id}"), SimpleNamespace(args=[])
    )

    assert "No results yet" in replies[-1]
    assert "running" in replies[-1]


# ---------------------------------------------------------------------------
# Failures stay visible
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_rejected_submission_shows_the_provider_reason(tmp_path):
    provider = Provider(reject_create=True)
    store = BatchJobStore(tmp_path)
    service = OpenRouterBatchService(
        OpenRouterBatchClient(
            api_key="test-key",
            chat_completions_url=CHAT_URL,
            transport=httpx.MockTransport(provider),
        ),
        store,
    )
    runtime, replies = _runtime(service=service)

    await batch_module.batch_command(
        runtime,
        _update(f"/batch submit --model {DEEPSEEK} write a haiku"),
        SimpleNamespace(args=[]),
    )

    job = store.list_jobs()[0]
    assert user_state(job) == STATE_FAILED
    text = replies[-1]
    assert "failed" in text
    assert "model is not available for batch" in text
    assert job.job_id in text

    # Status on the failed job reports it again without another HTTP call.
    before = len(provider.calls)
    await batch_module.batch_command(
        runtime, _update(f"/batch status {job.job_id}"), SimpleNamespace(args=[])
    )
    assert "failed" in replies[-1]
    assert len(provider.calls) == before


@pytest.mark.asyncio
async def test_an_unknown_submission_outcome_keeps_the_job_id_and_refuses_retry(tmp_path):
    provider = Provider(transport_error=True)
    store = BatchJobStore(tmp_path)
    service = OpenRouterBatchService(
        OpenRouterBatchClient(
            api_key="test-key",
            chat_completions_url=CHAT_URL,
            transport=httpx.MockTransport(provider),
        ),
        store,
    )
    runtime, replies = _runtime(service=service)

    await batch_module.batch_command(
        runtime,
        _update(f"/batch submit --model {DEEPSEEK} write a haiku"),
        SimpleNamespace(args=[]),
    )

    job = store.list_jobs()[0]
    assert user_state(job) == STATE_UNCONFIRMED
    text = replies[-1]
    assert job.job_id in text
    assert "unconfirmed" in text
    # The hint tells the user to check before re-sending the same work.
    assert "/batch status" in text

    await batch_module.batch_command(
        runtime, _update(f"/batch retry {job.job_id}"), SimpleNamespace(args=[])
    )
    assert "only a submission the provider definitely rejected" in replies[-1]


@pytest.mark.asyncio
async def test_retry_is_offered_for_a_definitely_rejected_submission(tmp_path):
    provider = Provider(reject_create=True)
    store = BatchJobStore(tmp_path)
    service = OpenRouterBatchService(
        OpenRouterBatchClient(
            api_key="test-key",
            chat_completions_url=CHAT_URL,
            transport=httpx.MockTransport(provider),
        ),
        store,
    )
    runtime, replies = _runtime(service=service)

    await batch_module.batch_command(
        runtime,
        _update(f"/batch submit --model {DEEPSEEK} write a haiku"),
        SimpleNamespace(args=[]),
    )
    job_id = store.list_jobs()[0].job_id

    # The provider recovers: the same content may be sent again, exactly once.
    provider.reject_create = False
    await batch_module.batch_command(
        runtime, _update(f"/batch retry {job_id}"), SimpleNamespace(args=[])
    )

    job = store.get(job_id)
    assert job.batch_id == "batch-1"
    assert user_state(job) == STATE_QUEUED
    assert job.job_id in replies[-1]
    assert len(provider.submissions) == 1


# ---------------------------------------------------------------------------
# Refusals that never reach the network
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_unknown_model_is_refused_locally_and_lists_the_alternatives(tmp_path):
    provider = Provider()
    runtime, replies = _runtime(service=_service(tmp_path, provider))

    await batch_module.batch_command(
        runtime,
        _update("/batch submit --model nope/not-a-batch-model do something"),
        SimpleNamespace(args=[]),
    )

    text = replies[-1]
    assert "nope/not-a-batch-model" in text
    assert DEEPSEEK in text
    assert not provider.calls, "a local typo must not cost a provider round trip"


@pytest.mark.asyncio
async def test_submit_without_a_prompt_says_what_is_missing(tmp_path):
    provider = Provider()
    runtime, replies = _runtime(service=_service(tmp_path, provider))

    await batch_module.batch_command(
        runtime, _update("/batch submit"), SimpleNamespace(args=[])
    )

    assert "Missing prompt" in replies[-1]
    assert not provider.calls


@pytest.mark.asyncio
async def test_an_unknown_job_id_is_reported_as_such(tmp_path):
    provider = Provider()
    runtime, replies = _runtime(service=_service(tmp_path, provider))

    await batch_module.batch_command(
        runtime, _update("/batch status deadbeef00"), SimpleNamespace(args=[])
    )

    assert "No batch job matches deadbeef00" in replies[-1]


# ---------------------------------------------------------------------------
# Provider resolution (no injected service)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_current_herv3_target_is_the_default_model(tmp_path):
    provider = Provider()
    service = _service(tmp_path, provider)
    backend = Backend(service)
    manager = Manager(backend, model=DEEPSEEK)
    runtime, replies = _runtime(manager=manager)

    await batch_module.batch_command(
        runtime, _update("/batch submit write a haiku"), SimpleNamespace(args=[])
    )

    assert manager.calls == [("openrouter-api", DEEPSEEK, None)]
    assert provider.submissions[0]["model"] == DEEPSEEK
    assert backend.shutdown_called, "the ephemeral backend must be released"
    assert BatchJobStore(tmp_path).list_jobs()[0].job_id in replies[-1]


@pytest.mark.asyncio
async def test_a_provider_without_a_batch_path_is_named_in_the_refusal(tmp_path):
    class NoBatch:
        async def shutdown(self):
            return None

    manager = Manager(NoBatch(), model=DEEPSEEK, provider="ollama")
    runtime, replies = _runtime(manager=manager)

    await batch_module.batch_command(
        runtime, _update("/batch submit write a haiku"), SimpleNamespace(args=[])
    )

    text = replies[-1]
    assert "ollama" in text
    assert "asynchronous batch path" in text


@pytest.mark.asyncio
async def test_privacy_level_two_uses_the_qualified_provider_path(tmp_path):
    provider = Provider()
    service = _service(tmp_path, provider)
    backend = Backend(service)
    manager = Manager(backend, model=DEEPSEEK)
    manager.privacy_level = 2
    runtime, _replies = _runtime(manager=manager)

    await batch_module.batch_command(
        runtime, _update("/batch submit write a haiku"), SimpleNamespace(args=[])
    )

    assert manager.calls == [("qualified", "openrouter-api", DEEPSEEK)]


@pytest.mark.asyncio
async def test_no_provider_at_all_is_reported_instead_of_crashing(tmp_path):
    runtime, replies = _runtime(manager=None)

    await batch_module.batch_command(
        runtime, _update("/batch submit write a haiku"), SimpleNamespace(args=[])
    )

    assert "no HERV3 Provider" in replies[-1]


# ---------------------------------------------------------------------------
# Rendering and lookup helpers
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_provider_text_is_escaped_in_the_results_card(tmp_path):
    provider = Provider(statuses=["completed"], result_texts=["<b>not markup</b>"])
    store = BatchJobStore(tmp_path)
    service = OpenRouterBatchService(
        OpenRouterBatchClient(
            api_key="test-key",
            chat_completions_url=CHAT_URL,
            transport=httpx.MockTransport(provider),
        ),
        store,
    )
    runtime, replies = _runtime(service=service)

    await batch_module.batch_command(
        runtime,
        _update(f"/batch submit --model {DEEPSEEK} say it"),
        SimpleNamespace(args=[]),
    )
    job_id = store.list_jobs()[0].job_id
    await batch_module.batch_command(
        runtime, _update(f"/batch results {job_id}"), SimpleNamespace(args=[])
    )

    assert "&lt;b&gt;not markup&lt;/b&gt;" in replies[-1]
    assert "<b>not markup</b>" not in replies[-1]


def test_a_job_prefix_resolves_and_an_ambiguous_prefix_is_refused(tmp_path):
    store = BatchJobStore(tmp_path)
    first = store.save(
        BatchJob(
            job_id="job-aaaa-1",
            idempotency_key="k1",
            base_model_id=DEEPSEEK,
            reasoning_effort=None,
        )
    )
    store.save(
        BatchJob(
            job_id="job-aaaab-2",
            idempotency_key="k2",
            base_model_id=DEEPSEEK,
            reasoning_effort=None,
        )
    )

    assert BatchEntryService.find(SimpleNamespace(store=store), "job-aaaa-1").job_id == first.job_id
    with pytest.raises(BatchEntryError) as ambiguous:
        BatchEntryService.find(SimpleNamespace(store=store), "job-aaaa")
    assert ambiguous.value.code == "ambiguous"


def test_user_state_maps_every_service_state_to_a_visible_bucket():
    def job(state: str) -> BatchJob:
        return BatchJob(
            job_id="job-x",
            idempotency_key="k",
            base_model_id=DEEPSEEK,
            reasoning_effort=None,
            state=state,
        )

    assert user_state(job("prepared")) == STATE_QUEUED
    assert user_state(job("submitting")) == STATE_QUEUED
    assert user_state(job("accepted")) == STATE_QUEUED
    assert user_state(job("processing")) == STATE_RUNNING
    assert user_state(job("completed")) == STATE_COMPLETED
    assert user_state(job("completed_with_errors")) == STATE_COMPLETED
    assert user_state(job("failed")) == STATE_FAILED
    assert user_state(job("expired")) == STATE_FAILED
    assert user_state(job("cancelled")) == STATE_FAILED
    assert user_state(job("submission_unconfirmed")) == STATE_UNCONFIRMED
# HASHI-Fingerprint: hfp_ceaf7b2dcca74137acdd9c628cd9e1d9
