# OpenRouter Batch API path (HERV3)

Status: implemented in `adapters/openrouter_batch.py`, wired through
`OpenRouterAdapter.create_batch_service()`.

Realtime conversation is unchanged: HERV3 keeps using Chat Completions for
interactive turns. This document covers the **separate** asynchronous path on
OpenRouter's `/api/v1/batches`.

## Catalogue

| Base model id | Batch variant | Reasoning tiers | Default | Reasoning mandatory |
| --- | --- | --- | --- | --- |
| `deepseek/deepseek-v4.1-flash-1017` | `:batch` | `none`, `low`, `high`, `max` | `high` | no |
| `google/gemini-4-neon` | `:batch` | `low`, `medium`, `high`, `xhigh` | `medium` | yes |

Rules enforced by code, not convention:

* **Submit the base id.** `build_batch_item()` always writes the base model id
  into the request body and lets the Batch API pick the `:batch` variant. A
  literal `...:batch` input is normalised to the base id.
* **Tiers are per model.** An unpublished tier (`medium` for DeepSeek, `none`
  for Gemini) is rejected locally with the published list, before any HTTP
  call. Gemini publishes no tier that disables reasoning, so reasoning is
  mandatory there in the strongest sense the API allows.
* **`:batch` never reaches realtime.** `assert_realtime_model_allowed()` is
  called when the adapter starts and on every payload build, so a runtime
  model switch cannot route an interactive turn to a batch-only variant.

## Credentials and configuration

The batch path reuses exactly what the realtime adapter already resolved:

* API key: the adapter's `api_key` (Provider secret resolution unchanged).
* Base URL: derived from `global_config.openrouter_url` by stripping
  `/chat/completions`.
* Job store: `<bridge_home>/state/openrouter_batches` (fallbacks:
  `base_logs_dir`, `project_root`); override with `HASHI_OPENROUTER_BATCH_DIR`.

No second credential store, no separate key file.

## User entry: `/batch`

`orchestrator/commands/batch.py` is the only user-facing entry to this path.
It is a renderer over `orchestrator/batch_entry.py`. There is no second job
store, no second client and no second credential resolution, but there are two
ways a service is built, and they exist for opposite reasons:

* a **submission** rides `OpenRouterAdapter.create_batch_service()` on the
  adapter the Agent's current selection already needs;
* a **recorded job** (`status`, `results`, `retry`) is read back under the
  `:batch` variant it was admitted by, through
  `FlexibleBackendManager.create_batch_service()`. The realtime adapter is
  deliberately not constructed there: its constructor refuses a `:batch`
  variant (`assert_realtime_model_allowed`), because such a variant cannot serve
  a live turn, and that refusal must stay. Building the batch service from the
  Provider's own identity and secret is what makes a variant-only card readable
  at all; the credential still comes from the one Provider profile and secret
  lookup, and a variant the Provider does not offer is still refused.
  A named Provider remains authoritative. On legacy engine-only configurations,
  submission selects the Agent's matching `allowed_backends` row before the
  instance profile. The task stores opaque identifiers for that configuration
  and the credential slot used for submission. Status, results and retry read
  that slot only. If the slot or configuration is unavailable, the command stops
  before contacting OpenRouter and reports the problem. Updating the key in the
  same slot preserves the binding. The record contains no API key.
  An old record with a configuration selector but no slot cannot prove which
  credential it used. A record with no selector follows the legacy rule and
  reports ambiguity when multiple Agent rows could have submitted it.

```
/batch submit [--model <id>] [--effort <tier>] <prompt>
/batch status <job id>
/batch results <job id> [--part <n>]
/batch retry <job id>
/batch list [count]
/batch models
```

* **Default model** is the model selected for HERV3. `--model` overrides it for
  one submission; the value is checked against the catalogue *before* any HTTP
  call, so a typo never costs a provider round trip.
