# HASHI Troubleshooting

[Install](INSTALL.md) · [User guide](USER_GUIDE.md) ·
[Configuration](CONFIGURATION.md) · [Releases](RELEASES.md)

## Identify what is installed

For the current npm command surface:

~~~bash
hashi version
hashi help
hashi status --all
hashi doctor
hashi logs --lines 100
~~~

If help does not list these commands, first inspect the installed package:

~~~bash
npm list --global hashi-bridge --depth=0
npm view hashi-bridge dist-tags --json
~~~

A legacy npm install can coexist with a newer Git checkout. Updating source
files does not replace the global command, and replacing the global command
does not prove an existing running instance adopted it.

On Windows use Get-Command hashi -All in PowerShell or where hashi in CMD.
On Linux/macOS/WSL use command -v hashi. Keep native Windows and WSL
installations in their intended OS environment.

### Remote LAN diagnostics

`hashi doctor` reports Remote configuration validity separately from endpoint
reachability. Correct an invalid `remote/config.yaml` port even when the probe
can reach an endpoint selected by fallback. On Windows, an Allow rule by itself
reports no rule conflict. A matching Block with an unreadable firewall profile
or protocol is a possible conflict. A confirmed Block requires a readable scope.

## Runtime setup is incomplete

The current runtime requires the approved CPython patch and locked dependency
set. A successful npm download is not sufficient if post-install reported
incomplete runtime setup.

From a source checkout, use the approved interpreter to inspect the contract:

~~~bash
python --version
python scripts/check_runtime_contract.py --json
~~~

Follow the reported missing/runtime mismatch details. Prepare an environment
for the intended program version; do not upgrade dependencies underneath a
running Core. See [dependency profiles](DEPENDENCIES.md).

### The TUI still starts when this check fails

The TUI is the rescue hatch, so `windows\start_tui.bat`,
`windows\TUI_onboarding.bat`, `mac/start_tui.command` and
`mac/tui_onboarding.command` no longer refuse to start when this contract
fails. A failing contract is reported as a notice line, inside the TUI, and by
`/doctor`; it never means "the TUI is broken". The launchers pick the first
interpreter that can import the three TUI packages (`textual`, `rich`,
`aiohttp`) in this order: installer Functions runtime, `\python`, `.venv`,
`python` on `PATH`.

If no interpreter has those three packages, the launchers still start
`tui.py`, which falls back to a standard-library rescue shell:

~~~bash
python tui.py --rescue
~~~

Inside the shell and inside a working TUI:

- `/doctor` - local checks: interpreter, TUI packages, server dependency
  contract, `agents.json` and `secrets.json` parse errors, workbench port,
  loopback `/api/health`, newest launcher log;
- `/logs [n]` - tail of the newest launcher and bridge logs;
- in the rescue shell only: `/start` launches the Core bridge and waits for
  `/api/health`, `/setup` prints the offline configuration steps.

`tests/test_tui_minimal_import_boundary.py` enforces the underlying rule: the
TUI must never import Playwright, `telegram`, `cryptography`, `httpx` or the
other server packages.

## Engine or provider cannot connect

Use /connect in the local TUI, or hashi onboard. Choose an installed CLI or
configure a HERV3 provider in the masked local page. Confirm the chosen
provider's minimal connection check before expecting model tasks to work.

For CLI engines, verify the executable and authentication from the same OS
and user environment as HASHI. For API providers, check the configured
endpoint, credential reference, and model permission. Credentials entered
into ordinary chat do not configure a connection.

## Privacy Level 2 cannot activate or blocks a request

Open `/privacy` to check the effective level. Level 2 requires HERV3 with its
qualified official DeepSeek Model Provider, an available local detector, and
explicit acceptance of the displayed risk. Other Engines and Model Providers
are unavailable at this level; an incompatible selection is refused.

