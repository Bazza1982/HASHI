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
from orchestrator import batch_entry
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
        self.store_roots: list = []

    def create_batch_service(self, *, store_root=None) -> OpenRouterBatchService:
        # The real adapter honours ``store_root``; doing the same here is what
        # keeps the command's read side on the store the provider writes to.
        self.store_roots.append(store_root)
        if store_root is None:
            return self.service
        return OpenRouterBatchService(self.service.client, BatchJobStore(store_root))

    async def shutdown(self) -> None:
        self.shutdown_called = True


class Manager:
    def __init__(
        self,
        backend=None,
        *,
        model: str = DEEPSEEK,
        provider: str = "openrouter-api",
        provider_id: str | None = None,
        backends: dict | None = None,
        policy_models: list[str] | None = None,
    ):
        self.backend = backend
        self.model = model
        self.provider = provider
        self.provider_id = provider_id
        self.backends = dict(backends or {})
        self.policy_models = policy_models
        self.privacy_level = 1
        self.calls: list[tuple] = []

    def select(self, *, provider: str, model: str | None = None, provider_id: str | None = None):
        """Point the Agent at another Provider, the way /config her would."""

        self.provider = provider
        self.provider_id = provider_id
        if model is not None:
            self.model = model

    def get_her_v3_target(self):
        return SimpleNamespace(
            provider=self.provider, model=self.model, provider_id=self.provider_id
        )

    def get_her_v3_provider_options(self):
        if self.policy_models is None:
            return []
        return [
            {
                "provider_id": self.provider_id,
                "engine": self.provider,
                "models": list(self.policy_models),
                "available": True,
            }
        ]

    def create_ephemeral_backend(self, engine, target_model=None, provider_id=None):
        self.calls.append((engine, target_model, provider_id))
        if self.backends:
            return self.backends.get(str(provider_id or engine), self.backend)
        return self.backend

    def create_herv3_provider_backend(self, engine, target_model=None, provider_id=None):
        self.calls.append(("qualified", engine, target_model))
        return self.backend


def _runtime(*, service=None, manager=None, name="may", global_config=None):
    replies: list[str] = []

    async def reply_text(_update, text, **_kwargs):
        replies.append(text)

    runtime = SimpleNamespace(
        name=name,
        _reply_text=reply_text,
        injected_batch_service=service,
        backend_manager=manager,
        global_config=global_config,
    )
    return runtime, replies


def _config(base):
    return SimpleNamespace(bridge_home=str(base))


def _update(text: str, *, chat_id=4242, session_id=None, owner_id=None, surface=None):
    """One command invocation, the way a front end delivers it.

    A chat surface always carries a chat, so the default is a real Telegram
    chat.  The Workbench path carries the trusted Session attribution instead,
    which is what ``session_id`` / ``owner_id`` reproduce here.
    """

    chat = None if chat_id is None else SimpleNamespace(id=chat_id)
    update = SimpleNamespace(
        effective_message=SimpleNamespace(text=text),
        message=SimpleNamespace(text=text),
        effective_chat=chat,
    )
    if session_id is not None:
        update._hashi_session_id = session_id
    if owner_id is not None:
        update._hashi_owner_id = owner_id
    if surface is not None:
        update._hashi_session_surface = surface
    return update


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
    runtime, replies = _runtime(manager=manager, global_config=_config(tmp_path))

    await batch_module.batch_command(
        runtime, _update("/batch submit write a haiku"), SimpleNamespace(args=[])
    )

    assert manager.calls == [("openrouter-api", DEEPSEEK, None)]
    assert provider.submissions[0]["model"] == DEEPSEEK
    assert backend.shutdown_called, "the ephemeral backend must be released"
    stored = BatchJobStore(batch_entry.store_root(runtime)).list_jobs()[0]
    assert stored.job_id in replies[-1]
    assert stored.provider == "openrouter-api", (
        "the job must remember which Provider paid, so a later query cannot "
        "bill a different one"
    )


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

    assert BatchEntryService.find(store, "job-aaaa-1").job_id == first.job_id
    with pytest.raises(BatchEntryError) as ambiguous:
        BatchEntryService.find(store, "job-aaaa")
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


