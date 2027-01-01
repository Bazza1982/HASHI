# HASHI v6.0.0-beta.2

This second v6 beta is for local testing from source. It reduces repeated
writes in long HERV3 sessions, improves Windows and local device startup, and
adds an optional Exchange relay route for Workbench.

## Before upgrading

**Back up your session database before starting this version.** Stop writers,
verify a consistent SQLite backup and upgrade all workers sharing that database
together. HERV3 reads older inline records and adds storage for shared content.
Earlier readers cannot resolve the new shared records.

If no new writes have occurred, restore the pre-upgrade snapshot to roll back.
After new writes, retain the current database and a compatible reader. An
older reader needs an offline copy expanded to inline records and verified
before use. Restoring just the old snapshot would lose new work. See
[HERV3 storage and rollback](https://github.com/Bazza1982/HASHI/blob/v6.0.0-beta.2/docs/HERV3_UPGRADE.md#fixed-session-storage-for-new-writes).

## Changes since Beta 1

- **Python runtime.** Use CPython 3.12.16 for Beta 2. The published Beta 1 still requires 3.12.13.
- **Steering.** Send longer instructions and attachments with `/steer`.
- **Local providers.** HERV3 now reads back named providers and supports opt-in reasoning effort.
- **HERV3 sessions.** Repeated checkpoint items and long rendered histories
  can reuse verified content within a session. New writes benefit according
  to how much text repeats. Existing history is left in place.
  [#469](https://github.com/Bazza1982/HASHI/pull/469)
- **Windows startup.** The launchers handle quoted runtime paths and the TUI
  honours the caller's `BRIDGE_HOME`.
  [#467](https://github.com/Bazza1982/HASHI/pull/467)
- **Local device workers.** Eligible same-machine HTTP configurations use
  loopback for registration and heartbeats so a LAN address change no longer
  strands the worker. Explicit bindings, HTTPS and cross-host routes retain
  their existing behaviour.
  [#470](https://github.com/Bazza1982/HASHI/pull/470)
- **Workbench connections.** Direct LAN remains preferred. A compatible
  Workbench can use a paired, authorised Exchange relay for bounded HTTP
  requests to a peer's gateway. Streaming SSE and WebSocket tunnels are
  outside this route. See [relay requirements](https://github.com/Bazza1982/HASHI/blob/v6.0.0-beta.2/docs/INTEGRATIONS.md#exchange-relay-for-workbench-connections).
  [#474](https://github.com/Bazza1982/HASHI/pull/474) ·
  [#475](https://github.com/Bazza1982/HASHI/pull/475)
- **Workbench and HChat tasks.** The model now sees clearer guidance that
  ordinary owner requests in Workbench and trusted internal HChat commands
  can proceed without extra disclosure permissions. Empty permission fields
  are omitted from the prompt. Stored message context stays intact.
  [#479](https://github.com/Bazza1982/HASHI/pull/479)

- **Grok CLI and thinking display.** Grok runs with `--no-wait-for-background`
  and forwards the provider's reasoning text without rejoining truncated
  summaries. Workbench suppresses leading blank lines in new thinking blocks.
  Periodic thinking output prefers complete sentence boundaries, preserving
  unfinished text where possible until the next fragment or final flush.
  [#483](https://github.com/Bazza1982/HASHI/pull/483)

## Installation and scope

With Git, Node.js, npm and CPython 3.12.16 installed, check out Beta 2.

```sh
git clone --branch v6.0.0-beta.2 https://github.com/Bazza1982/HASHI.git
cd HASHI
```

Follow the [source installation guide](https://github.com/Bazza1982/HASHI/blob/main/docs/INSTALL.md#source-install) for Beta 2. Prepare and qualify the versioned Core and Functions
runtimes before switching an installation. A working Beta 1 registration
alone does not establish that Beta 2 will start. Read the
[migration guide](https://github.com/Bazza1982/HASHI/blob/v6.0.0-beta.2/docs/MIGRATION_AND_RETIREMENTS.md) if coming from an older release.

Product and Node package metadata use `6.0.0-beta.2`. Python uses `6.0.0b2`.
This pre-release advances the beta counter for the v6 target while retaining
Core generation 6 and its wire contracts. Workbench has its own release cycle.

This source-only pre-release has no accompanying registry package, installer,
image or Helm chart. See the [release checklist](https://github.com/Bazza1982/HASHI/blob/v6.0.0-beta.2/docs/RELEASE_CHECKLIST.md) for
runtime qualification steps. Live relay deployment and production acceptance
have not been verified for this beta.
