"""OpenRouter Batch path: catalogue, realtime guard, submission and recovery."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest

from adapters.openrouter_api import OpenRouterAdapter
from adapters.openrouter_batch import (
    BATCH_MODELS,
    BatchJob,
    BatchJobStore,
    BatchModelNotSupported,
    BatchOutcomeUnknown,
    BatchReasoningEffortError,
    BatchRequestRejected,
    BatchSubmissionUnconfirmed,
    JOB_STATE_ACCEPTED,
    JOB_STATE_COMPLETED,
    JOB_STATE_COMPLETED_WITH_ERRORS,
    JOB_STATE_EXPIRED,
    JOB_STATE_FAILED,
    JOB_STATE_PROCESSING,
    JOB_STATE_SUBMITTING,
    JOB_STATE_UNCONFIRMED,
    OpenRouterBatchClient,
    OpenRouterBatchService,
    RealtimeBatchModelError,
    assert_realtime_model_allowed,
    base_model_id,
    batch_api_root,
    build_batch_item,
    is_batch_variant,
    map_provider_status,
    resolve_batch_spec,
)

DEEPSEEK = "deepseek/deepseek-v4.1-flash-1017"
GEMINI = "google/gemini-4-neon"
CHAT_URL = "https://openrouter.invalid/api/v1/chat/completions"


class Recorder:
    """Records every HTTP request and answers from a callable."""

    def __init__(self, responder):
        self.responder = responder
        self.calls: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        return self.responder(request)

    def posts(self) -> list[httpx.Request]:
        return [call for call in self.calls if call.method == "POST"]

    def gets(self, needle: str = "") -> list[httpx.Request]:
        return [
            call
            for call in self.calls
            if call.method == "GET" and needle in str(call.url)
        ]


def _service(tmp_path, recorder, *, api_key: str = "test-key") -> OpenRouterBatchService:
    client = OpenRouterBatchClient(
        api_key=api_key,
        chat_completions_url=CHAT_URL,
        transport=httpx.MockTransport(recorder),
    )
    return OpenRouterBatchService(client, BatchJobStore(tmp_path))


def _ok(request: httpx.Request, payload) -> httpx.Response:
    return httpx.Response(200, json=payload, request=request)


def _messages(text: str = "say hello") -> list[dict]:
    return [{"role": "user", "content": text}]


# ---------------------------------------------------------------------------
# Catalogue and reasoning tiers
# ---------------------------------------------------------------------------


def test_catalogue_publishes_both_models_and_their_tiers():
    assert set(BATCH_MODELS) == {DEEPSEEK, GEMINI}
    deepseek = BATCH_MODELS[DEEPSEEK]
    assert deepseek.reasoning_efforts == ("none", "low", "high", "max")
    assert deepseek.default_reasoning_effort == "high"
    assert deepseek.reasoning_required is False
    gemini = BATCH_MODELS[GEMINI]
    assert gemini.reasoning_efforts == ("low", "medium", "high", "xhigh")
    assert gemini.default_reasoning_effort == "medium"
    assert gemini.reasoning_required is True


def test_base_and_batch_ids_resolve_to_the_same_spec():
    assert resolve_batch_spec(DEEPSEEK) is BATCH_MODELS[DEEPSEEK]
    assert resolve_batch_spec(DEEPSEEK + ":batch") is BATCH_MODELS[DEEPSEEK]
    assert base_model_id(DEEPSEEK + ":batch") == DEEPSEEK
    assert is_batch_variant(DEEPSEEK + ":batch") is True
    assert is_batch_variant(DEEPSEEK) is False


def test_unknown_model_is_rejected_with_the_known_list():
    with pytest.raises(BatchModelNotSupported) as error:
        resolve_batch_spec("openai/gpt-nope")
    assert DEEPSEEK in str(error.value)
    assert GEMINI in str(error.value)


def test_published_defaults_apply_when_no_tier_is_given():
    assert resolve_batch_spec(DEEPSEEK).normalise_effort(None) == "high"
    assert resolve_batch_spec(GEMINI).normalise_effort(None) == "medium"
    assert resolve_batch_spec(GEMINI).normalise_effort("HIGH") == "high"


def test_unpublished_tiers_are_rejected_per_model():
    with pytest.raises(BatchReasoningEffortError) as error:
        resolve_batch_spec(DEEPSEEK).normalise_effort("medium")
    assert "none, low, high, max" in str(error.value)
    # Reasoning is mandatory for Gemini: there is no tier that disables it.
    with pytest.raises(BatchReasoningEffortError):
        resolve_batch_spec(GEMINI).normalise_effort("none")


def test_batch_item_submits_the_base_id_and_the_resolved_reasoning():
    item = build_batch_item(_messages(), model=GEMINI + ":batch")

    assert item["custom_id"] == "item-1"
    assert item["body"]["model"] == GEMINI
    assert item["body"]["reasoning"] == {"enabled": True, "effort": "medium", "exclude": False}
    assert "stream" not in item["body"]


def test_deepseek_none_tier_disables_reasoning_explicitly():
    item = build_batch_item(_messages(), model=DEEPSEEK, reasoning_effort="none")

    assert item["body"]["reasoning"] == {"enabled": False}


# ---------------------------------------------------------------------------
# Realtime guard
# ---------------------------------------------------------------------------


def test_realtime_entry_rejects_the_batch_variant():
    with pytest.raises(RealtimeBatchModelError) as error:
        assert_realtime_model_allowed(DEEPSEEK + ":batch")
    assert "realtime chat" in str(error.value)
    # The base id stays selectable for Chat Completions.
    assert_realtime_model_allowed(DEEPSEEK) is None


def _adapter(tmp_path, model: str) -> OpenRouterAdapter:
    config = SimpleNamespace(
        name="nana",
        model=model,
        workspace_dir=tmp_path,
        system_md=None,
        extra={},
    )
    return OpenRouterAdapter(
        config,
        SimpleNamespace(
            openrouter_url=CHAT_URL,
            bridge_home=tmp_path,
            base_logs_dir=None,
            project_root=None,
        ),
        api_key="test-key",
    )


def test_adapter_refuses_to_start_on_a_batch_only_model(tmp_path):
    with pytest.raises(RealtimeBatchModelError):
        _adapter(tmp_path, DEEPSEEK + ":batch")


def test_adapter_refuses_a_runtime_switch_to_the_batch_variant(tmp_path):
    adapter = _adapter(tmp_path, "qwen/qwen3.7-flash")
    adapter.config.model = GEMINI + ":batch"

    with pytest.raises(RealtimeBatchModelError):
        adapter._build_payload(_messages())


def test_adapter_builds_the_batch_service_from_its_own_credentials(tmp_path):
    adapter = _adapter(tmp_path, "qwen/qwen3.7-flash")

    service = adapter.create_batch_service()

    assert service.client.root == "https://openrouter.invalid/api/v1"
    assert service.client._headers["Authorization"] == "Bearer test-key"
    assert service.store.root == tmp_path / "state" / "openrouter_batches"


def test_batch_api_root_is_derived_from_the_chat_url():
    assert batch_api_root(CHAT_URL) == "https://openrouter.invalid/api/v1"
    assert batch_api_root("https://openrouter.ai/api/v1/chat") == "https://openrouter.ai/api/v1"


# ---------------------------------------------------------------------------
# Submission
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_submission_posts_once_and_records_the_batch_id(tmp_path):
    recorder = Recorder(
        lambda request: _ok(request, {"id": "batch-1", "status": "validating"})
    )
    service = _service(tmp_path, recorder)

    job = await service.submit(_messages(), model=DEEPSEEK)

    assert job.state == JOB_STATE_ACCEPTED
    assert job.batch_id == "batch-1"
    assert job.reasoning_effort == "high"
    assert len(recorder.posts()) == 1
    sent = json.loads(recorder.posts()[0].content)
    assert sent["requests"][0]["body"]["model"] == DEEPSEEK
    assert sent["requests"][0]["body"]["reasoning"]["effort"] == "high"


@pytest.mark.asyncio
async def test_the_same_content_is_never_submitted_twice(tmp_path):
    recorder = Recorder(lambda request: _ok(request, {"id": "batch-1", "status": "validating"}))
    service = _service(tmp_path, recorder)

    first = await service.submit(_messages(), model=DEEPSEEK)
    second = await service.submit(_messages(), model=DEEPSEEK)

    assert first.job_id == second.job_id
    assert first.batch_id == second.batch_id
    assert len(recorder.posts()) == 1


@pytest.mark.asyncio
async def test_a_definite_rejection_fails_the_job_and_allows_an_explicit_retry(tmp_path):
    answers = [
        httpx.Response(400, json={"error": {"message": "bad model"}}),
        None,
    ]

    def responder(request: httpx.Request) -> httpx.Response:
        answer = answers.pop(0)
        if answer is not None:
            answer.request = request
            return answer
        return _ok(request, {"id": "batch-2", "status": "validating"})

    recorder = Recorder(responder)
    service = _service(tmp_path, recorder)

    rejected = await service.submit(_messages(), model=DEEPSEEK)
    assert rejected.state == JOB_STATE_FAILED
    assert rejected.batch_id is None
    assert "rejected" in (rejected.error or "")

    retried = await service.submit(_messages(), model=DEEPSEEK)
    assert retried.job_id == rejected.job_id
    assert retried.state == JOB_STATE_ACCEPTED
    assert retried.batch_id == "batch-2"
    assert len(recorder.posts()) == 2


@pytest.mark.asyncio
async def test_an_unknown_outcome_is_never_resubmitted(tmp_path):
    def responder(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            raise httpx.ConnectError("connection reset", request=request)
        return _ok(request, {"data": []})

    recorder = Recorder(responder)
    service = _service(tmp_path, recorder)

    job = await service.submit(_messages(), model=DEEPSEEK)
    assert job.state == JOB_STATE_UNCONFIRMED
    assert job.batch_id is None

    with pytest.raises(BatchSubmissionUnconfirmed):
        await service.submit(_messages(), model=DEEPSEEK)

    assert len(recorder.posts()) == 1


@pytest.mark.asyncio
async def test_an_operator_release_is_the_only_way_back_from_unconfirmed(tmp_path):
    attempts = {"posts": 0}

    def responder(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            attempts["posts"] += 1
            if attempts["posts"] == 1:
                raise httpx.ConnectError("reset", request=request)
            return _ok(request, {"id": "batch-9", "status": "validating"})
        return _ok(request, {"data": []})

    service = _service(tmp_path, Recorder(responder))
    job = await service.submit(_messages(), model=DEEPSEEK)
    assert job.state == JOB_STATE_UNCONFIRMED

    released = service.release_unconfirmed(job.job_id, reason="provider list has no such batch")
    assert released.state == JOB_STATE_FAILED
    assert released.retryable is True

    retried = await service.submit(_messages(), model=DEEPSEEK)

    assert retried.batch_id == "batch-9"
    assert attempts["posts"] == 2


@pytest.mark.asyncio
async def test_a_server_error_is_treated_as_an_unknown_outcome(tmp_path):
    def responder(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(502, text="bad gateway", request=request)
        return _ok(request, {"data": []})

    recorder = Recorder(responder)
    service = _service(tmp_path, recorder)

    job = await service.submit(_messages(), model=DEEPSEEK)

    assert job.state == JOB_STATE_UNCONFIRMED
    assert len(recorder.posts()) == 1


@pytest.mark.asyncio
async def test_reconciliation_adopts_the_matching_provider_batch(tmp_path):
    def responder(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            raise httpx.ConnectError("timed out", request=request)
        return _ok(
            request,
            {
                "data": [
                    {
                        "id": "batch-remote",
                        "status": "in_progress",
                        "model": DEEPSEEK,
                        "created_at": datetime.now(timezone.utc).isoformat(),
                    }
                ]
            },
        )

    recorder = Recorder(responder)
    service = _service(tmp_path, recorder)

    job = await service.submit(_messages(), model=DEEPSEEK)

    assert job.batch_id == "batch-remote"
    assert job.state == JOB_STATE_PROCESSING
    assert len(recorder.posts()) == 1


@pytest.mark.asyncio
async def test_reconciliation_without_a_unique_match_keeps_the_job_parked(tmp_path):
    def responder(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            raise httpx.ConnectError("timed out", request=request)
        created = datetime.now(timezone.utc).isoformat()
        return _ok(
            request,
            {
                "data": [
                    {"id": "batch-a", "status": "in_progress", "model": DEEPSEEK, "created_at": created},
                    {"id": "batch-b", "status": "in_progress", "model": DEEPSEEK, "created_at": created},
                ]
            },
        )

    recorder = Recorder(responder)
    service = _service(tmp_path, recorder)

    job = await service.submit(_messages(), model=DEEPSEEK)

    assert job.state == JOB_STATE_UNCONFIRMED
    assert job.batch_id is None
    assert "2 matching" in (job.error or "")


@pytest.mark.asyncio
async def test_restart_recovery_parks_in_flight_jobs_and_reconciles_them(tmp_path):
    recorder = Recorder(
        lambda request: _ok(
            request,
            {
                "data": [
                    {
                        "id": "batch-adopted",
                        "status": "in_progress",
                        "model": DEEPSEEK,
                        "created_at": datetime.now(timezone.utc).isoformat(),
                    }
                ]
            },
        )
    )
    store = BatchJobStore(tmp_path)
    client = OpenRouterBatchClient(
        api_key="k", chat_completions_url=CHAT_URL, transport=httpx.MockTransport(recorder)
    )
    service = OpenRouterBatchService(client, store)

    # A crash between "submitting" and "accepted" leaves this record behind.
    job = BatchJob(
        job_id="job-crashed",
        idempotency_key="batch-key",
        base_model_id=DEEPSEEK,
        reasoning_effort="high",
        items=[{"custom_id": "item-1", "body": {"model": DEEPSEEK, "messages": _messages()}}],
        state=JOB_STATE_SUBMITTING,
        submitted_at=datetime.now(timezone.utc).isoformat(),
    )
    store.save(job)

    recovered = await service.recover()

    assert [item.job_id for item in recovered] == ["job-crashed"]
    assert recovered[0].batch_id == "batch-adopted"
    assert recovered[0].state == JOB_STATE_PROCESSING
    assert recorder.posts() == []


# ---------------------------------------------------------------------------
# Polling and results
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_refresh_keeps_a_running_batch_in_processing(tmp_path):
    def responder(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return _ok(request, {"id": "batch-1", "status": "validating"})
        return _ok(request, {"id": "batch-1", "status": "in_progress"})

    recorder = Recorder(responder)
    service = _service(tmp_path, recorder)
    job = await service.submit(_messages(), model=DEEPSEEK)

    refreshed = await service.refresh(job.job_id)

    assert refreshed.state == JOB_STATE_PROCESSING
    assert refreshed.provider_status == "in_progress"
    assert refreshed.is_terminal is False


@pytest.mark.asyncio
async def test_a_completed_batch_collects_every_item_and_its_errors(tmp_path):
    def responder(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return _ok(request, {"id": "batch-1", "status": "validating"})
        if "/results" in str(request.url):
            return _ok(
                request,
                {
                    "data": [
                        {
                            "custom_id": "item-1",
                            "response": {
                                "body": {
                                    "choices": [
                                        {"message": {"content": "hello"}, "finish_reason": "stop"}
                                    ],
                                    "usage": {"prompt_tokens": 5, "completion_tokens": 2, "cost": 0.0001},
                                }
                            },
                        },
                        {"custom_id": "item-2", "error": {"code": "content_filter", "message": "blocked"}},
                    ]
                },
            )
        return _ok(request, {"id": "batch-1", "status": "completed"})

    recorder = Recorder(responder)
    service = _service(tmp_path, recorder)
    job = await service.submit(_messages(), model=GEMINI)

    refreshed = await service.refresh(job.job_id)

    assert refreshed.state == JOB_STATE_COMPLETED_WITH_ERRORS
    assert refreshed.result_counts == {"total": 2, "ok": 1, "failed": 1}
    assert refreshed.results[0]["text"] == "hello"
    assert refreshed.results[0]["usage"]["completion_tokens"] == 2
    assert refreshed.results[1]["error"]["code"] == "content_filter"


@pytest.mark.asyncio
async def test_a_clean_completion_is_reported_as_completed(tmp_path):
    def responder(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return _ok(request, {"id": "batch-1", "status": "validating"})
        if "/results" in str(request.url):
            return _ok(
                request,
                {"data": [{"custom_id": "item-1", "response": {"body": {"choices": [{"message": {"content": "ok"}}]}}}]},
            )
        return _ok(request, {"id": "batch-1", "status": "completed"})

    service = _service(tmp_path, Recorder(responder))
    job = await service.submit(_messages(), model=DEEPSEEK)

    refreshed = await service.refresh(job.job_id)

    assert refreshed.state == JOB_STATE_COMPLETED
    assert refreshed.error is None


@pytest.mark.asyncio
async def test_an_expired_batch_is_terminal_and_does_not_fetch_results(tmp_path):
    def responder(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return _ok(request, {"id": "batch-1", "status": "validating"})
        return _ok(request, {"id": "batch-1", "status": "expired"})

    recorder = Recorder(responder)
    service = _service(tmp_path, recorder)
    job = await service.submit(_messages(), model=DEEPSEEK)

    refreshed = await service.refresh(job.job_id)

    assert refreshed.state == JOB_STATE_EXPIRED
    assert refreshed.is_terminal is True
    assert recorder.gets("/results") == []


@pytest.mark.asyncio
async def test_a_failed_result_read_keeps_the_job_open_without_resubmitting(tmp_path):
    def responder(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return _ok(request, {"id": "batch-1", "status": "validating"})
        if "/results" in str(request.url):
            raise httpx.ReadTimeout("slow", request=request)
        return _ok(request, {"id": "batch-1", "status": "completed"})

    recorder = Recorder(responder)
    service = _service(tmp_path, recorder)
    job = await service.submit(_messages(), model=DEEPSEEK)

    refreshed = await service.refresh(job.job_id)

    assert refreshed.state == JOB_STATE_PROCESSING
    assert "result fetch deferred" in (refreshed.error or "")
    assert len(recorder.posts()) == 1


def test_unknown_provider_status_is_never_reported_as_final():
    assert map_provider_status("something-new") == JOB_STATE_PROCESSING
    assert map_provider_status("validating") == JOB_STATE_ACCEPTED
    assert map_provider_status("EXPIRED") == JOB_STATE_EXPIRED


# ---------------------------------------------------------------------------
# Durability
# ---------------------------------------------------------------------------


def test_jobs_survive_a_new_store_instance(tmp_path):
    store = BatchJobStore(tmp_path)
    job = BatchJob(
        job_id="job-1",
        idempotency_key="key-1",
        base_model_id=DEEPSEEK,
        reasoning_effort="high",
        items=[{"custom_id": "item-1", "body": {"model": DEEPSEEK, "messages": []}}],
        state=JOB_STATE_ACCEPTED,
        batch_id="batch-1",
    )
    store.save(job)

    reloaded = BatchJobStore(tmp_path).get("job-1")

    assert reloaded.idempotency_key == "key-1"
    assert reloaded.batch_id == "batch-1"
    assert reloaded.state == JOB_STATE_ACCEPTED
    assert BatchJobStore(tmp_path).find_by_key("key-1").job_id == "job-1"
# HASHI-Fingerprint: hfp_b877177f014c4a9095344765c3b5d6a2
