"""OpenRouter Batch path: catalogue, realtime guard, submission and recovery."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from adapters.openrouter_api import OpenRouterAdapter
from adapters.openrouter_batch import (
    BATCH_ENDPOINT,
    BATCH_MODELS,
    BatchJob,
    BatchJobStore,
    BatchModelNotSupported,
    BatchOutcomeUnknown,
    BatchReasoningEffortError,
    BatchRequestRejected,
    BatchResultsNotReady,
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


class BatchContractStub:
    """Independent stand-in for the documented ``/api/v1/batches`` contract.

    It accepts only the documented shapes, so it fails the same way the real
    service does when the client drifts:

    * the create body must carry the outer ``model`` and ``endpoint`` before
      ``requests`` (a flat ``{"requests": [...]}`` gets 400);
    * results are paged with ``cursor`` (``offset`` gets 400);
    * an unready result read answers 409.
    """

    def __init__(self, *, results=None, not_ready_reads: int = 0, page_size: int = 1):
        self.calls: list[httpx.Request] = []
        self.submissions: list[dict] = []
        self.results = list(results or [])
        self.not_ready_reads = not_ready_reads
        self.page_size = max(1, int(page_size))
        self.batch_seq = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        if request.method == "POST":
            body = json.loads(request.content)
            if list(body)[:3] != ["model", "endpoint", "requests"]:
                return httpx.Response(400, json={"error": "batch envelope"}, request=request)
            if body["endpoint"] != BATCH_ENDPOINT:
                return httpx.Response(400, json={"error": "endpoint"}, request=request)
            self.submissions.append(body)
            self.batch_seq += 1
            return httpx.Response(
                200,
                json={"id": f"batch-{self.batch_seq}", "status": "validating", "model": body["model"]},
                request=request,
            )
        if "/results" in str(request.url):
            if "offset" in str(request.url):
                return httpx.Response(400, json={"error": "offset"}, request=request)
            if self.not_ready_reads > 0:
                self.not_ready_reads -= 1
                return httpx.Response(409, json={"error": "not ready"}, request=request)
            start = int(request.url.params.get("cursor") or 0)
            page = self.results[start : start + self.page_size]
            payload: dict = {"data": page}
            if start + self.page_size < len(self.results):
                payload["next_cursor"] = str(start + self.page_size)
            return httpx.Response(200, json=payload, request=request)
        return httpx.Response(200, json={"id": "batch-1", "status": "completed"}, request=request)

    def result_urls(self) -> list[str]:
        return [str(call.url) for call in self.calls if "/results" in str(call.url)]


def _result_item(custom_id: str, text: str = "ok") -> dict:
    return {
        "custom_id": custom_id,
        "response": {"body": {"choices": [{"message": {"content": text}}]}},
    }


def _submitted_custom_ids(recorder: "Recorder") -> list[str]:
    """The ids this instance actually sent, which is what a provider echoes."""

    posts = recorder.posts()
    assert posts, "no submission was recorded"
    payload = json.loads(posts[0].content)
    return [entry["custom_id"] for entry in payload["requests"]]


def _seed_job(store: BatchJobStore, custom_ids, *, model: str = DEEPSEEK) -> BatchJob:
    job = BatchJob(
        job_id="job-" + "-".join(custom_ids),
        idempotency_key="key-" + "-".join(custom_ids),
        base_model_id=model,
        reasoning_effort="high",
        items=[
            {"custom_id": custom_id, "body": {"model": model, "messages": _messages()}}
            for custom_id in custom_ids
        ],
        state=JOB_STATE_ACCEPTED,
        batch_id="batch-1",
        submitted_at=datetime.now(timezone.utc).isoformat(),
    )
    return store.save(job)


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
async def test_the_submission_carries_the_documented_outer_envelope(tmp_path):
    stub = BatchContractStub()
    service = _service(tmp_path, stub)

    job = await service.submit(_messages(), model=DEEPSEEK)

    assert job.state == JOB_STATE_ACCEPTED
    assert stub.submissions, "the contract stub rejected the create body"
    sent = stub.submissions[0]
    # Order matters: the provider documents model and endpoint before requests.
    assert list(sent) == ["model", "endpoint", "requests"]
    assert sent["model"] == DEEPSEEK
    assert sent["endpoint"] == BATCH_ENDPOINT == "/v1/chat/completions"
    assert sent["requests"][0]["body"]["model"] == DEEPSEEK


def test_the_contract_stub_rejects_the_previous_flat_body():
    stub = BatchContractStub()

    answer = stub(
        httpx.Request(
            "POST", "https://openrouter.invalid/api/v1/batches", json={"requests": []}
        )
    )

    assert answer.status_code == 400


@pytest.mark.asyncio
async def test_two_instances_on_one_directory_submit_the_same_content_once(tmp_path):
    recorder = Recorder(lambda request: _ok(request, {"id": "batch-1", "status": "validating"}))
    service_a = _service(tmp_path, recorder)
    service_b = _service(tmp_path, recorder)

    first, second = await asyncio.gather(
        service_a.submit(_messages("shared work"), model=DEEPSEEK),
        service_b.submit(_messages("shared work"), model=DEEPSEEK),
    )

    assert len(recorder.posts()) == 1, "the second instance sent a duplicate submission"
    assert first.job_id == second.job_id
    assert len(BatchJobStore(tmp_path).list_jobs()) == 1


@pytest.mark.asyncio
async def test_a_live_claim_from_another_instance_is_not_taken_over(tmp_path):
    recorder = Recorder(lambda request: _ok(request, {"id": "batch-1", "status": "validating"}))
    service = _service(tmp_path, recorder)
    job, _ = service.prepare(_messages("in flight"), model=DEEPSEEK)

    other = BatchJobStore(tmp_path)
    claimed, started = other.begin_submission(job.job_id, owner="other-host:4242:abcd1234")
    assert started is True and claimed.state == JOB_STATE_SUBMITTING

    answer = await service.submit(_messages("in flight"), model=DEEPSEEK)

    assert recorder.posts() == [], "a second instance sent while the first was in flight"
    assert answer.state == JOB_STATE_SUBMITTING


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
                        "requests": [
                            {"custom_id": custom_id}
                            for custom_id in _submitted_custom_ids(recorder)
                        ],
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
                    {
                        "id": "batch-a",
                        "status": "in_progress",
                        "model": DEEPSEEK,
                        "created_at": created,
                        "requests": [
                            {"custom_id": custom_id}
                            for custom_id in _submitted_custom_ids(recorder)
                        ],
                    },
                    {
                        "id": "batch-b",
                        "status": "in_progress",
                        "model": DEEPSEEK,
                        "created_at": created,
                        "requests": [
                            {"custom_id": custom_id}
                            for custom_id in _submitted_custom_ids(recorder)
                        ],
                    },
                ]
            },
        )

    recorder = Recorder(responder)
    service = _service(tmp_path, recorder)

    job = await service.submit(_messages(), model=DEEPSEEK)

    assert job.state == JOB_STATE_UNCONFIRMED
    assert job.batch_id is None
    assert "2 verifiable matching" in (job.error or "")


@pytest.mark.asyncio
async def test_a_neighbouring_batch_is_never_adopted_without_matching_custom_ids(tmp_path):
    def responder(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            raise httpx.ConnectError("timed out", request=request)
        return _ok(
            request,
            {
                "data": [
                    {
                        "id": "batch-someone-else",
                        "status": "in_progress",
                        "model": DEEPSEEK,
                        "created_at": datetime.now(timezone.utc).isoformat(),
                        "requests": [{"custom_id": "item-other-work"}],
                    }
                ]
            },
        )

    recorder = Recorder(responder)
    service = _service(tmp_path, recorder)

    job = await service.submit(_messages(), model=DEEPSEEK)

    assert job.state == JOB_STATE_UNCONFIRMED
    assert job.batch_id is None
    assert "verifiable" in (job.error or "")
    assert len(recorder.posts()) == 1


@pytest.mark.asyncio
async def test_a_batch_without_published_custom_ids_is_never_adopted(tmp_path):
    def responder(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            raise httpx.ConnectError("reset", request=request)
        return _ok(
            request,
            {
                "data": [
                    {
                        "id": "batch-opaque",
                        "status": "in_progress",
                        "model": DEEPSEEK,
                        "created_at": datetime.now(timezone.utc).isoformat(),
                    }
                ]
            },
        )

    service = _service(tmp_path, Recorder(responder))

    job = await service.submit(_messages(), model=DEEPSEEK)

    assert job.state == JOB_STATE_UNCONFIRMED
    assert job.batch_id is None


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
                        "requests": [{"custom_id": "item-1"}],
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
                            "custom_id": _submitted_custom_ids(recorder)[0],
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
                {
                    "data": [
                        {
                            "custom_id": _submitted_custom_ids(recorder)[0],
                            "response": {"body": {"choices": [{"message": {"content": "ok"}}]}},
                        }
                    ]
                },
            )
        return _ok(request, {"id": "batch-1", "status": "completed"})

    recorder = Recorder(responder)
    service = _service(tmp_path, recorder)
    job = await service.submit(_messages(), model=DEEPSEEK)

    refreshed = await service.refresh(job.job_id)

    assert refreshed.state == JOB_STATE_COMPLETED
    assert refreshed.error is None


@pytest.mark.asyncio
async def test_a_409_on_the_result_read_surfaces_as_not_ready(tmp_path):
    stub = BatchContractStub(not_ready_reads=1)
    client = OpenRouterBatchClient(
        api_key="k", chat_completions_url=CHAT_URL, transport=httpx.MockTransport(stub)
    )
    try:
        with pytest.raises(BatchResultsNotReady):
            await client.get_batch_results("batch-1")
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_results_are_read_page_by_page_with_the_provider_cursor(tmp_path):
    stub = BatchContractStub(results=[_result_item("item-1", "first"), _result_item("item-2", "second")])
    store = BatchJobStore(tmp_path)
    job = _seed_job(store, ["item-1", "item-2"])
    service = OpenRouterBatchService(
        OpenRouterBatchClient(
            api_key="k", chat_completions_url=CHAT_URL, transport=httpx.MockTransport(stub)
        ),
        store,
    )

    done = await service.refresh(job.job_id)

    assert done.state == JOB_STATE_COMPLETED
    assert [item["custom_id"] for item in done.results] == ["item-1", "item-2"]
    urls = stub.result_urls()
    assert len(urls) == 2, "a single page was treated as the whole result set"
    assert "offset" not in urls[0]
    assert "cursor=1" in urls[1]


@pytest.mark.asyncio
async def test_a_not_ready_result_read_keeps_polling_instead_of_failing(tmp_path):
    stub = BatchContractStub(results=[_result_item("item-1")], not_ready_reads=1)
    store = BatchJobStore(tmp_path)
    job = _seed_job(store, ["item-1"])
    service = OpenRouterBatchService(
        OpenRouterBatchClient(
            api_key="k", chat_completions_url=CHAT_URL, transport=httpx.MockTransport(stub)
        ),
        store,
    )

    waiting = await service.refresh(job.job_id)

    assert waiting.state == JOB_STATE_PROCESSING
    assert waiting.is_terminal is False
    assert "not ready" in (waiting.error or "")

    done = await service.refresh(job.job_id)

    assert done.state == JOB_STATE_COMPLETED
    assert done.batch_id == "batch-1"


@pytest.mark.asyncio
async def test_a_partial_result_set_is_not_reported_as_complete(tmp_path):
    stub = BatchContractStub(results=[_result_item("item-1")])
    store = BatchJobStore(tmp_path)
    job = _seed_job(store, ["item-1", "item-2"])
    service = OpenRouterBatchService(
        OpenRouterBatchClient(
            api_key="k", chat_completions_url=CHAT_URL, transport=httpx.MockTransport(stub)
        ),
        store,
    )

    partial = await service.refresh(job.job_id)

    assert partial.state == JOB_STATE_PROCESSING
    assert "results incomplete" in (partial.error or "")
    assert "1 of 2" in (partial.error or "")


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


_CLAIM_WORKER = '''
import importlib.util
import sys
from pathlib import Path

repo_root = Path(sys.argv[1])
spec = importlib.util.spec_from_file_location(
    "openrouter_batch_worker", repo_root / "adapters" / "openrouter_batch.py"
)
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)

store = module.BatchJobStore(Path(sys.argv[2]))
job = module.BatchJob(
    job_id="job-" + sys.argv[3],
    idempotency_key="shared-key",
    base_model_id="deepseek/deepseek-v4.1-flash-1017",
    reasoning_effort="high",
    items=[
        {
            "custom_id": "item-1",
            "body": {"model": "deepseek/deepseek-v4.1-flash-1017", "messages": []},
        }
    ],
)
_, created = store.claim_or_get(job)
print("created" if created else "existing")
'''


def test_the_submission_claim_is_atomic_across_processes(tmp_path):
    import subprocess
    import sys

    repo_root = Path(__file__).resolve().parents[1]
    worker = tmp_path / "claim_worker.py"
    worker.write_text(_CLAIM_WORKER, encoding="utf-8")
    store_dir = tmp_path / "store"

    processes = [
        subprocess.Popen(
            [sys.executable, str(worker), str(repo_root), str(store_dir), tag],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for tag in ("a", "b")
    ]
    answers = []
    for process in processes:
        out, err = process.communicate(timeout=180)
        assert process.returncode == 0, err
        answers.append(out.strip())

    assert sorted(answers) == ["created", "existing"]
    assert len(BatchJobStore(store_dir).list_jobs()) == 1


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


# ---------------------------------------------------------------------------
# Ownership evidence: the wire item id belongs to one submission only
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_two_different_contents_never_share_one_item_id(tmp_path):
    recorder = Recorder(lambda request: _ok(request, {"id": "batch-1", "status": "validating"}))
    service = _service(tmp_path, recorder)

    await service.submit(_messages("first task"), model=DEEPSEEK)
    await service.submit(_messages("second task"), model=DEEPSEEK)
    # The same content again is the same intended submission: it is not resent.
    await service.submit(_messages("first task"), model=DEEPSEEK)

    posts = recorder.posts()
    assert len(posts) == 2, "identical content must not produce a second submission"
    ids = [json.loads(post.content)["requests"][0]["custom_id"] for post in posts]
    assert ids[0] != ids[1], "two different submissions shared one item id"
    assert all(item_id.startswith("hashi-") for item_id in ids)
    assert "item-1" not in ids


@pytest.mark.asyncio
async def test_a_caller_label_is_namespaced_rather_than_used_as_proof(tmp_path):
    recorder = Recorder(lambda request: _ok(request, {"id": "batch-1", "status": "validating"}))
    service = _service(tmp_path, recorder)

    # Two unrelated contents both asking for the label "item-1" must still be
    # distinguishable on the wire, otherwise the label itself is the collision.
    await service.submit(_messages("one"), model=DEEPSEEK, custom_id="item-1")
    await service.submit(_messages("two"), model=DEEPSEEK, custom_id="item-1")

    ids = [json.loads(post.content)["requests"][0]["custom_id"] for post in recorder.posts()]
    assert len(ids) == 2
    assert ids[0] != ids[1]
    assert all(item_id.endswith("-item-1") for item_id in ids)


@pytest.mark.asyncio
async def test_a_batch_carrying_the_previous_default_item_id_is_not_adopted(tmp_path):
    def responder(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            raise httpx.ConnectError("timed out", request=request)
        return _ok(
            request,
            {
                "data": [
                    {
                        "id": "batch-legacy",
                        "status": "in_progress",
                        "model": DEEPSEEK,
                        "created_at": datetime.now(timezone.utc).isoformat(),
                        "requests": [{"custom_id": "item-1"}],
                    }
                ]
            },
        )

    recorder = Recorder(responder)
    service = _service(tmp_path, recorder)

    job = await service.submit(_messages(), model=DEEPSEEK)

    assert job.state == JOB_STATE_UNCONFIRMED
    assert job.batch_id is None
    assert len(recorder.posts()) == 1


@pytest.mark.asyncio
async def test_reconciliation_still_adopts_a_batch_that_echoes_our_own_ids(tmp_path):
    def responder(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            raise httpx.ConnectError("timed out", request=request)
        return _ok(
            request,
            {
                "data": [
                    {
                        "id": "batch-ours",
                        "status": "in_progress",
                        "model": DEEPSEEK,
                        "created_at": datetime.now(timezone.utc).isoformat(),
                        "requests": [
                            {"custom_id": custom_id}
                            for custom_id in _submitted_custom_ids(recorder)
                        ],
                    }
                ]
            },
        )

    recorder = Recorder(responder)
    service = _service(tmp_path, recorder)

    job = await service.submit(_messages(), model=DEEPSEEK)

    assert job.batch_id == "batch-ours"
    assert job.state == JOB_STATE_PROCESSING


# ---------------------------------------------------------------------------
# Out-of-order writes: a late answer never undoes a newer one
# ---------------------------------------------------------------------------


def test_a_late_write_cannot_rewind_a_completed_job(tmp_path):
    store = BatchJobStore(tmp_path)
    job = _seed_job(store, ["item-1"])
    # One instance read the record before the other instance's answer landed.
    stale = store.get(job.job_id)

    finished = store.get(job.job_id)
    finished.state = JOB_STATE_COMPLETED
    finished.completed_at = datetime.now(timezone.utc).isoformat()
    finished.error = None
    finished.results = [{"custom_id": "item-1", "ok": True, "text": "done"}]
    finished.result_counts = {"total": 1, "ok": 1, "failed": 0}
    store.save(finished)

    stale.state = JOB_STATE_PROCESSING
    stale.provider_status = "in_progress"
    stale.error = "results not ready; polling again"
    stale.results = []
    saved = store.save(stale)

    assert saved.state == JOB_STATE_COMPLETED
    assert saved.batch_id == "batch-1"
    assert [item["custom_id"] for item in saved.results] == ["item-1"]
    assert saved.result_counts == {"total": 1, "ok": 1, "failed": 0}
    assert store.get(job.job_id).results, "the stored record lost its results"


@pytest.mark.asyncio
async def test_a_late_poll_from_another_instance_cannot_erase_the_result(tmp_path):
    store = BatchJobStore(tmp_path)
    job = _seed_job(store, ["item-1"])

    read_happened = asyncio.Event()
    newer_saved = asyncio.Event()

    def newer(request: httpx.Request) -> httpx.Response:
        if "/results" in str(request.url):
            return _ok(
                request,
                {
                    "data": [
                        {
                            "custom_id": "item-1",
                            "response": {"body": {"choices": [{"message": {"content": "ok"}}]}},
                        }
                    ]
                },
            )
        return _ok(request, {"id": "batch-1", "status": "completed"})

    async def slower(request: httpx.Request) -> httpx.Response:
        if "/results" in str(request.url):  # pragma: no cover - never reached
            return _ok(request, {"data": []})
        # The job snapshot is already taken at this point; hold the answer
        # until the other instance has committed its newer one.
        read_happened.set()
        await newer_saved.wait()
        return _ok(request, {"id": "batch-1", "status": "in_progress"})

    slower_service = OpenRouterBatchService(
        OpenRouterBatchClient(
            api_key="k",
            chat_completions_url=CHAT_URL,
            transport=httpx.MockTransport(slower),
        ),
        BatchJobStore(tmp_path),
    )
    faster_service = OpenRouterBatchService(
        OpenRouterBatchClient(
            api_key="k",
            chat_completions_url=CHAT_URL,
            transport=httpx.MockTransport(newer),
        ),
        BatchJobStore(tmp_path),
    )

    slow_poll = asyncio.create_task(slower_service.refresh(job.job_id))
    await read_happened.wait()
    finished = await faster_service.refresh(job.job_id)
    assert finished.state == JOB_STATE_COMPLETED
    newer_saved.set()
    await slow_poll

    final = store.get(job.job_id)
    assert final.state == JOB_STATE_COMPLETED
    assert final.batch_id == "batch-1"
    assert [item["custom_id"] for item in final.results] == ["item-1"]
    assert final.result_counts == {"total": 1, "ok": 1, "failed": 0}


def _completed_snapshot(store: BatchJobStore, custom_id: str = "item-1") -> BatchJob:
    finished = store.get(_seed_job(store, [custom_id]).job_id)
    finished.state = JOB_STATE_COMPLETED
    finished.completed_at = datetime.now(timezone.utc).isoformat()
    finished.error = None
    finished.last_http_status = 200
    finished.results = [{"custom_id": custom_id, "ok": True, "text": "done"}]
    finished.result_counts = {"total": 1, "ok": 1, "failed": 0}
    return store.save(finished)


def test_a_late_terminal_failure_cannot_overwrite_a_settled_success(tmp_path):
    store = BatchJobStore(tmp_path)
    settled = _completed_snapshot(store)
    stale = store.get(settled.job_id)  # read before the newer answer landed

    stale.state = JOB_STATE_FAILED
    stale.last_http_status = 429
    stale.error = "result fetch rejected: rate limited"
    stale.completed_at = datetime.now(timezone.utc).isoformat()
    stale.results = []
    saved = store.save(stale)

    assert saved.state == JOB_STATE_COMPLETED
    assert saved.error is None
    assert saved.last_http_status == 200
    assert saved.completed_at == settled.completed_at
    assert [item["custom_id"] for item in saved.results] == ["item-1"]
    assert store.get(settled.job_id).result_counts == {"total": 1, "ok": 1, "failed": 0}


@pytest.mark.asyncio
async def test_a_429_on_the_result_read_is_not_a_terminal_failure(tmp_path):
    reads = {"n": 0}

    def responder(request: httpx.Request) -> httpx.Response:
        if "/results" in str(request.url):
            reads["n"] += 1
            if reads["n"] == 1:
                return httpx.Response(429, json={"error": "rate limited"}, request=request)
            return _ok(request, {"data": [_result_item("item-1", "done")]})
        return _ok(request, {"id": "batch-1", "status": "completed"})

    service = _service(tmp_path, responder)
    job = _seed_job(BatchJobStore(tmp_path), ["item-1"])

    deferred = await service.refresh(job.job_id)
    assert deferred.state == JOB_STATE_PROCESSING
    assert "deferred" in (deferred.error or "")
    assert deferred.last_http_status == 429
    assert deferred.results == []

    finished = await service.refresh(job.job_id)
    assert finished.state == JOB_STATE_COMPLETED
    assert [item["custom_id"] for item in finished.results] == ["item-1"]


@pytest.mark.asyncio
async def test_a_late_throttled_result_read_cannot_relabel_a_completed_job(tmp_path):
    """The reviewer's race: the newer read finishes, the older one is throttled."""

    store = BatchJobStore(tmp_path)
    job = _seed_job(store, ["item-1"])

    read_happened = asyncio.Event()
    newer_saved = asyncio.Event()

    def newer(request: httpx.Request) -> httpx.Response:
        if "/results" in str(request.url):
            return _ok(request, {"data": [_result_item("item-1", "done")]})
        return _ok(request, {"id": "batch-1", "status": "completed"})

    async def throttled(request: httpx.Request) -> httpx.Response:
        if "/results" in str(request.url):
            return httpx.Response(429, json={"error": "rate limited"}, request=request)
        read_happened.set()
        await newer_saved.wait()
        return _ok(request, {"id": "batch-1", "status": "completed"})

    slower_service = OpenRouterBatchService(
        OpenRouterBatchClient(
            api_key="k",
            chat_completions_url=CHAT_URL,
            transport=httpx.MockTransport(throttled),
        ),
        BatchJobStore(tmp_path),
    )
    faster_service = OpenRouterBatchService(
        OpenRouterBatchClient(
            api_key="k",
            chat_completions_url=CHAT_URL,
            transport=httpx.MockTransport(newer),
        ),
        BatchJobStore(tmp_path),
    )

    slow_poll = asyncio.create_task(slower_service.refresh(job.job_id))
    await read_happened.wait()
    finished = await faster_service.refresh(job.job_id)
    assert finished.state == JOB_STATE_COMPLETED
    newer_saved.set()
    await slow_poll

    final = store.get(job.job_id)
    assert final.state == JOB_STATE_COMPLETED
    assert final.error is None
    assert final.batch_id == "batch-1"
    assert [item["custom_id"] for item in final.results] == ["item-1"]
    assert final.result_counts == {"total": 1, "ok": 1, "failed": 0}


