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
| `her_context_observations` | one per Session/Turn | System/message composition of the last stored boundary |

Everything in them is recomputable from `her_provider_requests`,
`her_provider_request_valuations`, `her_active_turn_recovery` and
`her_provider_context_items`. Deleting a Session cascades to all three, and a
Turn deletion cascades to its observation.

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
  at most one boundary observation. It never scans request detail.

## Context occupancy

`her_context_observations` is written from the exact message boundary that
`record_provider_context_checkpoint()` just stored, so it can be rebuilt from
`her_provider_context_items` alone. Estimates use the same stored JSON payload,
so a rebuild is byte-stable.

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

### One measurement belongs to one boundary

The total is a measured `input_tokens`, but the split is an estimate of a
separately stored boundary. They describe the same boundary only when that
estimate already existed when the request was recorded. Each observation
therefore carries the boundary sequence it was written from, and the Session row
records the sequence that was current for its measurement. A reader that finds a
different current sequence — the Turn stored a newer boundary after the
measurement, before any new request — publishes the measured total with
`components.available: false` and `reason:
"boundary_advanced_since_measurement"`, rather than splicing the new split onto
the old total. `no_boundary_link` covers the case where no boundary had been
written when the measurement was recorded.

The boundary identity is the immutable `provider_context_checkpointed` event:
its `canonical_sequence` and `created_at` are what the write path recorded. The
recovery row cannot serve that purpose, because unrelated work (routing freezes,
recovery projections, archiving) advances its `updated_at` and
`last_event_sequence` without touching the boundary.

A rebuild reproduces both halves: observations are recomputed from
`her_provider_context_items` and stamped from that event, and the fold re-links
each measurement to the boundary that preceded it. One case cannot be recovered:
if a Turn stored a newer boundary after a measurement and no later measurement
exists, the older boundary's composition is no longer stored anywhere, so a
rebuild reports `no_boundary_link` instead of
`boundary_advanced_since_measurement`. Both answers are the same truthful one —
the measured total without a split — and the next measurement re-pairs against
the boundary then in force.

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
