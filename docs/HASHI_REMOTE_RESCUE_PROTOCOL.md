# HASHI WatchTower And Remote Rescue Protocol

For the full side-program rollout plan, see
`HASHI_REMOTE_SIDE_PROGRAM_UPGRADE_PLAN.md`. This document defines the concrete
start/status/restart rescue endpoint contract.

Hashi Remote must be able to survive HASHI core failures. It should be treated
as a small sidecar service, not as a child process whose lifecycle depends on a
running Telegram agent.

## WatchTower Role

HASHI WatchTower is an optional external rescue controller for a protected
HASHI instance. It runs outside the HASHI process and exposes a narrow LAN
rescue API for status, logs, start, and hard restart.

WatchTower enables two operational capabilities:

- **LAN rescue**: another trusted HASHI instance or operator tool can inspect
  and start a down HASHI instance without relying on that instance's Telegram
  bot or Backend API.
- **External cold restart**: an operator can ask WatchTower to stop a HASHI
  process, restart it with the configured launcher, and verify that Backend API
  health returns.

The normal `/restart` command does not depend on WatchTower. It selects the
calling instance's running authenticated HASHI Remote, and that Remote owns
stop/start/verify. The Remote advertises `rescue_restart` with its default
terminal policy; child versus supervised mode is not an authorization gate. On
Windows a Limited Remote triggers a separate exact-instance Highest actuator,
so Core privilege does not require elevating the network service. An explicitly
named trusted peer is routed to that peer's Remote only after the bilateral
handshake and live capability checks pass. There is no automatic WatchTower
fallback.

## Problem

`/remote on` can start `python -m remote` from a running HASHI Function process.
That process is a valid restart provider while it remains running, but OS
supervision still provides stronger independent availability:

- if HASHI core crashes or the launcher terminal closes, the child Remote
  process can also disappear depending on the platform/session;
- `/hchat` delivery depends on the local Backend API, so it cannot deliver to
  agents while HASHI core is down;
- generic `/terminal/exec` is too broad for a clean remote-start protocol.

## Target Shape

Run Hashi Remote under an OS-level supervisor:

- Linux/WSL: `systemd --user`, `tmux`, `supervisord`, or another user service.
- Windows: Task Scheduler, NSSM, or a small persistent PowerShell service.
- Development fallback: manually run `python -m remote --no-tls --hashi-root <repo>`.

Windows supervisor control accepts a separate `CodeRoot` for installed program
assets while `HashiRoot` remains the instance home owning identity, credentials,
configuration, logs and health claims. The task runner imports that explicit
program distribution and runs from the instance home. Function callers pass
both roots; they never substitute a source checkout for instance configuration.
A separate home without its own cold-restart actuator does not acquire one
merely by registering the Limited Remote service. Credential provisioning checks
the intended runtime user's ACL grant: an elevated read through Administrators
does not prove that the Limited task can read the same file. The canonical
private-file helper provisions only the writer and declared runtime principals.
Remote supervision is
independent of Function hot handoff and preserves the Remote process across it.

HASHI may still start/stop Remote for convenience. Provider authorization uses
live identity, trust, and capability evidence rather than launch mode.

## Native Windows and Linux/WSL restart

Remote and its controlled Core run in the same native OS environment. A Windows
Remote controlling Linux processes across the WSL boundary is not supported;
run that instance's Remote inside WSL.

- Windows uses the exact-instance `hashi_restart_ctl.ps1` actuator, with the
  existing same-privilege `bridge_ctl.ps1` fallback for manual installations.
  The platform protection policy's `service_targets` is an allowlist for
  protection, **not** evidence of the live process's service owner. Remote must
  not select an NSSM/SCM restart from that list.
- On Windows, Remote reserves up to 90 seconds for the fixed task to stop the
  previous process and confirm Core launch, plus two seconds for the controller
  to return its receipt. If that window no longer fits in the 300-second
  transaction, Remote rejects the restart before stopping the running instance.
  The 15-second graceful exit wait counts time spent scanning processes.
  An in-flight scan can finish after the deadline. Readiness verification
  uses the remaining transaction time and still requires independent evidence.
- Linux/WSL uses its local `bridge-u.sh --resume-last --api-gateway --force`
  controller in an independent session. Both OS launch paths close stdin and
  bind `BRIDGE_HOME`/`BRIDGE_CODE_ROOT` to the controlled root, discarding
  inherited Python import paths. They never infer a sibling instance by prefix.
- v5 restart first resolves the installed Core/Functions pair through the
  authoritative installer selector and executes its isolated qualification
  checker. The destination contract is stored in the durable receipt **before**
  launching a stop/start action. Failed qualification leaves the live instance
  running; no fallback to the coupled legacy virtual environment is allowed.
