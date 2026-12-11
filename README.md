# HASHI

**Your agents. Your context. Your choice of engine.**

HASHI is an open-source, local-first platform for persistent AI agents.
Bring identity, memory, tools, conversations, and workflows together on
infrastructure you control. Work through a terminal, Telegram, WhatsApp, or
an authenticated client API.

Use HASHI's native **HERV3** engine or connect engines such as Claude Code,
Codex CLI, Antigravity CLI, Grok CLI, and DeepSeek Harness (DSH). HERV3 keeps a
single durable Engine Session while the selected model reasons, uses tools,
adapts, and verifies in a continuous loop.

[Get started](docs/INSTALL.md) · [User guide](docs/USER_GUIDE.md) ·
[Integrations](docs/INTEGRATIONS.md) ·
[Recent changes](CHANGELOG.md#unreleased) · [Retired features](docs/MIGRATION_AND_RETIREMENTS.md) ·
[Documentation](https://github.com/Bazza1982/HASHI/blob/main/docs/README.md) ·
[Changelog](https://github.com/Bazza1982/HASHI/blob/main/CHANGELOG.md)

## HASHI Suite

**An open-source ecosystem for human–AI collaboration.**

HASHI Suite brings together four independently maintained projects. People and
AI agents can work in a shared environment while retaining control over their
own tools, data and infrastructure.

| Project | Role | Licence |
| --- | --- | --- |
| [HASHI](https://github.com/Bazza1982/HASHI) | Agent runtime and orchestration. Start here to run agents, connect engines, and manage workflows. | MIT |
| [HASHI Workbench](https://github.com/Bazza1982/hashi-workbench) | Human–AI workspace for working with and managing HASHI agents. | AGPL-3.0-only, with optional commercial licensing |
| [HASHI Whiteboard](https://github.com/Bazza1982/Hashi_whiteboard) | Human–AI team coordination for shared tasks, ownership, and handoffs. | MIT |
| [HASHI Agent Presence](https://github.com/Bazza1982/hashi-agent-presence) | Local desktop experience with optional character packs. | MIT for software code. Barry Li's included character packs have their own asset scope in that repository. |

Each project maintains its own installation instructions and release status.
Hub, SOK, and Compute are separate closed-source products.

Contributions, reproducible bug reports and documentation improvements are
welcome through the relevant project's GitHub Issues and pull requests.

## Why HASHI

- **Agents with continuity.** Keep each agent's persona, context, memory, and
  project access together across tasks. Inspect work and recovery records.
- **A choice of engines and models.** Use CLI engines with their own local
  authentication, or configure model providers inside HERV3.
- **Work that extends beyond a reply.** Give agents tools, schedule recurring
  work, track background processes, and coordinate multi-agent workflows.
- **Several ways to stay connected.** Use the built-in terminal UI and messaging
  connectors, or build a client on HASHI's Backend and Persistent Session APIs.
- **Control over deployment and credentials.** Self-host the runtime and keep
  local configuration under your control. External providers and messaging
  services still receive the data needed for the requests you send them.

## What You Can Do

| Task | HASHI capabilities |
|---|---|
| Research and writing | Project Workzones, memory, skills, file and browser tools |
| Coding and local automation | CLI engines or HERV3, scoped tools, background jobs, logs |
| Repeatable multi-step work | [HAL event automation](docs/HAL_RUNTIME_v0.1.md), Nagare workflows, scheduled jobs |
| Long-running coordination | Superloop taskboards, explicit waits, HChat across trusted instances |
| Client integrations | Authenticated Backend APIs and an optional model API Gateway |
| Interactive explanations | [Blackboard](docs/HASHI_BLACKBOARD_V1.md) lets an Agent hand off an interactive board to a compatible Workbench. |
| Pair and manage instances | Optional [Supervision](docs/HASHI_SUPERVISION_M1.md) separates administration, control and reporting. See [report visibility](docs/HASHI_SUPERVISION_M3.md) for what leaves a managed instance. |

Capabilities depend on the selected engine, permissions, installed extras,
and connected services. See the [integration guide](docs/INTEGRATIONS.md).

## Why version 6

v6 restores startup availability while preserving v5's separation of Core and
Functions. Deep byte verification remains an installation, adoption and audit
operation; routine Core and Worker startup now uses a bounded admission
contract. Ordinary backed `__pycache__/*.pyc` extras no longer invalidate an
otherwise qualified installation, and connector failure is local. See
[the v6 recovery notes](docs/RELEASE_NOTES_v6.0.0-alpha.1.md).

## Project Status

The development source is **v6.0.0-beta.1** (Python **6.0.0b1**).
The local-first runtime is in Beta, and team and enterprise features are in
Alpha. For available GitHub releases, npm versions, and installers, see the
[release and distribution guide](docs/RELEASES.md).

| Area | Current boundary |
|---|---|
| Personal/local use | Primary development path; v6 Beta source for broader validation |
| HERV3 | Native Python engine with one model/tool loop, durable sessions, optional Strategy Cards and Habits. Configured providers include [Hashi Local Inference](docs/HLI_PROVIDER.md) via Hashi Compute. |
| Team/enterprise governance | Alpha profiles, policy, approvals, audit, and deployment artifacts; production deployment validation remains pending |
| Frontends | Built-in TUI, Telegram, WhatsApp, and client APIs; the independently maintained Workbench v2 is an external client, not bundled with HASHI |
| Platform evidence | Windows-native and WSL/Linux deployment templates are included; macOS releases still need platform acceptance |
| Shared demo | A restricted Demo Connector supports simple operator-hosted online demos; public hosting and capacity validation remain operator gates |
| Portable Windows | A verified USB installation bundle can carry HASHI to a new Windows PC and install it locally with its private runtime |
| Device/browser control | Requires the relevant worker, browser, permissions, and per-platform validation |

See the [v6 Beta notes](docs/RELEASE_NOTES_v6.0.0-beta.1.md)
and [changes on main](CHANGELOG.md#unreleased). The
[migration and retirements guide](docs/MIGRATION_AND_RETIREMENTS.md) explains
which old commands and routes were removed and what existing installations
should check before switching.

## Installation

Start with the [installation guide](docs/INSTALL.md), which covers source
installs, npm, named instances, and portable distributions.

The npm package is **hashi-bridge** and the command is **hashi**. The package
named **hashi** belongs to another project. Inspect published versions first:

~~~bash
npm view hashi-bridge dist-tags --json
npm view hashi-bridge versions --json
~~~

Choose an actually published version using the guide. An unqualified npm
install uses its registry's latest tag, which may still point to a legacy
release until a matching candidate package is actually published.

Source and npm preparation require the approved **CPython 3.12.13** runtime,
Node.js and npm. The supported preparation creates separate qualified Core and
Functions environments with locked dependencies; the npm tarball does not
bundle a base Python interpreter.
CLI engines, API credentials, and optional tool dependencies are configured
separately. Telegram is optional.

Portable distributions have their own bundled capability profiles. The
[Portable Windows builder](https://github.com/Bazza1982/HASHI/blob/main/packaging/portable_windows/README.md)
creates verified USB installation media for quickly installing HASHI and its
private runtime on another Windows PC. The separate
[Windows trial starter](packaging/trial_starter/README.md) is an online
bootstrap that requires prepared trial configuration and pinned download
assets. Its presence in source does not mean a trial installer is published. HASHI runs from the verified local
installation; an npm tarball alone is not a self-contained offline installer.

## Quick start

1. Follow the [first-run instructions](docs/INSTALL.md) for your platform. For
   this Beta source tree, follow the [source install](docs/INSTALL.md#source-install).
2. Set up an instance and configure a supported engine or model provider. Keep
   credentials in local configuration. See [Configuration](docs/CONFIGURATION.md).
3. Start the configured instance and open the terminal UI.

   ```bash
   hashi start
   hashi tui
   ```

4. Select an agent and send a short prompt. Run `hashi status` if the instance
   does not appear. For a graphical workspace, follow the separate installation
   instructions in [HASHI Workbench](https://github.com/Bazza1982/hashi-workbench).

## Using HASHI

After setup, choose an agent and give it a task. Add the relevant project
Workzone, then use the live command help for the options available on your
instance.

- [Everyday usage](docs/USER_GUIDE.md): sessions, task controls, memory, skills,
  jobs, voice, and TUI operation.
- [Configuration](docs/CONFIGURATION.md): instance data, credentials, model
  opt-ins, permissions, and local extensions.
- [Integrations](docs/INTEGRATIONS.md): engines, messaging, APIs, browser/device
  tools, and Remote.
- [Shadow inbox](docs/SHADOW_INBOX.md): connect an external coding agent through
  a local inbox without HASHI running the agent's model.
- [HAL automation](docs/HAL_RUNTIME_v0.1.md): author a Canvas rule in Workbench,
  send prompts to trusted peers, or trigger from supported Whiteboard stage transitions.
- [Instance backup and restore](docs/HASHIBACKUP.md): use `/hashibackup` to
  package Agent settings and memory. It does not include credentials or chat
  transcripts and is not a full instance backup. The optional ZIP password
  is not strong encryption.
- [Troubleshooting](docs/TROUBLESHOOTING.md): installation, connection, logs,
  and recovery.

## Architecture

HASHI has four functional owners:

| Owner | Responsibility |
|---|---|
| PCM — Persona, Context, Memory | Assemble and project an agent's context and memory |
| PAO — Provider-Agnostic Orchestration | Agents, conversations, runs, engine selection, tools, jobs, and coordination |
| HERV3 — HASHI Engine Runtime | Durable Engine Sessions, one model/tool loop, Model Provider selection, optional Strategy Cards and Habits |
| Frontend Connectors | User-facing channels and client protocols |

These owners are separate from the engineering layers: Core, Functions,
Platform Configuration, and Instance Configuration. Normal product behavior
lives in replaceable Functions and configuration. See
[ARCHITECTURE.md](https://github.com/Bazza1982/HASHI/blob/main/ARCHITECTURE.md)
for authority and session boundaries.

## Privacy and Deployment

Credentials and authoritative HASHI state are stored locally by default.
That does not make remote inference or messaging offline: review each
provider's data handling and your agent's tool permissions.

The opt-in [Level 2 privacy trial](docs/USER_GUIDE.md#privacy-levels-and-level-2-trial)
uses a replaceable local detector to mask PII it finds before qualified HERV3
DeepSeek requests. It cannot detect every sensitive value, especially in
non-English text. Level 2 is limited to that Engine and Model Provider and
requires explicit risk acceptance; installing the detector does not enable it.

The authenticated Backend API and the optional OpenAI-compatible API Gateway
are different services. The Gateway does **not** enforce caller authentication;
keep it private. Its model/tool compatibility is described in the
[API guide](https://github.com/Bazza1982/HASHI/blob/main/docs/API_GUIDE.md).

Back up instance data before upgrades. Tools can modify real files and invoke
external services. Enterprise features remain Alpha and do not imply a
security certification or general production readiness.

## Name and Credits

HASHI (橋) means **bridge** in Japanese.

Conceived and directed by [Barry Li](https://barryli.phd), HASHI grew through
AI-assisted development and cross-model review under human architectural and
operational direction.

[OpenClaw](https://github.com/openclaw/openclaw), Peter Steinberger, and its
contributors provided important early inspiration. HASHI now has its own
orchestration and native HERV3 runtime; the earlier Claw-derived HER v1 and staged HERV2 workflow are retired.
Legacy identifiers can still appear in existing data or compatibility entry
points. See [migration and retirements](docs/MIGRATION_AND_RETIREMENTS.md).

## Contributing and Support

See [CONTRIBUTING.md](https://github.com/Bazza1982/HASHI/blob/main/CONTRIBUTING.md)
and the [roadmap](https://github.com/Bazza1982/HASHI/blob/main/docs/ROADMAP.md).
Changes run the checks their affected area calls for: the
[testing policy](docs/TESTING_POLICY.md) says how to pick that scope, and the
[CI policy](.github/CI_POLICY.md) explains which suites run where. Documentation-only
changes need static checks; a complete CI run is scheduled separately and is not
a daily pull-request step.
[GitHub Issues](https://github.com/Bazza1982/HASHI/issues) is the current public
support and feedback channel. Include versions, reproduction steps, and
redacted logs with bug reports. Report suspected vulnerabilities privately
using the [security policy](SECURITY.md).

HASHI is released under the [MIT License](LICENSE). See
[third-party notices](THIRD_PARTY_NOTICES.md) for bundled components.
