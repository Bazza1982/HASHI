# HASHI Remote Migration and Rollback

This guide covers migration from child-process Remote to the default-on,
shared-token, rescue-capable Remote sidecar.

## Migration Goals

- Remote starts by default unless explicitly disabled.
- Trusted protocol traffic uses shared-token HMAC.
- `/health`, `/peers`, and `/protocol/status` are redacted for unauthenticated
  non-loopback callers.
- Agent directories refresh without restarting Remote.
- Same-host WSL/Windows routes prefer loopback with unique Remote ports.
- Stale persisted LAN routes self-heal when a non-WSL peer is reachable on its
  verified Remote port.
- Rescue status/logs remain available when HASHI core is down.

## Before You Start

1. Confirm each instance has a unique `remote_port` when it can run on the same
   host as another HASHI instance.
2. Pick one long random shared token for trusted peers.
3. Install the exact-instance fixed lifecycle launcher. Authenticated
   start/restart work with the default `L2_WRITE` terminal policy; no additional
   restart feature switch is required.

## Shared Token Setup

Preferred for supervisors and shells:

```bash
export HASHI_REMOTE_SHARED_TOKEN="<long random token>"
```

Persistent per-instance option:

```json
{
  "hashi_remote_shared_token": "<long random token>"
}
```

Put the JSON key in each instance's `secrets.json`. All trusted peers must use
the same token. If a token is missing, Remote starts in `discovery-only` mode:
peers can be counted/discovered, but trusted protocol messaging and rescue
control are unavailable.

## Rolling Upgrade Order

Windows service registrations pass Python arguments as a Base64-encoded JSON
array. This preserves module flags, ports and instance paths containing spaces
or non-ASCII characters. The legacy task runner also accepts older
`-PythonArgs` registrations. Run the controller to adopt the service as part of
an authorized Remote deployment.

1. Upgrade one instance and start Remote.
2. Check local status:

```bash
/remote status
```

3. Confirm token mode is `shared-token`, not `discovery-only`.
4. Upgrade the next peer and repeat.
5. During mixed-version rollout, old peers without HMAC may appear as
   `untrusted`, `auth_required`, or legacy-only. This is expected and should
   not be treated as a network outage.
6. After every peer is upgraded, verify:

```bash
/remote list
python tools/remote_rescue.py capabilities <INSTANCE>
python tools/hchat_send.py --to agent@INSTANCE --from <agent> --check
```

The first `git pull` updates code only. Restart or refresh the Remote sidecar on
that instance before treating `/remote list` as evidence for the new behavior.

For the Remote P2P function-layer upgrade, "upgraded" means all of the
following are true on each instance:

1. The instance has pulled the published commits from GitHub.
2. The running code has been refreshed with `/reboot` or `/remote off` followed
   by `/remote on`.
3. Local loopback `/protocol/status` reports:

   - `ok: true`
   - `protocol_announce_v1`
   - `protocol_directory_v1`
   - `protocol_outbound_correlation_v1`
   - `protocol_ack_v1`
   - `protocol_reply_v1`

4. Local loopback `/protocol/directory` returns `ok: true`, `agents`, and
   `agent_directory`.
5. A cross-instance smoke to `agent@INSTANCE` reaches the target without
   duplicate delivery or reply recursion.

During mixed-version rollout, successful GitHub push alone is not sufficient
evidence. A peer that has not pulled and refreshed may still use legacy
directory or `/hchat` compatibility paths.

## Supervisor Install

Linux / WSL:

```bash
bin/hashi-remote-ctl.sh install
bin/hashi-remote-ctl.sh start
bin/hashi-remote-ctl.sh status
```

The Linux/WSL helper installs one unit per configured instance, such as
`hashi-remote-hashi1.service` and `hashi-remote-hashi2.service`. It does not
replace another instance's legacy `hashi-remote.service`. Confirm the resolved
name with `bin/hashi-remote-ctl.sh service-name`, then retire a legacy unit only
after proving which checkout it owns.

Windows:

```powershell
.\bin\hashi_remote_ctl.ps1 enable
.\bin\hashi_remote_ctl.ps1 status
.\bin\hashi_remote_ctl.ps1 doctor
```

