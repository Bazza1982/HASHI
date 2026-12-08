# Codex CLI failure contract

HASHI treats the JSONL stream from `codex exec --json` as the authoritative
protocol.  stderr is only a fallback when Codex exits without a structured
terminal event.  This follows the official OpenAI documentation, which lists
`turn.completed`, `turn.failed`, and `error` as distinct non-interactive event
types: <https://learn.chatgpt.com/docs/non-interactive-mode>.

## Adapter behavior

`turn.failed.error` is decoded even when the provider nests another JSON error
object inside the message string.  A failed `BackendResponse` carries:

- the exact provider message in `error`;
- a stable `error_code` and `error_retryable` decision;
- `http_status`, `provider_request_id`, and `retry_after_s` when supplied or
  unambiguously recoverable;
- unique `tool_call_count` and conservative `side_effects_possible` evidence;
- a short provider-neutral description in `stream_metadata`.

Top-level `error` events are retained as diagnostics but are not terminal by
themselves: Codex also uses them while reconnecting.  A later
`turn.completed` therefore remains successful.  A `turn.failed` event is
terminal and starts the same bounded subprocess-exit grace period as
`turn.completed`.

That terminal grace covers both direct-process exit and output-stream drain.
A long-running descendant can inherit stdout or stderr after the direct Codex
process has exited, so pipe EOF is not proof of turn completion.  Once a typed
terminal event is recorded, HASHI accepts the buffered result and cancels any
reader still awaiting EOF when the grace period expires.  A completed turn
must not remain busy until an operator sends `/stop`.

Current stable classifications include:

| Code | Typical condition | Retryable |
|---|---|---:|
| `CONTEXT_CAPACITY_REJECTED` | Serialized request exceeds context capacity | No direct replay |
| `PROVIDER_CAPACITY_UNAVAILABLE` | Selected model is temporarily at capacity | Yes |
| `PROVIDER_QUOTA_EXHAUSTED` | Account usage allowance is exhausted | Only with an unambiguous numeric delay |
| `PROVIDER_RATE_LIMITED` | Provider rate limit | Yes |
| `PROVIDER_INCOMPLETE_STREAM` | Connection/stream ended before completion | Yes |
| `PROVIDER_REQUEST_TIMEOUT` | Provider or idle timeout | Yes |
| `PROVIDER_SERVER_ERROR` | HTTP 5xx provider failure | Yes |
| `PROVIDER_AUTHENTICATION_FAILED` | Invalid or missing credentials | No |
| `PROVIDER_PERMISSION_DENIED` | Account/model access denied | No |
| `PROVIDER_MODEL_UNAVAILABLE` | Invalid or unsupported model | No |
| `PROVIDER_SAFETY_REJECTED` | Provider safety rejection | No |
| `PROVIDER_BAD_REQUEST` | Other invalid request | No |
| `PROVIDER_EMPTY_RESPONSE` | Successful exit without deliverable content | Yes |
| `PROVIDER_UNKNOWN` | No stable classification was possible | No |
| `CODEX_PROCESS_EXIT_UNCONFIRMED` | Codex exited without a terminal JSONL turn event; exit code is reported and effects are unknown | No |
| `CODEX_THREAD_WRITER_BUSY` | Another Codex process holds this thread's writer lock, for example a desktop client that resumed the same session | No |

`error_retryable=true` never proves that replay is safe.  Runtime retry logic
must also require `side_effects_possible=false` and no observed tool activity.
An untyped nonzero Codex process exit is conservatively marked as possibly
having unobserved effects, even when no Tool event reached HASHI. It is not
automatically replayed. HASHI's own process-tree kill and `process_kill` Tool
reject the current Function process and its parent by PID; this guard does not
prove the cause of an external Codex shell command that killed its own process.
Collaboration tool calls are treated as potentially state-changing.  A Codex
diagnostic reporting dropped provider events also fails closed because the
missing interval could contain an unobserved command or file mutation.

## Authoritative empty completion and one-way notices