# ---------------------------------------------------------------------------
# Attribution: one shared store, no shared work
# ---------------------------------------------------------------------------


async def _submit(runtime, prompt: str, *, model: str = DEEPSEEK, chat_id=4242) -> None:
    await batch_module.batch_command(
        runtime,
        _update(f"/batch submit --model {model} {prompt}", chat_id=chat_id),
        SimpleNamespace(args=[]),
    )


@pytest.mark.asyncio
async def test_a_batch_belongs_to_one_agent_and_one_caller(tmp_path):
    """Every Agent shares one instance store; nobody shares the work."""

    provider = Provider(statuses=["completed"])
    service = _service(tmp_path, provider)
    may, may_replies = _runtime(service=service, name="may")
    await _submit(may, "may's private work", chat_id=111)
    job_id = BatchJobStore(tmp_path).list_jobs()[0].job_id

    # The owner sees it, from the chat that submitted it.
    await batch_module.batch_command(
        may, _update(f"/batch status {job_id}", chat_id=111), SimpleNamespace(args=[])
    )
    assert may_replies[-1] != batch_module.tr("error.not_found", job_id=job_id)
    assert "state:" in may_replies[-1]

    # Another Agent on the same instance gets the same answer as for an id that
    # does not exist: no record, and no hint that it does.
    not_found = batch_module.tr("error.not_found", job_id=job_id)
    other, other_replies = _runtime(service=service, name="kqs2")
    await batch_module.batch_command(
        other, _update(f"/batch status {job_id}", chat_id=222), SimpleNamespace(args=[])
    )
    assert other_replies[-1] == not_found

    await batch_module.batch_command(
        other, _update("/batch list", chat_id=222), SimpleNamespace(args=[])
    )
    assert job_id not in other_replies[-1]

    await batch_module.batch_command(
        other, _update(f"/batch results {job_id}", chat_id=222), SimpleNamespace(args=[])
    )
    assert other_replies[-1] == not_found

    # Same Agent, another chat: still a different party.
    same_agent_other_chat, third_replies = _runtime(service=service, name="may")
    await batch_module.batch_command(
        same_agent_other_chat,
        _update(f"/batch status {job_id}", chat_id=333),
        SimpleNamespace(args=[]),
    )
    assert third_replies[-1] == not_found

    # A record written before attribution existed belongs to nobody.
    legacy = BatchJobStore(tmp_path).save(
        BatchJob(
            job_id="legacy-1",
            idempotency_key="legacy-key",
            base_model_id=DEEPSEEK,
            reasoning_effort=None,
            state="completed",
        )
    )
    assert legacy.owner == ""
    await batch_module.batch_command(
        may, _update("/batch status legacy-1", chat_id=111), SimpleNamespace(args=[])
    )
    assert may_replies[-1] == batch_module.tr("error.not_found", job_id="legacy-1")


@pytest.mark.asyncio
async def test_one_agents_repeat_is_deduplicated_without_folding_two_agents_together(
    tmp_path,
):
    """The store is shared, so the identity — not the content — prevents sharing."""

    provider = Provider(statuses=["completed"])
    service = _service(tmp_path, provider)
    may, _ = _runtime(service=service, name="may")
    kqs2, _ = _runtime(service=service, name="kqs2")

    await _submit(may, "identical words", chat_id=111)
    await _submit(may, "identical words", chat_id=111)
    await _submit(kqs2, "identical words", chat_id=222)

    jobs = BatchJobStore(tmp_path).list_jobs()
    assert len(jobs) == 2, "two parties, two records — one repeat is folded"
    assert sorted(job.owner for job in jobs) == ["kqs2", "may"]
    assert len(provider.posts()) == 2, "the repeated submission must not be re-sent"


