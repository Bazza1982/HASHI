# Asynchronous questions within a Run

## November 21: durable continuation after an answer

Before requesting another provider response after a Run question resolves,
HERV3 persists the withheld assistant response and the authenticated answer at
the existing `ready_provider_request` boundary. The normal provider and Gateway
adapters both use this boundary. If persistence fails, the next provider
request is not sent; recovery uses the saved complete context without replaying
the question's side effects.

## November 14: SQLite contention and event-loop isolation

PAO question state remains in the existing Session database and schema. Backend
API question list, tool create/get and answer execute lazy service construction
and database calls in the FC database executor. Authentication, parsed request
values, display projection, HTTP responses and the existing Stop command stay
on their original event loop and in their original order.

The process-local executor admits at most eight database calls and runs at most
two. Admission exhaustion or a refused SQLite write reservation returns
`question_storage_busy` (HTTP 503); it does not replay a question, answer or Stop.
Cancellation retains admission until the submitted call settles. A disconnected
caller has no success receipt and must reconcile its original idempotency key.


Interactive HTTP and Telegram question operations use a question-only 200 ms
SQLite busy timeout, including first-use schema setup, answer/consume/Stop
claims and question-rendition writes. Schema mutex acquisition is also bounded.
This connection policy does not change SessionStore's global 30-second default.
Schema DDL now runs atomically under the same writer reservation; its ready
flag is published only after commit.

A failed reservation before any write returns the existing typed
`question_storage_busy` response (HTTP 503), or the localized Telegram busy
notice. The caller may retry the original idempotency key; no write or transport
effect is automatically replayed. Errors after a possible commit remain
unconfirmed. In particular, once a Stop answer is saved, a later busy Stop claim
reports `question_stop_unconfirmed`, not a pre-write refusal, and preserves the
existing explicit Stop retry and current-Run fence.

`tests/test_run_question_busy.py` sustains an independent writer across repeated
HTTP and Telegram attempts while probing actual HTTP and serialized Worker IPC.
It verifies fast busy outcomes without committed answers, bounded executor
recovery after unlock, exactly-once creation/answer/consumption and delivery,
plus post-commit uncertainty and Stop ordering. These are isolated checks;
production deployment and external-client acceptance remain separate.

Question reads use a deferred, consistent read snapshot. Empty scans and current
pending/terminal rows take no writer reservation. If expiry, cancellation or
confirmed delivery failure requires persistence, the read snapshot closes first;
a short write transaction re-reads the complete owner/Session/Run/generation
scope and current question before applying the change. SQLite BEGIN IMMEDIATE,
not the process-local SessionStore mutex, is the cross-process mutation fence.
Waiting for this writer must not hold that shared mutex and obstruct WAL reads.
Creation, answering, consumption and Stop claims retain their existing atomicity.

Question and Telegram-rendition schema setup is cached only after successful
commit, per SessionStore lifetime. Initialization locks are separate from the
SessionStore read mutex; a failed initialization remains retryable. Independent
processes use their own connections and the existing idempotent schema DDL.
No persisted schema version, database format or Core protocol changes.

The Worker delivery sweep separates synchronous discovery/refresh/claim from
async Telegram sends. Projection, replay eligibility, post-send receipt/reference
persistence and rendition updates also leave the loop. Maintenance refresh write
reservations use a 100 ms busy timeout. A SQLite BUSY/LOCKED or executor admission
failure backs off discovery with bounded jitter (2–30 seconds), never a network
effect, answer or uncertain outbox result. Frozen endpoints, leases and unknown
outcome reconciliation remain authoritative.

Slow database work records operation, instance, PID/role, opaque correlation,
queue/lock wait and transaction duration as applicable. Fast paths are quiet;
logs contain neither question/answer content nor credentials.

Focused regression: `tests/test_run_question_contention.py` uses synthetic SQLite
databases, an independent writer connection, actual aiohttp question routes and
a serialized Worker JSON pipe. It checks first-use initialization, normal Session
reads and health during contention; scan/claim/post-send persistence; bounded
admission and cancellation; no-op reads, real expiry and concurrent scope changes.
The pipe uses the real Worker request handler with isolated metadata, not a
running production Worker or an external Telegram client. Existing Run-question,
connector, Stop and unknown-delivery regressions remain mandatory.