# ---------------------------------------------------------------------------
# A provider status is not a result set
# ---------------------------------------------------------------------------


def _reconcilable_job(store: BatchJobStore, custom_id: str = "item-1"):
    """A job whose submission outcome is unknown, as reconciliation finds it."""

    now = datetime.now(timezone.utc).isoformat()
    job = BatchJob(
        job_id="job-" + custom_id,
        idempotency_key="key-" + custom_id,
        base_model_id=DEEPSEEK,
        reasoning_effort="high",
        items=[
            {"custom_id": custom_id, "body": {"model": DEEPSEEK, "messages": _messages()}}
        ],
        state=JOB_STATE_UNCONFIRMED,
        submitted_at=now,
    )
    return store.save(job), now


def _adopting_responder(custom_id: str, created_at: str, results):
    """A provider that lists the batch as finished, with results either ready
    (a list) or not ready (``None`` answers 409)."""

    def respond(request: httpx.Request) -> httpx.Response:
        if "/results" in str(request.url):
            if results is None:
                return httpx.Response(409, json={"error": "not ready"}, request=request)
            return _ok(request, {"data": list(results)})
        if request.url.path.rstrip("/").endswith("/batches"):
            return _ok(
                request,
                {
                    "data": [
                        {
                            "id": "batch-1",
                            "model": DEEPSEEK,
                            "status": "completed",
                            "created_at": created_at,
                            "custom_ids": [custom_id],
                        }
                    ]
                },
            )
        return _ok(request, {"id": "batch-1", "status": "completed"})

    return respond