@pytest.mark.asyncio
async def test_a_query_uses_the_provider_the_job_was_submitted_with(tmp_path):
    """Switching Provider must not redirect a job's read to the new credential."""

    first, second = Provider(statuses=["completed"]), Provider(statuses=["completed"])
    manager = Manager(
        model=DEEPSEEK,
        provider="openrouter-api",
        provider_id="prov-first",
        backends={
            "prov-first": Backend(_service(tmp_path, first)),
            "prov-second": Backend(_service(tmp_path, second)),
        },
    )
    runtime, replies = _runtime(manager=manager, global_config=_config(tmp_path))
    await _submit(runtime, "x")
    assert manager.calls[-1] == ("openrouter-api", DEEPSEEK, "prov-first")
    stored = BatchJobStore(batch_entry.store_root(runtime)).list_jobs()[0]
    assert (stored.provider, stored.provider_id) == ("openrouter-api", "prov-first")

    manager.select(provider="openrouter-api", provider_id="prov-second")
    await batch_module.batch_command(
        runtime, _update(f"/batch status {stored.job_id}"), SimpleNamespace(args=[])
    )

    # The Provider replayed is the recorded one; the model presented to the
    # gate is the batch variant the job was admitted under (the base id the
    # record stores stays on the wire, normalised by the adapter).
    assert manager.calls[-1] == ("openrouter-api", f"{DEEPSEEK}:batch", "prov-first"), (
        "a read must replay the recorded Provider, not the newly selected one"
    )

    await batch_module.batch_command(
        runtime, _update(f"/batch results {stored.job_id}"), SimpleNamespace(args=[])
    )
    assert manager.calls[-1] == ("openrouter-api", f"{DEEPSEEK}:batch", "prov-first")
    assert second.calls == [], "the other Provider was never called"


# ---------------------------------------------------------------------------
# The Agent/Provider policy decides which batch variant may be sent
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_batch_variant_the_policy_did_not_open_is_refused_before_http(tmp_path):
    provider = Provider()
    manager = Manager(
        Backend(_service(tmp_path, provider)),
        model=DEEPSEEK,
        provider="openrouter-api",
        provider_id="prov-a",
        # The base model is enabled; the :batch variant is not.
        policy_models=[DEEPSEEK],
    )
    runtime, replies = _runtime(manager=manager, global_config=_config(tmp_path))

    await _submit(runtime, "a haiku")

    assert provider.calls == [], "nothing may reach the provider"
    assert BatchJobStore(batch_entry.store_root(runtime)).list_jobs() == []
    assert f"{DEEPSEEK}:batch" in replies[-1], "the refusal names the variant"


@pytest.mark.asyncio
async def test_a_batch_variant_the_policy_opened_is_submitted(tmp_path):
    provider = Provider()
    manager = Manager(
        Backend(_service(tmp_path, provider)),
        model=DEEPSEEK,
        provider="openrouter-api",
        provider_id="prov-a",
        policy_models=[DEEPSEEK, f"{DEEPSEEK}:batch"],
    )
    runtime, replies = _runtime(manager=manager, global_config=_config(tmp_path))

    await _submit(runtime, "a haiku")

    assert len(provider.posts()) == 1
    stored = BatchJobStore(batch_entry.store_root(runtime)).list_jobs()[0]
    assert stored.job_id in replies[-1]


