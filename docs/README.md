# HASHI Documentation

This directory contains user guides, operational references and design records for HASHI.

The Level 0 authority is [HASHI System Architecture](../ARCHITECTURE.md). It
defines the two orthogonal dimensions—four functional modules and four
engineering layers—and governs every lower-level design in this directory.

> **Development source:** [v6.0.0-beta.2](RELEASE_NOTES_v6.0.0-beta.2.md)
> (Python `6.0.0b2`). Review the [session storage changes](HERV3_UPGRADE.md#fixed-session-storage-for-new-writes) before upgrading.
>
> **Published source pre-release:** HASHI [v6.0.0-beta.1](https://github.com/Bazza1982/HASHI/releases/tag/v6.0.0-beta.1) (Python `6.0.0b1`) retains
> protected Core/Functions separation while simplifying startup admission and
> recovery. See [the v6 Beta notes](RELEASE_NOTES_v6.0.0-beta.1.md) for
> the migration, operational evidence and remaining gates.
> Source availability, published packages and running-instance adoption are
> separate; [release/distribution status](RELEASES.md) records that distinction.
>
> Enterprise AAI `v0.1.0-alpha.1` is a historical tagged milestone, not a
> parallel current version. Its production-validation limits still apply to
> claims inherited from that alpha.
>
> **Recent user-visible changes:** see the [Beta 2 changes](RELEASE_NOTES_v6.0.0-beta.2.md)
> and [migration and retirements](MIGRATION_AND_RETIREMENTS.md).
>
> **Changelog:** see [`../CHANGELOG.md`](../CHANGELOG.md) · **Roadmap:** see [ROADMAP.md](ROADMAP.md).

---

## Start Here

HASHI began as a personal, local, vibe-coded AI agent project and is now
evolving into **HASHI AAI**: an open-source Agent as Interface control plane for
professional, governed human-AI work orchestration.

Use these docs by intent:

- **Install or operate HASHI:** start with [Installation](INSTALL.md),
  [User Guide](USER_GUIDE.md), [Integrations](INTEGRATIONS.md), and
  [Troubleshooting](TROUBLESHOOTING.md).
- **Configure access and automation:** see [Configuration](CONFIGURATION.md),
  [Telegram controls](TELEGRAM_NOTIFICATION_MODES.md),
  [Remote Shared Token](HASHI_REMOTE_SHARED_TOKEN.md), and [HAL](HAL_RUNTIME_v0.1.md).
- **Use specialized capabilities:** see [AgentPresence](USER_GUIDE.md#agentpresence),
  [Office Toolkit](HASHI_OFFICE_TOOLKIT.md), [Shadow inbox](SHADOW_INBOX.md),
  and [instance backup and restore](HASHIBACKUP.md). These features have separate
  setup and adoption requirements.
- **Understand HASHI architecture and terminology:** start with
  [HASHI System Architecture](../ARCHITECTURE.md), then read the PCM, PAO, HERV3,
  Frontend Connector, and engineering-layer specifications linked below.
- **Choose release numbers and Portable labels:** use
  [HASHI Versioning and Distribution Policy](HASHI_VERSIONING_POLICY.md), then
  the [release checklist](RELEASE_CHECKLIST.md). The policy does not itself
  bump the current candidate or prove runtime adoption.
- **Understand the product direction:** start with
  [HASHI_ENTERPRISE_AAI_VALUE_PROPOSITION.md](HASHI_ENTERPRISE_AAI_VALUE_PROPOSITION.md)
  and [HASHI_ENTERPRISE_AAI_PRD.md](HASHI_ENTERPRISE_AAI_PRD.md).
- **Understand the historical Enterprise AAI alpha boundary:** read
  [HASHI_ENTERPRISE_AAI_READINESS_REVIEW.md](HASHI_ENTERPRISE_AAI_READINESS_REVIEW.md)
  and
  [RELEASE_NOTES_HASHI_AAI_ENTERPRISE_v0.1.0-alpha.1.md](RELEASE_NOTES_HASHI_AAI_ENTERPRISE_v0.1.0-alpha.1.md).
- **Understand the long-term route:** read [ROADMAP.md](ROADMAP.md) and
  [HASHI_ENTERPRISE_AAI_IMPLEMENTATION_ROADMAP.md](HASHI_ENTERPRISE_AAI_IMPLEMENTATION_ROADMAP.md).
- **Identify the release or build you are using:** [Releases](RELEASES.md)
  separates development source, published distributions and installed
  instances. The [v4 Beta notes](RELEASE_NOTES_v4.0.0-beta.1.md) apply to that
  published build.
- **Operate the current deployment artifacts:** read
  [HASHI_ENTERPRISE_DEPLOYMENT.md](HASHI_ENTERPRISE_DEPLOYMENT.md) and the
  enterprise runbooks linked from the readiness review.

The documentation should be read with one important boundary: the historical
Enterprise AAI `v0.1.0-alpha.1` milestone was artifact-ready for alpha testing,
not production-certified. Personal/local operation is the main development
path. Enterprise installation and provider-specific features have separate
acceptance requirements.

---

## Active (keep these current)

### Core references

- [HERV3_UPGRADE.md](HERV3_UPGRADE.md) — current HERV3 identity, single-loop routing, progress controls, retained Strategy Cards/Habits, and compatibility boundaries
- [HERV3_OLLAMA_CONTEXT_PILOT.md](HERV3_OLLAMA_CONTEXT_PILOT.md) — opt-in native Ollama configuration, exact admission and preserved tool-result pages, binary reasoning, reference-budget measurements, and separate adoption/performance limits
- [HASHI_RUNTIME_PROTECTION_REBOOT_RECOVERY_PLAN_2026-09-17.md](HASHI_RUNTIME_PROTECTION_REBOOT_RECOVERY_PLAN_2026-09-17.md) — 已确认的重大修复边界：实例证据冻结、最小 PR 门禁、精确 live Core 保护、不可变 Function `/reboot`、简化 `/restart` 及分阶段验收
- [HASHI3_SMART_TOOL_TEXT_QUERY_PILOT_2026-09-13.md](HASHI3_SMART_TOOL_TEXT_QUERY_PILOT_2026-09-13.md) — HASHI3-only Smart Tool admission, bounded `log_query`, foreground safety-fuse implementation and verification record
- [SMART_TOOL_REGISTRY.md](SMART_TOOL_REGISTRY.md) — HERV3 Smart Tool admission, typed results, specialised safe queries, repeat guidance, and Ledger contract
- [HASHI_DOCUMENTATION_BETA_READINESS_2026-09-11.md](HASHI_DOCUMENTATION_BETA_READINESS_2026-09-11.md) — public-documentation cleanup, GitHub/npm status, package checks, FYI truncation fix, and remaining baseline test conflicts

- [HASHI_VERSIONING_POLICY.md](HASHI_VERSIONING_POLICY.md) — accepted Core/functional/maintenance numbering, pre-release maturity, Portable build identity, compatibility evidence, and prospective adoption boundary
- [HASHI1_RELEASE_PREFLIGHT_2026-09-08.md](HASHI1_RELEASE_PREFLIGHT_2026-09-08.md) — HASHI1 unified-candidate delta, Core/ABI decision, local-config preservation, Codex READY and `/move` no-staging evidence, plus cold-adoption and rollback runbook
- [HASHI3_RUNTIME_CLOSEOUT_2026-09-05.md](HASHI3_RUNTIME_CLOSEOUT_2026-09-05.md) — current HASHI3 live runtime/device-control receipts, completed gates, installed Browser/Computer components, and remaining operator-dependent canaries
- [HASHI3_FUNCTION_WORKER_PAUSE_CHECKPOINT_2026-09-04.md](HASHI3_FUNCTION_WORKER_PAUSE_CHECKPOINT_2026-09-04.md) — superseded historical safe-pause snapshot retained for audit continuity
- [HASHI_PYTHON_RUNTIME_COMPATIBILITY.md](HASHI_PYTHON_RUNTIME_COMPATIBILITY.md) — normative CPython 3.12.16 Core, per-Agent Function Worker, immutable generation, JSON IPC, rollback, recovery, test and migration contract
- [HASHI_NATIVE_AUDIO_CHAT_DESIGN.md](HASHI_NATIVE_AUDIO_CHAT_DESIGN.md) — implemented and qualified provider- and terminal-neutral native audio input/output, HER routing, Safe Voice, fallback, retention, and generic frontend Events
- [PCM Exchange v1.0](PCM_EXCHANGE_V1.md) — the implemented per-agent memory export, import preview, supported formats, and owner API
- [HASHI_PCM_SYSTEM_DESIGN.md](HASHI_PCM_SYSTEM_DESIGN.md) — authoritative target design for backend-neutral HASHI Persona-Context-Memory ownership, assembly, retrieval and migration
- [CODEX_FAILURE_CONTRACT.md](CODEX_FAILURE_CONTRACT.md) — terminal status, event evidence, typed failure, and side-effect-safe retry contract for Codex CLI execution
- [PROVIDER_AGNOSTIC_MULTIMODAL_INPUT_UPGRADE_TEST_PLAN.md](PROVIDER_AGNOSTIC_MULTIMODAL_INPUT_UPGRADE_TEST_PLAN.md) — current HERV3 model-exact native/fallback media contract and remaining live multi-provider canary matrix
- [TELEGRAM_NOTIFICATION_MODES.md](TELEGRAM_NOTIFICATION_MODES.md) — `/notify on|quiet|off`, final/error notification policy, persistence, and Telegram sound/vibration boundary
- [HASHI_PERSISTENT_MULTI_SESSION_FRONTEND_DESIGN.md](HASHI_PERSISTENT_MULTI_SESSION_FRONTEND_DESIGN.md) — client-neutral persistent Session, Run, Message and Event architecture for agentic frontends
- [HASHI_PCM_UPGRADE_TEST_PLAN.md](HASHI_PCM_UPGRADE_TEST_PLAN.md) — accepted assertion migration and minimum 24-contract backend-neutral PCM verification gate
- [FIXED_FLEX_WORKING_MODES.md](FIXED_FLEX_WORKING_MODES.md) — authoritative Fixed-by-default/Flex working-mode, configuration, transition, retirement-migration, and regression contract
- [AGENT_FYI.md](AGENT_FYI.md) — Bridge environment FYI (operational reference)
- [AGENT_PERSONA_SPEC.md](AGENT_PERSONA_SPEC.md) — persona block format and authoring guidance for new agents
- [STEER_COMMAND.md](STEER_COMMAND.md) — typed `/steer` across Workbench, Telegram and Session API; native vs linked continuation, direction limits and file attachments
- [FOCUS_RECALL_COMMANDS.md](FOCUS_RECALL_COMMANDS.md) — Telegram `/focus` scope correction and `/recall [count]` queued-request withdrawal
- [DELAY_COMMAND.md](DELAY_COMMAND.md) — persistent `/delay` messages, timing semantics, queue interaction, cancellation, and lifecycle safety
- [HASHI_HERV3_PRIVACY_PILOT_2026-10-02.md](HASHI_HERV3_PRIVACY_PILOT_2026-10-02.md) — current HERV3-only Level 2 trial decision, residual risk, implementation evidence, and adoption boundary
- [HASHI_PRIVACY_LEVEL_2_PLAN.md](HASHI_PRIVACY_LEVEL_2_PLAN.md) — superseded historical plan; its API-only proposal is not the current Level 2 contract
- [initial.md](initial.md) — Onboarding prompt template (onboarding-only)
- [tools.md](tools.md) — Tools & operations reference
- [WORKBENCH_NOTES.md](WORKBENCH_NOTES.md) — Workbench retirement and retained Backend API compatibility names
- [HASHI_ENTERPRISE_AAI_VALUE_PROPOSITION.md](HASHI_ENTERPRISE_AAI_VALUE_PROPOSITION.md) — Agent as Interface value proposition and enterprise positioning
- [HASHI_ENTERPRISE_AAI_PRD.md](HASHI_ENTERPRISE_AAI_PRD.md) — Enterprise AAI product requirements and development plan
- [HASHI_ENTERPRISE_PROFILE_ADR.md](HASHI_ENTERPRISE_PROFILE_ADR.md) — accepted decision for one codebase, `personal`/`team`/`enterprise` profiles, and enterprise identity roles
- [HASHI_ENTERPRISE_AAI_IMPLEMENTATION_ROADMAP.md](HASHI_ENTERPRISE_AAI_IMPLEMENTATION_ROADMAP.md) — Enterprise AAI phase plan, `0.1 Alpha` cut line, tickets, dependencies, and migration matrix
- [HASHI_ENTERPRISE_AAI_READINESS_REVIEW.md](HASHI_ENTERPRISE_AAI_READINESS_REVIEW.md) — Enterprise AAI `0.1 Alpha` readiness decision, evidence, deferred work, and completion boundary
- [HASHI_ENTERPRISE_DEPLOYMENT.md](HASHI_ENTERPRISE_DEPLOYMENT.md) — Enterprise `0.1 Alpha` deployment skeleton and current limits
- [HASHI_SLIM_CORE_ARCHITECTURE.md](HASHI_SLIM_CORE_ARCHITECTURE.md) — stable Core, per-Agent Worker, route gate, transaction and crash-recovery architecture
- [HASHI_LAYERED_RUNTIME_BOUNDARIES.md](HASHI_LAYERED_RUNTIME_BOUNDARIES.md) — four-layer boundary: protected Core, replaceable Function Workers, platform config, and instance config
- [HASHI_CROSS_PLATFORM_DEVICE_CONTROL_PLAN.md](HASHI_CROSS_PLATFORM_DEVICE_CONTROL_PLAN.md) — implemented HASHI3 Browser/Computer Worker design, unified capability leases, WSL/Windows discovery, live Computer acceptance, and remaining Browser/disruptive gates
- [HASHI_CORE_SLIMMING_PLAN.md](HASHI_CORE_SLIMMING_PLAN.md) — historical v3.2 migration record; superseded for current `/reboot` behavior
- [WRAPPER_AGENT_MODE_PLAN.md](WRAPPER_AGENT_MODE_PLAN.md) — historical v3.2 wrapper-mode design and acceptance record; the mode is retired in v4
- [API_GUIDE.md](API_GUIDE.md) — OpenAI-compatible API Gateway guide, including per-instance gateway port rules
- [CODEX_API_TOOL_CALL_BRIDGE.md](CODEX_API_TOOL_CALL_BRIDGE.md) — Codex app-server bridge for caller-owned OpenAI function tools, structured history, isolation, and Agent usage contract
- historical: [HASHI_XAI_API_BACKEND_PLAN.md](HASHI_XAI_API_BACKEND_PLAN.md) — xAI/Grok API backend design using Hermes-managed OAuth refresh and OpenAI-compatible gateway routes (retired: the `xai-api` backend and the xAI device-login utility were removed; Grok runs only through the Grok CLI)
- [OPTION_D_BROWSER_BRIDGE.md](OPTION_D_BROWSER_BRIDGE.md) — Option D Chrome extension browser bridge (actions, native host, logging)
- [BROWSER_BRIDGE_HOVER_NOTE.md](BROWSER_BRIDGE_HOVER_NOTE.md) — Extension `hover` (CDP mouseMoved) for flyouts such as LinkedIn reactions
- [ANATTA_MIGRATION_PLAN.md](ANATTA_MIGRATION_PLAN.md) — historical Anatta design. The observer and command are retired.
- [HASHI_REMOTE_FILE_TRANSFER.md](HASHI_REMOTE_FILE_TRANSFER.md) — direct cross-PC file push support for release artifacts and EXP transfer
- [HASHI_REMOTE_FILE_TRANSFER_AND_ATTACHMENTS_PLAN.md](HASHI_REMOTE_FILE_TRANSFER_AND_ATTACHMENTS_PLAN.md) — planned shared-token file transfer upgrade and message attachment design
- [SUPERLOOP_PLAN.md](SUPERLOOP_PLAN.md) — draft architecture plan for a long-running loop controller above Nagare
- [SUPERLOOP_FUNCTION_CONTRACT.md](SUPERLOOP_FUNCTION_CONTRACT.md) — runnable Superloop operational contract for schema, waits, HChat replies, evidence, and closeout
- [HASHI_REMOTE_SIDE_PROGRAM_UPGRADE_PLAN.md](HASHI_REMOTE_SIDE_PROGRAM_UPGRADE_PLAN.md) — comprehensive plan to make Hashi Remote a supervised side program with backward-compatible rescue
- [TUI_INSTANCE_SWITCHING.md](TUI_INSTANCE_SWITCHING.md) — authenticated local/WSL/LAN instance discovery, proxy, and atomic TUI switching contract
- [HASHI_REMOTE_P2P_UPGRADE_PLAN.md](HASHI_REMOTE_P2P_UPGRADE_PLAN.md) — Remote peer-to-peer messaging plan, function-layer implementation status, and rollout/adoption checklist
- [HASHI_REMOTE_RESCUE_PROTOCOL.md](HASHI_REMOTE_RESCUE_PROTOCOL.md) — Remote sidecar survival model and fixed HASHI start/status rescue endpoints
- [HASHI_REMOTE_PLATFORM_PROFILES_PLAN.md](HASHI_REMOTE_PLATFORM_PROFILES_PLAN.md) — platform differentiation plan for WSL, Windows sidecars, WatchTower, LAN peers, and validation aliases without forking `main`
- [HASHI2_WSL_STABLE_PORT_ROLLOUT_PLAN.md](HASHI2_WSL_STABLE_PORT_ROLLOUT_PLAN.md) — staged HASHI2 WSL rollout and full-function validation plan for stable Remote port allocation
- [AUDIT_VIBE_CODING_SUPERLOOP.md](AUDIT_VIBE_CODING_SUPERLOOP.md) — end-to-end vibe-coded product superloop with mandatory independent reviews and live runtime exit gates
- [HASHI_VOICE_BRIDGE_PLAN.md](HASHI_VOICE_BRIDGE_PLAN.md) — local-first voice runtime plan for the WhatsApp Desktop call bridge and future provider transports
- [HASHI_UNRELEASED_CHECKPOINT_2026-08-27.md](HASHI_UNRELEASED_CHECKPOINT_2026-08-27.md) — historical HERV2, Session, notification, WIP Journal, multimodal, and publication checkpoint
- [HASHI_UNRELEASED_CHECKPOINT_2026-08-24.md](HASHI_UNRELEASED_CHECKPOINT_2026-08-24.md) — historical compulsory-Replanning integration and publication record, superseded by the 27 August checkpoint
- [HASHI_UNRELEASED_CHECKPOINT_2026-08-13.md](HASHI_UNRELEASED_CHECKPOINT_2026-08-13.md) — historical native-HER integration and release-preparation evidence
- [HER_HABIT_MEDITATION.md](HER_HABIT_MEDITATION.md) — default-off adapter-direct HER Habit controls, JSON persistence, recovery, audit, and change notifications
- [her_multimedia_multimodal_plan.md](her_multimedia_multimodal_plan.md) — implemented HER media bridge, security limits, compatibility paths, and remaining live rollout matrix

### Legacy HERV2 archive (non-normative)

These filenames remain stable for provenance and inbound links. They describe
the retired staged runtime and must not be used as HERV3 product or routing
authority. Current behavior is defined by [HERV3_UPGRADE.md](HERV3_UPGRADE.md).

- [her-v2-issues.md](her-v2-issues.md) — historical HERV2-only defect and open-design-gap register
- [HER_V2_PRODUCT_REQUIREMENTS_AND_TECHNICAL_DESIGN.md](HER_V2_PRODUCT_REQUIREMENTS_AND_TECHNICAL_DESIGN.md) — historical HERV2 lifecycle, provider, delivery, and compatibility contract
- [HER_V2_CONTINUOUS_STRATEGY_EXECUTION_IMPLEMENTATION_PLAN.md](HER_V2_CONTINUOUS_STRATEGY_EXECUTION_IMPLEMENTATION_PLAN.md) — implemented HERV2 fixed Engine Session record with incremental PCM/turn input and Model-Provider-neutral routing; current recovery/accounting authority is the Session control-plane document
- [HER_V2_SESSION_CONTROL_PLANE.md](HER_V2_SESSION_CONTROL_PLANE.md) — implemented durable routing, recovery, physical Provider accounting, settled-history compaction, and WIP shadow migration contract
- [HER_V2_TRIAGE_TO_STRATEGY_REWIRING_PLAN.md](HER_V2_TRIAGE_TO_STRATEGY_REWIRING_PLAN.md) — historical Strategy-stage experiment record; all staged routing is now retired
- [HER_V2_PLANNED_MEDIUM_DECISION.md](HER_V2_PLANNED_MEDIUM_DECISION.md) — historical Planned/Medium boundary retained only as HERV2 provenance
- [HER_V2_THREE_MODE_DECISION.md](HER_V2_THREE_MODE_DECISION.md) — historical Direct/Strategic/Planned product decision superseded by HERV3's single loop
- [HER_V2_TESTING_PLAN.md](HER_V2_TESTING_PLAN.md) — historical HERV2 behavioral and integration test contract
- [HER_V2_COMPULSORY_REPLAN_REPAIR_PLAN.md](HER_V2_COMPULSORY_REPLAN_REPAIR_PLAN.md) — historical implemented Replanning contract retained for dormant higher-mode regression coverage
- [HER_V2_HIGH_RISK_PERIODIC_CHECKPOINT_PLAN.md](HER_V2_HIGH_RISK_PERIODIC_CHECKPOINT_PLAN.md) — retired incorrect optional-checkpoint design retained only as a migration pointer
- [HER_V2_AUTO_COMPACTION_DESIGN.md](HER_V2_AUTO_COMPACTION_DESIGN.md) — HERV2 Quick/Light high-effort compaction policy, protected context, atomic commit, and Tier 2/Tier 3 isolation
- [HER_V2_WIP_JOURNAL.md](HER_V2_WIP_JOURNAL.md) — historical HERV2 WIP recovery and lifecycle evidence retained for internal compatibility provenance

### Nagare Flow System (v2.1)
- [NAGARE_FLOW_SYSTEM.md](NAGARE_FLOW_SYSTEM.md) — Complete technical reference for the multi-agent workflow orchestration engine
- [MIGRATION_FROM_HASHI.md](MIGRATION_FROM_HASHI.md) — Current extraction boundary and host responsibilities
- [HANDLER_GUIDE.md](HANDLER_GUIDE.md) — Step handler protocol and implementation guidance
- [ADAPTER_GUIDE.md](ADAPTER_GUIDE.md) — Host integration guidance for downstream adapters
- [LOGGING.md](LOGGING.md) — Stable event and snapshot contract
- [RELEASE_CHECKLIST.md](RELEASE_CHECKLIST.md) — Release-readiness gate for package and editor
- [KNOWN_LIMITATIONS_NAGARE.md](KNOWN_LIMITATIONS_NAGARE.md) — Current standalone limitations
- [RELEASE_NOTES_NAGARE_v0.1.0.md](RELEASE_NOTES_NAGARE_v0.1.0.md) — Initial extracted-package release notes
- [KASUMI_MCP_SERVER_PLAN.md](KASUMI_MCP_SERVER_PLAN.md) — Architecture and upgrade plan for a unified Kasumi MCP server spanning Nexcel, Wordo, and future modules

### Installation
- [INSTALL.md](INSTALL.md) — Standard installation guide
- [MACOS_INSTALL.md](MACOS_INSTALL.md) — macOS-specific installation

### Roadmap
- [ROADMAP.md](ROADMAP.md) — Version history + future plans

### Debugging
- [DEBUGGING.md](DEBUGGING.md) — Debugging guide and troubleshooting
- [KNOWN_ISSUES.md](KNOWN_ISSUES.md) — Known issues (keep minimal)
- [TROUBLESHOOTING.md](TROUBLESHOOTING.md) — Troubleshooting guide

### Release Notes
- [RELEASE_NOTES_HASHI_AAI_ENTERPRISE_v0.1.0-alpha.1.md](RELEASE_NOTES_HASHI_AAI_ENTERPRISE_v0.1.0-alpha.1.md) — historical Enterprise AAI v0.1 alpha release notes and known limits
- [RELEASE_NOTES_v4.0.0-beta.1.md](RELEASE_NOTES_v4.0.0-beta.1.md) — published v4 Beta scope, testing paths, and limitations
- [RELEASE_NOTES_v4.0.0-alpha.2.md](RELEASE_NOTES_v4.0.0-alpha.2.md) — historical unified HASHI v4 release-candidate scope and alpha boundaries
- [RELEASE_PREPARATION_v4.0.0-alpha.2.md](RELEASE_PREPARATION_v4.0.0-alpha.2.md) — historical consolidation, verification, publication-hygiene findings, and original tag/push boundary
- [RELEASE_NOTES_v4.0.0-alpha.1.md](RELEASE_NOTES_v4.0.0-alpha.1.md) — v4 alpha release notes for HER mode and Superloop foundation
- [RELEASE_NOTES_v1.1.md](RELEASE_NOTES_v1.1.md) — v1.1 release notes

---

## Archive

Historical debug sessions, plans, and one-off fix docs:
- `docs/ARCHIVE/`

---

## Repo-level user docs

User-facing docs also exist at the repo root:
- `README.md`
- `INSTALL.md`
- `CHANGELOG.md`
- `LICENSE`
