# HASHI source preparation and release adoption

PAO owns source deployment in Functions and platform configuration. Protected
Core, runtime selectors and ordinary Agent tool protection are unchanged.

## Operator commands and result states

| Command | Result | Live actions |
|---|---|---|
| `hashi --instance <name> deploy --confirm <name>` | Ready to reboot | None |
| `hashi --instance <name> update --stage-only --confirm <name>` | Ready to reboot | None |
| `/hashideploy` | Ready to reboot | None |
| `/hashideploy force` | Ready to reboot | None |
| `hashi --instance <name> update --confirm <name>` | Complete running release | Core and Remote restart |

CLI source commands default to `origin/main`; `--remote` and `--branch` select
another explicit source. The standard owner-only slash command always prepares
`origin/main` for the current configured instance, with no executable, root,
peer or lifecycle argument. It is discovered by the shared command registry,
including help and frontend command dispatch.

Git source preparation is a supported successful outcome. It explicitly does
**not** mean the target is already running. Complete running adoption still
requires source, Core, shared Functions, every configured Worker and the
independently supervised Remote to report the target commit.

## Preparing a checkout for fast Agent creation

For an instance checkout, use the stage-only deploy command above in place
of a bare Git pull. It works even when the checkout has already advanced to
the target. Each instance owns its own receipt. Direct Git operations in a
development checkout never invoke HASHI or start a process. A missing cache
still costs a full probe on the first Agent start after source changes.

## Preparation without restart

1. Resolve the exact instance and source; CLI requires the exact registered
   name as confirmation. The slash command verifies the authorized owner.
2. Serialize preparation per instance. Require a clean Git checkout and fetch
   the requested branch, allowing only an exact fast-forward. Git hooks are
   disabled so a post-merge hook cannot perform an implicit lifecycle action.
   A clean checkout left on another branch is accepted only while its HEAD is
   an ancestor of the fetched target; it is then checked out at the requested
   branch and exact commit instead of advancing the unrelated branch. Dirty or
   diverged checkouts are refused without fetching, moving or deleting
   anything, and the reply names the branch and both commits.

    `/hashideploy force` is the explicit exception, available to the human
    owner only: automated HAL dispatch cannot run it. It fetches first (a
    network failure changes nothing), stashes tracked and untracked changes
    with `git stash push --include-untracked` (never ignored files), refuses
    to continue if anything remains, records a `refs/hashideploy-backups/...`
    ref whenever the old HEAD is not part of the target history, and only then
    checks out
    `main` at the fetched commit. Local commits are never reset away and
    nothing is force-pushed. The readiness receipt records the stash commit,
    the backup ref and the previous branch/commit. All source, protected-Core,
    runtime-pair, qualification and receipt gates still run; force changes how
    the checkout is aligned, not what must pass.
3. Run the protected-Core source gate and invoke the fetched coordinator with
   the separate `stage` verb. An older coordinator without that verb fails
   safely; it cannot fall back to restarting deployment.
4. Verify the installer-owned Core/Functions runtime pair and its file seals,
   then qualify the complete committed Function source/assets, bundled
   observers and dependency/import contract in an isolated process. Missing
   or incompatible runtimes produce a useful error; no packages are installed
   in an existing interpreter. Per-Agent observer declarations do not seed the
   release manifest. A retired or unavailable observer produces a local warning;
   its legacy config is kept for inspection and rollback.
5. Materialize the candidate once in the instance's immutable, content-addressed
   Function store. Recheck the exact clean target and atomically publish the
   per-invocation readiness receipt under source_deployments. Only then cache
   the probe receipt separately as staged-generation.json. A subsequent Agent
   start may reuse it after checking the exact source commit, runtime seal and
   artifact bytes. Missing or rejected candidates fall through to normal
   qualification. Staging never changes the active generation or recovery
   receipt. A raw Git pull does not create a staged receipt.
6. Return `state=ready_to_reboot`, `message=Ready to reboot`,
   `restarts_performed=false` and `running_verified=false`, with the exact
   commit, instance, qualification and receipt location.

Preparation does not require an idle live instance, an available Remote,
shared-token credentials or a running API. Its isolated probes never activate
providers or connectors. It never stops, starts, restarts, reloads or reboots
Core, Functions, Workers, Remote, Workbench or the computer.

The slash command retains its preparation task until the actual work finishes.
Cancelling the command or interrupting a notification does not stop the source
operation or admit a second preparation. Completion releases the busy state
and records the final result in the log even without a reply recipient. To
reconcile an interrupted reply, compare the checkout HEAD with the exact target
in its persisted readiness receipt; cancellation alone does not establish
success or failure, and absence of a matching receipt is not readiness.

The user chooses when to adopt. Ordinary Function updates use the existing
`/reboot` controls; shared Functions use `/reboot max`. Core and Remote retain
their separate maintenance lifecycles. Check `/version full` after adoption.
A readiness receipt is dated evidence, not permission to skip later source,
runtime, busy-state or adoption checks.

## Existing complete update

The default `hashi update` workflow retains its healthy/idle runtime and
independently supervised Remote preflight. After the same exact fast-forward
and source gate it re-executes the fetched `deploy` coordinator, asks Remote
to cold-restart Core, re-registers and restarts Remote, then verifies the complete
Worker set and all component versions. Partial or mixed adoption returns failure.

## Failure and recovery

Failures return a non-zero result and a human-readable reply. The reply names
one real failure class: instance source/Git configuration, dirty checkout,
fetch, non-fast-forward, protected gate, runtime/toolchain, commit mismatch,
receipt/state-I/O, or force recovery. It always states whether the checkout had
already moved, with the relevant commit, and never prints an internal phase
identifier or a raw `??` status line. Force failures additionally report the
stash commit and backup ref so nothing is lost.

