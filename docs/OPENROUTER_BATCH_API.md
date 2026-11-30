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

## No double submission, no double billing

* Each intended submission has a deterministic idempotency key over the base
  model and the canonical request items. The same content always resolves to
  the same local job; a job that already has a `batch_id` is returned as-is.
* A **definite** rejection (HTTP 4xx) fails the job and marks it retryable:
  the provider proved it created nothing.
* An **unknown** outcome (transport error, timeout, 5xx, or a crash between
  `submitting` and `accepted`) parks the job in `submission_unconfirmed`.
  `submit()` then refuses to send again and raises
  `BatchSubmissionUnconfirmed`; recovery reads the provider's batch list and
  adopts a unique match instead. If the match is not unique, the job stays
  parked — a human decides, the machine does not guess with money.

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
realtime guard, single submission, idempotent re-submission, definite
rejection + explicit retry, unknown outcome, reconciliation (unique and
ambiguous), restart recovery, status mapping, partial failures, expiration,
deferred result reads and durable job reload.