def _write_legacy_record(store: BatchJobStore, job: BatchJob, **overrides) -> None:
    """Persist a record the way an older build left it on disk.

    Writing the document directly is the only way to reproduce a state the
    current merge refuses to produce: a stored success that holds no result.
    """

    record = job.to_dict()
    record.update(overrides)
    store.root.mkdir(parents=True, exist_ok=True)
    store.path.write_text(
        json.dumps({"version": 1, "jobs": {job.job_id: record}}), encoding="utf-8"
    )


@pytest.mark.asyncio
async def test_reconcile_keeps_the_batch_id_and_never_settles_without_results(tmp_path):
    store = BatchJobStore(tmp_path)
    job, created_at = _reconcilable_job(store)
    recorder = Recorder(_adopting_responder("item-1", created_at, results=None))
    service = _service(tmp_path, recorder)

    reconciled = await service.reconcile(job.job_id)

    assert reconciled.batch_id == "batch-1"
    assert reconciled.state == JOB_STATE_PROCESSING
    assert reconciled.results == []
    assert reconciled.completed_at is None
    assert "not ready" in (reconciled.error or "")
    # Reconciliation adopts the batch; it never submits anything.
    assert recorder.posts() == []

    stored = store.get(job.job_id)
    assert stored.state == JOB_STATE_PROCESSING
    assert stored.results == []


