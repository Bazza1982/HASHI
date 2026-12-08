# HASHI Supervision M2 (backend enforcement)

Status: implemented on the Backend API listener and the tool admission path.
M1 (pairing, switches, configuration dispatch) is unchanged; M2 makes a
dispatched policy bite.

## What M2 adds

One more section in the same overlay M1 already delivers -- `control` -- and
three consumers that refuse on their own. A frontend that hides a button is not
a control: the backend refuses the request, whatever the page shows.

| Consumer | Where | What it refuses |
| --- | --- | --- |
| HTTP middleware | `orchestrator/workbench_api.py` (before any handler) | Agent create/modify/delete, model/provider writes, credential writes, automation writes |
| Tool admission | `tools/registry.py::_check_supervision_control_gate` | shell, file access, computer use, internet egress, automation tools |
| Path guard | same gate | any tool write aimed at the policy or its credential |

Everything is inert unless the instance is `managed` **and** the section carries
`enforce: true`. Standalone and administrator instances behave exactly as they
did before M2.

## The `control` section

Dispatched by the administrator like any other section, validated before
anything is written (`orchestrator.supervision_control.validate_control`):

```json
{
  "control": {
    "enforce": true,
    "locked": ["agent.create", "agent.modify", "agent.delete",
               "model.modify", "credential.modify",
               "tool.shell", "tool.file_access", "tool.computer_use",
               "egress.internet", "egress.automation"],
    "usage_window": {"start": "08:00", "end": "22:00"}
  }
}
```

* `locked` names the capabilities to refuse. Anything not named keeps working:
  "only restrict what is explicitly specified".
* `usage_window` (optional, local time, may wrap midnight) refuses **new work**
  -- tool calls and turn entry (`/api/chat`, bridge message/reply/exchange,
  `/api/admin/notify`) -- outside the window. Reading the UI is never refused.
* The section is **replaced whole** on every dispatch, so an administrator
  unlocks by dispatching an empty `locked` list. Merging would keep a capability
  that was just removed from the list.
* An unknown capability, a malformed window or a non-boolean `enforce` is
  refused with `invalid_control` before a single line is written.

## Which route writes which capability

`orchestrator.supervision_control._ROUTE_RULES` is the single table
(`route_capability(method, path)`); the middleware is the only caller.

| Capability | Local routes |
| --- | --- |
| `agent.create` | `POST /api/admin/add-agent` |
| `agent.modify` | agent document, metadata, active, workzones, prompt/topic deletion, `settings/permissions`, `settings/privacy`, telegram access |
| `agent.delete` | `POST|DELETE /api/admin/agents/{id}/deletion` |
| `model.modify` | `/api/admin/her-providers` (POST/PATCH/DELETE, `/test`) |
| `credential.modify` | `POST|PUT /api/admin/agents/{id}/telegram-credential` |
| `egress.automation` | scheduler, superloops, `jobs/run`, background jobs, `settings/activity`, `/api/v1/hal/*` |

A refused request answers `403` with
`{"error": "supervision_control", "reason": ..., "capability": ..., "policy_version": ...}`
and never reaches the handler.

The supervision surface itself (`/api/v1/supervision/*`) is never refused: the
local owner must be able to read the policy and leave the pairing while it is
locked.

## Tools, and the two documents an Agent may never rewrite

`tool_capability()` maps the model-visible tools to the same vocabulary
(`shell`/`bash` → `tool.shell`; file tools → `tool.file_access`;
`desktop_*` → `tool.computer_use`; `browser_*`/`web_*` → `egress.internet`;
`hashi_scheduler_*`/background jobs → `egress.automation`). A refusal is a
normal tool error with `details.reason`, `details.capability` and
`details.retryable = false`, so the Agent is told why instead of silently
losing a tool.

`state/supervision.json` (the policy) and `state/supervision_credential.json`
(the pairing secret) are refused to every Agent tool: path arguments are
resolved and compared, and a shell command naming either file is refused
outright (proving the absence of a write from shell syntax is not a guarantee
we can offer). This is the anti-self-unlock guard: an injected prompt cannot
edit its way out of the policy that constrains it.

## Offline continuity and clock skew

The policy is a local document read on every decision (cached by file stat), so:

* an offline instance keeps enforcing the last policy it received -- nothing
  polls the administrator;
* a delivered change applies on the next request, without a restart.

Reports carry `sent_at_epoch`. When the skew between that stamp and the
administrator's clock exceeds 120 s, the administrator records a `clock_skew`
event (bounded to the last 50 events) and the peer's `clock_skew_seconds`. The
administrator's own policy is never armed, so a skewed peer cannot lock the
administrator.