@pytest.mark.asyncio
async def test_a_retry_re_checks_the_same_policy_and_the_recorded_provider(tmp_path):
    provider = Provider()
    runtime, replies = _runtime(global_config=_config(tmp_path))
    runtime.backend_manager = Manager(
        model=DEEPSEEK,
        provider="openrouter-api",
        provider_id="prov-a",
        policy_models=[DEEPSEEK],
    )
    store = BatchJobStore(batch_entry.store_root(runtime))
    client = OpenRouterBatchClient(
        api_key="test-key",
        chat_completions_url=CHAT_URL,
        transport=httpx.MockTransport(provider),
    )
    service = OpenRouterBatchService(client, store)
    job, _ = service.prepare(
        [{"role": "user", "content": "x"}],
        model=DEEPSEEK,
        owner="may",
        caller="chat:4242",
        provider="openrouter-api",
        provider_id="prov-a",
    )
    job.state = "failed"
    job.retryable = True
    store.save(job)
    runtime.backend_manager.backend = Backend(service)

    await batch_module.batch_command(
        runtime, _update(f"/batch retry {job.job_id}"), SimpleNamespace(args=[])
    )

    assert provider.calls == [], "a refused retry must not reach the provider"
    assert f"{DEEPSEEK}:batch" in replies[-1]


# ---------------------------------------------------------------------------
# Long results arrive whole; a failed save is reported
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_recorded_answer_is_delivered_whole_not_as_a_preview(tmp_path):
    """A stored answer is delivered whole, not cut down to a preview."""

    recorded = "".join(f"line {index:04d} of the answer\n" for index in range(40))
    recorded = (recorded * 8)[:3000]
    provider = Provider(statuses=["completed"], result_texts=[recorded])
    service = _service(tmp_path, provider)
    runtime, replies = _runtime(service=service)
    await _submit(runtime, "one long one")
    job = BatchJobStore(tmp_path).list_jobs()[0]

    await batch_module.batch_command(
        runtime, _update(f"/batch results {job.job_id}"), SimpleNamespace(args=[])
    )

    delivered = "\n".join(replies[1:])
    assert recorded.splitlines()[-1] in delivered, "the tail must survive"
    assert recorded in delivered, "the whole recorded answer must arrive"


@pytest.mark.asyncio
async def test_a_large_answer_set_is_split_instead_of_truncated(tmp_path):
    """Many recorded answers exceed one message, so they arrive in parts."""

    runtime, replies = _runtime(service=_service(tmp_path, Provider()))
    job = BatchJob(
        job_id="job-many",
        idempotency_key="k",
        base_model_id=DEEPSEEK,
        reasoning_effort=None,
        state="completed",
        owner="may",
    )
    items = [
        {"custom_id": f"c{index}", "text": f"answer {index} " + "x" * 1500, "usage": {}}
        for index in range(20)
    ]
    payload = batch_entry.BatchResultPayload(job=job, items=items, path="")

    await batch_module._send_long(runtime, _update("/batch results"), batch_module._results_card(payload))

    delivered = "\n".join(replies)
    for index in range(20):
        assert f"answer {index} " in delivered
    assert len(replies) > 1, "the answer set is split rather than truncated"
    assert all(len(reply) <= batch_module.REPLY_CHUNK + 40 for reply in replies)


@pytest.mark.asyncio
async def test_a_failed_result_save_is_reported_and_the_answer_still_arrives(tmp_path):
    provider = Provider(statuses=["completed"], result_texts=["still delivered"])
    service = _service(tmp_path, provider)
    runtime, replies = _runtime(service=service)
    await _submit(runtime, "x")
    job = BatchJobStore(tmp_path).list_jobs()[0]

    # Make the real write path fail: ``results`` cannot become a directory
    # because a regular file already sits there.
    (tmp_path / "results").write_text("in the way", encoding="utf-8")

    await batch_module.batch_command(
        runtime, _update(f"/batch results {job.job_id}"), SimpleNamespace(args=[])
    )

    assert "still delivered" in replies[-1], "the answer is not lost with the file"
    assert "FileExistsError" in replies[-1], "a failed save must be named"


