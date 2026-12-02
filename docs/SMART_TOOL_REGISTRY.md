# Smart Tool Registry

HASHI uses one deterministic layer around its existing tools. It is not a model
or a semantic task planner. It may, however, reject a mechanically unsafe tool
shape before execution and return typed guidance so the HERV3 main model can
choose a safer alternative inside the same loop.

```text
HERV3 main loop -> Smart Tool admission -> Tool Registry -> Tool
                         |                 |             |
                         +--------------- Ledger <-------+
```

The Registry keeps existing permission checks, performs bounded deterministic
admission checks, invokes the original tool, adapts the result, adds a soft
repeat warning when appropriate, and appends one ledger row. Permission and
process execution remain PAO/Tool Registry responsibilities; HERV3 owns how it
responds to `needs_replan` and chooses the suggested alternative. The retained
`needs_replan` result name means “choose another action”; it does not invoke a
Replanning stage.

## Safe text and log search

`log_query` is the first Smart Tool with a safer specialised execution path. It
searches one authorised UTF-8 text, log, JSONL, or NDJSON file for escaped
literal terms in fixed-size chunks. It never evaluates a caller-provided regex,
never materialises a complete record, and returns only bounded excerpts.

Before `shell` or its legacy `bash` alias starts a process, Smart Tool admission
recognises line-oriented `grep`/`ripgrep` forms that combine only-matching
output, wildcard context expansion, or an unbounded result with a probed large
record. The process is not spawned. HER receives `status: needs_replan`, exact
reason data, and `suggested_tool: log_query`. This is a narrow deterministic
safety rule, not a general shell parser or a model-level task decision.

## Tool profiles

Every registered tool inherits one of six shared behaviours:

| Profile | Intended use | Repeat behaviour |
| --- | --- | --- |
| `query` | Read, search, inspect | Warn after the same result is seen three times |
| `poll` | Observe changing job or UI state | Allow repeats and suggest a longer interval |
| `verify` | Run a correctness or validation check | Warn after the same input and result repeat |
| `idempotent_action` | Apply or re-check a desired state | Always execute; the adapter decides `changed` or `no_change` |
| `side_effect_action` | Send, create, delete, or otherwise cause an external effect | Execute, but warn when the same arguments already succeeded |
| `generic` | Tools whose effect cannot be predicted safely | Observe the actual return only |

Each tool has a name, semantic version, profile, and short natural-language
description. A legacy adapter is declared only when deterministic translation
is required.

## Result contract

The original consumer-facing tool output is never replaced. Every completed
call keeps `result.output` as the native tool text (a JSON envelope for JSON
tools, plain text otherwise), preserving search-result schemas, tool-call IDs,
error semantics, receipts and canonical audit metadata.

Smart classification is recorded as structured advisory metadata on
`ToolResult.details`, not as a replacement for the output:

```text
smart_status   success | failed | unavailable | partial | needs_replan
smart_effect   observed | changed | no_change | unknown
smart_warning  optional {code, message, suggested_action}
smart_error    optional {code, message, retryable}
smart_admission optional {code, message, suggested_tool, data}
```

`needs_replan` means the requested Tool was not executed and HER should choose
the typed safer alternative. `effect` defaults to `unknown` for a failed action
unless the adapter can prove no change occurred (for example, a rejected patch
or a missing Scheduler gateway are deterministic `no_change` outcomes).

`is_error` always preserves the native execution truth: a genuine tool failure
cannot be reclassified as success by an inconsistent smart envelope, while an
admission denial (`needs_replan`) or unavailable tool is still reported as an
error. If a classifier reports success or partial for a native failure, HASHI
records `failed` with unknown effect and no invented retry advice; the original
classification is recorded as `smart_classifier_status` in the result details
and `classifier_status` in the Smart ledger. The native output is unchanged. A
structured search partial result without a native failure is not an error.

### Model-visible guidance

Guidance is narrow and only appears when it is actionable. An admission denial
names the suggested tool directly in its error message (for example,
`log_query`). Repeat/poll/side-effect warnings carry a short
`HASHI_SMART_GUIDANCE` note separately from the native tool result in the
OpenAI-compatible Provider follow-up. The system-origin note is derived from
locally defined warning codes, never from Tool-supplied text, and identifies
itself as a HASHI-generated advisory rather than a user request. Ordinary calls receive no
added note; native text, standalone JSON and audit records are unchanged.

## Ledger

Each completed invocation appends one JSON line containing:

```text
timestamp, task_id, call_id, stage, model, tool, tool_version,
args_hash, status, effect, error_code, duration_ms, result_hash, repeat_count
```

There are no requested/started/classified sub-events. Composite tools remain a
single top-level call. Existing canonical security audit evidence is retained,
and the standard Tool Action Audit is recorded on every call; SmartTools does
not disable it.

## Repeat rules

Within one task, the third consecutive call with the same tool, arguments, and
result receives a warning. Poll tools receive an unchanged-state/backoff
warning. A repeated successful side-effect action receives an intent warning.
Repeat rules do not block or short-circuit execution. Deterministic admission
rules may do so before execution when they can name a concrete safer Tool.

The first version deliberately does not infer semantic novelty, causal
contribution, task success, or evidence quality.

## Configuration

```json
{
  "smart_registry": {
    "enabled": true,
    "ledger_path": "tool_ledger.jsonl",
    "repeat_threshold": 3,
    "shell_text_search_guard": true,
    "large_record_bytes": 1000000,
    "file_probe_bytes": 33554432,
    "foreground_timeout_seconds": 1800
  }
}
```

