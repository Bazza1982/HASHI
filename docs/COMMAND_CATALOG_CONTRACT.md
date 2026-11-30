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
| `agent_id` | an Agent in this instance | Echoed back as `agent_id`; an unknown Agent is `404 agent_not_found`. |

Response (200):

```json
{
  "ok": true,
  "contract": {"type": "hashi.command-catalog", "version": 1},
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

The check runs on the *re-parsed* command line, so whitespace cannot hide a
global-only argument. Omitting `panel_scope` keeps every existing caller's
behaviour unchanged (Telegram, TUI and older Workbench builds).

Commands that are not in the authoritative table (local command extensions)
are not judged by this boundary; they keep their existing admission path.

## Source of truth

`orchestrator/command_scopes.py` holds one row per retained command and
validates itself at import: a retained command without a declared scope fails
the import instead of reaching the frontend with a default. The table is joined
with the runtime registry, so `/askme`, `/telegram`, `/api` and the other
module-registered commands appear exactly once.