# ---------------------------------------------------------------------------
# The party is the trusted Session, not the transport chat id
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_two_trusted_sessions_of_one_agent_do_not_share_a_batch(tmp_path):
    """Workbench gives every Session the same actor and the same chat id."""

    provider = Provider(statuses=["completed"])
    service = _service(tmp_path, provider)
    may, replies = _runtime(service=service, name="may")

    def wb(text: str, session: str):
        # Same Agent, same authenticated owner, same generated chat id.
        return _update(text, session_id=session, owner_id="4242", surface="workbench")

    await batch_module.batch_command(
        may, wb(f"/batch submit --model {DEEPSEEK} session A work", "ses-a"), SimpleNamespace(args=[])
    )
    job_id = BatchJobStore(tmp_path).list_jobs()[0].job_id
    assert job_id in replies[-1]

    await batch_module.batch_command(may, wb(f"/batch status {job_id}", "ses-a"), SimpleNamespace(args=[]))
    assert "state:" in replies[-1], "the submitting Session still sees its job"

    not_found = batch_module.tr("error.not_found", job_id=job_id)
    await batch_module.batch_command(may, wb(f"/batch status {job_id}", "ses-b"), SimpleNamespace(args=[]))
    assert replies[-1] == not_found, "another Session is another party"

    await batch_module.batch_command(
        may, wb(f"/batch results {job_id}", "ses-b"), SimpleNamespace(args=[])
    )
    assert replies[-1] == not_found

    await batch_module.batch_command(may, wb("/batch list", "ses-b"), SimpleNamespace(args=[]))
    assert job_id not in replies[-1]

    # The two Sessions therefore own separate scopes: the same words from the
    # other Session are its own job, not a deduplication hit on session A's.
    await batch_module.batch_command(
        may, wb(f"/batch submit --model {DEEPSEEK} session A work", "ses-b"), SimpleNamespace(args=[])
    )
    assert len(BatchJobStore(tmp_path).list_jobs()) == 2
    assert len([post for post in provider.posts()]) == 2


@pytest.mark.asyncio
async def test_a_command_with_no_confirmable_party_is_refused(tmp_path):
    """No Session and no authenticated owner: nothing to scope a record to."""

    provider = Provider()
    service = _service(tmp_path, provider)
    runtime, replies = _runtime(service=service, name="may")
    anonymous = _update("/batch submit --model " + DEEPSEEK + " x", chat_id=None, surface="workbench")

    await batch_module.batch_command(runtime, anonymous, SimpleNamespace(args=[]))

    assert replies[-1] == batch_module.tr("error.no_caller")
    assert provider.calls == [], "nothing may be sent"
    assert BatchJobStore(tmp_path).list_jobs() == [], "nothing may be written"

    await batch_module.batch_command(
        runtime, _update("/batch list", chat_id=None, surface="workbench"), SimpleNamespace(args=[])
    )
    assert batch_module.tr("error.no_caller") in replies[-1], "the reads close too"


# ---------------------------------------------------------------------------
# The Provider that pays is part of the identity
# ---------------------------------------------------------------------------


def provider_posts(*providers: Provider) -> list:
    """Every POST the given providers received, across them."""

    return [post for provider in providers for post in provider.posts()]


@pytest.mark.asyncio
async def test_the_same_content_through_another_provider_is_a_new_submission(tmp_path):
    first, second = Provider(statuses=["completed"]), Provider(statuses=["completed"])
    manager = Manager(
        model=DEEPSEEK,
        provider="openrouter-api",
        provider_id="prov-first",
        backends={
            "prov-first": Backend(_service(tmp_path, first)),
            "prov-second": Backend(_service(tmp_path, second)),
        },
    )
    runtime, replies = _runtime(manager=manager, global_config=_config(tmp_path))

    await _submit(runtime, "identical words")
    first_job = BatchJobStore(batch_entry.store_root(runtime)).list_jobs()[0]
    assert len(first.posts()) == 1

    manager.select(provider="openrouter-api", provider_id="prov-second")
    await _submit(runtime, "identical words")

    jobs = BatchJobStore(batch_entry.store_root(runtime)).list_jobs()
    assert len(jobs) == 2, "another Provider is another submission"
    assert len(second.posts()) == 1, "the new Provider is the one that received it"
    assert len(first.posts()) == 1, "the first Provider is not re-sent"
    recorded = {job.job_id: job.provider_id for job in jobs}
    assert recorded[first_job.job_id] == "prov-first", "the old record keeps its Provider"
    assert sorted(recorded.values()) == ["prov-first", "prov-second"]
    assert len(provider_posts(first, second)) == 2