@pytest.mark.asyncio
async def test_an_adopted_batch_finishes_only_when_every_result_is_read(tmp_path):
    store = BatchJobStore(tmp_path)
    job, created_at = _reconcilable_job(store)
    ready = [_result_item("item-1", "done")]
    service = _service(tmp_path, Recorder(_adopting_responder("item-1", created_at, ready)))

    finished = await service.reconcile(job.job_id)

    assert finished.state == JOB_STATE_COMPLETED
    assert [item["custom_id"] for item in finished.results] == ["item-1"]
    assert finished.result_counts == {"total": 1, "ok": 1, "failed": 0}
    assert finished.completed_at is not None


@pytest.mark.asyncio
async def test_a_legacy_completed_job_without_results_is_read_again(tmp_path):
    """The record the reviewer described: completed, no result, never re-read."""

    store = BatchJobStore(tmp_path)
    seeded = _seed_job(store, ["item-1"])
    _write_legacy_record(
        store,
        seeded,
        state=JOB_STATE_COMPLETED,
        results=[],
        result_counts={"total": 0, "ok": 0, "failed": 0},
        completed_at=datetime.now(timezone.utc).isoformat(),
    )

    throttled = _service(
        tmp_path, Recorder(_adopting_responder("item-1", seeded.submitted_at, results=None))
    )
    healing = await throttled.refresh(seeded.job_id)

    # The stored "completed" is not protected: the job is being read again.
    assert healing.state == JOB_STATE_PROCESSING
    assert healing.completed_at is None
    assert healing.batch_id == "batch-1"
    assert healing.results == []

    ready = _service(
        tmp_path,
        Recorder(_adopting_responder("item-1", seeded.submitted_at, [_result_item("item-1")])),
    )
    finished = await ready.refresh(seeded.job_id)
    assert finished.state == JOB_STATE_COMPLETED
    assert [item["custom_id"] for item in finished.results] == ["item-1"]