This repair is prepared in nonproduction for PR review. Offline regression does
not establish runtime adoption or external-client acceptance. Adoption, sustained
instance observation and any production lifecycle action remain separate. Roll
back by adopting the complete prior validated Functions version; retain private
configuration and databases rather than reverting or copying user data.

## November 2: accurate answer rejection

Telegram callbacks and text replies distinguish invalid answers, already saved
answers, expiration, cancellation, an unavailable scoped question, and changed
Session state. Rejection leaves the pending card and its Run intact. Only PAO's
actual terminal state may be rendered as ended. An unconfirmed outcome asks the
user to refresh and check the saved answer; it does not claim failure or
replay an answer/Stop. Error codes map to bounded translations in all four
frontend locales; exception text and answer content are never echoed.
Answer validation, identity checks and permission rules remain with PAO.

## October 28: question-card controls

Approved scope: implement on the current HASHI3 branch. PAO persists one
instance-wide switch and one switch per Agent, both defaulting to enabled.
The effective policy is their conjunction. `/askme` shows and changes both;
`/askme on|off` changes the current Agent and `/askme global on|off`
changes this instance. Re-enabling the instance preserves Agent preferences.
Changes are immediate and independent of presentation clients.

The Codex CLI adapter reads the effective PAO policy before each `turn/start`
and sends it as `additionalContext.hashi_askme` of kind `application`.
The latest setting supersedes older question-card settings, including those
in threads created before this change. Codex can retain the original developer
instructions across `thread/resume`, so thread instructions contain only stable
rules. Switching either preference takes effect on the next turn without
`/new`. PAO still checks the live policy when a card is requested mid-turn.

HERV3 includes its question-card instruction only when both question tools
are in the selected request's tool catalogue, the request permits them, and
PAO's current Agent and instance preferences are enabled. Before composing a
stage prompt it reads the original PAO owner; restricted hosts use a read-only
port bound to their existing Run. If the policy cannot be read, the question
instruction is omitted and the failure is logged. The actual question operation
checks the authoritative policy again, including changes made after the prompt.

PAO rejects a new card when either switch is off and cancels existing pending
cards with an explicit non-answer. Both HERV3 and native Codex receive guidance
to finish the current turn by asking the necessary question in ordinary final
text; ordinary chat remains available. Silence and rejection grant no authority.

Every card projects two reserved system choices in addition to the model's
options. Continue conveys the authenticated user's instruction to stay within
the original task and closes other pending questions in the same Run. Stop
fences the original question's active Run and invokes the Agent's existing
`/stop` path; it is never returned to a model as an answer. Late cards cannot
stop a later Run. A previously delivered pending Telegram card is refreshed
with both choices. If Stop cannot be confirmed, the card offers only a Stop
retry and the original Run claim is revalidated. This explicit retry is the
only case where the same saved answer may use a new idempotency key; it never
turns Stop into a model answer. Frontends must report an unconfirmed stop honestly.

Source and offline validation are distinct from Function adoption, real
Provider behavior and external frontend acceptance. No production deployment
or Protected Core modification is part of this approval.

## October 26: five-minute resolution and usable connector delivery

PAO caps every question at 300 seconds from creation, including persisted
legacy deadlines and older callers requesting a longer lifetime. Shorter
explicit deadlines remain valid. A timely saved answer remains consumable
after the deadline; expiry never invents an answer or discards an already
authenticated answer. Confirmed failure of every frozen delivery destination
resolves the question early as an explicit non-answer. An outbox `unknown`
outcome remains indeterminate: it neither proves non-delivery nor cancels the
question, and it remains outside claim/retry selection until explicit evidence
reconciles it. This prevents both premature cancellation and duplicate sends.

Native Codex expiry resolves the original RPC with a typed unanswered error,
the question identity, every authenticated answer already consumed from the
same native batch, and fixed runtime guidance. The adapter scans the whole
batch before resolving expiry, so question order cannot hide a partial answer.
It never returns an empty or suggested answer. The Engine must reassess the
original goal: stop and
restate a critical unanswered question in ordinary final chat, or state a
reasonable assumption and continue already-authorized work. Recreating the
same question just to restart its deadline is forbidden. HER uses the same
guidance; its terminal guard respects the remaining card deadline and bounds
transport-error retries instead of waiting indefinitely.