def test_the_low_level_entry_keeps_the_identity_it_wrote_before_scopes(tmp_path):
    """A caller that names no party must still deduplicate its own records."""

    import hashlib

    item = {"body": {"messages": [{"role": "user", "content": "x"}]}, "custom_id": "wire-id"}
    canonical = json.dumps(
        [{"body": item["body"]}], sort_keys=True, separators=(",", ":"), ensure_ascii=True
    )
    digest = hashlib.sha256()
    digest.update(DEEPSEEK.casefold().encode("utf-8"))
    digest.update(b"\0")
    digest.update(canonical.encode("utf-8"))
    expected = "batch-" + digest.hexdigest()

    from adapters.openrouter_batch import submission_identity

    assert submission_identity([item], base_model=DEEPSEEK) == expected

    # Naming a party or a Provider is what makes it a different identity.
    assert submission_identity([item], base_model=DEEPSEEK, scope="may\0chat:1\0") != expected
    assert submission_identity(
        [item], base_model=DEEPSEEK, scope="may\0chat:1\0prov-a"
    ) != submission_identity([item], base_model=DEEPSEEK, scope="may\0chat:1\0prov-b")

    # And the low-level service still folds its own repeated, unscoped submit.
    client = OpenRouterBatchClient(
        api_key="test-key",
        chat_completions_url=CHAT_URL,
        transport=httpx.MockTransport(Provider()),
    )
    service = OpenRouterBatchService(client, BatchJobStore(tmp_path))
    one, created_one = service.prepare([{"role": "user", "content": "x"}], model=DEEPSEEK)
    two, created_two = service.prepare([{"role": "user", "content": "x"}], model=DEEPSEEK)
    assert created_one is True
    assert created_two is False
    assert one.job_id == two.job_id


@pytest.mark.asyncio
async def test_an_answer_longer_than_the_old_cap_is_stored_and_delivered_whole(tmp_path):
    """A 2223-character answer used to be stored as its first 2000 characters."""

    base = "".join(f"line {index:04d} of the answer\n" for index in range(200))
    recorded = base[:2223]
    assert len(recorded) == 2223 and not recorded.endswith("\n")
    provider = Provider(statuses=["completed"], result_texts=[recorded])
    runtime, replies = _runtime(service=_service(tmp_path, provider), name="may")

    await _submit(runtime, "one long answer")
    job = BatchJobStore(tmp_path).list_jobs()[0]
    await batch_module.batch_command(
        runtime, _update(f"/batch status {job.job_id}"), SimpleNamespace(args=[])
    )

    stored = BatchJobStore(tmp_path).get(job.job_id)
    assert stored.results[0]["text"] == recorded, "collection must not truncate"

    await batch_module.batch_command(
        runtime, _update(f"/batch results {job.job_id}"), SimpleNamespace(args=[])
    )
    delivered = "\n".join(replies)
    assert recorded in delivered, "the whole answer must reach the user"
    artifact = tmp_path / "results" / f"{job.job_id}.json"
    written = json.loads(artifact.read_text(encoding="utf-8"))
    assert written["results"][0]["text"] == recorded, "the artifact holds the whole answer"


# HASHI-Fingerprint: hfp_ceaf7b2dcca74137acdd9c628cd9e1d9


# ---------------------------------------------------------------------------
# Round 4: a job is read back under the variant it was admitted by, and an
# over-long answer always leaves the user with something they can actually get.
# ---------------------------------------------------------------------------

ENGINE = "openrouter-api"


