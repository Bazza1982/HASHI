# HASHI — Installation Guide (Windows / macOS / Linux)

> This is the **single source of truth** for installing and running HASHI.
>
> Scope: source installation, npm command packaging, and
> isolated instances. Published packages may lag behind this source.

---

## Contents

- [npm command install and named instances](#npm-command-install-and-named-instances)
- [Source install](#source-install)
- [Windows](#windows)
- [macOS](#macos)
- [Linux (native) / WSL2](#linux-native--wsl2)
- [Python dependency profiles](#python-dependency-profiles)
- [Multi-instance ports](#multi-instance-ports)
- [Hashi Remote](#hashi-remote)
- [Nagare developer install](#nagare-core-developer-install)

Check [release and package selection](RELEASES.md) before choosing an archive
or npm version. The [v6.0.0-beta.1](https://github.com/Bazza1982/HASHI/releases/tag/v6.0.0-beta.1) release provides source code only. Read the [v6 Beta notes](RELEASE_NOTES_v6.0.0-beta.1.md)
and [migration guide](MIGRATION_AND_RETIREMENTS.md) before replacing an existing
installation.

---

## npm command install and named instances

The npm package name is **`hashi-bridge`**. The unscoped package name `hashi`
belongs to an unrelated third party and must not be used for this project. A
current-generation `hashi-bridge` package installs the `hashi` and
`hashi-onboard` commands. Inspect what is published:

```bash
npm view hashi-bridge dist-tags --json
npm view hashi-bridge versions --json
```

Replace the placeholder below with an actually published version. A bare
install selects npm's `latest` tag and may install a legacy package.
Pre-release channels such as `beta` are usable only after publication:

```bash
npm install --global hashi-bridge@<published-version>
hashi help
```

Use Node.js 18+ and npm 9+ as declared in the package metadata, plus the
CPython version required by the selected package in the same OS environment.
The current development checkout requires CPython 3.12.16.
For the v6 Beta, follow [Source install](#source-install).

Post-install prepares a versioned, user-scoped pair of independent Core and
Functions environments using the approved CPython policies. It copies a fresh
build/sidecar base first, installs only hashed Function wheels into a new
directory, and seals the zero-application-dependency Core separately. It prints
ready only after both qualified roles pass. Existing environments and instance
data are not upgraded or changed; failed candidates are never selected.

Post-install also prepares the HERV3 Level 2 privacy detector in a **separate**
user-scoped environment from `requirements-privacy.txt`. The `hashi` launcher
selects it automatically. If that optional setup fails, ordinary HASHI remains
available but `/privacy 2` fails closed until the detector is repaired.
`HASHI_POSTINSTALL_NO_PRIVACY=1` skips the large detector download. Level 2 is
never enabled automatically; the user must explicitly accept its residual PII
miss risk before activation.

One program installation serves multiple isolated named instances in the same
OS environment. Windows, each WSL distribution, native Linux, and macOS keep
separate registries and never follow another environment's PATH or runtime.
The default locations are:

| Environment | Registry | Instance data |
|---|---|---|
| Windows | `%LOCALAPPDATA%\HASHI\instances.json` | `%LOCALAPPDATA%\HASHI\instances\<name>` |
| Linux / WSL | `${XDG_CONFIG_HOME:-~/.config}/hashi/instances.json` | `${XDG_DATA_HOME:-~/.local/share}/hashi/instances/<name>` |
| macOS | `${XDG_CONFIG_HOME:-~/.config}/hashi/instances.json` | `${XDG_DATA_HOME:-~/.local/share}/hashi/instances/<name>` |

`HASHI_REGISTRY_ROOT` and `HASHI_DATA_ROOT` are supported explicit overrides,
primarily for managed deployments and tests. They do not make a Windows
registry visible to WSL or vice versa. Both roots must remain outside the npm
program directory so a later package uninstall cannot remove instance data.

On Windows, keep a custom data root short (for example `C:\HASHIData`). Native
third-party DLL loading can fail in very deep paths. Full Function import
qualification must succeed before the installer publishes the runtime selection.

Native Windows fixed restart tasks retain an explicitly selected
`HASHI_DATA_ROOT` in their runtime action through `-RuntimeDataRoot`. The
controller restores that catalogue root before runtime resolution because
Task Scheduler does not inherit the registering Remote's environment.
Core/Functions role qualification and installation integrity checks still run.

### Commands

```text
hashi
hashi start
hashi tui
hashi status
hashi stop
hashi ui
hashi --instance <name> ...
hashi instance create <name>
hashi instance list
hashi instance default <name>
hashi instance bind <name> [directory]
hashi instance remove <name>
hashi instance restore <name>
hashi instance adopt <name>
```

`hashi` starts or attaches the selected instance and opens the TUI. `start`
runs it in the background, while `status`, `stop`, and `tui` all use the same
registry, bridge home, configured Backend API port, instance lock, and runtime
identity. Instance selection is deterministic:

1. explicit `--instance`;
2. the longest matching current-directory binding;
3. the user default;
4. the only registered instance;
5. a terminal prompt when interactive, or an explicit ambiguity error for a
   script/non-interactive caller.

The first interactive `hashi` run creates a minimal `default` instance and
enters onboarding. A scripted first run fails with instructions instead of
creating an identity implicitly. To create another isolated instance:

```bash
hashi instance create research --default
hashi instance bind research /path/to/research-project
hashi --instance research onboard
hashi --instance research start
```

Creation writes only a new instance ID, an unused adjacent Backend/API Gateway
port pair, and an empty Agent list. Credentials are created only through that
instance's onboarding. Onboarding writes workspaces, language, wakeup state,
configuration, secrets, and crash logs beneath the selected bridge home—not
the shared npm program directory.

An existing Git instance can be registered without reconstructing or editing
its identity:

```bash
hashi instance create hashi2 --from /home/me/projects/hashi2
hashi instance create split-home --from /opt/hashi --home /srv/hashi-data
```

Registration requires an existing HASHI `main.py`, runtime contract, and
`agents.json`; it reads the configured instance ID/ports and binds the code and
data roots. It does not copy or rewrite the checkout, credentials, workspaces,
or Agent PCMs. External/Git data can be unregistered but is never recursively
purged by this command.

### Stop, remove, upgrade, and uninstall safety

`hashi stop` first verifies the exact local API identity plus every Agent's
live generation/queue/transfer state and all non-terminal background jobs. If
work exists—or either activity endpoint cannot be verified—it sends no shutdown
request and never falls back to a force kill.
When idle, it requests the existing authenticated graceful-shutdown API and
waits for the instance lock to release.

`hashi instance remove <name>` requires the instance to be stopped. Managed
data moves atomically into the user-scoped HASHI recovery area and can be
returned with `instance restore`; Git/external data remains where it was.
Permanent deletion is available only for marker-verified managed data and
requires both `--purge` and an exact `--confirm <name>` (or exact interactive
entry):

```bash
hashi instance remove research --purge --confirm research
```

Updating the npm program never restarts a running instance and never rewrites
its identity or data. A stopped managed instance whose recorded version differs
from the installed version reports `update-pending`; adopt it explicitly, then
start it:

```bash
npm install --global hashi-bridge@<version>
hashi --instance research status
hashi instance adopt research
hashi --instance research start
```

`npm uninstall --global hashi-bridge` removes program entry points only. It has
no uninstall lifecycle script and leaves the registry, versioned runtime,
recoverable removals, identities, credentials, workspaces, transcripts, and
logs intact.

The former bundled Workbench is retired; Workbench v2 is a separate client.
`hashi ui` only starts an independently installed
`hashi-ui` executable (or the exact path in `HASHI_UI_EXECUTABLE`) against the
selected instance's Backend API; no Workbench implementation is bundled or
silently restored.

---

## Source install

Install Git and the exact CPython version for your checkout. The command below
selects **v6.0.0-beta.1**, which requires **CPython 3.12.13**. To use `main`,
omit `--branch v6.0.0-beta.1` and install **CPython 3.12.16**.

The development candidate
[v6.0.0-beta.2](RELEASE_NOTES_v6.0.0-beta.2.md) changes how HERV3 stores new
session records. Before opening an existing database, stop writers, verify a
consistent backup and read the [rollback limits](HERV3_UPGRADE.md#fixed-session-storage-for-new-writes).

```bash
git clone --branch v6.0.0-beta.1 https://github.com/Bazza1982/HASHI.git
cd HASHI
python --version
```

Verify the exact version above before continuing. Use `python3.12` or
the Windows `py -3.12` launcher instead if needed, after verifying its exact
patch version.

The v6 Beta uses the same canonical preparation as npm. Install
Node.js 18+ as well, keep the approved Python available, and run from the clean
committed repository root:

```bash
node postinstall.js
```

Preparation creates fresh versioned runtimes outside the program, including
separate privacy and speech helpers. It does not start Core or migrate an
existing instance. Do not install application dependencies into a running
interpreter or reuse an old coupled environment as Core. Windows and native
Linux qualification are required; macOS acceptance remains a separate gate.

The optional Level 2 detector is prepared independently. It is never enabled
automatically; a failed preparation leaves Level 2 unavailable. Explicit
media opt-outs are reported as partial installations, not complete readiness.

Open the connection setup through the qualified Functions launcher from the
repository root:

```bash
node cli.js onboard
```

Choose a detected CLI engine or a HERV3 Model Provider, enter any required
credentials in the masked local page, and confirm the minimal connection
check. Telegram is optional. After setup, launch with the platform helper
below. The launcher resolves the installer-owned role pair; direct startup
must use that qualified Core interpreter with -I -B, not the Functions Python.

This runs the checked-out source. A GitHub source archive uses the same setup
steps after extraction; it is not a portable installation bundle.

## Windows

### Prerequisites
- Windows 10/11
- CPython 3.12.13 for `v6.0.0-beta.1` or 3.12.16 for `main`
- Node.js + npm for the supported source/npm environment preparation or
  Nagare visual editor development; a prepared Core process does not itself
  require Node.js unless a selected engine or tool does

### Install
Follow [Source install](#source-install) or the explicit npm version path.

For a self-contained Windows handoff, use the allowlisted Portable Windows
builder described in the [Portable Windows guide](https://github.com/Bazza1982/HASHI/blob/main/packaging/portable_windows/README.md).
The resulting USB is verified installation media; HASHI runs from the local
copy installed on the recipient PC. Core and Functions stay in separate
qualified runtimes. Lossless transfer payloads preserve all runtime and speech
files; the installer verifies and expands them before final-path qualification.
The destination needs space for the expanded copy, staging and complete rollback
version, beyond the transfer image's capacity. No active interpreter is patched.

The Portable Windows image has a strict 957 MB capacity and does not contain
the Level 2 detector packages or model. After installation on the PC, run
`Enable_Privacy_Level2_On_This_PC.bat` **from the local copy** as administrator
with network access. It installs the isolated detector under local instance
data and checks it. A failed or skipped setup leaves `/privacy 2` unavailable.

### Run
- Preferred: use the unified launcher `bin/bridge-u.bat`.
- HASHI exposes its Python Backend API on the configured `workbench_port`.
  Workbench v2 is installed separately; the launcher does not open it.

### Optional WSL login task

For a source checkout that runs inside WSL but should start at Windows
interactive logon, use the versioned platform installer from an elevated
Windows PowerShell 5.1 prompt:

```powershell
.\packaging\windows\install-wsl-hashi-user-runtime.ps1 `
    -InstanceId research `
    -Distro Ubuntu-22.04 `
    -LinuxRoot /home/me/projects/hashi `
    -LinuxPython /home/me/projects/hashi/.venv/bin/python3 `
    -StartNow
```

The task is bound to the exact Windows identity and explicit WSL paths. Its
launcher keeps lifecycle, stdout, and stderr logs separate and treats the
native `wsl.exe` exit code—not the presence of stderr—as the process result.
Stop the exact instance before replacing an existing task. See the
[Windows deployment assets](../packaging/windows/README.md) for log locations,
transaction behavior, and verification boundaries.

### Windows System Service & Session 0 coordination

When HASHI runs as a **Windows System Service (`SYSTEM` in Session 0)**, Windows isolates Session 0 from interactive user sessions, per-user `HKCU` settings, and signed-in desktop applications. For deployments that need authorized coordination across `SYSTEM`, logged-on user accounts, and elevated local-administrator tasks (including guarded task/service restarts without exporting user credentials), see **[HASHI Sidecar](https://github.com/Bazza1982/Hashi-Sidecar)** — an optional, standalone native CLI backed by on-demand Windows Task Scheduler workers.

---

## macOS

> The source launchers target macOS 12+ on supported Python environments. The
> portable builder currently targets Apple Silicon only and has deterministic
> source-copy and asset-integrity contracts; each release still requires a
> real macOS smoke run before claiming platform qualification.

### Prerequisites
- macOS 12.0+ (Monterey) recommended
- A way to install the approved Python runtime (Homebrew is optional)

### Install
Follow [Source install](#source-install). Homebrew alone does not guarantee
the exact approved Python patch. Install Node.js/npm for the supported
source/npm environment preparation or work on the Nagare editor.

For an offline handoff image, start from a clean checkout on a connected Mac:

```bash
bash mac/prepare_usb.sh /Volumes/MyUSB
```

The builder copies committed files only, verifies the Apple Silicon CPython
archive by its pinned SHA-256 digest, and refuses to overwrite an existing
`/Volumes/MyUSB/HASHI` image. Intel Macs must use the source-install path: the
current locked dependency generation does not provide a complete Intel wheel
set, so the portable builder fails closed instead of compiling unreviewed
native dependencies.

---

## Linux (native) / WSL2

### Prerequisites
- Ubuntu 22.04+ recommended
- CPython 3.12.13 for `v6.0.0-beta.1` or 3.12.16 for `main`, with venv
- Node.js + npm for the supported source/npm environment preparation or
  Nagare editor work

Follow [Source install](#source-install) before launching.

### Run
- Preferred: `./bin/bridge-u.sh --resume-last`

---

## Python dependency profiles

For a normal local HASHI installation, use the canonical role preparation:

```bash
node postinstall.js
```

The Functions version authority is constraints/standard-py312.lock; installation
uses its derived constraints/functions-py312.hashes.lock. Core has a separate
empty application lock. Test/development environments are disposable tools,
not production Core or Functions environments.

`requirements.txt` is the human-maintained dependency input; launch and
deployment use the generated lock above. The standard profile includes the
core plus media handling, Hashi Remote, and the terminal UI. Test packages are
deliberately separate:

```bash
python -m pip install -r requirements-dev.txt
```

Every launcher checks the interpreter against `[tool.hashi.runtime]` before
importing HASHI. Linux/WSL uses a separate `.venv-wsl` when the checkout also
contains a native Windows `.venv`. Do not install or upgrade packages in a
running Core environment; rebuild the environment and perform a planned Core
migration instead.

HASHI sets `[tool.uv] managed = false` because the repository-local environment
may belong to a running Core. Run diagnostics with that environment's Python
directly. For disposable helpers, use `uv run --no-project` or an explicitly
isolated environment; project-aware `uv run`, `uv lock`, and `uv sync` must not
modify the runtime environment implicitly.

Minimal or specialised environments can install from `pyproject.toml` instead:

```bash
python -m pip install -e .
python -m pip install -e ".[media,remote]"
python -m pip install -e ".[browser,voice]"
python -m pip install -e ".[all]"
```

The last command installs every declared optional integration and can be very
large. See [Dependency profiles](DEPENDENCIES.md) before choosing it.

The npm installer prepares locked local transcription and TTS Function runtimes
by default, alongside the standard and privacy runtimes. The free TTS helper
contains Edge and Kokoro, caches every configured Kokoro voice, and verifies the
model before publishing `tts-active.json`. Installed Windows SAPI voices are
discovered separately at runtime. `hashi` passes only owned, version- and
lock-matched helpers to the selected instance. A failed speech dependency
preparation reports incomplete media capability and preserves the previous
helper selection. npm never installs speech packages into Core and does not
enable voice replies or select a user voice. `HASHI_POSTINSTALL_NO_TRANSCRIPTION=1`
and `HASHI_POSTINSTALL_NO_TTS=1` are explicit specialised-deployment opt-outs.

The native Windows and WSL user-runtime deployment templates also prepare and
check the selected instance's transcription and TTS sidecars before registering
its task. `-WhatIf` does not provision anything. The legacy-named
`-SkipTranscription` switch skips the full media sidecar step, including TTS,
and reports the missing local media capability. These are installation operations;
ordinary launch/reboot does not reinstall dependencies. A native import probe
qualifies dependencies only: the first actual transcription may still need the
configured Whisper model download and separate inference qualification.

These defaults cover npm and checkout user-runtime deployments. They do not
retroactively add speech dependencies to existing instances or certify
container images. The separately capacity-limited 957 MB Windows portable
artifact uses Edge, installed Windows SAPI voices and Piper, but intentionally
omits Kokoro/Torch under its own verified Edge-only lock.

Local voice transcription is the exception to in-process feature installation:
its native packages must not enter the Core environment. Provision and verify
the instance-owned helper instead:

```bash
python scripts/provision_transcription_runtime.py --bridge-home /path/to/instance
python scripts/provision_transcription_runtime.py --bridge-home /path/to/instance --check
```

The command uses `constraints/transcription-py312.lock`, creates a separate
runtime under the instance's `state/runtimes/transcription` directory, and
publishes `state/platform/transcription.json` only after native import and
version checks pass. Running the provisioner with the Core Python is safe; the
installation subprocess always targets the separate helper interpreter.

---

## Multi-instance ports

HASHI supports running multiple instances simultaneously.

- Each instance should have its own `bridge_home` directory.
- Each instance should use a unique `workbench_port`.

Managed creation allocates ports and stores them in instance configuration.
Use the selected instance's status/doctor output and configuration to discover
them. Older named-instance port examples are not defaults for new installs.

---

## Hashi Remote

Hashi Remote is included and enabled by default. On supported platforms HASHI
registers and enables its per-instance OS supervisor on first startup. If OS
supervision is unavailable, HASHI uses bundled child mode so Remote remains
available for the current session. `/remote on|off` remains the operator control.

### Shared token

Configure the same shared token on each trusted HASHI instance:

```bash
export HASHI_REMOTE_SHARED_TOKEN="<long random token>"
```

or add this key to each instance's `secrets.json`:

```json
{
  "hashi_remote_shared_token": "<long random token>"
}
```

Without a token, Remote starts in `discovery-only` mode. Peers can discover one
another, but trusted protocol messaging, full peer detail, file transfer, and
rescue controls are unavailable.

### Linux / WSL

```bash
bin/hashi-remote-ctl.sh enable
bin/hashi-remote-ctl.sh status
```

The helper derives a distinct unit name from each checkout's configured
`global.instance_id` (for example, `hashi-remote-hashi1.service`). This lets
multiple HASHI instances on the same Linux/WSL user session keep independent
Remote supervisors. Use `bin/hashi-remote-ctl.sh service-name` to print the
resolved unit name.

For manual development fallback:

```bash
python -m remote --hashi-root "$(pwd)" --no-tls --discovery lan
```

### Windows

```powershell
.\bin\hashi_remote_ctl.ps1 enable
.\bin\hashi_remote_ctl.ps1 status
.\bin\hashi_remote_ctl.ps1 doctor
```

`Hashi Remote` is installed as a Windows service
(`NT AUTHORITY\LocalService`, `Automatic`), so the supervisor starts at boot
and is reachable before anyone logs on. The account is the low-privilege service
account on purpose: peer terminal commands and the LAN control API inherit it,
while the instance-bound fixed tasks keep `RunLevel Highest` as the only
elevated path. One name still identifies each instance (for example
`HashiRemote-hashi1`); pass `-TaskName` only when an explicit override is
required.

`register`, `install`, and `enable` use the same migration when a matching
logon-triggered task exists. The task and its credential access are retained
until the new service passes instance-specific `/health` acceptance. During
acceptance the new service starts on `Manual`. On success it switches to
`Automatic` and the old task is retired. On failure the new service is stopped
and the old task is restarted. With a running Windows service, all three
commands keep it running through interpreter preflight, then require the new
service to pass `/health`. If registration or acceptance fails after cutover
begins, the controller restores the previous definition and start mode, starts
it, and checks that SCM reports it running. With neither a running service nor
a matching task, `register` and `install` prepare automatic startup. `enable`
also starts the service and waits for acceptance.

Registration is two-phase on purpose. The definition is created `Disabled` and
only switched to `Automatic` once the account, the crash-recovery policy and the
per-instance delegation have all been read back from the SCM. A rejected step
therefore cannot leave a bootable registration behind, and on a host that already
ran a supervisor the previous definition is restored instead of being lost.

Before stopping an existing supervisor, Windows checks the interpreter's effective
read and execute access using the `LocalService` service logon token and the
instance service SID. The check covers the launcher, virtual environment
configuration, base interpreter and runtime DLLs, including explicit deny
rules. On hosts such as EXAMPLE-LAN-PEER where the instance `.venv` uses a user-private
Python, pass the path to a machine-wide interpreter with Remote's installed
dependencies:

```powershell
.\bin\hashi_remote_ctl.ps1 enable -Python "C:\Program Files\Python312\python.exe"
```

A runtime under the instance home or program root can use the service SID's
inherited read and execute grant. The controller lists inaccessible paths and
leaves the previous supervisor running when the preflight fails.

The credential grant follows the switch. While the logon task is still the
fallback it keeps its own access to `secrets.json`, so a restarted task can still
read the shared token; once the service has passed `/health` and the task is
retired, that grant is withdrawn and the instance's service SID remains the only
runtime reader. A refused switch reports whether the restarted task answered
`/health` itself rather than claiming recovery from a process that came up broken.

The legacy supervised Windows logon task monitors its own instance's Core PID
through the existing Backend API health probe. After a confirmed Core
replacement, Remote lets any active rescue restart record its result before
closing its listener and withdrawing its runtime claim. The task runner starts
a fresh Remote child on the dedicated refresh exit code.
A temporary outage or hot Function reboot keeps the child running. An already
running task must load this version of the runner and Remote once before
automatic refresh takes effect.

Every instance delegates its fixed tasks to its own service SID
(`NT SERVICE\HashiRemote-<instance-slug>`), never to the shared
`NT AUTHORITY\LocalService` account: several instances on one host run under the
same account, so only the service SID can express "this supervisor may start this
instance's restart task". Check it with:

```powershell
sc.exe showsid HashiRemote-<instance-slug>
sc.exe qsidtype HashiRemote-<instance-slug>   # SERVICE_SID_TYPE: UNRESTRICTED
```

Registration grants that SID the runtime scope it actually uses and nothing
more: read + execute on the instance home and code root, `Modify` on `state\`
and `logs\`, and `FullControl` on `secrets.json` (the shared account SID keeps
no credential grant). The instance root itself stays read-only for the service,
so the account cannot delete `agents.json` or `config.yaml`; `instances.json`
therefore keeps being written by the instance owner, and the supervisor logs one
informational line while `state\remote_live_endpoints.json` stays the live
cache. Re-registration replaces those ACEs instead of stacking them.

Verify a migration from the old logon task:

```powershell
Get-Service HashiRemote-<instance-slug> | Select-Object Status,StartType
(Get-CimInstance Win32_Service -Filter "Name='HashiRemote-<instance-slug>'").StartName
Get-ScheduledTask -TaskName HashiRemote-<instance-slug> -ErrorAction SilentlyContinue
```

The service must be `Running`/`Automatic` and the task lookup must return
nothing. Creating a service requires an elevated shell.

Keep the default `security.max_terminal_level: "L2_WRITE"`. The authenticated
fixed start/restart/reboot endpoints are installed with normal lifecycle
support; they require no extra feature enablement. Windows setup verifies the
exact-instance restart and runtime tasks while the network Remote stays
Limited. Split installations pass `-HashiRoot <private-home>` and
`-CodeRoot <program-root>`. Existing credentials and task principals are retained.

New personal installations prepare separate private Remote and local API keys.
The API gateway and authenticated desktop interface are available by default.
An explicit owner opt-out remains effective. See
[default function readiness](DEFAULT_FUNCTION_READINESS.md).

### Opt out

Existing installs can opt out of default-on Remote:

```yaml
lifecycle:
  remote_enabled: false
```

Operators can also run `/remote off`, which writes
`state/remote_disabled.json` under the configured Remote lifecycle root and prevents supervised restart until
`/remote on` clears it.

---

## Nagare Core (Developer Install)

Use this path when working on the extracted workflow engine directly.

### Python package

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e ".[test]"
```

### Smoke verification

```bash
python -m nagare.cli --help
python -m nagare.cli run tests/fixtures/smoke_test.yaml --yes --silent --smoke-handler
```

The `--smoke-handler` flag is for packaging and CI validation. It avoids external model CLIs and writes deterministic artifacts locally.
The separately selected Nagare contract gate is documented in the
[Nagare release checklist](https://github.com/Bazza1982/HASHI/blob/main/docs/NAGARE_RELEASE_CHECKLIST.md);
the repository's entire contract directory is not a Nagare-only smoke test.
Run state defaults to `flow/runs/` below the current directory. Pass
`--runs-root <directory>` to relocate it. Pass `--repo-root <directory>` when
relative `agent_md` paths should resolve against a different trusted checkout.

## nagare-viz

```bash
cd nagare-viz
npm ci
npm run build
```

The current release gate for `nagare-viz` is a clean production build.

## Terminal and local connection

Run `hashi help`, `hashi help tui` or `hashi help instance create` for syntax.
Use `hashi status --all`, `hashi status --check`, `hashi doctor`,
`hashi logs --lines 100`, and `hashi version` for inspection. `hashi tui
--attach-only` connects without starting or creating an instance. `start` and
`stop` accept `--timeout 1..300`; a timeout never force-kills a process.
`hashi instance default` reads the current default; `hashi instance unbind`
removes only the current directory binding. Completion scripts are printed by
`hashi completion powershell|bash|zsh|fish` and are not installed automatically. Completions query the command parser for the current subcommand, option and value; they do not offer unrelated destructive flags.

For first connection, interactive `hashi` asks for one detected CLI or one API
provider. Confirm a minimal adapter call, then enter Hashiko's TUI conversation.
API credentials use masked local input and configure HERV3 internally.
`/connect` opens the same local repair page when a model is unavailable.
Telegram can be skipped; its optional local page requires a Bot Token and your
numeric user ID. Do not paste credentials into ordinary chat.

Before replacing a legacy npm 1.0.1 entry, back up the installed program and
verify where its instance data resides. Installation, stopped-instance program
adoption, and actual running generations remain separate. Replacing the npm
entry does not authorize stopping or migrating a live instance.