For an already-configured personal Remote bridge, configuration loading
publishes a missing independent loopback API credential through the private,
revision-checked configuration owner. Existing credentials and unrelated
declarations are retained; governed-profile authentication is unchanged.
Remote's existing per-request credential lookup can then authenticate question
list/answer requests. Anonymous requests remain rejected.

Telegram question cards have FC-owned durable transport renditions rather than
pretending a question Event is a final assistant Message. Explicit replies can
resolve the original card even if a Telegram client omits the quoted keyboard.
A restart preserves the binding; answered, expired and cancelled cards update
in place. These rendition records never become answer or permission authority.

Focused regression evidence covers simulated five-minute expiry, legacy
deadlines, authenticated HTTP list/answer, original-RPC non-answer resolution,
late consumption of timely answers, card restoration/expiry, Unicode text
replies without quoted keyboards, and bounded HER transport failure.
These are isolated checks, not proof of external client display or live
adoption. Shared API changes require a user-initiated shared Functions adoption;
no Remote restart or Protected Core change is required.

## October 20: terminal guard for unanswered cards

A successful provider response can no longer end an HERV3 Run while a question
created by that Run is still pending. The request-local PAO guard records issued
question IDs, performs one non-blocking reconciliation followed by one bounded
30-second long poll, and makes no further provider call while waiting. When the
question is consumed, expired, or cancelled, the same provider conversation
continues with a typed resolution. Authenticated answer content remains at user
authority; the fixed runtime instruction contains no user-controlled text.

This repair does not increase Workbench polling. Visible pending cards retain the
existing two-second UI refresh and hidden conversations remain paused. HASHI API
continuations fall back to one complete fresh request after a question resolves,
because the Gateway's incremental external-tool contract accepts tool-result
deltas only. Direct OpenRouter-family providers continue in their existing local
message loop.

## October 10: complete Engine and frontend round trip

Approved scope: implement in HASHI3 and Workbench, then deploy to HASHI4.
HASHI3 adoption is authorized; HASHI4 reboot and real Telegram button acceptance
are reserved to the user. Approval, source delivery and live adoption are separate.

Canonical active Codex Runs use the bidirectional app-server protocol. Native
`item/tool/requestUserInput` batches become PAO questions; explicit answers are
returned to the same native RPC, original question IDs and original Turn. A
cancelled/expired question is an error, never an empty or default answer. Native
secret-input requests are rejected. Provider-only callers retain exec transport.
The request-scoped HASHI MCP inventory is retained. App-server lacks exec's
invocation-scoped hook trust, so its native shell and hooks are disabled: execution
and process control remain with the managed HASHI Gateway. Permission RPCs are
not clarification questions and are not granted by this bridge.

HERV3's main prompt requires the existing ask_user/get_user_answer contract when
clarification is needed, independent work while waiting, and no premature final
answer while required information is pending.

Creation atomically publishes the question event into the existing FC outbox.
The Agent delivery sweep derives pending Telegram work from that outbox. Telegram
renders option buttons and a localized free-text action. Clicking an option, or
replying to that bot's question message, enters PAO after actor, Agent, instance
and frozen Run destination checks. It never enters the ordinary new-Run queue.
Duplicate deliveries use existing FC claims; duplicate answers preserve one
durable result. Closed cards retain their question identity for late text replies.
The text action asks the user to reply to the question message; it is not a new
conversation prompt. Telegram client interaction remains a separate acceptance.

Workbench displays pending cards above the composer, outside the scrollable
transcript, with their own bounded scroll area. Session, context generation and
connection scope fence both rendering and submission. No option is auto-selected.

Evidence: focused PAO/HTTP/Telegram transport/native RPC tests cover scope,
expiry, cancellation, idempotency, Unicode and continuation. A real installed
Codex model received a question answer and completed the same native Turn.
Full deployment/adoption receipts are recorded separately in the dated repair.

Owner: PAO owns question identity, durable state and scope. Frontend Connectors
project question cards and collect authenticated answers. Engineering layer:
Functions. Parent: `HASHI_PAO_SYSTEM_DESIGN.md`. This changes no Protected Core.