def _provider_gate(tmp_path, *, models: list[str]):
    """A real FlexibleBackendManager holding one HERV3 Provider.

    ``_instance_provider_backend_cfg`` is the code that refuses a model the
    Provider does not offer, so the gate is exercised as it ships rather than
    re-implemented here.
    """

    from orchestrator.config import FlexibleAgentConfig, GlobalConfig
    from orchestrator.flexible_backend_manager import FlexibleBackendManager

    workspace = tmp_path / "gate-agent"
    workspace.mkdir(exist_ok=True)
    config = FlexibleAgentConfig(
        name="gate-agent",
        workspace_dir=workspace,
        system_md=workspace / "agent.md",
        telegram_token_key="gate-agent",
        active_backend="her-v2",
        allowed_backends=[
            {
                "engine": "her-v2",
                "model": "role-configured",
                "effort": "high",
                "her_v2": {
                    "main": {"engine": ENGINE, "model": GEMINI, "provider_id": "relay"},
                    "v3_provider_allowlist": ["relay"],
                },
            }
        ],
        project_root=workspace,
    )
    global_config = GlobalConfig(
        authorized_id=1,
        base_logs_dir=workspace / "logs",
        base_media_dir=workspace / "media",
        project_root=workspace,
        her_providers={
            "providers": {
                "relay": {
                    "engine": ENGINE,
                    "status": "stable",
                    "models": list(models),
                    "available_models": list(models),
                    "base_url": CHAT_URL,
                    "api_key_secret": "relay-key",
                }
            }
        },
    )
    return FlexibleBackendManager(config, global_config, secrets={"relay-key": "sk-test"})


class FreshBackend:
    """A stubbed adapter that hands out a new service per command.

    The command closes the service it is given, so a shared client would be
    dead by the second command — a harness detail, not a product behaviour.
    """

    def __init__(self, provider: Provider, root) -> None:
        self.provider = provider
        self.root = root
        self.store_roots: list = []
        self.shutdown_called = False

    def create_batch_service(self, *, store_root=None) -> OpenRouterBatchService:
        root = store_root or self.root
        self.store_roots.append(root)
        client = OpenRouterBatchClient(
            api_key="test-key",
            chat_completions_url=CHAT_URL,
            transport=httpx.MockTransport(self.provider),
        )
        return OpenRouterBatchService(client, BatchJobStore(root))

    async def shutdown(self) -> None:
        self.shutdown_called = True


class GatedManager:
    """The real Provider gate in front of a stubbed adapter.

    Only the backend construction is stubbed out; the decision about which
    model may reach the Provider is the manager's own.
    """

    def __init__(self, gate, backend, *, provider=ENGINE, provider_id="relay"):
        self.gate = gate
        self.backend = backend
        self.provider = provider
        self.provider_id = provider_id
        self.privacy_level = 1
        self.created: list[tuple] = []

    def get_her_v3_target(self):
        # The Agent's current selection is the base Gemini model: submit rides
        # it, which is exactly the configuration the card describes.
        return SimpleNamespace(provider=self.provider, model=GEMINI, provider_id=self.provider_id)

    def get_her_v3_provider_options(self):
        return self.gate.get_her_v3_provider_options()

    def create_ephemeral_backend(self, engine, target_model=None, provider_id=None):
        self.created.append((engine, target_model, provider_id))
        cfg = self.gate._instance_provider_backend_cfg(
            engine, target_model=target_model, provider_id=provider_id
        )
        if not cfg:
            raise ValueError(f"Backend {engine} is not configured for gate-agent.")
        return self.backend

    def create_herv3_provider_backend(self, engine, target_model=None, provider_id=None):
        return self.create_ephemeral_backend(engine, target_model, provider_id)


