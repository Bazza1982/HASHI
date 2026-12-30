# HASHI User Guide

[Install](INSTALL.md) · [Configuration](CONFIGURATION.md) ·
[Integrations](INTEGRATIONS.md) · [Troubleshooting](TROUBLESHOOTING.md) ·
[Retired features and migration](MIGRATION_AND_RETIREMENTS.md) ·
[Recent changes](../CHANGELOG.md#unreleased)

This guide covers everyday operation of the current source candidate.
Installed releases can expose a different command set. Use the live /help
menu and terminal hashi help for the available commands and options.

## Start a conversation

After connecting an engine or model provider during onboarding, choose an
agent in the TUI and describe the task. Use /connect in the local TUI to
repair a connection without sending credentials through model chat.
Telegram is optional.

An agent has its own identity, memory, permissions, and workspace. A
conversation has its own session and execution history. Switching an engine
does not make all engines share one native conversation thread.

### Warm up local models

`/localmodelwarmup status` shows the instance setting and eligible local HLI
targets. Warm-up is off by default. `/localmodelwarmup on` schedules a
background warm-up and enables it for subsequent instance starts;
`/localmodelwarmup off` disables it. Only active local HLI targets are warmed,
not standby models or remote providers. Named HLI Providers are skipped if
their endpoint cannot be resolved or conflicts with the inference endpoint.
See [HERV3 Provider administration](API_GUIDE.md#herv3-provider-administration).

### When a provider connection drops

On current main, network auto-resume is enabled by default. After an eligible
provider connection or timeout failure ends a turn, HASHI checks the provider
starting after five minutes, backing off on repeated failures. The check makes
an HTTP request without sending credentials, conversation text, or a model
request. A response below HTTP 500 shows the connection is back; it does not
prove that authentication or inference will succeed.

When the check succeeds, HASHI gives the Agent one prompt in the affected
session to inspect what already happened and decide whether to continue.
It does not replay your original message. A new message, `/stop`, `/new`
or `/clear` cancels the pending recovery; restarting HASHI also clears it.
Authentication, quota and invalid-request errors do not start this recovery.
Set `global.network_auto_resume` to `false` in the instance configuration to
turn it off.

## Commands and task control

| Intent | Entry point | Effect |
|---|---|---|
| Inspect the agent | /status | Show the selected engine/model and current state |
| Discover commands | /help | Show the current registered command surface |
| Cancel work | /stop | Cancel the active request |
| Change direction | /steer | Add a course correction to active work |
| Restore task focus | /focus | Refocus work on the original request |
| Withdraw queued work | /recall or /queue | Inspect or remove waiting requests |
| Send a message later | /delay | Persist a delayed message for the normal queue |
| Start a conversation | /new [title] | Create/select a new HASHI conversation session; an optional multi-word title is retained |
| Replay a delivered result | /resend | Repeat output without new model work |
| Retry a request | /retry | Reset the execution context and rerun the last retryable prompt |

On current main, use `/steer <direction>` to send a course correction without
starting the task from scratch. Multi-line directions are supported up to
65,536 characters. A Workbench message can include a screenshot or file with
`/steer <direction>`, or use bare `/steer` with an attachment. An empty `/steer`
without attachments shows usage. A live Codex App Server turn can continue in
place for text-only steer; other busy turns (including a steer with an
attachment) use a linked successor. When idle, steer submits a new request.
See [typed steer behavior](STEER_COMMAND.md) for details.

Menus provide exact syntax, scope, and confirmation where needed. In an
authenticated Workbench connection, ordinary menus such as `/help` and `/status`
do not require a configured Telegram owner. Existing command permissions and
configured-owner restrictions still apply. See
[task control](https://github.com/Bazza1982/HASHI/blob/main/docs/FOCUS_RECALL_COMMANDS.md),
[delayed messages](https://github.com/Bazza1982/HASHI/blob/main/docs/DELAY_COMMAND.md),
and [recovery commands](https://github.com/Bazza1982/HASHI/blob/main/docs/RETRY_RESEND_COMMANDS.md)
for persistence and failure behavior.

For owner-only Call, live-voice and Translate timing controls, see
[Runtime settings](CONFIGURATION.md#runtime-settings). These settings do not
require a HASHI restart.

## Projects and Workzones

Use /workzone to attach projects to the current agent. The same revisioned
Workzone set remains active across /new, /use, /fresh, and /archive. Backends
and HASHI tools receive the exact enabled roots frozen when each request is
accepted. Attaching several projects does not implicitly authorize their
common parent directory.

The agent's own workspace contains identity and continuity data; a project
Workzone is where the requested project work belongs. Available filesystem
actions also depend on engine and tool permissions.

A Workzone that is not reachable right now - a stopped WSL distribution, an
offline network share - is kept in the configuration but treated as unavailable.
The Agent still starts in its own workspace, and the zone applies again once the
path is reachable.

Use `/workzone copy <agent> [slot]` to send configuration to a sibling Agent
or `/workzone import <agent> [slot]` to pull it. The transfer stays within the
current instance. Omit the slot to transfer all configured entries. The
target keeps occupied slots, uses the next free slot where possible, skips
duplicates, and reports entries that could not be copied. `/workzone clear`
clears this Agent's slot configuration. It does not remove directories or
files. A stopped target adopts the changes at its next start.

## Engines, models, and working modes

/mode selects Fixed or Flex. Fixed is the default for session-capable engines
and preserves their native session continuity. /backend is available directly
in both modes. A successful selection saves Fixed for a session-capable target
and Flex for a stateless target; failure preserves the old selection and mode.

Within HERV3, /provider selects a Model Provider and /model selects one of that
Provider's configured models. Its durable Engine Session remains bound to the
HASHI conversation. Changing a HER Model Provider is distinct from selecting
another top-level Engine.

DeepSeek Harness (`dsh-cli`, shown as **DSH**) is a separate locally installed
CLI engine with its own sessions. Hashi Local Inference (HLI) is a HERV3 Model
Provider that uses a configured Hashi Compute endpoint. See
[engine setup](INTEGRATIONS.md#engines-and-model-providers) and
[HLI configuration](HLI_PROVIDER.md).

For HERV3, /effort selects only a reasoning level supported by the current
Provider/model. It never selects Direct, Strategic, Planned, or another HASHI
workflow. HERV3 uses one continuous model/tool loop; Triage, Strategy,
Planning, Replanning, Review, and stage-based Finalisation routing are removed.
The live menus derive choices from configuration and capabilities; this guide
does not maintain a second model/effort catalogue.

See [working modes](https://github.com/Bazza1982/HASHI/blob/main/docs/FIXED_FLEX_WORKING_MODES.md)
and the [HERV3 upgrade](https://github.com/Bazza1982/HASHI/blob/main/docs/HERV3_UPGRADE.md).

## Privacy levels and Level 2 trial

`/privacy` shows the current level. Level 0 turns the privacy filter off;
Level 1 is the default and trusts the selected provider without a local PII
filter. Level 2 runs a replaceable local PII detector before a qualified
online-model request. Levels 3–5 are planned and cannot be selected yet.

This Level 2 trial works only with HERV3 and its qualified official DeepSeek
Model Provider. Other Engines and Model Providers, and unsupported media are
unavailable while Level 2 is active. Select HERV3 and
DeepSeek first, then open `/privacy 2` and accept the displayed residual risk.
Activation checks that the local detector is ready and saves the setting for
the Agent. Lowering the level requires separate confirmation.

The detector masks PII it finds in text sent to DeepSeek, including text from
tools, with typed placeholders. Masking is neither encryption nor a guarantee
of anonymity. The current Presidio/spaCy detector uses an English model; it
can miss sensitive values, especially in non-English text. Future local
detectors can replace it, but this level cannot promise 100% detection. Choose
Level 2 only if you accept that risk. For stronger protection, wait for a
future level or avoid processing sensitive information with online AI.
Detector failure and unsupported input block the request rather than sending
it without filtering.

See [Level 2 setup](INSTALL.md), [configuration](CONFIGURATION.md#privacy-configuration),
and the [trial decision](HASHI_HERV3_PRIVACY_PILOT_2026-10-02.md).

## Memory and instructions

/memory controls memory injection. Memory+ is an independent optional
continuity layer; /notepad shows its current work card and archived pointers.
/handoff restores recent completed exchanges for explicit context recovery.

`/memory on` enables both recent-turn and saved-memory injection; `/memory
pause` disables both. `/memory search on|off` changes only saved-memory search.
The two choices persist independently and are reapplied by every Session
command instead of being reset by a conversation change.

On HERV3, /fresh creates a durable context boundary for Session history while
preserving underlying records and files. It retains the user's two memory
injection choices rather than silently enabling them. Saved-memory search is
on by default for an unconfigured workspace. An explicit `/memory search off`
remains in effect. Recall supports Chinese, Japanese and Korean text.

Use /sys for Agent-local instructions. Instance-global slots apply across
agents in that instance and show confirmation for broad changes. A running
request is not rewritten by changing a slot. `/sys copy <agent> [slot]` and
`/sys import <agent> [slot]` transfer only Agent-local slots within the same
instance, using the same free-slot and duplicate rules as Workzone.
`/sys clear` clears this Agent's local slots. These three actions leave
instance-global instructions and files untouched.

HER Habit–Meditation is optional, disabled by default, and owned by HERV3.
The /habit menu controls agent-local learned advice. It is separate from
ordinary skills and memory consolidation; it is not a guarantee that an agent
improves after every task. Optional Strategy Cards are likewise retained as
advice; neither feature recreates the retired staged routing pipeline.

See [PCM](https://github.com/Bazza1982/HASHI/blob/main/docs/HASHI_PCM_SYSTEM_DESIGN.md),
[Memory+](https://github.com/Bazza1982/HASHI/blob/main/docs/MEMORY_PLUS_V2.md),
and [Habit–Meditation](https://github.com/Bazza1982/HASHI/blob/main/docs/HER_HABIT_MEDITATION.md).

## Skills, jobs, and workflows

/skill browses the instruction packages available to the instance. Packages
use the Agent Skills layout with a SKILL.md entry. Tools and permissions
remain governed by HASHI and the chosen engine.

/jobs manages scheduled work, including prompts, skills, and deterministic
Function actions. /bg tracks long-running OS/process jobs with status, logs,
cancellation, and terminal notifications. Scheduled work is subject to
permissions and provider policy. Missed schedules may produce a recovery
choice; they should not be assumed to replay every occurrence automatically.

Nagare coordinates dependency-ordered workflows. Superloop provides a
long-running controller with taskboards, waits, issues, and closeout evidence.
HChat connects agents locally and across trusted Remote peers.

For event-driven coordination, add a **HAL** workflow block in Workbench
Canvas. Edit the rule, validate and save it on the owning HASHI instance, then
enable it explicitly. A trusted instance-qualified target such as
`@reviewer@peer-instance` can receive a prompt, with each step's outcome
tracked by the rule owner. A configured compatible Whiteboard can also trigger
rules on committed card stage transitions. Check event availability before
enabling a rule. See the [HAL guide](HAL_RUNTIME_v0.1.md).

See the [skills guide](https://github.com/Bazza1982/HASHI/blob/main/skills/README.md),
[background jobs](https://github.com/Bazza1982/HASHI/blob/main/docs/HASHI_BACKGROUND_JOBS_DESIGN.md),
[Nagare reference](https://github.com/Bazza1982/HASHI/blob/main/docs/NAGARE_FLOW_SYSTEM.md),
and [Superloop contract](https://github.com/Bazza1982/HASHI/blob/main/docs/SUPERLOOP_FUNCTION_CONTRACT.md).

## Media, voice, and notifications

Telegram's /long … /end controls group text and attachments into one request.
Media remains ordered. HASHI routes images as typed Image items on supported
native input paths. It keeps ordinary message text intact, including literal
`data:` text. Local inspection and fallback depend on the selected model and
configured routes. After compatible Session recovery, stored attachment
references remain usable subject to current access.

Shadow Agents can deliver a file directly into the Workbench conversation as a
Session attachment via the existing admin notification API. The file may come
with a caption; it does not need a `/getfile` round trip or a model request.
The usual Session attachment size and access rules still apply.

SafeVoice adds confirmation for transcribed voice commands. Native audio,
transcription, and spoken replies have separate capability requirements.
/voice configures speech. /say reads the newest confirmed final Agent reply on
the current route. /say 2 through /say 4 read that many recent replies, and
/say 1-3 reads the newest three, oldest first. Automated cost, command, and
progress messages are skipped. A range such as /say 2-4 selects the second
through fourth most recent replies. Speech stays within the current Agent and
conversation; Telegram only reads replies confirmed delivered to that chat.

`/call` supports non-shadow Agents when the instance has an available voice
service and a tool-free text renderer. The renderer can differ from the
Agent's normal chat backend; the call does not switch that backend. Shadow
Agents still cannot use `/call`.

Use `/notify` to choose how delivered Telegram messages alert you.
`/telegram` controls mirroring, instance-wide safety silence, or a bot
disconnect. See [Telegram delivery and notifications](TELEGRAM_NOTIFICATION_MODES.md)
for the distinction and recovery commands.

| Display control | What it changes |
|---|---|
| `/think` | Thinking output exposed by the selected engine or provider. |
| `/verbose` | A technical activity summary. |
| `/commentary` | User-facing progress updates for HERV3. Choose Off (`off`), Technical (`raw`), Persona (`original`) or Polished (`packaged`). Polishing uses a separate presentation call. Local providers may run a simpler effective mode, which the menu shows alongside the saved choice. |
| `/meter` | Available usage and cost evidence. Missing prices are shown as unknown. |

Display settings do not erase records or hide the final result. See
[HERV3 progress updates](HERV3_UPGRADE.md#persona-commentary).

See [audio](https://github.com/Bazza1982/HASHI/blob/main/docs/HASHI_NATIVE_AUDIO_CHAT_DESIGN.md),
[notifications](https://github.com/Bazza1982/HASHI/blob/main/docs/TELEGRAM_NOTIFICATION_MODES.md),
and [metering](https://github.com/Bazza1982/HASHI/blob/main/docs/METER_COST_DISPLAY_PLAN.md).

### AgentPresence

AgentPresence is a separate desktop app, not a second conversation store. On
HASHI, `/agentpresence` shows its current binding, configured default Agent and
whether mirroring is enabled. Mirroring is off by default for the owner;
`/agentpresence on` enables it and `/agentpresence off` disables it.
`/agentpresence default <agent>` selects a configured active Agent for this
instance, and `/agentpresence default clear` removes that default. Selecting
an instance in Presence stays local to the Presence app.

Native captions mirror eligible public messages in the bound primary
conversation, not historical conversations, reasoning or tool events. The
Presence app can hide captions independently of audio. See the
[desktop context](HASHI_AGENTPRESENCE_DESKTOP_CONTEXT.md) and
[caption and input feedback](HASHI_AGENTPRESENCE_INPUT_FEEDBACK.md) contracts.

## Terminal UI and instance management

hashi opens the selected instance's TUI. hashi tui --attach-only connects
without starting an instance. hashi status, hashi doctor, and hashi logs
provide inspection; hashi help shows detailed subcommand help.

For a registered Git source instance, `hashi --instance <name> update
--confirm <name>` performs the complete source-release lifecycle. It
fast-forwards from `origin/main`, restarts Core through the independently
supervised Remote, reloads Remote itself, and succeeds only after every running
component reports the same target commit. It refuses dirty, busy,
non-fast-forward, packaged, or partially adopted instances. See the
[source release decision](HASHI_SOURCE_RELEASE_CLOSURE.md).

In the TUI, /to selects an agent and /instance selects an eligible trusted
peer. Peer switching requires the Remote handshake and advertised TUI proxy
capability. The TUI is a reference client; it does not yet implement the full
Persistent Session API multi-session experience.

Presentation controls include /language, /theme, and /sidepanel. These affect
the interface rather than the model's identity or stored conversation state.
See [TUI instance switching](https://github.com/Bazza1982/HASHI/blob/main/docs/TUI_INSTANCE_SWITCHING.md).

## Apply changes at the right scope

Choose the action according to what you intend to change.

| Action | Scope |
|---|---|
| `/hashideploy` | Prepare the exact source candidate from `origin/main` for the current source instance. A ready receipt means the candidate was prepared. It takes a separate action to load it. |
| `/reboot min` or `/reboot same` | Adopt qualified Functions for the current Agent Worker. A numeric scope selects a bounded set. |
| `/reboot max` | Adopt shared Functions and replace the running Agent Workers through the shared handoff. A Remote that is still on older code is restarted afterwards. |
| `/reboot max delay=30` | Wait up to 30 minutes for the targets to become idle. `/reboot cancel` cancels while the operation is still waiting. |
| `/reboot max force` | Stop busy targets before cutover. Captured queued work is restored after adoption, and interrupted turns may rerun from the start. Review any effects already produced before using force. |
| `hashi --instance <name> update --confirm <name>` | Complete a verified source update, including Core and Remote restart, on an eligible source instance. |

Combining `delay` and `force` waits first and interrupts busy targets only if
the wait expires. If stops cannot be confirmed, cutover is refused.
`/hashideploy force` is a different, human-owner-only operation for aligning a
local Git checkout. It records the stash and recovery refs for local work.
See [reboot receipts](HASHI_REBOOT_RECEIPTS.md) and
[source preparation](HASHI_SOURCE_RELEASE_CLOSURE.md).

### Set or inspect the automatic update window

`/autoupdate` shows the current window, examples and the latest outcome. To
save a window in the instance's configured timezone, enter
`/autoupdate 02:00 05:00` (or `/autoupdate 0200 0500`). Telegram's status
card and the Workbench instance command panel also offer presets.
`/autoupdate off` turns off future automatic attempts.

Before an automatic update, HASHI can move untracked checkout files outside
the repository to a timestamped `_hashi_autoupdate_quarantine` directory.
The batch's `manifest.txt` maps the original paths to their new locations.
Tracked local changes still block the update, and nothing is moved in that case.

For identity and recovery use `/version full` and the receipt for the exact
instance. Package installation, source preparation and running-instance
adoption are separate. See [upgrade and data preservation](INSTALL.md#stop-remove-upgrade-and-uninstall-safety).
