# Command catalog contract (Stage 2B)

The command catalog is HASHI's single authoritative answer to *where* a slash
command belongs and *what* each panel may offer for it. Workbench V2 renders
both command surfaces from this payload; no panel hard-codes a command list.

Nothing in this contract grants execution authority. Every invocation still
passes the existing identity, admission, permission and secondary-confirmation
paths.

## `GET /api/commands/catalog` (alias `GET /api/v1/commands/catalog`)

Authentication: the caller must resolve to an authenticated owner, exactly like
`/api/v1/capabilities`. The response is `Cache-Control: private, no-store`.

Query parameters (all optional):

| Name | Values | Meaning |
| --- | --- | --- |
| `locale` | `en`, `zh-CN`, `zh-TW`, … | Localizes command descriptions, category labels and action labels. |
| `panel` | `agent`, `global` | Returns only commands that panel may render. Default: all. |
| `agent_id` | an Agent in this instance | Names the Agent whose panel is being built. An unknown Agent is `404 agent_not_found`. When given, that Agent's own judgement decides what the Agent panel may offer: for a Worker-hosted Agent, the capability set its Worker reported; for an in-process Agent, its command policy. |

Response (200):

```json
{
  "ok": true,
  "contract": {"type": "hashi.command-catalog", "version": 1},
  "capabilities": ["command_panel_scope"],
  "locale": "en",
  "panel": "all",
  "counts": {"agent": 62, "global": 21, "both": 14, "total": 97},
  "categories": [{"id": "ops", "label": "Runtime operations"}],
  "groups": [{"id": "everyday", "icon": "⚡", "label": "Everyday"}],
  "panels": {"agent": ["status", "..."], "global": ["status", "..."]},
  "commands": [
    {
      "name": "reboot",
      "description": "Switch Agent Function Workers",
      "scope": "both",
      "panel_category": "ops",
      "panel_visible": true,
      "danger_confirm": true,
      "group": "execution",
      "menu_visible": true,
      "alias_of": null,
      "source": "spec",
      "available": {"agent": true, "global": true},
      "panels": {"agent": true, "global": true},
      "actions": {
        "agent": [
          {
            "action_id": "min",
            "panel": "agent",
            "label": "Hot restart this Agent",
            "label_key": "panel.action.reboot.agent_min",
            "command_template": "/reboot min",
            "requires_input": false,
            "danger_confirm": false
          }
        ],
        "global": [
          {
            "action_id": "max",
            "panel": "global",
            "label": "Hot restart all Agents",
            "label_key": "panel.action.reboot.global_max",
            "command_template": "/reboot max",
            "requires_input": false,
            "danger_confirm": true
          }
        ]
      }
    }
  ]
}
```

Field notes:

* `scope` — `agent` (per-Agent panel only), `global` (control panel only) or
  `both` (both panels, each with its own actions).
* `panel_visible` — `false` for aliases and commands that must not render a
  button (`/metre`, `/use`, `/current`, `/archive`, `/promote`, `/wipe`,
  `/group`). Hidden commands still exist and still run.
* `actions.<panel>` — structured buttons. `command_template` is the exact slash
  line to submit; `requires_input` tells the panel to prompt for arguments
  before sending. Commands without explicit actions get one `invoke` action.
* `source` — `spec` for the static command table, `runtime` for commands that a
  command module registers at runtime.
* `available.<panel>` — whether that panel may offer the command for the Agent
  the request named. Only the Agent panel is narrowed: it reflects what that
  Agent may actually run. A Worker-hosted Agent answers with the set its
  Worker evaluated against its own command policy (`available_commands`, the
  subset of the handler registry the policy still allows); the Worker keeps
  publishing the full registry as `supported_commands` for callers that need
  it, but the catalog never uses the registry as if it were availability. An
  in-process Agent answers with its own command policy. A command either of
  those rejects keeps its row but leaves `panels.agent` and the Agent panel
  list, so the panel never offers a button whose execution the backend would
  refuse. Without `agent_id` nothing is narrowed.
* `agent_filter` — `{"applied": bool, "hidden": [...]}`: whether an Agent
  judgement was applied, and which commands it removed from the Agent panel.
* `capabilities` — what this instance guarantees about the catalog it just
  published. `command_panel_scope` means the instance *judges* the panel a
  command was declared for (see "Panel boundary on invocation"), not merely
  that it describes one. The list is additive and sits beside the contract, so
  the contract stays at version 1 and an older client simply ignores it. A
  client that offers an executable panel should require this capability: an
  instance that publishes a catalog without it will accept a declaration it
  never checks.
* `{agent}` in a `command_template` — the Agent this panel is scoped to. The
  panel substitutes the Agent id it is showing. `/clone {agent}` and
  `/move {agent}` bind their target this way; see below.