@pytest.mark.asyncio
async def test_a_job_reads_back_when_only_its_batch_variant_is_allowed(tmp_path):
    """The read path must ask the gate for the variant, not the base id.

    The card's configuration opens the ``:batch`` variant and leaves the base
    deepseek id unauthorized.  Submit rides the current Gemini selection and
    succeeds; status and results then have to reach the same Provider, and the
    subject they present is the variant the job was admitted under.
    """

    provider = Provider(statuses=["validating", "completed"], result_texts=["done"])
    backend = FreshBackend(provider, tmp_path / "jobs")
    manager = GatedManager(_provider_gate(tmp_path, models=[GEMINI, f"{DEEPSEEK}:batch"]), backend)
    runtime, replies = _runtime(manager=manager, global_config=_config(tmp_path))

    await _submit(runtime, f"/batch submit --model {DEEPSEEK} one task")
    job = BatchJobStore(batch_entry.store_root(runtime)).list_jobs()[0]
    assert job.provider_id == "relay"

    await batch_module.batch_command(
        runtime, _update(f"/batch status {job.job_id}"), SimpleNamespace(args=[])
    )
    status_text = replies[-1]
    assert "unavailable" not in status_text.lower(), status_text
    assert batch_module.tr("state.failed") not in status_text

    await batch_module.batch_command(
        runtime, _update(f"/batch results {job.job_id}"), SimpleNamespace(args=[])
    )
    assert "done" in "\n".join(replies)
    presented = [call[1] for call in manager.created if call[0] == ENGINE]
    # Submit rides the Agent's current selection; the two reads present the
    # variant the job was admitted under, which is what the card authorizes.
    assert presented[0] == GEMINI
    assert presented.count(f"{DEEPSEEK}:batch") >= 2
    assert DEEPSEEK not in presented, "the base id is not what the gate allows"
    assert len(provider.calls) >= 2, "the provider served the reads, not just the submit"


@pytest.mark.asyncio
async def test_an_answer_too_long_for_the_chat_points_at_the_record(tmp_path):
    """105000 characters on one line: the tail is reachable, not just announced.

    The old receipt said the whole record was "in the file above" after both
    the body and the saved-path line had been cut off the card.
    """

    body = "x" * 105_000
    provider = Provider(statuses=["completed"], result_texts=[body])
    runtime, replies = _runtime(service=_service(tmp_path, provider))

    await _submit(runtime, "one enormous answer")
    job = BatchJobStore(tmp_path).list_jobs()[0]
    await batch_module.batch_command(
        runtime, _update(f"/batch results {job.job_id}"), SimpleNamespace(args=[])
    )

    artifact = tmp_path / "results" / f"{job.job_id}.json"
    assert artifact.is_file()
    assert json.loads(artifact.read_text(encoding="utf-8"))["results"][0]["text"] == body

    delivered = "\n".join(replies)
    assert delivered.count("x") >= 90_000, "the body must actually be sent, not dropped"
    assert str(artifact) in replies[-1], "the receipt must name the record it points at"
    assert "/getfile" in replies[-1], "the receipt must say how to fetch the rest"


@pytest.mark.asyncio
async def test_a_record_that_could_not_be_written_is_not_pointed_at(tmp_path):
    """No false pointer: without a file the receipt says the rest is missing."""

    body = "y" * 105_000
    provider = Provider(statuses=["completed"], result_texts=[body])
    runtime, replies = _runtime(service=_service(tmp_path, provider))

    await _submit(runtime, "one enormous answer")
    job = BatchJobStore(tmp_path).list_jobs()[0]
    # A file where the record directory should be: the write really fails.
    (tmp_path / "results").write_text("not a directory", encoding="utf-8")

    await batch_module.batch_command(
        runtime, _update(f"/batch results {job.job_id}"), SimpleNamespace(args=[])
    )

    receipt = replies[-1]
    assert str(tmp_path / "results" / f"{job.job_id}.json") not in receipt, (
        "no pointer to a file that is not there"
    )
    assert "/getfile" not in receipt, "the fetch hint would be a lie here"
    assert "FileExistsError" in receipt, "the write failure itself must be reported"
    assert "".join(replies).count("y") >= 90_000, "the head still arrives"