Windows uses the same isolation rule with one supervisor name per instance
(such as `HashiRemote-hashi1`), installed as an
`NT AUTHORITY\LocalService`/`Automatic` Windows service. The service account is
deliberately not `LocalSystem`: generic terminal commands and the LAN control
API inherit it, so they stay unprivileged, and only the instance-bound fixed
tasks (`RunLevel Highest`) elevate. An explicit `-TaskName` still overrides the
derived name. When a matching logon-triggered task exists, `register`,
`install`, and `enable` verify the service's effective access to Python before
stopping the task. They preserve the task registration and its credential grant
until the new service passes instance-specific `/health` acceptance. A failed
switch attempts to restart the task and reports whether it answered `/health`.
For an already-running Windows service, the same commands check the interpreter
before stopping the service. If the replacement fails after cutover begins,
the controller restores the old service definition and verifies its running
state in SCM.
If the default Python uses a private user profile, see the
[Windows installer instructions](INSTALL.md#windows-1) for the `-Python` option.

Each service also carries its own SID (`NT SERVICE\<service name>`) and the fixed
tasks delegate their trigger to that SID, so two instances on one host cannot
start each other's tasks. Re-running `install` on a host registered by an older
release withdraws the shared `LocalService` trigger grant it left on those tasks
and keeps every other ACE. A host that still runs only the retired logon task
has no instance SID and delegates nothing. If the SCM refuses a step while
restoring the previous registration, the definition is left `Disabled` - it
cannot start at boot - and the error names that state.

Keep the default `security.max_terminal_level: "L2_WRITE"`. Authenticated fixed
start/restart/reboot are independent of generic terminal permission levels.
Windows setup prepares the fixed actuator during installation. For separate
program and data roots, supply both `-CodeRoot` and `-HashiRoot`.

## Verification

- `/remote status` shows lifecycle, supervisor mode, token mode, route warnings,
  and rescue start state.
- `/remote list` shows peers as `online` after secure handshake.
- `/protocol/status` includes `route_diagnostics`, `local_agent_directory`, and
  rescue capability flags.
- For P2P function-layer rollout, `/protocol/status` also advertises
  `protocol_announce_v1`, `protocol_directory_v1`,
  `protocol_outbound_correlation_v1`, `protocol_ack_v1`, and
  `protocol_reply_v1`.
- `/protocol/directory` returns authenticated local agent directory data.
- `python tools/remote_rescue.py status <INSTANCE>` returns the core state.
- `python tools/remote_rescue.py logs <INSTANCE> --name start` returns a bounded
  log tail.
- `python tools/hchat_send.py --to agent@INSTANCE --from <agent> --check`
  resolves the same target instance as `/remote list`. A successful hchat route
  alone is not enough to close a network fix; `/remote list`, `/peers`, and
  `instances.json` must agree.

For cross-host Windows/Linux/macOS peers, Remote bootstrap may probe the default
Remote port `8766` when the persisted port is stale and the existing peer is
offline. This is intentionally not applied to `platform=wsl` peers, because WSL
same-host deployments often depend on unique ports such as HASHI1 `8766` and
HASHI2 `8767`.

## Directory Failure Semantics

`/protocol/directory` reports the health of the local agent directory instead of
pretending an unreadable file is an empty one.

- `200` with `ok: true` and `agents` means the directory was read successfully.
  `agent_directory.directory_state` is `fresh` (Core online) or `stale` (Core
  offline, cached data).
- `200` with `degraded: true` and `agent_directory.error_code` means the answer
  comes from the last good snapshot because the current file cannot be read.
- `503` with `error_code: "directory_unavailable"`, `directory_state`
  (`config_unreadable` or `config_missing`), `directory_error_code`
  (`permission_denied`, `invalid_json`, `read_error`, `missing`), and
  `retryable: true` means there is no trustworthy snapshot at all.
- `directory_state: "core_offline"` stays reserved for Core being down with no
  usable data. A permission or parse failure never reports it.
- `/protocol/message` answers `503 directory_unavailable` while the directory is
  not trustworthy, and only reports `404 target_agent_not_found` after the
  directory was actually read.
- A failed read never becomes the new baseline. A corrupt `agents.json` keeps
  failing on every poll until it is repaired, instead of turning into a "fresh"
  empty directory on the second look.

Peers that predate this contract treat the `503` as a retryable failure and keep
their legacy `/protocol/agents` fallback.

## Troubleshooting

- `discovery-only`: set `HASHI_REMOTE_SHARED_TOKEN` or
  `hashi_remote_shared_token` in `secrets.json`.
- `auth_required`: one side is upgraded and requires HMAC, while the other side
  is missing token support or the token differs.
- same-host port conflict: give each same-host instance a unique `remote_port`.
- stale directory: Remote is alive but HASHI core or Backend API health is down.
- hchat works but `/remote list` still shows offline: restart/refresh the local
  Remote sidecar so its peer registry reloads the latest bootstrap self-healing
  code, then check `/peers` and `/remote list` again.
- peer still offline after upgrade: test both the Remote port and Backend API port
  from another machine. If both timeout, this is a host/firewall/service outage,
  not a stale registry bug.
- rescue start rejected: inspect authentication, target identity and fixed
  launcher readiness; changing terminal permission levels is not a remedy.

## Rollback

1. Stop Remote and persist operator disable:

```text
/remote off
```

2. Stop the OS helper:

```bash
bin/hashi-remote-ctl.sh stop
```

or on Windows:

```powershell
.\bin\hashi_remote_ctl.ps1 stop
```

3. Disable default startup:

```yaml
lifecycle:
  remote_enabled: false
```

4. Restart HASHI core. Local single-instance HASHI does not depend on Remote.
5. To re-enable, set `remote_enabled: true` or remove the override, then run
   `/remote on` or start the supervisor.