`ask_user` creates a bounded clarification/preference question and immediately
returns its question_id. The Engine may continue independent work, then call
`get_user_answer` in the same original active Run. This is one PAO contract shared
by HERV3 and the Codex Tool Gateway. An answer does not create another Run,
resubmit the task, change tool permissions or authorize side effects. Unanswered
questions, default options, expired questions and silence never mean approval.

The question is bound to the durable instance/owner/Agent/Session/Run/request
and context generation. Agent identity comes from the canonical Run, not the
token's spelling. Question creation and authenticated answer submissions use
explicit idempotency keys: same key/same content replays one durable result;
same key/different content is a conflict. Different questions can be answered
out of order. No cross-Run answer lookup or cross-owner/session answer is allowed.

States are `pending`, `answered`, `consumed`, `expired` and `cancelled`.
Pending questions can be answered before their deadline. The matching Run tool
consumes an answered question without starting another task. Run termination,
inactive Session or a changed context generation invalidates outstanding
questions; expiry is explicit and never an inferred answer. Late writes reject
accurately. At most eight pending/answered questions exist per Run; expired
entries are refreshed before enforcing that limit. Lists are bounded at 50.

Every state read that can refresh or mutate a question begins a SQLite
`BEGIN IMMEDIATE` transaction before reading Run or Session scope. All scope
reads and writes use that same connection. This fences independent Agent Worker
connections, preventing cancellation/context changes from committing between
validation and an answer or question write. A rejected late answer can still
commit the legitimate cancellation/expiry refresh; it never persists the answer.
Unexpected persistence errors roll back. Events are written in the same
transaction and concurrent idempotent submissions produce one creation/answer.

The private tool endpoint accepts only a signed instance/Agent/request token.
The Codex Gateway carries that token rather than the administrator secret.
Public question list/answer routes require an authenticated owner; the scoped
tool token cannot act as an admin token or answer on the user's behalf. Token
lifetimes are one hour. HERV3 can issue a fresh token per call; an already
serialized Codex Gateway token expires after that hour and no automatic renewal
contract is claimed here. Questions have an effective 30–300 second deadline;
answer polling waits at most 30 seconds per tool call. Cancellation propagates
normally through the running tool. Reserved operation fields cannot override
the Engine tool's mechanical create/get operation.

## 2026-10-05 HASHI1 evidence

An independent real SQLite connection reproduced a pre-fix cancellation
committing before the answer write while that answer still reported saved.
The repaired boundary fences that cancellation until the answer commit; a
cancellation that wins first rejects the answer and durably refreshes state.
A malformed HERV3 tool payload previously overrode ask_user with get; it now
fails with question_reserved_field. A mixed-case Agent previously produced a
noncanonical row and unusable scope; its row now comes from the actual Run.

Focused QnA owner/review scope: 10 tests passed. It includes real isolated HTTP
for HERV3/Codex, continued independent file_list work, owner authentication,
cross-Run/admin-token rejection, expiry, durable out-of-order answers, real
independent SQLite connection fencing, concurrent single-effect idempotency
and canonical Agent scope. These are isolated evidence, not live model or
external client screenshots. Actual HASHI1 adoption and client/model acceptance
are pending the task coordinator's authorized canary; no other instance is used.


## FYI v1 migration clarifications

The following operational constraints were relocated intact from the prior bootstrap during the FYI v2 migration. They remain within this document's existing ownership and authority; they are not a new state owner or proof of deployment. Future behavior changes update their owning contract and tests, not the bootstrap or this migration checklist.

### FYI v1 035 Owner-bound questions and uncertain answers

Telegram proactive routes: owner-only; revalidate actor/egress after restart.
Only owner's same-ID private chat binds. `/askme`: instance/Agent cards; off: plain
text. Offer original-task continuation/Agent stop. `unknown` never cancels/retries;
Codex expiry keeps authenticated partial answers. 无效答复不代表问题结束；按实际状态提示，结果不明先刷新核对。
[FC](HASHI_FRONTEND_CONNECTOR_ARCHITECTURE.md), [questions](HASHI_RUN_QUESTIONS.md).
