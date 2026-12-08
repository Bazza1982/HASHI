# HASHI Supervision M3 (local filtering, offline queue, reports)

Status: implemented on the Backend API listener; no new service, port or process.
M1 (roles, switches, pairing, dispatch) is in `docs/HASHI_SUPERVISION_M1.md`, M2
(control policy, file guard, clock skew) in `docs/HASHI_SUPERVISION_M2.md`.

M3 answers one question on the **Managed** machine: what may leave me at all?
The decision is made locally, before a payload is serialised, so an Administrator
never receives data the Managed owner did not allow — the receiver's allowlist
(`_filter_report`) stays as a second gate, not the only one.

## Levels

| Level | What leaves the machine | Typical use |
|---|---|---|
| `l3` (default) | Metadata only: instance, role, state digest, model, timestamps, token/cost counters, agent activity counts, content-free event names and counts | Always-on supervision of a family machine |
| `l2` | L3 plus names (agent, tool), policy event identifiers, and a violation snippet **only** when `snippets` is on | School/enterprise oversight without transcripts |
| `l1` | The report's declared fields plus its free text, scrubbed and capped | An explicit, time-boxed deep check |

A level does not decide by field *name* alone: every report kind has an explicit
schema (`REPORT_SCHEMAS` in `orchestrator/supervision_privacy.py`) naming the
fields it may carry, each with a type or an enumeration and the most private
level that may still carry it. A field the schema does not describe never
leaves the machine — a numeric counter called `widget_count` is dropped as
firmly as free text. Values of the wrong type are dropped, never coerced, and
labels such as `event` must match `^[a-z0-9][a-z0-9_.:-]{0,39}$`, so an event
name cannot smuggle a sentence.

Redaction is not a level either, and it is not a single pattern: credential-shaped
keys (`api_key`, `password`, `token`, `authorization`, `cookie`, …) and inline
bearer tokens are dropped at **every** level, token *counters* (`tokens`,
`tokens_in`, `tokens_out`) are measurements and survive, and free text is bounded
— inline secrets and long opaque runs are replaced, control bytes dropped, and
the result capped at `MAX_SNIPPET`. A digest (a long hex run) is metadata and is
kept.

Content lives only at `l1`. `l3` carries no content at all; `l2` carries an
authorised `snippet` and nothing else from the body.

## Bounded offline queue

`POST /api/v1/supervision/report` returns one of these receipts for the filtered report.

| Outcome | HTTP status and receipt |
|---|---|
| The Administrator accepted the report | `200`, `ok: true`, `queued: false` |
| The Managed instance saved the report for offline delivery | `200`, `ok: true`, `queued: true`, `queued_count` with the current queue size |
| Delivery is unconfirmed and the local queue refused the report | `502`, `ok: false`, `error: "report_not_queued"` |

The third outcome covers disabled Supervision, a changed pairing or a lower
reporting level when the local queue is checked after a failed connection.

The queue only ever stores the filtered, redacted form, and it is bounded twice:

* `QUEUE_MAX_ITEMS = 50` — the newest 50 reports are kept.
* `QUEUE_TTL_SECONDS = 24h` — older entries are dropped on the next flush.

`POST /api/v1/supervision/queue/flush` sends what is held, oldest first. A
permanent refusal (4xx) drops that entry so the queue cannot wedge; a transport
failure or a 5xx stops the flush and everything not delivered stays queued in
order.

### Downgrades clear what the richer level captured

Lowering the level (`set_level`) and switching `supervision` off (`set_switches`)
both prune the queue: entries captured at a more detailed level are dropped, so a
downgrade never leaves richer data waiting to be sent. With `supervision` off,
nothing new is queued either.

Revoking L2 snippet permission removes any report carrying such a snippet from
the stored queue in the same transaction. Reports with metadata alone remain
queued. An L2 snippet can enter or leave the queue only under the grant in force
when the report was created. A later grant cannot authorise an older snippet.

### The queue belongs to the pairing that produced it

Queueing checks the original administrator address and pairing stamp in the
write transaction, along with the current role, switch and level. Reports
without a pairing stamp or from an earlier pairing are refused, including
re-pairing to the same address. The flush uses the same pairing check and
discards stale reports so eligible reports behind them can be delivered.
Returning to Standalone (`unmanage`) clears the queue, level and snippet
authorisation.

An entry keeps **when the report happened** (`occurred_at_epoch`) and is stamped
with **when it is actually posted** (`sent_at_epoch`) at send time. The
Administrator uses occurrence time for daily and weekly summaries and send time
for clock skew. The envelope accepts whole and fractional numeric epoch seconds
within the supported epoch range. If occurrence time is missing or invalid,
the Administrator uses arrival time. Expired entries are removed from the
stored queue during flush.

## Routes

| Route | Purpose |
|---|---|
| `GET /api/v1/supervision` | Status, now including `level`, `snippets`, `queued`, `queue_max` |
| `POST /api/v1/supervision/level` | `{"level": "l1"\|"l2"\|"l3", "snippets": bool}` |
| `POST /api/v1/supervision/queue/flush` | Deliver the held reports |
| `GET /api/v1/supervision/summary?window=<seconds>` | Redacted report counts and coverage for the requested occurrence window. The default is 86,400 seconds and the accepted range is 60 seconds to 30 days. |

All of them are owner-authenticated; the mutating ones also require the
administrator, like every other instance-level operation.

## Reports

M3 does **not** add a supervisor model. `summary()` returns metadata an existing
Agent or HAL report can turn into prose:

```json
{
  "instance": "beta",
  "role": "managed",
  "level": "l3",
  "event_counts": {"agent.started": 4, "task.completed": 12},
  "queued": {"count": 2, "oldest_age_seconds": 41.0, "max": 50, "ttl_seconds": 86400},
  "managed_instances": 0,
  "redacted": true
}
```

The HASHI backend acceptance covers local filtering, offline delivery, and the
owner-authenticated summary. Use `received` and `received_coverage` for the
requested time window. Use `event_counts` for combined local and received counts.

Workbench tracks the Administrator's `Activity & Reports` entries under
`workbench/supervision/m3-activity-and-reports`. The daily and weekly entries
request 86,400 and 604,800 seconds respectively. The violation-alert entry needs
an authorised source of identifiable policy events. The summary supplies
aggregate counts. Report generation reuses the existing Agent or HAL flow.

## Tests

`tests/test_supervision_m3.py` covers the filter per level, redaction at every
level, queue bounds and expiry, downgrade pruning, offline queueing, flush
(including stop-on-refusal), summary shape, and that the receiver's allowlist
still rejects a payload that bypassed the local filter.
