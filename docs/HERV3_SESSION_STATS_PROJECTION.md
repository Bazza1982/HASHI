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
- **Rebuildable.** `rebuild_session_stats()` recomputes every row from the
  canonical tables and reproduces the incremental values exactly;
  `verify_session_stats()` compares the counters with their source and names
  the mismatched fields.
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