* **Submit returns a job id** immediately after the provider accepts the batch.
  The provider's own batch id is shown by `status`, not used as the handle.
* **Status shows five buckets, not four**: `queued`, `running`, `completed`,
  `failed`, and `submission_unconfirmed`. The last one is an unknown outcome
  (the submission may or may not exist at the provider); folding it into
  "failed" would invite a duplicate submission and a duplicate bill.
* **Results** keep the whole answer**: collection no longer truncates a
  successful item, so what the provider returned is what the record, the
  artifact and `results` all agree on. Per-item text is printed in full and the
  whole job record is written to `<store>/results/<job id>.json` for
  diagnostics.
* **An answer longer than one delivery is paged, not lost.** Each part carries
  up to 100 000 characters and the receipt names the next read:
  `/batch results <job id> --part N`. Every part re-applies the same ownership
  check as the first, so paging cannot be used to reach another party's job.
  The paged text is the **answer alone**: a refresh warning or a save failure
  describes *that* read rather than the job, so it is sent as its own message
  instead of being folded in. Pages are cut by absolute offset of the stable
  answer, so two parts always meet exactly — a line that appeared on one read
  and not the next used to shift the boundary and drop the characters in
  between.
  Naming the record file instead would be a pointer to nowhere: the store lives
  in the instance's shared state directory, which `/getfile` refuses for an
  Agent, so the tail could not be fetched that way even when the file had been
  written perfectly. A record that could not be written is reported as such, and
  the answer is still readable in parts, because the parts come from the stored
  job and not from the file.
* **Retry** is offered only for a submission the provider *definitely*
  rejected (`retryable`). An unconfirmed job is parked on purpose and refuses
  to be resent.
* **Cancel is not offered**: the Batch API path in this repository has no
  cancel call, so the command does not pretend to have one.

Provider failures, refusals and the reasons behind them are rendered, never
swallowed: a rejected submission shows the provider's message, and a refresh
that cannot reach the provider keeps the stored record and says why.

### Who may see a job

One instance shares one job store between every Agent, so ownership lives in
the record rather than in the directory:

* `owner` is the Agent that submitted it; `caller` is the party that asked,
  taken from the command's **trusted Session attribution**
  (`session:<owner>:<session id>`, or `owner:<owner>` when the authenticated
  path knows the owner but no Session). The transport chat id is used only on
  a chat surface (Telegram, WhatsApp), where it is a real party boundary: the
  authenticated command bridge hands every Workbench Session of one instance
  to the same configured actor and generates the chat id, so a chat id would
  merge two Sessions into one scope. A command with no confirmable party is
  refused (`no_caller`) instead of being scoped to a guess.
* Lookups, listings and result reads are filtered on owner and caller, and a
  rejected lookup answers exactly like an unknown id — no record, no hint
  that it exists.
* The owner, caller and Provider are part of the submission identity, so the
  store still folds one party's repeated submission while never folding two
  parties — or one party's two Providers — together. An empty scope keeps
  the original identity, so a record written before scopes existed is still
  recognised as the same submission by the low-level adapter entry.
* Records written before attribution existed carry no owner. They are shown to
  nobody rather than to everybody: submit the work again to get a job id that
  belongs to someone.

### Which model may be sent, and which Provider pays

* The model that reaches OpenRouter is the `:batch` **variant**
  (`<base>:batch`), not the base id. That variant is what the existing
  HERV3 Agent/Provider policy has to allow, so `submit` and `retry` both check
  it against the allowlist — before the record is written and before any HTTP
  call. Enabling the base model alone does not open its batch variant.
* Each new user task records its Provider, configuration and credential slot.
  These fields route `status`, `results`, `retry` and any continuation of a
  duplicate submission. Repeating an identical
  submission on the same engine keeps its existing job id and account.

## Job lifecycle

```
prepared → submitting → accepted → processing → completed
                │                       │      └→ completed_with_errors
                │                       ├→ failed
                │                       ├→ expired
                │                       └→ cancelled
                └→ submission_unconfirmed   (outcome unknown: never auto-resent)
```