SmartTools is on by default under the default configuration; the block above
lists the tunable knobs and omitting it does not disable the feature.
`foreground_timeout_seconds` is an explicit instance safety fuse for one
foreground subprocess; it is deliberately generous and does not bound a HER
Turn, stage, Tool loop, or managed background job. When it is absent the
executor still applies its own built-in 300 s foreground fuse (see below); the
configured value replaces that fuse in either direction.

## Foreground shell deadline and drain receipts (2026-12-02)

An omitted caller `timeout` never means "wait forever". `bash` and `shell`
resolve their deadline like this, and the receipt records which branch applied:

| Situation | Effective deadline | Receipt |
| --- | --- | --- |
| caller passes `timeout` | `min(timeout, timeout_max)` | `timeout_explicit: true`, `timeout_requested_s`, `timeout_effective_s`, `timeout_capped`, `timeout_max_s` |
| caller omits `timeout` | `min(shell_default_timeout_seconds, timeout_max)` | `timeout_explicit: false`, `timeout_source: "instance_safety_default"`, `timeout_effective_s`, `timeout_max_s` |

`shell_default_timeout_seconds` is `foreground_timeout_seconds` when the
instance configures it, otherwise the built-in 300 s fuse
(`_DEFAULT_FOREGROUND_TIMEOUT_SECONDS`). The fuse belongs to the executor, not
to the Smart Registry policy switch, so switching `smart_registry.enabled` off
cannot restore an unbounded wait. `timeout_max` caps a caller request and also
caps the safety default. None of this bounds a HER Turn, an Agent, a Run, a
stage, a Tool loop or a managed background job: it is one foreground
subprocess.

### Drain grace

A grandchild that inherited the stdout/stderr handles keeps the pipes from
reaching EOF after the direct child exits. The drain therefore gets a fixed
grace of 2 s (`_PIPE_DRAIN_GRACE_SECONDS`); whatever was already read is kept
and the drain is abandoned rather than holding the call open.

### Receipt fields

| Field | Meaning |
| --- | --- |
| `stop_reason` | `completed`, `timeout` or `cancelled`. A cancellation is recorded as `cancelled`, never as `timeout`, so it is never presented as a retryable timeout. |
| `elapsed_ms` | Wall time from spawn to receipt. |
| `stdout_bytes` / `stderr_bytes` | Bytes actually captured. |
| `output_counters` | The executor's own counters for the same call. |
| `pipe_drain_timed_out` + `pipe_drain_grace_s` | The grace expired before EOF. Present only when it happened. |
| `pipe_drain_incomplete` + `pipe_read_errors` | A read ended in an error or a cancellation, so the captured text is a fragment, not the whole output. |
| `deadline_expired_after_exit` | The direct child exited before the deadline and only the drain outlived it. The real exit code and the bytes already read are kept, and the call stays `completed` with incomplete output instead of being reported as a timeout for work that already ran. |
| `partial_output` | Bounded tail captured whenever the drain did not complete: a timeout, a cancellation, **or a normal exit whose drain was incomplete** (`stop_reason=completed`). `null` when nothing was captured. This field is not a timeout marker; read it alongside `stop_reason`. |
| `exit_code` | The reaped child's return code, `null` when no child code was observed. |

A normal exit can still ship an incomplete drain: `pipe_drain_incomplete` and
`deadline_expired_after_exit` exist so a truncated capture is never mistaken
for the command's full output. That case is also why `partial_output` cannot
be read as "the call timed out or was cancelled": it is filled for a
`completed` call whose drain was cut short, and it is `null` when there was no
tail to keep.

## Search execution budgets (2026-11-17)

Local search tools carry recoverable per-call execution budgets. They are tool
budgets, never Agent, Run, task or conversation limits:

| Operation | Engineering default | Override |
| --- | --- | --- |
| `file_search` | 45 s | per-call `timeout_seconds` argument or `tool_options.file_search.timeout_seconds` |
| `file_list` nonrecursive | 15 s | same keys |
| `file_list` recursive | 45 s | same keys |
| `log_query` | 45 s | same keys |
| `repo_discover` | 30 s | same keys |

Precedence: an explicit per-call `timeout_seconds` request wins; then the
configured `timeout_seconds` (including the Smart Registry foreground fuse);
then the per-operation default. A configured `timeout_max_seconds` caps
per-call requests only. Existing installations with explicit search settings
keep their exact behaviour; installations without any deadline configuration
now receive the defaults above instead of an unbounded scan.

On reaching its budget the scanner stops scheduling new work, serializes its
partial matches, truthful coverage and continuation state, and returns them.
The parent waits a short cleanup grace (default 2 s, configurable via
`tool_options.file_search.cleanup_grace_seconds`) for that serialization;
only if the worker fails to finish is the owned process tree terminated, and
the result then explicitly reports `continuation_lost` without inventing a
cursor. A deadline stop is never reported as complete coverage, and a cursor
is never a command to continue: the model decides whether to continue, narrow
the roots, refine the query, switch tools, or stop.

`repo_discover` identifies local Git checkouts by directory name, remote name
or remote URL without scanning repository contents (`.git` directories,
worktree `gitdir` files, remotes and HEAD branch only). It is read-only, uses
the existing read scope, and performs no network access.
