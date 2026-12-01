# HERV3 Session statistics projection

| Field | Value |
|---|---|
| Status | Implemented |
| Date | 2026-12-01 |
| Scope | `orchestrator/her_v2/session_store.py`, `orchestrator/her_v2/session_stats.py` |
| Authority | Canonical HER tables; the projection is derived only |
| Parent | [HERV3 upgrade](HERV3_UPGRADE.md) |

## Why

`HerSessionStore.usage_summary()` is the authoritative per-Turn, per-Provider
usage read. It materialises every `her_provider_requests` row of a Session,
joins each valuation, and aggregates in Python. That is correct but its cost
grows with the number of Provider calls a Session has made, which is a poor fit
for a status surface that a Workbench can poll.

Aggregating in SQL (`GROUP BY`) removes the Python work but still visits every
matching index entry, and money still needs the valuation join. An index-only
answer therefore does not make the read bounded. A small derived projection
does.

## Tables

| Table | Row | Authority |
|---|---|---|
| `her_session_stats` | one per Session | Derived totals and the latest context-occupancy pointer |
| `her_session_provider_stats` | one per Session/Provider/model | Derived totals dimension |
| `her_context_observations` | one per Session/Provider request | System/message composition of the exact prompt that request sent |

Everything in them is recomputable from `her_provider_requests`,
`her_provider_request_valuations` and the immutable `provider_context_sent`
events. Deleting a Session cascades to all three.

## Invariants

- **Derived, never canonical.** No reader may treat a projection row as a
  Provider fact. `usage_summary()` remains the authority for money and usage
  detail; the projection reproduces its totals.
- **One counting event.** Rows are folded inside the transaction that inserts
  the canonical request, and only for rows the canonical `INSERT OR IGNORE`
  actually created. A repeated receipt, a rolled-back write, or a failed
  valuation check cannot move a counter.
- **`unknown` is not `0`.** A request without a valuation keeps
  `cost_usd = NULL` and increments `cost_unknown_requests`; a genuine `0.0`
  local/free call is a known zero. Once a Session or Provider dimension has an
  unknown cost its money stays unknown until a rebuild proves otherwise. Cache
  hit/miss tokens follow the same rule: a request that did not report both
  numbers increments `cache_unknown_requests` and contributes no inference.
- **Complete or explicitly not ready.** Incremental folding is only valid once
  the projection is known to be complete. A database carried over from a release
  without the projection holds canonical facts but no folded row, so its first
  touch backfills the whole Session from canonical tables — in pages of 500
  requests, so a long history never materialises at once — and records
  `backfilled_at`. Until that happens `session_stats()` reports
  `projection.status = "not_ready"` and `complete: false` instead of presenting
  a zeroed placeholder as a total. A Session with canonical facts and no
  projection row is never rendered as an empty history.
- **Money keeps the authority's precision.** Each receipt is accumulated
  unrounded and the total is rounded to six decimals only when it is read, which
  is exactly what `usage_summary()` does. Rounding every receipt first would turn
  a sum of sub-micro charges into a known zero.
- **Rebuildable.** `rebuild_session_stats()` recomputes every row from the
  canonical tables and reproduces the incremental values exactly;
  `verify_session_stats()` compares the counters with their source — including
  the money columns, the per-Provider dimension, the pricing revisions and the
  context measurement — and names the mismatched fields, providers and
  dimensions.
- **Bounded reads.** `session_stats()` performs a fixed number of primary-key
  lookups: the Session row, the aggregate row, the Provider dimension rows and
  at most one sent-prompt observation. It never scans request detail.

## Context occupancy

`her_context_observations` is written by `record_provider_context_sent()`, which
the Adapter calls **before** each physical Provider call with the exact messages
that call is about to send. The row is keyed by that call's Provider request
identity, so it names the request it describes rather than the Turn.

Occupancy itself is the measured `input_tokens` of the latest Provider request.
The composition splits it as:

- `system` — estimated share of `system`/`developer` messages;
- `messages` — estimated share of every other message;
- `tools` — the measured remainder. It covers tool schemas, the Provider
  envelope, cached-prefix accounting and estimator error, and is reported as a
  remainder rather than a measurement.

If the two estimates exceed the measured prompt, no share is published: the
projection reports `available: false` with a reason instead of inventing one.
A caller that knows the target model's capacity passes
`context_window_tokens=` to receive a utilization ratio; the store never stores
or guesses a model window.

### One measurement belongs to the request that sent it

The total is a measured `input_tokens`; the split is an estimate of a prompt.
They describe the same prompt only when both name the same Provider request, so
the pairing is an identity match and never a recency match:

- The Adapter derives the request identity before the call —
  `sha256(adapter class, model, request_id, call_serial)` — records the prompt
  under it, and the settled usage receipt carries the same identity. The link is
  therefore valid in either arrival order: a receipt folded before its send is
  recorded is attached when the observation arrives, and one folded afterwards
  finds the observation already there.
- The recorded prompt is read back from the payload that is actually submitted,
  i.e. after outbound privacy processing and after any capacity rebuild has
  replaced it. A privacy rewrite therefore splits the measurement against what
  the Provider received, not against the caller's pre-filter messages. A payload
  shape that carries no message list (or an empty one) records no observation:
  the measurement is then reported without a split rather than against content
  that request never sent.
- A send observation with no settled receipt (a failed attempt, an orphan) can
  never be used, because no measurement names it.
- A checkpoint stored by `record_provider_context_checkpoint()` is *not* a
  composition source. It describes a boundary a later request may already have
  replaced — `completed_provider_response` even contains the response — so it
  cannot say what any particular request sent. It stays the recovery boundary.

When no observation names the measured request, the total is still reported and
the split is `available: false` with `reason: "no_sent_context_observation"`.
That is the honest answer for a Provider path that cannot prove what it sent, and
it is never replaced by another boundary's estimate.

A rebuild reproduces both halves from canonical facts: observations are replayed
from their immutable `provider_context_sent` events, and each measurement is
re-linked by identity. `verify_session_stats()` names
`context_provider_request_id` when the Session row does not point at the request
the canonical record calls the latest measurement, and `context_observation` when
the stored observation does not match that link.

Send-time recording costs one token estimate per physical call and is
display-only: if it fails the call proceeds and the composition is reported
unavailable.
## Not a Compact input

The observation is a display fact that can be stale by definition ("latest
observed"). Automatic Compact must keep deciding from the real target model and
the next real Provider context, as `docs/HER_V2_AUTO_COMPACTION_DESIGN.md`
requires. `orchestrator/context_compaction.py` does not import or read this
projection.

## Explicit non-goals

No cold/hot split of the SQLite file, no compression or archival service, no
second database, and no rewrite of event sourcing or Session recovery. The
projection adds three small tables in the existing store file.