* `accepted` is "the provider took the batch" (validating/queued), not a result.
* `processing` covers in-progress and any status this code does not recognise;
  the raw provider status is kept on the job so a new status never looks final.
* `completed` / `completed_with_errors` are the only states with per-item
  results. Every item is inspected: a batch is not "done" because one item
  succeeded.

## Wire shapes

`POST /api/v1/batches` sends the documented envelope, in this order:

```json
{"model": "<base model id>", "endpoint": "/v1/chat/completions", "requests": [{"custom_id": "...", "body": {...}}]}
```

The per-request `model` does **not** replace the outer `model`, and omitting
`endpoint` is a 400 from the provider.

`GET /api/v1/batches/{id}/results` is read with the provider **cursor**:

* `?limit=&cursor=<next_cursor>`; `offset` is not part of this contract.
* an answer with `next_cursor` means "there is another page".
* HTTP **409** means the results are not ready yet and is treated as "keep
  polling", never as a terminal failure.
* the batch is only reported complete once every submitted `custom_id` has a
  result; a short or partly delivered page stays `processing`.

## No double submission, no double billing

* Each intended submission has a deterministic idempotency key over the base
  model, the canonical request items and the submission scope (`owner` +
  `caller`). The same content from the same party always resolves to the same
  local job; a job that already has a `batch_id` is returned as-is. Content is
  never folded across parties, because one store holds every Agent's work.
* Look-up and insert are **one atomic store operation**
  (`BatchJobStore.claim_or_get`), and the submission attempt is claimed the
  same way (`BatchJobStore.begin_submission`). The store takes one exclusive
  lock per job directory (in-process lock + cross-process file lock) and
  re-reads the document from disk inside it, so two service instances on the
  same directory cannot both submit the same content: one wins the claim, the
  other sees the live claim and does not send. A claim left by a dead process
  is only taken over once it is stale (15 minutes).
* A **definite** rejection (HTTP 4xx) fails the job and marks it retryable:
  the provider proved it created nothing.
* An **unknown** outcome (transport error, timeout, 5xx, or a crash between
  `submitting` and `accepted`) parks the job in `submission_unconfirmed`.
  `submit()` then refuses to send again and raises
  `BatchSubmissionUnconfirmed`; recovery reads the provider's batch list and
  adopts a batch **only when it can prove the batch is this submission**:
  matching model, a creation time inside the submission window, and the exact
  set of submitted `custom_id`s echoed by the provider. A record that does not
  publish custom ids cannot be verified and is never adopted automatically —
  the job stays parked and a human decides.

## Tooling

`scripts/openrouter_batch_probe.py` submits one minimal task per model, prints
the Batch ID, polls to a terminal state, and prints per-item results and the
tier that was actually sent. It needs only `OPENROUTER_API_KEY`
(and optionally `OPENROUTER_CHAT_URL` for a stub):

```
python scripts/openrouter_batch_probe.py --store state/openrouter_batches_probe
```

## Tests

`tests/test_openrouter_batch.py` covers the catalogue, tier validation, the
realtime guard, the documented create envelope (against an independent
contract stub), single submission across two service instances and two
processes, idempotent re-submission, definite rejection + explicit retry,
unknown outcome, cursor-paged results, 409-as-not-ready, incomplete result
sets, reconciliation (verifiable, unverifiable, absent and ambiguous
candidates), restart recovery, status mapping, partial failures, expiration,
deferred result reads and durable job reload.

`tests/test_batch_command.py` covers the user entry: attribution (a second
Agent, a second chat and a pre-attribution record all see nothing), the
repeated submission that is folded and the identical content from two parties
that is not, Provider binding across a Provider switch, the batch-variant
allowlist gate on `submit` and `retry`, whole-answer delivery across several
messages, and a failed record write that is still reported.