- Terminal verification compares every frozen runtime field, including
  `dependency_digest`, against that qualified destination B. The old runtime A
  remains in `status_before`: A→B is valid adoption, while an unexpected B→C
  fails verification even when only Functions dependencies differ or disappear.
  `runtime_version_changed` compares against A; `runtime_version_verified`
  compares against B. Legacy programs retain their pre-restart baseline contract.
- Both Windows Remote recovery fallbacks explicitly request `-ApiGateway`,
  preserving the required Gateway even without an old Core or command-line
  metadata. Ordinary manual `bridge_ctl.ps1 restart` still preserves detected
  Gateway use and does not enable it unless requested or previously observed.
- Windows's separate runtime task starts the qualified Core with API Gateway.
  Its readiness check requires the exact instance and accepts local services
  ready with zero failed Agents when an optional connector is degraded. Remote
  still independently verifies old PID exit, new PID, runtime and generation.

After updating Windows supervisor assets, run the existing privileged
`hashi_restart_ctl.ps1 ensure -HashiRoot <home> -Python <management-python>`
under the intended runtime user. This updates mismatching fixed task definitions
without triggering a restart. A later Limited Remote trigger refuses mismatching
tasks instead of rewriting them or guessing a service. Back up existing task
definitions before operational migration.

## Rescue Endpoints

Hashi Remote exposes a fixed control protocol:

```text
GET  /control/hashi/status
GET  /control/hashi/logs?name=start|restart|audit|supervisor&tail=120
POST /control/hashi/start
POST /control/hashi/restart
POST /control/hashi/reboot
GET  /control/hashi/restarts/{restart_id}
```

`/control/hashi/status` reports whether local HASHI core is reachable through
the Backend API health endpoint and whether this instance's
`state/instance/process.pid` process appears
alive.

The status response should distinguish:

- `state=running`: Backend API health is reachable.
- `state=starting_or_stuck`: PID is alive but Backend API health is not reachable.
- `state=stale_pid`: PID file exists but the process is gone.
- `state=offline`: no live PID and no Backend API health.

`/control/hashi/start` starts HASHI through a fixed launcher command:

- Windows native: `bin/bridge_ctl.ps1 -Action start -Resume`, falling back to
  `bin/bridge-u.bat --resume-last --no-pause`.
- Linux/WSL/macOS: `bin/bridge-u.sh --resume-last`.

The endpoint writes stdout/stderr to:

```text
logs/remote_rescue_hashi_start.log
```

Each start attempt also appends a structured audit record to:

```text
logs/remote_rescue_audit.jsonl
```

`/control/hashi/logs` returns bounded tails from fixed log names only. It does
not accept arbitrary paths.

`tail` contract for v1:

- default `120`
- maximum `1000`
- values above `1000` are truncated to `1000`
- non-positive or invalid values return `400`
- responses include `requested_tail`, `effective_tail`, and `tail_truncated`

The audit record includes requester, reason, launcher command, PID, log path,
outcome, status state, and error text when available.

`/control/hashi/restart` performs a supervised hard restart:

1. create a restart record under `state/restarts/`
2. stop the controlled HASHI process with the fixed launcher/control script
3. wait for the old process to stop
4. start HASHI again with the fixed launcher
5. verify Backend API health
6. verify the old PID exited, the new PID differs and is alive, Backend API
   health is serving, instance identity matches, runtime matches the qualified
   destination contract, and the process publishes a Function generation
7. update the restart record to `completed` or a failed phase
8. append a structured audit event to `logs/remote_rescue_audit.jsonl`

Terminal verification must not monopolize Remote's request loop. Blocking
Workbench health probes run outside that loop so the newly started Core can
query Remote `/health` while the original restart request is still waiting.
This liveness rule does not relax any PID, identity, runtime, generation, or
Backend health evidence required for a completed receipt.

Backend health evidence is the startup *terminal* state, not a fully healthy
Agent roster. A `ready` startup completes the restart immediately. A `degraded`
terminal startup - Backend API and local services serving, some configured
Agents failed to start - also completes it instead of polling to the
verification deadline, because those Agents cannot recover by waiting. Such a
receipt carries `degraded: {ready, total, failed}` and the completion notice
shows the measured restart time and online count, with failed Agent IDs on
a separate warning line. A fully available roster shows the total online.
The duration ends at verified Core completion and excludes any subsequent
Remote refresh. Use the same localized wording for chat delivery and the
restart status view. Omit missing timing or roster data on older records.
Agents the backend preflight rejected
(`startup.skipped_agents`, for example a missing CLI or unusable provider
credentials) never reach `agent_states`/`failed_agents`/`total`, so Remote
counts them itself: they are named in `failed` and added to `total`, and a
restart that skipped one reports `1/2` instead of a complete roster. The
readiness wording ("the Backend API and services did not become ready") is
reserved for a Backend API that never served.