## The local owner escape hatch

The owner of the machine is the last authority over it:

```
python -m orchestrator.supervision_cli reset --home <bridge home> --reason "administrator unreachable"
```

`--home` may come from `HASHI_BRIDGE_HOME`. The command appends an audit entry
(`action: escape_hatch`, actor, reason, role before, administrator) to the state
document, then runs the ordinary M1 `unmanage()`: role returns to Standalone,
the overlay is dropped, the credential is cleared and the departure notice is
sent -- best effort, kept for the next contact when the administrator is
unreachable. The audit list survives the detach (bounded to the last 50
entries), so the record of *why* the lock was released is not lost.

## Boundaries (stated, not discovered later)

* The local/cloud model **toggle** has no dedicated backend route: model and
  provider writes happen through `agent.modify` / `model.modify`, which the same
  table locks. Nothing claims to cover a route that does not exist.
* The path guard protects the two supervision documents only. `agents.json` and
  `secrets.json` remain writable by tools on a managed instance (out of this
  card's scope); the policy that constrains tools does not live there.
* The middleware matches routes, so a **new** mutation route is unrestricted
  until it is added to `_ROUTE_RULES`. That table is the place to extend, and a
  test asserts every listed capability is reachable through it.
* The window is enforced against the managed machine's local clock; a deliberately
  skewed clock is reported as a `clock_skew` event, not silently trusted.

## Verification

`tests/test_supervision_control.py` (52 tests) covers the document, the route
table, the tool mapping, the middleware (locked / unrelated / supervision /
window / no-arm), the tool gate, the protected paths, dispatch replacement,
clock-skew events and the escape hatch. `tests/test_supervision.py` (M1) still
passes unchanged.

## Round 2: what the first review round exposed

The first round's enforcement was described as "the backend refuses", but four
entries were still open. Each one is now closed at the entry, not at the
symptom.

### Model use, not only model editing

`model.modify` guarded the provider admin routes; the runtime's own write entry
(`set_backend_model`, used by `/model` and the panels, and the HER configuration
applier) had no check at all, and locking edits never stopped a model that was
already configured.

* `model.local` and `model.cloud` are now capabilities of their own. The
  locality is decided by the engine that actually runs the work: `ollama-api`
  and `hli-api` are local, everything else is cloud, and for `her-v2`/`her-v3`
  the *provider* engine decides.
* `runtime_model_selection.set_backend_model` and
  `FlexibleBackendManager.apply_her_v2_configuration` consult `model.modify`
  before writing, so commands and panels meet the same rule.
* `runtime_pipeline.turn_admission_refusal` is consulted at the one place a new
  turn is claimed (`_claim_queue_item_waiting_for_writer`). A locked locality or
  a closed usage window refuses the turn there, which covers the user turn, the
  Remote enqueue, the bridge and the scheduler in a single rule.

### Every entry of a capability

* `windows_*` is the other half of the Computer Use registry and now maps to
  `tool.computer_use` alongside `desktop_*`.
* The activity surface is registered for `POST`, `PATCH` and `DELETE` (the job
  update and removal routes are `PATCH`/`DELETE`, which the route table missed).
* The usage window is no longer only an HTTP-route rule: the runtime queue
  refuses a new turn outside the window, whatever enqueued it.

### The boundary is the OS, not the tool names

Guarding writes by matching tool names and arguments cannot cover how an Agent
touches a file. `supervision_guard` makes the operating system the boundary:

* every publication re-applies an owner-only protection (files `0600` and the
  directory `0700` on POSIX; one protected DACL granting only the owner, SYSTEM
  and the built-in Administrators group on Windows, in SDDL form so the check is
  locale-free);
* `permissions()` reads that boundary back, `status()` shows it and every
  heartbeat reports it, so an administrator can see a peer whose documents
  stopped being owner-only;
* `escape_hatch()` (the local release) is authorised by that boundary: if the
  documents are reachable by anybody else, the release refuses with
  `supervision_boundary_broken` and names the remediations. The tool gate and
  the protected-path guard stay as defence in depth, not as the boundary.

Same-principal boundary, stated rather than hidden: where the trusted service
and the Agent runtime run under one OS principal (a SYSTEM service spawning
SYSTEM children, which is the common Windows deployment), an ACL cannot separate
them. The boundary then protects against every *other* principal, and a
same-principal edit is visible to the administrator through the reported
boundary rather than prevented.

### The release keeps its identity and its notice

* The persisted `instance` name is an identity, not a default: `_normalise_state`
  keeps it, so the local CLI (which loads the document with a `local`
  placeholder) no longer renames a managed machine and signs its reports as
  `local`.
* A local release binds its departure notice to that removal
  (`rollback_notice`) and keeps it when the administrator cannot be reached.
  `flush_pending_notice()` -- `POST /api/v1/supervision/notice/flush`, or
  `python -m orchestrator.supervision_cli flush --home <bridge home>` -- delivers
  it on the next contact. Pairing with the *same* administrator still settles the
  notice first, because a delayed unpair would retire the fresh pairing; pairing
  elsewhere leaves it untouched for the flush instead of contacting an
  administrator the operator just left.

### Verification

`tests/test_supervision_control.py` grows eight cases that run the real entries
(runtime write entry, turn admission, tool mapping, route table, boundary,
identity) and `tests/test_supervision.py` adds the offline-administrator
recovery. Each new case was proved red by flipping exactly one literal in the
production file and back:

* locality never declared -> `test_a_locked_locality_refuses_a_new_turn`
* runtime write not consulted -> `test_the_runtime_model_write_is_refused_by_the_policy`
* `windows_` prefix off -> `test_windows_desktop_actions_belong_to_computer_use`
* activity surface back to `POST` only -> `test_the_activity_surface_covers_patch_and_delete`
* boundary never applied -> `test_the_state_documents_are_owner_only`
* release not authorised by the boundary -> `test_a_loosened_boundary_blocks_the_local_release`
* placeholder overwrites the identity -> `test_a_local_release_keeps_the_real_instance_name`
* notice not bound to the removal -> `test_an_offline_administrator_still_learns_about_the_release`


## Round 2 (review 2): identity, per-record notices, drift

* **HERv3 targets are read by their adapter field.** ``HERv3ModelTarget`` names the
  inference adapter ``provider``; the policy reads ``provider`` and falls back to
  the legacy ``engine``. A local Ollama target behind HER is therefore decided by
  ``model.local`` -- not ``model.cloud`` -- and the mirror case holds too.
* **Departure notices are per pairing.** ``state/supervision_credential.json``
  keeps ``rollback_notices`` (bounded at 8), migrating the legacy single
  ``rollback_notice`` on read. A flush delivers what it can reach, retires only
  those records and reports ``remaining``; a second offline departure never
  overwrites the first.
* **The local release is an identity check, not only a permission check.**
  ``supervision_guard.owner_authorised()`` also requires the device owner's
  interactive console: on Windows a service-session process (session 0 -- what an
  Agent inside the service is) is refused, and on POSIX a process without a
  controlling terminal is refused. ``escape_hatch()`` returns before that check
  when the instance is already Standalone.
* **A same-principal edit is visible.** Every managed heartbeat reports
  ``state_digest`` (SHA-256 over the effective policy and its version). The
  administrator stores it and raises a ``state_modified`` event when the digest
  changes while the reported ``policy_version`` does not -- the case an ACL cannot
  prevent when the service and the Agent share one principal.

Boundary, stated plainly: on a same-principal deployment the ACL still cannot
separate the service from its own children, and an operator at the machine's
console can always release the lock -- that is what the escape hatch is for.
What changed is that the Agent's own process is no longer a valid owner, and an
edit that leaves the permissions intact now shows up in the administrator's
events.

## Round 3: the backend that runs decides the locality, and the owner's account

**A turn is classified by the backend it actually uses.** ``active_engines()``
reads the HER v3 target only when the active backend *is* HER v3, and the HER v2
provider when it is HER v2. Reading one saved HERV3 target for every backend let
a target this turn never touches decide the locality: local Ollama work was
refused by ``model.cloud`` while the ``model.local`` switch did nothing, and a
cloud backend was let through by a saved local target.

**The write boundary is enforced by the kernel, not by the principal.** An
owner-only ACL still lets the service's own principal write, which on a machine
whose Agent children share that principal separates nothing. After every
publication the service keeps each document open with write sharing denied
(Windows) and owner-read-only (POSIX), so any other open that asks for write
access fails -- whatever principal it runs as. The service releases the holds
inside ``guard.write_access()`` for its own atomic rename and re-applies them
immediately after; two threads publishing take turns on that same lock, because
a hold taken between another thread's release and its rename is an access-denied
race. Boundary: a reader is still allowed, and a process that already held the
file open before the hold keeps that handle.

**A local release is authorised by the device owner's account.** ``owner_authorised()``
requires the boundary to be owner-only *and* the caller to be the owner's own
account in the console session (Windows: session not 0, token user not SYSTEM /
LOCAL SERVICE / NETWORK SERVICE, and equal to the console session's user; POSIX:
not root and holding a terminal). The service subject is refused even though it
can read the documents, which is the part an ACL cannot give. ``status()`` reports
the resolved facts under ``release`` so an administrator can see whether the
local release path is owner-only.

**Departure notices are bounded, never silently short.** One obligation per
administrator (a repeat replaces its own record), the oldest are kept when the
queue is full, and the overflow is counted into ``rollback_notices_dropped`` and
reported as ``dropped`` by ``flush_pending_notice()``. ``delivered`` is a count of
what that flush actually delivered, so an empty queue reports ``0`` instead of a
success nobody earned. Boundary: the guarantee is "the last
``MAX_ROLLBACK_NOTICES`` administrators", not unbounded retention.


## Round 4: the target that runs, and releasing a lock the service holds

**The engine that runs a turn decides its locality.** A Provider-backed backend is
registered as `her-v2`, and `_build_adapter_config` builds the adapter for that
engine from `get_her_v3_target()`. `active_engines()` therefore reads that
target, never the older HER v2 selection kept in the artifact: reading the older
selection let the two diverge, so a saved on-box answer hid off-box work from
`model.cloud` and a saved off-box answer hid on-box work from `model.local`.

**The boundary covers a restart.** `register_routes()` calls
`SupervisionService.adopt_boundary()`, which re-applies the owner-only boundary
and takes the write hold whenever the document it loads is already managed. Before
this, the hold existed only after the next publication, so a machine locked before
a restart sat unprotected until something published again.

**A device owner can release while the service runs.** The holder keeps both
documents open for writing, so the owner's command cannot rename them
(`WinError 5`). It asks the holder over a local named pipe
(`\\.\pipe\hashi-supervision-release-<directory digest>`) and the holder performs
the write with its own access. The holder checks the connecting process's
Windows session and token for console-owner authority before accepting any
request data. The kernel rejects remote clients. After admission, the caller
sends one UTF-8 JSON object containing only a reason of at most 200 characters.
Both directions validate fields and cap messages at 4 KiB. The CLI deadline
covers connecting, admission, request and reply. The server bounds I/O per
connection, cancels waiting I/O on shutdown and continues serving after a
timeout or disconnect. The audit entry records the OS-reported session and
account.

**The caller is settled before its frame is decoded.** The refusal is made on
the kernel's identity alone -- before the holder reads, let alone parses, a
single byte of the request -- so a body that could not even be parsed still
earns the identity refusal, not a frame error
(`test_a_caller_that_cannot_be_the_owner_is_refused_before_its_frame_is_read`).

**The removal is the receipt; the notice is a separate obligation.** A release
that succeeds answers at once with `notice_pending`, and the departure notice is
delivered on its own thread, so an administrator that cannot be reached costs the
owner nothing. On shutdown the release server is waited for up to
`RELEASE_SETTLE_SECONDS`; a thread that is still settling keeps its reference
instead of being written off
(`test_a_release_answers_before_its_departure_notice_finishes`).

Boundary: the authority is the operating system's statement about the calling
process, not a belief about a file. A process running as the service subject is
refused even though it shares the documents' access, and a request that claims an
owner session is judged on the caller instead. A same-subject process that wanted
in could kill the holder and write the documents; that is the boundary stated
above, not authorization to ask for a release.

**Platforms that do not need the holder serve nothing.** Only Windows keeps a
share-mode hold on the documents; elsewhere the owner writes them directly. The
release server is not started and no request is ever waited for there, so nothing
idles on a platform that has no delegation to do.

### Round 3 — a settling release keeps the owner's way back in

The release listener owns a process-wide pipe name. When an admitted release is
still settling past `RELEASE_SETTLE_SECONDS`, the retiring listener keeps that
name; a restart used to register once, fail, log a warning, and leave the
process with no owner release entry for the rest of its life.

- `serve_release_requests` now registers through `_listen_release_when_free`:
  bounded retry (`RELEASE_REGISTER_SECONDS`, 0.2s poll) until a predecessor lets
  go of the name. It stops retrying as soon as this listener is asked to stop.
- Each lifecycle owns its own stop event (`_start_supervision_release_listener`);
  a retiring thread keeps the event it was started with instead of silently
  adopting the new one.
- A listener that outlives the stop wait is recorded as `settling`
  (`supervision_release_status()` → `{listening, settling}`) and cleared when it
  exits, so a restart neither pretends the abandoned operation finished nor
  forgets it.