An `exit 0` (or `turn.completed`) run that produced no assistant text and no
error event is reported as `PROVIDER_EMPTY_RESPONSE` carrying
`stream_metadata.completion_without_content=true`.  The adapter records that
fact instead of inventing an upstream HTTP status: the recorded provider
failure carries no `http_status`, while a real error event keeps its own.
A `turn.failed`/`error`
event, a nonzero exit without a terminal event, or a completion with no terminal
event keeps its own code and carries no marker.

The runtime decides what the fact means:

- A one-way HChat notice (`_hchat_context.reply_policy = "no_reply"`) told the
  model not to answer, so an authoritative empty completion settles as a
  **silent completion**: the Run completes, no chat message is published, and no
  automatic fault report is scheduled. The settlement still forwards the
  provider's `tool_call_count` and `side_effects_possible`, so a notice that
  ran Tools keeps that evidence in its terminal diagnostics.
- Every other empty completion stays `PROVIDER_EMPTY_RESPONSE`, and every real
  upstream failure keeps its own code (for example `PROVIDER_SERVER_ERROR` with
  `http_status=502`), whether or not the request was one-way.

## Sessions and concurrency

Transient failures preserve a newly reported Codex thread ID so a later retry
can resume it.  `CONTEXT_CAPACITY_REJECTED` clears that provider thread before
HASHI's one typed compaction retry; resuming the rejected full thread would
recreate the same overflow.

`CODEX_THREAD_WRITER_BUSY` is a local concurrency condition, not a provider
failure.  Codex keeps a per-thread writer lock, so a second process (commonly
the desktop app with the same session open) makes the resume fail until that
writer exits.  HASHI classifies it explicitly, keeps it non-retryable, and
tells the user to close the process holding the thread or send `/new`; no
automatic unlock, no `CODEX_HOME` isolation, and no forced session switch.

The API Gateway pools adapters by `(engine, model)`.  A pooled adapter's model
is immutable, and each entry has an exclusive request lease.  Calls using the
same engine and model serialize; different model entries can run independently.
The Codex adapter also has its own lock for callers outside the Gateway.
Requests sharing a server-side `session_id` also serialize before reading the
session cache, so a concurrent second turn cannot miss the first turn's reply.

## API propagation

Synchronous `/v1/chat/completions` failures use the backend's typed HTTP status
and an OpenAI-compatible error object:

```json
{
  "error": {
    "message": "Selected model is at capacity.",
    "type": "server_error",
    "code": "PROVIDER_CAPACITY_UNAVAILABLE",
    "status": 503,
    "metadata": {
      "retryable": true,
      "provider_request_id": "req_example"
    }
  }
}
```

This replaces the legacy text-only `{"error": "..."}` response.  Consumers
must read `error.message`; consumers that already handle the Gateway's
structured/media errors need no separate path.

Streaming HTTP headers are already committed before a late provider failure,
so the transport status remains 200.  HASHI emits an SSE `error` object followed
by `[DONE]`; it does not emit a successful `finish_reason: stop`, persist the
partial answer in the session cache, or treat partial text as a completed turn.

Foreground, background, and scheduled runtime listeners receive the same typed
fields.  Telegram delivery intentionally retains the provider's readable error
message rather than exposing a JSON envelope.

## Diagnostic retention

`workspaces/<agent>/codex_exec_events.jsonl` is now written incrementally,
redacted, and rotated.  Defaults are 8 MiB per file plus two backups; one event
is capped at 64 KiB and replaced by a hash/preview envelope when larger.
Credential-shaped values and user-home prefixes are redacted before writing.
Commands, tool inputs/outputs, prompts, reasoning, and agent-message text are
stored only as byte counts and SHA-256 receipts; file-change paths and provider
failure metadata remain available for diagnosis.
Legacy current/backup logs are sanitized once on the first new Codex request
after the code is loaded; oversized files retain only a bounded sanitized tail.

Per-agent overrides live in backend `extra` configuration:

- `codex_event_log_max_bytes`
- `codex_event_log_backups`
- `codex_event_log_max_event_bytes`

Changing these values does not alter provider output or retry policy.