On Linux, Remote's systemd user unit manages only the Remote main process.
HASHI started through the rescue endpoint is a separately controlled runtime
and must survive a Remote supervisor reload; stopping or restarting HASHI still
uses the explicit HASHI control endpoint and its terminal receipt.

`/control/hashi/restarts/{restart_id}` returns the durable restart record for a
single restart id. Restart ids are validated before file lookup to avoid path
traversal.

`/control/hashi/reboot` accepts one validated Agent name and `mode=min`. It
first requests the ordinary per-Agent hot reboot through Workbench's
token-protected `/api/admin/command` endpoint. If Workbench is unreachable and
the caller permits fallback, Remote launches the fixed hard-restart path and
records that escalation in the rescue audit. A rejected hot reboot is returned
as a failure and is not silently upgraded to a hard restart.

`reason` contract for v1:

- stored as a single sanitized line
- truncated to at most `500` characters
- truncation is recorded in audit metadata when applicable

Restart requests bind the operation to the controlled instance and identify the
requesting Agent and supported command source:

```json
{
  "reason": "telegram /restart hard restart",
  "target_instance": "HASHI3",
  "request_source": "telegram",
  "requester_agent": "hashiko"
}
```

No separate human HMAC proof, nonce, replay database, or second confirmation is
required. Authorization remains the existing authenticated Remote control
protocol and exact-instance fixed lifecycle installation. The target Remote rejects a request before launch
unless `target_instance` matches the instance controlled by that Remote. The
same credential cannot authorize arbitrary shell execution, service-definition
changes, or secret reads through this endpoint.

After the controlled HASHI process comes back, Remote makes a best-effort call
when `notify_agent` was supplied:

```text
POST /api/admin/notify
```

on the controlled Backend API with an admin-authenticated payload such as:

```json
{"agent":"hashiko","text":"HASHI restart completed."}
```

This endpoint sends a bounded operator notification through the target agent's
primary chat. It is not a general command execution endpoint. Notification
success or failure is stored in the restart record but never changes the
already verified restart result.

## Readonly restart qualification

`GET /control/hashi/qualification` uses the same authenticated control admission.
It returns the exact program root and qualified destination without stopping or
starting Core. Qualification failures retain the underlying installer failure
rather than collapsing every cause into an unavailable-provider message.

## Capability Advertisement

Upgraded Remotes advertise rescue support through protocol capabilities:

- `rescue_control`: status endpoint exists.
- `rescue_start`: authenticated fixed start endpoint exists.
- `rescue_restart`: authenticated fixed restart endpoint exists.
- `rescue_reboot`: authenticated per-Agent hot reboot endpoint exists.

Older Remotes will not advertise these capabilities and may return `404` for
the rescue endpoints. Client tools must treat that as "unsupported", not as a
peer outage.

## Safety Gate

Fixed lifecycle operations use the existing authenticated Remote control
protocol and exact target binding. They do not require changing terminal
permissions. Generic shell commands keep their existing permission policy.

Windows deployment installs and verifies separate exact-instance runtime and
restart tasks. A Limited Remote can trigger those fixed definitions; it cannot
edit their commands or select another home. Updating a definition preserves its
registered principal and existing task access rules. Split installations pass
both the program CodeRoot and private HashiRoot explicitly.

Do not expose unauthenticated Remote control to the public internet. Preserve
the existing shared-token HMAC/pairing and trusted-peer checks.

## Operational Flow

From a healthy peer:

```bash
curl http://<host>:<remote-port>/control/hashi/status
curl -X POST http://<host>:<remote-port>/control/hashi/start \
  -H 'Content-Type: application/json' \
  -d '{"reason":"remote rescue"}'
curl -X POST http://<host>:<remote-port>/control/hashi/restart \
  -H 'Content-Type: application/json' \
  -d '{"reason":"operator hard restart"}'
curl -X POST http://<host>:<remote-port>/control/hashi/reboot \
  -H 'Content-Type: application/json' \
  -d '{"agent":"agent1","mode":"min","reason":"supervised hot reboot"}'
```

Then poll `/control/hashi/status` until `hashi_running` is true. After HASHI is
back, normal `/hchat`, Backend API, Telegram, and `/reboot` workflows can
resume.