A failed preparation never returns readiness or an activation claim. Errors
after source advancement include the previous and target commit, state that no
restart occurred, and retain the updated source for investigation. The command
never performs an automatic reset or rewind, which could discard concurrent
work or cross a migration. Resolve the cause and retry; an unchanged target is
requalified.

Existing configuration, credentials, databases, sessions and runtime selectors
stay in place. Packaged installs remain a separate verified release channel;
these source commands do not convert them into Git checkouts. A source/root
permission error is reported, without widening ordinary Agent tool permissions
or disguising a protected write as a read.

## Cold-start preflight gate (2026-12-12)

A hot-update acceptance is no longer sufficient. `tools/release_update.py deploy` and
`... stage` now run `orchestrator.deploy_cold_start.require_cold_start_preflight()` before
anything is checked out, stopped or restarted:

* it materialises the candidate commit in a throwaway `git worktree` (production stays put);
* it resolves that tree through the login task's own resolver
  (`scripts/hashi_instance_cli._select_core_runtime`, the call behind
  `scripts/resolve_launch_runtime.py`), so registration, version and the Core/Functions
  qualification rules are the boot-time ones -- never a second parser;
* a missing registration, a missing interpreter or an unusable selection aborts with
  `deploy_cold_start_blocked` and the code that names the cause, mapping to the same exit
  code 78 the login task surfaces;
* the accepted verdict is written into the deploy receipt as `cold_start_preflight`
  (commit, version, Core interpreter/installation, Functions installation, actor, trigger)
  next to the existing online health results.

Round 2 (review #408) tightened four things the first cut got wrong:

* the gate runs **inside the coordinator's deployment lock, after the candidate
  commit is known and before anything moves** -- `fast_forward_checkout` and
  `force_align_checkout` take a `preflight` callback, so the normal entry, the
  force entry and the automatic upgrade all refuse while the checkout still sits
  on the deployed commit (previously they fast-forwarded first and only the
  child verb blocked);
* the runtime directory is the **login task's** one: the scheduled task's
  `-RuntimeDataRoot` is read from the task definition and outranks this process's
  `HASHI_DATA_ROOT`; a disagreement is recorded as
  `runtime_data_root_conflict` instead of being resolved silently either way;
* the evidence is structured rather than a stringified selection:
  `core {python, installation}`, `functions {installation, command}`,
  `runtime_data_root`, `runtime_data_root_source`, and the real `trigger`/`actor`
  of the entry that ran the gate;
* the cold-start verdict is written into the **staged** receipt too
  (`ready.json`), with `online_health` kept as its own record: a 200 or a
  successful `reboot max` never stands in for the gate.

### Whose runtime directory the gate reads

The gate models the logon task, so it resolves runtimes in that task's
directory, never in one a deployment chose for itself:

* `-RuntimeDataRoot` on the task wins.
* Otherwise the account's persisted `HASHI_DATA_ROOT`
  (`HKCU\Environment`) is read. A deployment hands its children a temporary
  `HASHI_DATA_ROOT`; that value belongs to the deployment, not to the account,
  so it is never treated as the task's.
* Otherwise the profile default (`%LOCALAPPDATA%\HASHI`, `~/.local/share/hashi`)
  is used, computed without consulting `HASHI_DATA_ROOT`.
* A task that runs as another account and passes no root is refused
  (`cold_start_runtime_root_unknown`) rather than guessed.

A disagreement between the caller's environment and the resolved root is
recorded as `runtime_data_root_conflict` in the receipt.

### One gate per deployment

A coordinator that owns the checkout gates the candidate before the source
moves and passes the receipt to the subcommand it spawns
(`--cold-start-evidence`, bound to the commit, the instance and the resolved
runtime directory). The subcommand verifies that receipt instead of gating
again: a second gate would run after the switch, where a refusal can only be
reported as `post_change`, and its receipt would record the subcommand's
default trigger instead of the real one. A bare `stage` or `deploy`
invocation still runs its own gate.

### Cold-start preflight: trusted handoff (round 4)

- An unreadable logon-task definition is **refused**
  (`cold_start_runtime_root_unknown`), not folded into "no task".  Folding it
  used to let the gate fall back to the deployment process's own
  `HASHI_DATA_ROOT` and pass with `runtime_data_root_source=environment`.
- When Windows Task Scheduler confirms that the exact task is absent, the gate
  uses the ordinary instance data-root resolver and still qualifies the
  candidate runtime. Access denied and other query failures remain blocked.
- The stage and deploy coordinators use one handoff helper to pair the receipt
  with a nonce in
  `HASHI_COLD_START_HANDOFF` and the commit the gate ran against.  The
  subcommand requires the nonce, the matching commit and instance, and the
  `runtime_data_root` / `core.python` / `functions.command` fields a real gate
  records (`cold_start_evidence_untrusted` / `cold_start_evidence_invalid`).
  A caller that only writes the JSON can no longer skip the gate.
- A receipt that stops matching after the switch performs
  `git reset --hard <previous_commit>` and reports `restored` in the refusal
  details, instead of leaving the candidate deployed for the next boot.

## Trusted handoff (round 6)

The nonce a coordinator hands down now travels with a record it writes into the
release home: nonce, commit, instance, and when it was written.  The child
requires that record, checks it against the commit and instance it is deploying,
refuses anything older than ten minutes, and deletes it, so a receipt cannot be
replayed by another deployment and a caller that only pastes JSON into argv
cannot skip the gate.  Both entries share the mechanism.

When a receipt turns out to be stale, the checkout is only rewound while this
deployment still owns it: another owner moving HEAD, or a worktree that gained
edits after the switch, blocks the rewind and is reported instead of destroying
the work.