For a source installation, run
`python scripts/provision_privacy_runtime.py --check` from the source root
using its approved Python. If it fails, follow
the [installation steps](INSTALL.md) to prepare the separate detector. For npm,
check the post-install result; for Portable Windows, run its on-target Level 2
installer after copying HASHI to the local PC. Installation does not turn
Level 2 on automatically. A new source version does not prove a running Agent
has adopted it.

A detector failure, unsupported media, or uninspectable input blocks outbound
transport rather than sending it unfiltered. If an example slips through the
detector, that is a known limitation of Level 2, especially for non-English
text. Use fabricated examples when reporting misses. If that residual risk is
unacceptable, do not process sensitive content with an online model.

## Telegram does not respond

Check the configured agent's telegram_token_key and corresponding private
secret, the authorized numeric user ID, and whether the agent is enabled.
Inspect `/telegram global` for instance mirror or safety-silence state.
[Telegram controls](TELEGRAM_NOTIFICATION_MODES.md) explains which settings
leave direct conversation available and how to restore it. To remove an invalid
per-Agent Bot Token, use the disconnect action; credential removal does not
require the token to validate.
Each polling Bot Token should be used by only one running poller.
Telegram is optional; a skipped Telegram connection does not prevent local
TUI use once an engine is connected.

## An instance is already running or a port is occupied

Use status/doctor to identify the selected instance, its configured home,
and live process. Multiple instances may run on one machine, but each needs
its own identity/data scope and non-conflicting ports.

Do not infer ownership from a directory name, delete a live lock file, or
kill every Python/HASHI process. A duplicate launch of the same instance and
a different process occupying its port are different problems.

## A task is stalled

Use /status and the relevant /queue or /bg status view. /stop cancels work;
/steer changes direction; /resend repeats prior output; /retry executes the
last retryable request again. Review possible side effects before retrying
a task that may already have changed files or external state.

A restart is an operational action, not a diagnostic prerequisite. Function
adoption, shared replacement, and Core migration have different scopes.

## A Remote peer appears offline

Check Remote health, its configured port, the peer handshake, and the
capability required for the operation. Discovery-only is not a completed
trusted connection. An available Remote peer does not imply that its Backend
API, agents, or browser workers are ready.

Use [`/remote token verify`](HASHI_REMOTE_SHARED_TOKEN.md) on the intended
instance. In Workbench, Remote Diagnostics can check a saved failed or offline
target independently of the selected Chat backend. Separate a network or
gateway failure from an authentication rejection.

See [Remote setup](INSTALL.md#hashi-remote) and
[TUI switching](https://github.com/Bazza1982/HASHI/blob/main/docs/TUI_INSTANCE_SWITCHING.md).

## Exchange WebSocket upgrade returns HTTP 502

Check the Exchange connector log and its configured origin at the failure
time. If the connector reports a refused connection, confirm the Exchange
service is running and listening on the configured host and port, then check
the origin health endpoint. A working tunnel does not establish that its
origin is healthy. Exchange has its own service and deployment lifecycle.
See [Exchange integration](HASHI_EXCHANGE_INTEGRATION.md).

## The Gateway reports a retired default model

After an update, a saved default may refer to the removed `xai-api` backend.
Open `/api` to see the saved default and choose an available one. An API client
can also specify a model currently listed by `GET /v1/models`. See
[migration and retirements](MIGRATION_AND_RETIREMENTS.md) for affected routes.

## Logs and bug reports

hashi logs reads the selected instance's runtime logs. Source instances
normally keep logs under their configured bridge home. Gateway transport
and observability logs can contain request/response material; review and
redact them before sharing.

Report issues at [GitHub Issues](https://github.com/Bazza1982/HASHI/issues).
Include the program/package version, installation method, OS, Python version,
selected engine/model, reproduction steps, and relevant redacted errors.
Never attach secrets.json, OAuth profiles, Bot Tokens, or full private
conversation/workspace dumps.