* Instance-wide scheduling states its variant: the global panel sends
  `/cron list all`, `/cron run all <job_id>`, `/heartbeat list all` and
  `/heartbeat run all <job_id>`, exactly as `/jobs all` already did. The bare
  forms stay on the per-Agent panel and keep their per-Agent behaviour.
  `run all` starts the job in the owning Agent's own runtime (routed through
  the Core when that Agent lives in another Worker) and reports the dispatch
  result: a refused or failed start is reported as such, never as a started
  job. The dispatch names a job id; it never carries a definition. The Core
  resolves that id from its own Scheduler registry, requires the job to belong
  to the Agent being started and the request to come from that Worker's active
  connection, and the receiving Worker resolves the id again against its own
  registry before running anything. A job that is missing, owned by someone
  else, or sent from an inactive Worker is refused rather than executed.

Errors: `401 not_authenticated`, `404 agent_not_found`,
`400 command_catalog_query_invalid` (unsupported `panel`).

## Panel boundary on invocation

`POST /api/v1/sessions/{session_id}/commands` accepts one optional field:

```json
{"panel_scope": "agent"}
```

When present (`agent` or `global`), the backend verifies the command and its
arguments against that panel *before* touching Session state:

* a `global`-only command from the `agent` panel → `400 command_not_in_panel`;
* an `agent`-only command from the `global` panel → `400 command_not_in_panel`;
* a hidden command → `400 command_not_in_panel`;
* a global-only variant from the `agent` panel (for example `/reboot max`,
  `/telegram on global`, `/jobs all`, `/meter summary`, `/sys global …`) →
  `400 action_requires_global_panel`;
* an Agent-local variant from the `global` panel (for example `/reboot min`,
  `/telegram disconnect`) → `400 action_requires_agent_panel`.
* an Agent-panel action whose target is another Agent (for example
  `/clone mimi` while the Session belongs to `lily`) →
  `400 action_target_must_be_current_agent`.

The per-Agent panel speaks for exactly one Agent, so every action it offers is
bound to that Agent. `/clone` and `/move` name their target explicitly, and the
binding is enforced on both sides: the catalog publishes `/clone {agent}`, and
an Agent-panel invocation whose first argument is not the Session's own Agent is
refused before anything executes. The browse and resume forms (`list`,
`continue`, `finalize`) name no target and stay allowed. The global panel is
not bound; it may name any Agent.

The scope check runs on the *re-parsed* command line, so whitespace cannot hide
a global-only argument. It runs before Session state is touched; the action
target check has to run after the Session resolves (that is where the owning
Agent is known) and still before any command executes. Omitting `panel_scope` keeps every existing caller's
behaviour unchanged (Telegram, TUI and older Workbench builds).

Commands that are not in the authoritative table (local command extensions)
are not judged by this boundary; they keep their existing admission path.

### The same boundary on Workbench's command channels

The panels do not use the typed Session endpoint: their commands travel the
existing Workbench command channel (`POST /api/admin/command` and
`POST /api/agents/{name}/command`, the latter also carrying the encoded
`command_ui` transport). Both accept the same optional declaration:

```json
{"agent": "lily", "command": "/reboot max", "panel_scope": "agent"}
```

When present, the backend applies the rules above to that command **before**
anything executes: the plain slash line is re-parsed here, and an encoded
`command_ui` operation is judged after decoding, against the Session's own
Agent. An invalid declaration (`""`, a non-string, anything other than `agent`
or `global`) is refused with `400 command_panel_scope_invalid` rather than
ignored — a frontend that asked for a boundary must never silently run without
one. Omitting `panel_scope` keeps every older caller unchanged, and a backend
that predates this field simply ignores it, so the two sides can be upgraded in
either order.

### Windows host power status

The Windows host power commands share one instance countdown record. An
unconfirmed request reports an unknown outcome and blocks another schedule.
If the system call finishes without a definitive result, the protection
window starts at the recorded finish time and covers the full requested
countdown plus a timing margin. A claim without a usable finish time remains
unconfirmed until there is reliable evidence that it belongs to an earlier
host boot. An unconfirmed record does not authorize a cancellation.

### Choosing an Agent to carry an instance command

The panels run an instance command through the command channel of one Agent,
so the caller has to pick that Agent. `GET /api/admin/commands/{name}` (the
route Workbench already reads for its command menu) reports both facts:

```json
{"ok": true, "agent": "beta", "commands": ["model", "status"],
 "available": ["status"]}
```

`commands` is the handler registry — what that Agent could dispatch if policy
allowed. `available` is the same list after the Agent's own judgement
(a Worker's evaluated `available_commands`, or an in-process Agent's command
policy). A caller that picks a carrier must use `available`, or it hands the
command to an Agent whose policy will refuse it. The field is omitted when
nothing authoritative can be said (no policy, no evaluated report), and silence
is **not** a refusal: the caller falls back to the registry list rather than
treating every command as blocked.

## Source of truth

`orchestrator/command_scopes.py` holds one row per retained command and
validates itself at import: a retained command without a declared scope fails
the import instead of reaching the frontend with a default. The table is joined
with the runtime registry, so `/askme`, `/telegram`, `/api` and the other
module-registered commands appear exactly once.