The Telegram restart menu keeps its existing single dangerous-operation
confirmation. A directly authorized `/restart` command, including the local
admin command path used by an Agent, does not add a second confirmation layer.

Other supported frontends use their existing command authorization. They do not
create a separate proof or a second remote confirmation.

## Supervisor Control Scripts

Phase 2 adds optional OS supervisor helpers:

```text
bin/hashi-remote-ctl.sh
bin/hashi_remote_ctl.ps1
packaging/systemd/hashi-remote.service
```

Linux/WSL:

```bash
bin/hashi-remote-ctl.sh install
bin/hashi-remote-ctl.sh start
bin/hashi-remote-ctl.sh status
bin/hashi-remote-ctl.sh logs
```

Windows PowerShell:

```powershell
.\bin\hashi_remote_ctl.ps1 install
.\bin\hashi_remote_ctl.ps1 start
.\bin\hashi_remote_ctl.ps1 status
.\bin\hashi_remote_ctl.ps1 logs
```

The supervisor starts Remote with `--supervised`, so `/protocol/status` can
report `remote_supervisor.mode=supervised`. Legacy `/remote on` still works and
should report `remote_supervisor.mode=child`.

On Windows supervisor registration also provisions the deterministic
`HashiRestart-<instance>` task. Remote stays Limited; the no-argument task alone
runs Highest and invokes the fixed controller for that instance root. A second
deterministic `HashiRuntime-<instance>` task provides the replacement Core's
isolated elevated launch boundary. Keeping the Core launch outside the short
restart actuator lets the actuator finish successfully and accept every later
`/restart` while Remote remains online.

The Windows task runner refreshes Remote when a healthy local Core reports a
new PID for the same instance and restart verification has finished. Only on
this refresh, Remote gives in-flight requests five seconds to drain before
Uvicorn cancels remaining tasks. An open Workbench SSE stream cannot then
hold the closed listener indefinitely. Exit code 75 tells the runner to
relaunch Remote. Clients reconnect to the replacement listener. Verify the
new listener, authenticated Workbench probe and live events separately from
the Core restart receipt. Normal streaming and service stops keep their
existing timeout policy.

Supervisor health checks use the explicit command port first, then the
instance-owned `remote_port` from `instances.json` or `agents.json`, and only
then the YAML compatibility default. A healthy endpoint for another instance
is rejected; it must never satisfy `start`, `restart`, or `doctor`.

For an existing same-principal installation, `start` and `restart` verify that
the credential file is readable and preserve its restrictive ACL. ACL mutation
is reserved for initial provisioning or an intentional principal change.

Default supervised Remote remains `L2_WRITE`. Fixed lifecycle support is
included in normal installation and needs no separate enable flag. Use
`-HashiRoot <private-home> -CodeRoot <program-root>` for split installations.

## Operator Notes

- Treat `/control/hashi/start` as a fixed rescue lever, not a generic remote
  shell.
- Treat `/control/hashi/restart` as a destructive cold-restart operation. It
  must be scoped to the intended HASHI instance and audited.
- Prefer `/control/hashi/reboot` for a healthy Core. It is Function-scoped,
  authenticated at both Remote and Workbench, and falls back to a cold restart
  only when Workbench is unreachable and fallback was explicitly allowed.
- Prefer `bridge_ctl.ps1` on HASHI9 Windows because it follows the native
  bridge lifecycle more reliably than ad-hoc process creation.
- Use `/control/hashi/logs?name=audit` first when checking who initiated a
  rescue and why; use `name=start` for launcher output and `name=supervisor`
  for the always-on Remote wrapper.

## Client Helper

Phase 3 adds:

```text
tools/remote_rescue.py
```

Commands:

```bash
python tools/remote_rescue.py capabilities HASHI1
python tools/remote_rescue.py status HASHI1
python tools/remote_rescue.py logs HASHI1 --name start --tail 120
python tools/remote_rescue.py start HASHI1 --reason "core down"
python tools/remote_rescue.py restart WATCHTOWER --target-instance HASHI3 --reason "operator hard restart"
python tools/remote_rescue.py restart-status WATCHTOWER <restart-id>
python tools/remote_rescue.py status HASHI1 --json
```

The helper resolves peers from `instances.json`, tries HTTPS then HTTP, probes
live endpoints, and treats `404` from rescue endpoints as "unsupported" rather
than as a peer outage. Use `--token` or `HASHI_REMOTE_TOKEN` when the target
Remote is not in LAN auto-auth mode.

## Remaining Work

- Add end-to-end acceptance on a real Windows peer and a real WSL/Linux peer.
