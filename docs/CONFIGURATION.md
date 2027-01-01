# HASHI Configuration

[Install](INSTALL.md) · [User guide](USER_GUIDE.md) ·
[Integrations](INTEGRATIONS.md) · [Troubleshooting](TROUBLESHOOTING.md)

Prefer onboarding and the live settings menus for normal setup. They validate
available choices and preserve the existing instance identity. This guide
explains where configuration belongs.

## Program and instance data

The program directory contains shipped code and assets. Each instance has a
separate bridge home containing identity, credentials, workspaces, and state.
A source checkout may use its repository as its bridge home; npm-managed
instances keep data outside the installed program.

| Resource | Role |
|---|---|
| agents.json | Instance identity, ports, agent definitions, and runtime choices |
| secrets.json | Referenced API keys, Bot Tokens, and other local credentials |
| tasks.json | Scheduler definitions |
| workspaces/ | Agent identity and continuity material |
| state/ | Runtime-owned persisted control state |
| logs/ | Local execution and diagnostic records |

Paths are relative to the selected instance's bridge home unless a field
explicitly defines another base. See the
[registry locations](INSTALL.md#npm-command-install-and-named-instances).

Use the supplied
[agent configuration sample](https://github.com/Bazza1982/HASHI/blob/main/agents.json.sample)
and [secrets sample](https://github.com/Bazza1982/HASHI/blob/main/secrets.json.sample)
as schema examples. Onboarding generates a local configuration; do not copy
another operator's identities, paths, account IDs, tokens, or ports.

## Engine and model choices

Agent definitions explicitly use the supported Flex runtime type.
The runtime type and the Fixed/Flex working mode are different settings.

/backend selects an allowed Engine. /provider and /model configure HERV3's one
active Model Provider/model target. OpenRouter and DeepSeek are provider
adapters inside HERV3; their compatibility entries do not make them
selectable top-level engines.

Instance model and effort opt-ins belong in allowed_backends and its
supported model_efforts fields. Effective options resolve through the
runtime's existing capability resolver. Adding an instance model does not
require changing the shared catalogue.

Read the live `/backend`, `/provider`, `/model` and `/effort` menus for the
selected Agent's actual choices. Shared catalogue defaults can be narrowed by
instance opt-ins and credential availability. Older IDs accepted for loading
historical configuration do not necessarily appear in these menus. For local
inference, use the configured [HLI provider](HLI_PROVIDER.md) or the supported
[Ollama path](HERV3_OLLAMA_CONTEXT_PILOT.md).

HERV3 has no HER execution modes or stage routes. `/effort` is a
Provider/model capability and selects only a supported reasoning level.
Legacy Direct/Strategic/Planned values and Quick/Pro route matrices are
compatibility inputs, not current selectable behavior.

Detailed contracts:
[working modes](https://github.com/Bazza1982/HASHI/blob/main/docs/FIXED_FLEX_WORKING_MODES.md),
[HERV3 upgrade](https://github.com/Bazza1982/HASHI/blob/main/docs/HERV3_UPGRADE.md),
and [runtime configuration boundaries](https://github.com/Bazza1982/HASHI/blob/main/docs/HASHI_LAYERED_RUNTIME_BOUNDARIES.md).

## Privacy configuration

Each Agent starts at Privacy Level 1 unless its own saved state selects another
level. Use `/privacy` to inspect or change the effective level; do not edit
Agent state files by hand. Level 2 is available only with HERV3 and its
qualified official DeepSeek Model Provider. Its local detector must be ready,
and the user must explicitly accept the residual PII miss risk before the
setting is saved. Installing the detector alone does not activate Level 2.

The detector runs in a separate Python environment, outside the HASHI Core
interpreter. Source, npm, enterprise, and Portable Windows installation paths
have different preparation steps; see [installation](INSTALL.md) and
[dependency profiles](DEPENDENCIES.md#isolated-privacy-level-2-detector).
Advanced deployments may select another local interpreter with
`HASHI_PRIVACY_FILTER_PYTHON` or a trusted replacement detector with
`HASHI_PRIVACY_FILTER_SCRIPT`; the replacement must obey the same local span
contract. Level 2 still cannot guarantee that all PII is found.

## Credentials and authorization

Enter API credentials and optional Telegram credentials in the masked local
connection page. Telegram configuration uses the agent's telegram_token_key
reference and the configured authorized user ID. Do not paste credentials
into ordinary model chat.

Workbench can replace an individual Agent's Bot token from **Manage Agents →
Manage → Telegram**. HASHI returns only configured status and an opaque
revision, validates a submitted token with Telegram `getMe`, and publishes it
with revision-checked private-file replacement. Shared credential references
and missing authorized-user configuration fail closed. When the Agent is running,
HASHI attempts an Agent-scoped activation after saving. If the Agent is busy or
activation is unavailable, the saved credential stays pending. A connected
status requires an authorized Telegram user and both live transport directions;
it does not establish that a real user's round trip has succeeded.

To remove the Bot Token locally, use `/telegram disconnect [agent_id]` or
the Agent's Telegram settings in Workbench. Shared token references are
protected against removal from an individual Agent. See
[Telegram controls](TELEGRAM_NOTIFICATION_MODES.md) for the difference between
notification policy, mirroring, safety silence and credential removal.

Remote's instance Shared Token is a different credential. Use the private
owner [`/remote token` flow](HASHI_REMOTE_SHARED_TOKEN.md) or the authorized
Workbench settings. Do not put a token in an inline slash command.

Replacing the human Telegram account is a separate instance lifecycle. HASHI
requires a recent runtime-observed direct private-chat binding, preserves the
same PAO `owner_scope_id`, reduces every Agent allowlist to the one replacement
actor, and keeps the previous private fallback only until the new Function
generation is adopted. Finalization then revision-checks and replaces that
fallback without exposing Bot tokens. Historical channel bindings are retained
only as inert audit evidence; they are not authorization or delivery targets.

Keep secrets and OAuth stores private and out of source control. CLI engines
manage their own authentication; HERV3 uses configured provider profiles and
secret references.

Review permission_mode, access_scope, and tools.allowed for each engine
entry. Broad defaults are not a sandbox guarantee. Workzones, tool allowlists,
provider policy, and engine-level permissions each have their own role.
Configure access for the work that the agent is meant to perform.

## Ports and multiple instances

Use generated or explicitly configured per-instance ports. Port numbers and
instance names in older examples are not assignments for new installations.
The compatibility field global.workbench_port names the Backend API;
global.api_gateway_port names the optional model Gateway.

The registry chooses an instance; that instance's local configuration remains
the owner of its identity and ports. An existing Git registration reads those
facts without rebuilding them. Use status/doctor and the configured service
address to verify ownership.

## Runtime settings

On versions that include Runtime Settings Phase 1, use the owner-facing
`/settings` command to inspect or tune Call and live-voice timeouts and the
Translate sentence-merge gap. These are per-instance overrides stored in
`<bridge_home>/runtime_settings.json`. Changes are picked up on subsequent
reads without restarting HASHI; a timeout already in progress is not reset.

- `/settings list [call|live_voice|translate]` lists effective values.
- `/settings get <key>` shows one effective value.
- `/settings set <key> <value>` sets one override in the setting's displayed unit.
- `/settings reset <key|group|all>` clears overrides and restores defaults.

Trusted owner clients can read `GET /api/v1/settings`, apply a batch with
`PATCH /api/v1/settings` (the `updates` object), or restore defaults with
`POST /api/v1/settings/reset` (`scope` is `key`, `group`, or `all`;
`target` is the key or group where applicable). The API requires existing
admin authentication and owner authority. Pass the revision returned by a
read as `expected_revision` on writes to avoid overwriting concurrent edits;
on a conflict, read again before retrying. Unknown keys, invalid values and
inconsistent timeout combinations are rejected before anything is saved.

## Instructions, skills, and scheduled work

Use /sys for personal or instance-global instruction slots. Use /skill for
installed instruction packages and /jobs for scheduled work. These have
different owners and persistence; a skill body is not a replacement scheduler.

Local command extensions live outside the tracked program in the user-scoped
HASHI private_commands directory. A module can export COMMANDS or
get_commands(); inline controls can export CALLBACKS or get_callbacks().
Picker metadata and implementation stay in that local module. Apply updates
through the scoped Agent Function adoption path.

## Self-cancelling heartbeats

An Agent creates heartbeats as scratch state; when the work finishes it must be
able to close the loop. `scheduler.self_heartbeat_cancel` decides whether that
needs a human:

| Value | Behaviour |
|---|---|
| `normal` (default) | Deleting **this Agent's own** `heartbeat` needs no owner decision |
| `restricted` | Every deletion, including the Agent's own heartbeat, needs the trusted PAO owner decision |

Set it per instance in the global configuration (`scheduler:
{self_heartbeat_cancel: restricted}`) or per Agent in
`agents[].extra.scheduler`. The Agent value wins. An unrecognised value is not
a widening typo: it falls back to `restricted`.

`normal` narrows nothing else. The deletion still needs the exact
`expected_revision` snapshot from `hashi_scheduler_status`, an active Run, the
audit record (with `self_scope=true` and the policy source) and the per-Agent
rate limit. Deleting another Agent's task, a `cron` or a `nudge`, or acting
under a governed profile keeps the owner decision in both modes.

Self-scope also needs provenance. The persisted `agent` field only says whose
task it is, and the management API writes that same field when an operator
creates a heartbeat *for* an Agent. Heartbeats therefore carry
`created_via`, and only `agent_tool_gateway` (written exclusively by the scoped
Agent tool-gateway Run) is self-scope eligible. An operator-created heartbeat,
or one persisted before the marker existed, keeps the owner decision even under
`normal`. An operator re-writing such a task resets the marker.

The Agent-facing tool matches that split. Closing a heartbeat it created is
`hashi_scheduler_delete` with just `kind` and `job_id`; no `authorization`
marker and no human confirmation. Every other deletion needs
`authorization=explicit_user_authorization` and then the trusted owner decision.
The refusals stay distinguishable: a missing marker returns
`explicit_confirmation_required` (403), a blocked owner decision returns
`approval_required` (403), and a stale snapshot `revision_mismatch` (409).

## Local logs and canonical audit

Main after [#472](https://github.com/Bazza1982/HASHI/pull/472) uses bounded
diagnostic logs and canonical audit storage by default. These changes are
newer than the published Beta 2 tag. Set environment variables for the
processes that own the logs, rather than changing source files.

| Environment variable | Default |
|---|---|
| `HASHI_VERBOSE_LOGS` | Off; set to `1` for verbose diagnostics |
| `HASHI_AUDIT_TEXT_LIMIT_BYTES` | 2 KiB per selected audit text field |
| `HASHI_CANONICAL_AUDIT_MAX_BYTES` / `HASHI_CANONICAL_AUDIT_BACKUPS` | 10 MiB per event segment / 2 backups |
| `HASHI_CANONICAL_AUDIT_ARTIFACT_MAX_BYTES` / `HASHI_CANONICAL_AUDIT_ARTIFACT_MAX_AGE_DAYS` | 512 MiB / 14 days for artifact retention |
| `HASHI_WORKSPACE_AUDIT_MAX_BYTES` / `HASHI_WORKSPACE_AUDIT_BACKUPS` | 10 MiB / 2 backups |
| `HASHI_BRIDGE_LOG_MAX_BYTES` / `HASHI_BRIDGE_LOG_BACKUPS` | 10 MiB / 3 backups |
| `HASHI_LOG_RETENTION_DAYS` | 14 days for expired worker logs and timestamped session log directories |

These are defaults, not hard disk quotas. In normal mode, selected long
audit fields store a UTF-8 preview, original byte count and SHA-256 rather
than the entire text; retained `/forget` evidence is exempt. Verbose mode
disables that truncation and automatic artifact pruning, but not event-log
rotation or ordinary log cleanup. It cannot reconstruct previously truncated
or retired evidence. Audit segments retain the verified chain across
rotation; if a segment cannot be moved, rotation is deferred. Retention
preserves artifacts referenced by retained events, and automatic pruning
may defer oversized historical scans until rotation reduces the footprint.
Worker/session log cleanup skips active or recent files and does not follow
links or junctions. Back up evidence that must be retained before upgrading
or changing retention. The chat `/verbose` display command is separate from
this process logging switch.

## Backups and upgrades

Back up the complete selected bridge home, including credentials and
workspace/state files, before a migration. Treat backups as private.

An npm uninstall removes program entry points, not managed instance data.
Source-checkout deletion can remove its instance data when both share a
directory; locate and back up that data first. Portable uninstall has its
own contract and may permanently remove the installed data tree.

Use the [installation guide](INSTALL.md#stop-remove-upgrade-and-uninstall-safety)
for managed remove/restore and explicit program adoption. Never repair an
instance by replacing its configuration with a sample or deleting a lock
file while its process may still be running.