@pytest.mark.asyncio
async def test_submit_job_reads_a_legacy_completed_record_instead_of_returning_it(tmp_path):
    store = BatchJobStore(tmp_path)
    seeded = _seed_job(store, ["item-1"])
    _write_legacy_record(
        store,
        seeded,
        state=JOB_STATE_COMPLETED,
        results=[],
        result_counts={"total": 0, "ok": 0, "failed": 0},
        completed_at=datetime.now(timezone.utc).isoformat(),
    )
    recorder = Recorder(
        _adopting_responder("item-1", seeded.submitted_at, [_result_item("item-1")])
    )
    service = _service(tmp_path, recorder)

    healed = await service.submit_job(seeded.job_id)

    assert healed.state == JOB_STATE_COMPLETED
    assert [item["custom_id"] for item in healed.results] == ["item-1"]
    assert recorder.posts() == []


def test_a_success_write_without_results_cannot_settle_a_job(tmp_path):
    store = BatchJobStore(tmp_path)
    job = _seed_job(store, ["item-1"])
    job.state = JOB_STATE_COMPLETED
    job.results = []
    job.result_counts = {"total": 0, "ok": 0, "failed": 0}
    job.completed_at = datetime.now(timezone.utc).isoformat()

    saved = store.save(job)

    assert saved.state == JOB_STATE_PROCESSING
    assert saved.completed_at is None
    assert "not verified" in (saved.error or "")


@pytest.mark.asyncio
async def test_a_completed_status_with_no_submitted_items_is_never_a_success(tmp_path):
    store = BatchJobStore(tmp_path)
    job = BatchJob(
        job_id="job-empty",
        idempotency_key="key-empty",
        base_model_id=DEEPSEEK,
        reasoning_effort="high",
        items=[],
        state=JOB_STATE_ACCEPTED,
        batch_id="batch-1",
        submitted_at=datetime.now(timezone.utc).isoformat(),
    )
    store.save(job)
    service = _service(tmp_path, Recorder(lambda request: _ok(request, {"id": "batch-1", "status": "completed"})))

    result = await service.refresh(job.job_id)

    assert result.state == JOB_STATE_FAILED
    assert result.results == []
    assert "no verifiable submitted item" in (result.error or "")
# HASHI-Fingerprint: hfp_b877177f014c4a9095344765c3b5d6a2
