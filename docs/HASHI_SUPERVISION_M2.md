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
