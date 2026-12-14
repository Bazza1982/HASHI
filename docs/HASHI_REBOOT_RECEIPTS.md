# Agent reboot receipts

The [October scoped implementation record](repairs/REBOOT_FAST_RELIABLE_20261014.md)
superseded the old PID-change success rule and admission-time routing fence.
The historical incidents below record the behavior at their dates.

## Waiting and force on current main

- Without a modifier, busy targets are reported and the ordinary operation can
  be rejected. `delay` waits up to 30 minutes by default; `delay=<minutes>`
  overrides that wait up to six hours. Normal requests remain admitted while
  waiting. `/reboot cancel` cancels the operation while it is waiting.
- `force` captures queued work and stops busy targets, then requires fresh
  confirmation before cutover. With `delay` and `force` together, the stop
  begins only after the wait expires. If stop cannot be confirmed, cutover is
  rejected and the existing generation stays in service.
- Following verified adoption, captured queued work is re-admitted.
  An interrupted turn may rerun from the start in the same Session. Effects
  that already happened are not undone. Background jobs and pending permission
  prompts are not automatically resumed.
- Read the original operation receipt after a disconnect or timeout, before
  submitting another reboot. For the exact scope see the
  [user guide](USER_GUIDE.md#apply-changes-at-the-right-scope).

## Decision and ownership

Approved for HASHI2 on 2026-09-07. Implementation branch:
`feature/reboot-receipts-20260907`, based on `6c61ad16`.
The user approved code changes and will perform cold adoption separately.
This decision authorizes no operational restart or real message delivery.

PAO owns acceptance, the exact Agent target set, lifecycle outcome and persisted
receipts in the shared **Functions** process. Frontend Connector Functions own
command handling, localized wording and transport fallback. Core has no receipt,
retry, model, command or presentation policy. See
[Minimal Core](HASHI_SLIM_CORE_ARCHITECTURE.md) and
[Layered Runtime Boundaries](HASHI_LAYERED_RUNTIME_BOUNDARIES.md).

`/reboot min` and `/reboot same` replace only the requesting Agent Worker;
numbered and group scopes replace exactly their selected Workers. Only
`/reboot max` replaces shared Functions and all running Agent Workers through
the existing Core handoff. No `/reboot` mode replaces Core. The new shared
process skips Remote lifecycle setup, so the independently supervised Remote is
not part of the cutover: after a `max` reboot has persisted `succeeded`, and
only then, a Remote still running other code is restarted through the exact
instance's own Remote controller. A lost terminal write, a stopped or
operator-disabled Remote, a Remote already on the adopted code, or an unknown
adopted commit leaves it alone. An absent Remote identity requires
investigation, not an assumed restart.
See [Function Adoption and Remote Restart](HASHI3_FUNCTION_ADOPTION_AND_REMOTE_RESTART_2026-09-19.md).

## Observable contract

1. Commands and buttons await acceptance from shared Functions. Acceptance is
   persisted before the execution loop is signalled. A lost acknowledgement is
   reported as unconfirmed, never as proof of rejection or success.
2. A duplicate frontend update returns its existing receipt. A different request
   during a pending/active reboot or shared handoff is rejected as busy. The
   pending request is never overwritten. A group button submits one explicit
   target set; if any target is unavailable, the whole group request is rejected.
3. Runtime attempts one concise start notice and delivers one final outcome; the command
   path does not add a redundant acceptance reply. Multi-Agent success notices
   show counts instead of name lists, while failures retain actionable target
   names and failed checks. The old routes remain available during qualification,
   artifact preparation and candidate startup. A second live-activity gate runs
   immediately before the short cutover. Targeted modes then fence only selected
   Agents; `max` leaves all old routes and the Scheduler available until Core's
   existing handoff reaches its quiesce/commit window. Telegram leaves updates
   queued only during that window. A heartbeat due during shared-process handoff
   is recovered once with the existing Scheduler recovery identity rather than
   being silently lost or duplicated.
Workbench's Connector keeps the last verified Agent list and conversation
projection while the shared API is briefly unavailable, marks cached Agents
offline, and replaces the list on reconnection. A deliberate instance switch
clears this cache so one instance cannot display another's Agents.
Terminal operation projections retain the stable `reason` and expose
`blocking_targets` as bounded Agent ID/display-name pairs when live activity is
busy or cannot be read safely. Workbench renders that exact blocker with a
useful retry condition. A terminal safety rejection is the delivered command's
outcome; it must not turn the submitted command row into a chat send failure.
4. The terminal outcome is saved before notification delivery. Delivery never
   changes that outcome and never runs the operation again.
5. After a forced reboot is abandoned, a stop that settles late can return its
   work to the original Worker. Its outcome is merged into the latest valid
   recovery manifest. If the manifest cannot be read, validated or updated,
   preserve it and the original stop records. Retry only the disk update
   within the existing settle window. The confirmed Worker counts appear in
   the per-Agent receipt with `manifest_recorded: false` if the update remains
   unavailable. The operation summary retains the last recorded counts.
6. A broad reboot's Remote catch-up is recorded on the same receipt as
   `remote_restart` (status, reason, target and running commit, old and new
   process identity, `verified`) and never rewrites the reboot conclusion.
   A queued catch-up is written as `status: "pending"` with its `queued_at`
   before the task can run, so a finished reboot that still has a Remote to
   settle is not presented as a completed answer and a reader keeps observing.
   `verified` requires the new process identity, the adopted commit and a ready
   `/health` answered by that same process inside the verification budget; a
   claim file alone is not readiness. The probe uses the port the new process
   records in its runtime claim first, because a taken configured port moves
   the Remote to a stable fallback port, and falls back to the configured port
   for claims that carry none. A terminal write that could not be read back
   schedules no catch-up at all. The operation projection exposes the safe
   sub-result as `remote` and, while the catch-up is `failed` or `unconfirmed`,
   adds a `remote_restart_<status>[:<reason>]` warning beside the unchanged
   `status`. A `pending` marker that outlives its whole budget (restart window,
   verification window and slack) is projected as `unconfirmed` with
   `remote_restart_pending_expired` instead of promising a result for ever.
   A client that stops following a terminal operation must keep reading while
   `remote.status` is `pending`: the reboot is answered, the Remote is not.

| Lifecycle state | Required evidence | User meaning |
|---|---|---|
| `accepted` | Request and exact target set persisted | Work has not switched yet |
| `candidate_rejected` | Qualification, committed-source, dependency, probe or READY preparation failed before cutover | Reboot was not performed |
| `committed` | Atomic route-pointer exchange completed | New route exists, final health is still pending |
| `rolled_back` | Cutover failed; every previous Worker resumed and passed readiness | Original state restored |
| `online` | Supervisor route points to the expected Worker nonce, Agent and generation; its process is alive and reports ACTIVE, accepting, backend ready and startup successful | Selected Agents are verified online |
| `unconfirmed` | Observation was interrupted, a rollback was incomplete, or a committed switch lacks verified readiness | Result must not be claimed as success or rollback |

Schema 6 additionally separates the operation conclusion from observation
confidence. Canonical `outcome` is one of `succeeded`,
`succeeded_with_warning`, `partial`, `rejected`, `rolled_back` or `failed`.
`observation_confidence` is independently `confirmed` or `unconfirmed`. Thus a
committed 25/26 switch with one interrupted status read retains 25 confirmed
successes instead of collapsing the whole result into a meaningless failure.

Broad receipts additionally persist the shared request identity, old/new shared
process evidence, committed generation, and per-Worker evidence. Remote health
is independent of reboot success. A Core handoff receipt alone is not broad
reboot success. The Remote catch-up (item 6) follows the same rule: it is
reported beside the outcome, never folded into it.

The compatibility `status` field remains for existing clients, while
`lifecycle_state` carries the precise state above. Each committed/final receipt
also stores per-target expected/observed nonce, Agent identity, runtime ID,
generation ID, start/adoption time, diagnostic PID, source commit, state and
failed checks. PID is diagnostic only: Windows PID reuse is valid and cannot
decide success. The old `Process` handle proves exit. A healthy new route with
delayed old-process cleanup is `succeeded_with_warning`, not failure. Raw
exceptions remain in logs, not in the bounded user-queryable receipt.

Receipts also store exact stage timings and work counts for qualification,
materialization, candidate startup, cutover and final observation. These fields
are diagnostic and never enter ordinary user messages.

A batch reboot advances each target independently. A candidate that cannot be
prepared, a Worker that will not quiesce and a candidate that will not activate
each leave only that Agent on its current Worker, reported in the receipt
`kept` map as `{agent: "<stage>: <exception>: <message>"}` and summarised by
the `targets_kept` warning. Every healthy target still commits, so the receipt
is `partial` only when no healthy target could be switched at all; a
whole-receipt `rolled_back` is reserved for a generation-level failure (source
changed, verification failed) that affects every target equally.

Teardown of a candidate that never took over is also local. Route commit is the
transaction point: a leftover candidate that refuses to shut down is recorded on
its own `kept` entry as `cleanup: <exception>: <message>` and summed up by the
`candidate_cleanup_failed` warning, while every committed route keeps serving
and the receipt reports the Worker that route points at now.

The restore baseline is the set of Agents that were actually serving before the
handover, never the full configured list and never the runtimes table either: a
handle whose Worker already exited keeps its route so calls fail explicitly, but
it was not serving and cannot decide whether the candidate came back. Serving
means the startup readiness rule says so — alive, phase `ACTIVE`, accepting work
and a ready backend — so a Worker that is still running but paused, draining or
refusing work has not restored its Agent either. The baseline is recorded *before*
the old Workers are drained, because draining deliberately leaves every Worker
`DRAINING`/`QUIESCED`: probing readiness afterwards could not tell an Agent that
never served from one this cutover just paused.

That baseline decides one thing only: whether the candidate succeeded. It is
never the retry list. The handover's `agents` stay the retry set — every retained
handle plus every Agent this host was asked to run, minus the ones the user
stopped on purpose — so the candidate starts an Agent that was already offline,
and the committed checkpoint keeps asking for it on the next crash recovery even
when its Worker cannot come up this time. Carrying the baseline as `agents` is
what let one replacement erase such an Agent from every later attempt. The
baseline travels separately as `serving_agents`. An Agent the user stopped on
purpose is neither required back nor reported missing.

A candidate that restores part of that set keeps every restored Agent serving and
reports the rest through the `agent_restore_partial` warning issue, so one Agent
that cannot come back is a local defect instead of a rollback onto the same
defect. Each missing Agent counts once: the startup state map records it as
failed and the failure count is recomputed from that map. Only a candidate that
restores none of the baseline is a failed replacement.

A legacy handoff lists retry targets and has no serving baseline. The first
adoption can keep the instance up in a degraded state even when backend
preflight skips every Agent or no Worker starts. It reports the unavailable
Agents, retains the retry set and still verifies its shared services.

Later handoffs carry `serving_agents` separately. A candidate must restore
at least one Agent from a nonempty serving baseline. If a later replacement
fails and the outgoing baseline was explicitly empty, rollback to the
handoff-aware generation can restore shared services under the same degraded
startup rules. The instance retains the retry set. Startup reports
`agent_backend_unavailable` for Agents skipped by preflight or
`agent_startup_failed` for Workers that fail to start. The handoff also reports
`agent_restore_partial` when the retry targets remain unavailable.

A legacy release can reject this handoff if one of its retry targets remains
offline. To recover from the degraded state, commit a usable Functions
generation in the live Core's configured source checkout, with this handoff
handling and working Worker startup for the affected Agents. An authorized
local operator can adopt it using the existing worker-independent entrypoint:

```powershell
python main.py --bridge-home "<instance home>" --replace-functions
```

Core qualifies that checkout and records the result in
`state/instance/replacement-<request-id>.json`. Check the receipt for a
committed generation and verify readiness for each Agent the operator intended
to recover. Agents that still fail to start remain reported and in the retry
set.

Cancellation follows the same boundary. Once the route exchange has happened, a
cancelled reboot keeps the new Workers alive, disposes only the candidates that
never took a route, and stores the committed receipt with the
`cutover_interrupted_after_commit` warning instead of claiming a rollback.

A committed cancellation also finishes the post-commit steps the uninterrupted
path performs: the generation publication that writes the recovery snapshot
(`function-topology.json`) carries the generation the routes now serve, the
topology is scheduled, and the committed Workers are handed their connectors.
Cancelling the leftover teardown therefore never leaves crash recovery pointing
at a stale artifact reference. A failed publication is reported as
`generation_state_publish_failed`, a deferred connector hand-over as
`connector_activation_deferred`; neither can roll the commit back.

That post-commit tail (snapshot publication, connector hand-over, retirement
of the swapped-in Workers and the final observation) runs on a task of its
own, so a cancellation that lands in the middle of it cannot drop the rest.
Cancelling while the connector hand-over is still waiting keeps the committed
routes, lets the hand-over finish, schedules the old Workers for retirement
and stores the receipt for the generation the routes serve, with
`cutover_interrupted_after_commit` recorded on it.

A task of its own outlives the caller's cancellation, not the process: closing
the event loop would cancel the tail midway, leaving the new generation
published while the connector hand-over and the retirement never happen. The
host therefore settles the tail on its exit path, while the loop, the IPC pipe
and the connectors are still up. Committed tails, connector cancellation and
application shutdown share a 40-second Functions deadline within the existing
45-second Core stop RPC. Tail settlement can use up to 30 seconds of that
deadline. Pending tails are logged and retain their `unconfirmed`/`interrupted`
receipts. If connector or application shutdown exceeds the remaining time,
Functions returns `stopped: false` and logs the unfinished phase. The host
keeps IPC open for Core to receive the reply and reuses the same stop result
when it exits.

Readiness is a Worker lifecycle check, not a provider/model conversation probe.
A failure publishing diagnostics after route commit must not destroy the new
Workers or report a rollback. Gate waiting is bounded by the existing Worker
drain timeout. Cancelled preparation retires candidates; failed cutover releases
route gates and checks the old Workers rather than assuming restoration.

Chinese examples (runtime messages have no persona greeting):

- `🔄 开始热重启。通常会在1分钟内完成。`
- `✅ 月如热重启成功，耗时3秒。`
- `✅ 完整热重启成功，耗时12秒，20个代理在线。`
- `⚠️ 完整热重启部分成功：19/20 个代理已切换并在线；月如：后端尚未就绪。`
- `⚠️ 完整热重启已完成切换，但结果尚未完全确认：19/20 个代理已确认在线；月如：状态读取失败。`
- `❌ 系统最小热重启失败，月如已恢复原状态。`
- `❌ 系统最小热重启失败，月如暂未恢复在线。`

Names use display metadata and HTML escaping. Both English and Chinese wording
live in the runtime language catalogs. Normal notices omit operation IDs,
process IDs and raw exceptions. Detailed correlation remains in local logs.

## Frontend wording and estimates

Frontend Connector Functions own the operation projection's plain-text
`notice` and the runtime language catalogs. Workbench uses this canonical
notice instead of composing a second result from transport warning flags.
TUI, Telegram and other Connectors render the same notice, with transport
escaping handled at the boundary.

A verified local reboot with only optional connector recovery is a normal
success: `✅ 完整热重启成功，耗时139.8秒，12个代理在线。`
followed by `其它连接形式进行中。` when connection setup is still pending.
The diagnostic receipt may retain `connectors_unavailable` and
`old_worker_exit_pending`; expected background connection setup and retirement
are not user-facing reboot warnings. A successful `/reboot min` says only
`✅ 热重启成功，耗时23.7秒。` without connection or cleanup details.
Genuine cleanup/publication failures, partial results and unconfirmed outcomes
retain their warning/error presentation. Rendering never changes the receipt,
operation outcome, readiness checks or delivery state.

Single-Agent hot-reboot start notices, including `/reboot min`, say
approximately 30 seconds. Broader hot reboots say approximately 2 minutes;
full-system restart start notices say approximately 5 minutes. These are
user expectations, not
blocking timers or timeout changes. Both available runtime catalogs and all
active Workbench offline-fallback locales carry these estimates. Remote
restart projections use the same FC catalog for start, verified completion
and unconfirmed-outcome notices.

## Delivery and recovery

Delivery uses the initiating Agent's configured Bot credentials independently
of its Worker. If that Bot cannot send, the runtime tries the configured
preferred fallback and other Bots belonging to this instance. It retains the
original chat and topic/thread and labels a fallback sender. Shared credentials
are deduplicated and known active Telegram rate limits are respected. There is
no model call, new Agent, new poller or external monitoring service.

Destination identifiers are scoped to their frontend. A WhatsApp or Backend API
command receives the same start and final notices on that surface without an
extra acceptance message; its phone number or channel ID is never interpreted
as a Telegram chat ID.
Proactive fallback in this implementation is for Telegram-origin requests.

Each delivery round has a 15-second total budget and a 5-second per-Bot budget.
The final notice has at most four rounds, with persisted attempts and increasing
backoff respecting Telegram RetryAfter. The attempt is reserved before transport
I/O, so a failed acknowledgement write cannot reset the budget. Telegram can
accept a message whose response is lost; therefore exactly-once delivery is not
promised. The reboot itself is never retried by the notifier.

The bounded instance store is `state/instance/reboot-receipts.json` under the
canonical instance home: at most 50 records and 128 KiB. It contains identifiers,
display names, destination metadata, stable reason codes and delivery status;
never Bot tokens, prompts or raw exception bodies. Writes replace the record
file atomically. Old terminal records may be pruned even when their notices
remain undelivered; retention expiration is logged and never claimed as sent.
Active accepted/running operations are never discarded to admit a new request.
Storage filled by active operations, or invalid/unwritable storage, still rejects
a new reboot without interrupting healthy services.

On shared-process recovery, an inherited broad receipt with a published handoff
request remains active only in the successor shared process prepared by that
same live Core handoff. A normal cold/recovery startup marks the inherited
transaction interrupted and unconfirmed, even when it observes the requested
generation and every Worker online; cold availability is not continuity of the
hot transaction. Other inherited accepted/running receipts become unconfirmed.
Pending terminal notices retain their delivery budget without an extra
delayed-result label. Recovery does not rerun a targeted reboot or infer success
merely because an Agent is online.

For the one-generation transition from legacy Worker-only `same|max`, a newly
qualified deterministic leader Worker may publish the existing Core handoff only
after the schema-1/2 receipt is terminal, committed, and online for every exact
target. The successor does not promote that receipt to the current schema until
Core has written a successful replacement receipt for the expected generation.
This keeps pre-commit rollback compatible with the old shared process and avoids
claiming that the first Worker switch was the complete broad reboot.

`/reboot`, `/reboot status` and the refresh button show the latest receipt for
the same authenticated actor, frontend, original chat and thread. Another Agent in the
same instance can serve this query. The view separates outcome from delivery;
a queued start or an exhausted notification budget is never rendered as success.
The interactive menu labels an active receipt as the current reboot and a
terminal receipt as the previous reboot result. It shows the immutable target
scope and the receipt's UTC `created_at` or `finished_at` time, so an earlier
whole-instance success cannot be mistaken for a newly selected operation. This
menu context does not alter the concise proactive start and final notices.
No final message leaves delivery unconfirmed; the saved operation outcome may
already be verified. Runtime, network or Telegram delivery can be unavailable.
The saved status is the recovery/query path when available.

## Implementation and validation status

The 2026-10-14 HASHI3 correction keeps preparation online, uses Worker
nonce/Agent/generation and existing lifecycle receipts instead of PID inequality,
and removes repeated full-closure work from each Worker. The isolated probe owns
one full import/contract qualification per new generation; the protected
bootstrap still verifies the actual artifact once per process; each Worker still
performs real configuration and backend initialization. Focused offline tests,
live HASHI3 adoption and performance evidence are recorded separately in the
[scoped implementation record](repairs/REBOOT_FAST_RELIABLE_20261014.md).

The follow-up correction routes the Workbench administration action through the
same Frontend Connector slash-command RPC as ordinary Backend API and Telegram
commands. It no longer calls PAO's reboot method directly and no longer performs
a second activity query before PAO's authoritative preflight. A
content-identical Function generation can reuse its immutable artifact after a
documentation-only commit: exact bytes are revalidated once, the current
qualification receipt gets the new source commit, and artifact-creation
provenance remains unchanged. The final pre-cutover seal is still strict.

The rejection-presentation follow-up closes a separate Frontend Connector gap:
the backend projection now carries the exact busy/unreadable Agent identities,
and Workbench distinguishes a delivered `/reboot` rejection from a failed chat
send. Tests first reproduced both the generic banner and the false send-failure
state, then passed with localized actionable wording. This changes no reboot
scope, retry policy, Python environment or Core behavior.

The 2026-10-08 HASHI3 repair supersedes browser-display/start-delivery prerequisites
and terminal-notice retention blocking. Start delivery has a two-second head
start budget and failure is recorded without cancelling the reboot. New browser
projections require no presentation ACK; legacy ACKs remain scoped observations
and never move lifecycle progress backwards. Final delivery runs through the
independent persisted retry watcher rather than inside the reboot lifecycle.
Quiesce cancels optional Persona wording, invalidates late model responses and
still drains actual Runs, queues and background work. See the
[scoped verification record](repairs/REBOOT_NONBLOCKING_NOTICES_20261008.md).

The original 2026-09-07 acceptance below was offline in HASHI2 and did not claim
production reboot, cold start, real Telegram delivery or live adoption. The
dated HASHI3 repair record above carries the later live verification scope.

Focused checks exercise the real RebootManager and atomic route transaction,
with process/transport boundaries replaced by deterministic test fixtures. They
cover exact targets, group submission, acknowledged command/RPC handling,
identity-scoped status, readiness, rollback failure, storage failure, bounded
retries, cancellation and delivery without the initiating Worker.

Red/green evidence includes missing persisted results on the pre-change source;
retargeting after configuration reordering; a blocked Bot being retried through
its alias; newly accepted work misclassified during watcher startup; and repeated
notification sends when saving the delivery acknowledgement fails; and a
non-Telegram channel being misinterpreted as a Telegram destination. Each focused
case failed before its correction. Reversible mutations also demonstrated
readiness enforcement, truthful rollback, duplicate suppression, bounded pending
history, unready-process cleanup and HTML escaping. All mutations were restored.

The lifecycle/Worker minimum, direct UI/transport consumers, curated Core gate,
and isolated shared Functions/minimal-Core tests are required by
[Testing Policy](TESTING_POLICY.md). Verification counts are recorded in the
implementation commit. These checks are not live acceptance evidence.

## Receipt precision hardening (2026-09-17; PID rule superseded 2026-10-14)

PAO and Frontend Connector Functions now persist and render the explicit
`accepted`, `candidate_rejected`, `committed`, `rolled_back`, `online` and
`unconfirmed` lifecycle. The former requirement that a new PID differ from the
old PID is no longer authoritative. Current success uses exact
Agent/nonce/generation identity, the Supervisor route pointer, process handle,
ACTIVE/accepting and backend/startup readiness. Historical records remain
readable and normalized; new writes use schema 6. This change adds no retry,
timeout, Core restart or notification dependency to the transaction.


## Interactive recovery feedback (2026-09-08)

User scope: repair misleading two-minute reboot failures and explain recovery
when a user suspects a stuck agent. PAO Functions now reads live Worker activity
before qualification. Busy/queued work or unreadable metadata rejects without
cancelling work or touching routes. This observation is not an idle reservation.
The subsequent route wait and Worker drain each have a 10-second PAO reboot
budget; generic lifecycle timeouts are unchanged. RPC transport adds its existing
10-second allowance to drain. Preparation, delivery and rollback have separate
budgets, so 10 seconds is not an end-to-end reboot promise.

Start notices acknowledge the operation. Persisted failure reasons retain precise
diagnostic categories, while ordinary notices describe only the user-visible
outcome and next action. Recovery state is independently verified even when
restoration fails. Busy responses suggest /stop for work that appears stuck;
/reboot status remains an optional diagnostic view rather than required follow-up.
No forced cancellation, automatic retry or widening of targets is introduced.
Unresponsive activity rejects with a targeted recovery suggestion, not a claim
that the agent is healthy. New behavior requires shared Functions adoption;
an already updated Agent Worker does not establish coordinator adoption.

Validation: five focused regression cases failed on the preceding patch (generic
switch reason and missing actionable status guidance), then passed. Real manager,
route gate, persistent receipts and renderer are exercised with deterministic
process boundaries. Live restart and terminal delivery remain separate acceptance.

## Broad reboot busy preflight correction (2026-10-13)

The live HASHI4 incident showed that `/reboot max` bypassed the activity
preflight described above. A long Sakura Run remained active throughout the
shared handoff's 120-second drain budget, so Core correctly rolled back, but the
ordinary result could report only a generic shared-Functions replacement
failure. The Run completed six seconds after rollback.

PAO now reads live activity for every selected Worker before a broad replacement
request is published, just as it already does for targeted reboot modes. Any
busy or queued Worker rejects the operation before routes, Core, or candidates
are touched. The receipt retains `busy_targets`, and Frontend rendering names
those Agents. This remains an observation rather than an idle reservation; the
existing fenced transactional drain still handles the race after preflight.
This was the unmodified-command behavior. Later explicit wait and force
options are described above.

## Shared handoff fail-fast correction (2026-10-22)

A live HASHI3 retry exposed the race left after the Worker activity preflight.
A broad reboot could pass every Worker check while a Backend API request, API
Gateway request, or background-job monitor was still active. The shared host
then closed Backend API, API Gateway, and Telegram intake before waiting the
full 120-second handoff budget. The replacement rolled back, but HASHI had
already remained unavailable for roughly two minutes.

The shared Function host now checks those shared-process blockers before it
closes intake. If any are active, Core's handoff request fails immediately and
the current shared generation stays online. The host checks again after fencing
intake to close the race between observation and drain; a raced blocker resumes
the existing ingress immediately instead of entering the 120-second wait.
Worker quiescence retains its existing bounded transactional timeout. This
change does not cancel accepted work, retry the reboot, widen its scope, or
alter protected Core.

Red/green evidence: the focused regression timed out on the preceding
implementation; the corrected pre-fence and raced-after-fence cases both pass.
Live adoption and user-terminal confirmation remain separate evidence.


## HASHI1 notification diagnosis (2026-09-27)

On HASHI1, two of the latest three Telegram broad-reboot final notices used a
different Agent's Bot from the initiating Agent. The receipt retained the
initiating Agent and original destination, but the prior runtime did not log
whether the initiating Bot was skipped, rate limited or rejected by transport.
The existing fallback therefore made the failure invisible and the visible
sender surprising.

Frontend Connector Functions now logs each reboot notice attempt with its
operation ID, notice kind, source Agent, candidate Agent, safe delivery error
code/type and retry delay. Skipped source credentials and active delivery blocks
are logged too. Bot tokens, request URLs and raw exception text are excluded.
PAO passes the operation ID and notice kind from the owning receipt; the
persisted delivery outcome and retry budget are unchanged. Focused tests cover
the previously silent rate-limit and blocked-source paths. Live adoption and
root-cause verification are recorded separately after the authorized reboot.

The first HASHI1 adoption exposed a second logging fault: the notice logger
propagated only to console output, while `logs/bridge.log` is attached to the
dedicated `BridgeU.Bridge` logger with propagation disabled. Notice attempts
now use that persistent bridge audit logger. A focused red/green check verifies
that the rate-limit and blocked-source entries reach the same logger as reboot
acceptance and outcome records.

After that adoption, an authorized, read-only Telegram probe reproduced a
fresh Bot initialization failure for the initiating Agent's credentials:
`Bot.__aenter__()` calls `getMe`, and its new connection failed before the
actual destination or message was tested. The other initiating Bot completed
the same read-only checks. Both affected reboot results had been emitted after
their initiating ingress had started, yet the notice path created another Bot
connection instead of using the initialized ingress Bot. The prior two failure
classes cannot be reconstructed from the missing logs, but this is a live
reproduction of an avoidable failure in the same path.

The notice sender now reuses an initialized, active ingress Bot for that Agent.
Only when no initialized ingress is available does it create a short-lived Bot.
This removes an unnecessary `getMe` and connection setup at the vulnerable
post-reboot moment while preserving the existing fallback and persisted retry
contract. The attempt log records which transport was used. A focused test
failed before this correction because the notice opened a second Bot despite
an active ingress, then passed after the correction.

The next HASHI1 adoption exposed the startup failure behind the initiating
Bot's absence. The Lily Worker log showed `getMe` returning 200 on all three
attempts, followed each time by a five-second timeout while setting the
default command menu. The Worker then reported `local` and had no Telegram
ingress, even though its Agent remained otherwise ready. Command-menu setup
now retries independently after Bot startup, so a transient menu timeout
cannot disable the Telegram transport. The same diagnosis found that notice
credential lookup did not apply the configuration loader's default token key
(the Agent name) when an ingress was absent. It now uses that default before
considering another Bot. Both defects have focused red/green cases.

## HASHI1 scope correction — 2026-09-27

The user directed a lightweight `/reboot`: `min|same` affects only the selected
Agent, `max` replaces shared Functions and running Workers, and Remote remains
independent. The source change closes selected routes at admission, rejects
new old-process requests during `max`, and leaves Telegram updates queued on
its server. Empty Telegram polling is interrupted; accepted updates finish and
checkpoint. Workbench's Connector retains its last verified Agent list and
conversation projection during the shared API gap. The start and final notices
are short; success includes measured elapsed seconds. The obsolete Remote reboot
helper and assertions were removed.

Implementation and focused offline checks are recorded in the HASHI1 source
checkout and Workbench Connector checkout. No instance reboot, Remote restart,
or live frontend acceptance was authorized for this correction; source, tests,
and live adoption are separate facts.

## HASHI1 release adoption warning — 2026-09-27

The user observed that `/reboot max` and `/restart` both reported success while
the changed Functions source had not been adopted. Source qualification requires
the exact Function manifest to be committed in Git. When qualification fails,
the last verified generation can restore availability, but process liveness
must not be presented as adoption of the candidate code.

PAO passes a bounded adoption result (`qualified` or `fallback`, with a reason
code) from release qualification into the shared Function process. A broad
reboot receipt records that result, and the Frontend Connector shows an explicit
warning when a successful process replacement used the previous generation.
The Backend API health result exposes the same status as a warning issue, so
Remote's existing degraded-restart notification explicitly warns after a cold
restart too. Recovery still completes and the previous generation remains
usable. Neither notice claims that new source was adopted without evidence.

On HASHI1 `main`, the user authorized this correction and its necessary hot
adoption. The source was committed before `/reboot max`. The final receipt
reported `succeeded`, a new shared generation, `adoption.status=qualified`, and
all six Workers online; Backend health reported the same generation and
adoption status. The full curated Core gate passed (725 tests), plus the
Function/Worker/reboot minimum (170 tests). A cold `/restart` fallback was
verified offline through the health and notification contracts, not by a live
cold restart.

## Local recovery and background follow-up

Single-Agent and max recovery are confirmed from verified Worker identity,
Function generation, Backend readiness and the installed local route. Telegram
availability is a warning. An old Telegram connection does not require a new
Worker to connect before its route may commit. Global health reports local
readiness independently of connector warnings and pending retries.

After the verified atomic route exchange, topology fan-out is coalesced and
supervisor-owned. Already-QUIESCED old Workers are retained by bounded retirement
tasks. Neither unrelated topology RPCs nor old process cleanup delays local
confirmation. Exit pending remains a warning; actual local Backend, identity,
generation or route failures remain failures.

Measurements distinguish local Workbench usability, the persisted operation's
terminal confirmation, browser presentation, and Telegram API connectivity.
Qualification of a new source is recorded separately from steady state time.
Offline time does not consume a confirmation send budget.

### Linux service-owned cold restart

A Linux service may supply its own private HASHI_SERVICE_SOCKET. After target
and installer qualification, Remote requests replacement of the captured
Core PID at the exact instance home over a same-UID Unix socket. Only the
service owns the command. No other launcher is tried on rejection. Acceptance
does not complete the operation. The original identity, runtime, generation
and readiness checks remain mandatory. A pre-launch failure persists a
terminal receipt and attempts notification immediately. Missing PID evidence
before launch does not mean that a stop was attempted.
