# Changelog

All notable changes to HASHI will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and release numbering follows the [HASHI versioning policy](docs/HASHI_VERSIONING_POLICY.md):
Core generation, functional generation, and maintenance revision.

---

## [Unreleased]

- Bound local audit and log growth, preserve retained audit-chain verification,
  and quiet routine gateway logging. See [logging and retention controls](docs/CONFIGURATION.md#local-logs-and-canonical-audit).
  [#472](https://github.com/Bazza1982/HASHI/pull/472)

## [6.0.0-beta.2] - 2027-01-01

Published [v6.0.0-beta.2](https://github.com/Bazza1982/HASHI/releases/tag/v6.0.0-beta.2)
from [e04e26d8](https://github.com/Bazza1982/HASHI/commit/e04e26d899d7e442d4f43f88f3eb77fee351f156)
as a source-only GitHub pre-release (Python `6.0.0b2`).

- Reduce repeated writes within HERV3 sessions. **Back up before upgrading.**
  Older workers cannot resolve all new records. See
  [storage and rollback](docs/HERV3_UPGRADE.md#fixed-session-storage-for-new-writes).
- Preserve quoted Windows launcher paths and the TUI's `BRIDGE_HOME`.
- Keep eligible local device workers registered across DHCP changes.
- Allow paired peers to relay bounded Workbench gateway requests over Exchange.
- Clarify when Workbench and trusted HChat tasks need extra disclosure
  permissions to reduce unnecessary refusals.
- Preserve Grok CLI reasoning fragments and improve sentence boundaries in
  displayed thinking; do not delay Grok completion for background work.

[Beta 2 notes](docs/RELEASE_NOTES_v6.0.0-beta.2.md) · [Changes in Beta 2](https://github.com/Bazza1982/HASHI/compare/v6.0.0-beta.1...v6.0.0-beta.2)

## [6.0.0-beta.1] - 2026-12-16

Published [v6.0.0-beta.1](https://github.com/Bazza1982/HASHI/releases/tag/v6.0.0-beta.1) from [8584061d](https://github.com/Bazza1982/HASHI/commit/8584061d1ee778186acfaf83b023e6c4ac0067b4) as a source-only GitHub pre-release
(Python `6.0.0b1`). See the [v6 Beta notes](docs/RELEASE_NOTES_v6.0.0-beta.1.md)
and [migration guide](docs/MIGRATION_AND_RETIREMENTS.md) before upgrading.

### HERV3 OpenRouter batch path

- Use [`/batch submit`, `status`, and `results`](docs/OPENROUTER_BATCH_API.md#user-entry-batch)
  for asynchronous jobs without changing the realtime HERV3 route. A job ID
  lets an operator check results later. [#326](https://github.com/Bazza1982/HASHI/pull/326)

- Add an independent asynchronous OpenRouter `/api/v1/batches` path that
  submits the base model id (the Batch API selects the `:batch` variant),
  publishes per-model reasoning tiers with defaults, and keeps realtime
  Chat Completions untouched.
- Refuse `:batch` variants on the realtime entry, including at runtime model
  switch, so an interactive turn can never land on a batch-only model.
- Persist batch jobs locally; a submission with an unknown outcome is parked
  and reconciled against the provider instead of being resent, and recovery
  after a restart never double-submits.
- Create batches with the provider's documented envelope (`model`,
  `endpoint="/v1/chat/completions"`, then `requests`), read results page by
  page with the provider cursor, and treat 409 as "not ready" rather than a
  failure; a batch is complete only once every submitted `custom_id` has a
  result.
- Make job look-up, insert and submission claim one atomic operation on a
  store shared by every instance on the same directory, so two service
  processes cannot both submit the same content, and adopt a provider batch
  after an unknown outcome only when its custom ids prove it is this
  submission.

### Core v6 startup recovery

- Separate deep installation/adoption verification from fast routine runtime
  admission, and instrument the remaining full scans.
- Accept only ordinary backed `__pycache__/*.pyc` installation extras while
  continuing to reject unsealed startup hooks, `.pth` files, executables,
  libraries and sourceless bytecode.
- Qualify each Functions generation once, reuse its admitted identity across
  Workers, and preserve exact replacement failure and rollback evidence.
- Make cold restart task definitions fail fast, require a transaction-bound
  launch acceptance receipt, and use one bounded readiness deadline.
- Isolate permanent Telegram configuration failures and remove topology and
  all-Agent work from connector retry paths.

See [the v6 recovery notes](docs/RELEASE_NOTES_v6.0.0-alpha.1.md).

### Core v5 upgrade

- Separate protected Core code, the zero-application-dependency Core runtime,
  the locked Functions runtime and the immutable Function-source generation.
  v4 already isolated Worker processes; v5 removes the coupled environment
  contract so compatible Functions dependency replacement and rollback can
  preserve the Core process and interpreter.
- Bind real isolated startup, private cross-interpreter process identity,
  strict runtime seals and recovery to independently qualified installations.
- Use the separate roles in source/npm preparation, Windows launchers,
  Portable delivery and enterprise images; expose actual Core/Functions
  identities separately in version diagnostics.
- Carry forward Functions security dependency maintenance without installing
  application packages into Core. Preserve exact hashed locks and fresh-build
  qualification.

See [the v5 upgrade notes](docs/RELEASE_NOTES_v5.0.0-alpha.1.md) for why the
major changed, the other engine/context/permission/voice/portability work
included since the v4 Beta, migration steps and publication limits.

### Added

- Connect external coding agents with the [shadow inbox](docs/SHADOW_INBOX.md).
  HASHI relays messages to a local inbox; the external agent runs its own
  model and tools. A delivery acknowledgement is not a completed reply.
  [#330](https://github.com/Bazza1982/HASHI/pull/330)
- Let Workbench opt into [instance-owned display groups](docs/ROSTER_GROUPS_CONTRACT.md).
  Workbench-owned groups remain the default, with no change to routing or
  permissions. [#328](https://github.com/Bazza1982/HASHI/pull/328)
- Send Workbench-only text or native voice without sending to Telegram. Text
  replies use Markdown by default; explicit plain text and rendered system
  receipts retain their plain-text behavior. See the [Workbench reply guide](docs/SHADOW_INBOX.md#4-reply-directly-to-workbench-post-apiadminnotify).
  [#329](https://github.com/Bazza1982/HASHI/pull/329) ·
  [#332](https://github.com/Bazza1982/HASHI/pull/332)
- HAL context event `#rework_exhausted`: the takeover workflow HAL raises on the
  board transition that exhausts a card's rework round budget, with the same
  `where` conditions and card variables as `#whiteboard_stage`. One automatic
  takeover per card between human interventions, stored in `hal_v1.sqlite`.
- [HAL automation](docs/HAL_RUNTIME_v0.1.md) uses Workbench Canvas for
  authoring and HASHI for execution. It supports durable rules and receipts,
  authenticated peer prompt chains and configured Whiteboard stage events.
  [#200](https://github.com/Bazza1982/HASHI/pull/200) ·
  [#237](https://github.com/Bazza1982/HASHI/pull/237) ·
  [#251](https://github.com/Bazza1982/HASHI/pull/251)
- Choose [DeepSeek Harness (DSH)](docs/INTEGRATIONS.md#engines-and-model-providers)
  as a CLI engine with native sessions, or
  [Hashi Local Inference](docs/HLI_PROVIDER.md) as a HERV3 Model Provider backed
  by Hashi Compute. Availability depends on the instance and selected Agent.
  [#209](https://github.com/Bazza1982/HASHI/pull/209) ·
  [#177](https://github.com/Bazza1982/HASHI/pull/177)
- Copy or import Workzone settings and local `/sys` slots between Agents on
  the same instance. Clear slot settings without deleting files. Transfers
  report occupied/full slots and duplicates. [#247](https://github.com/Bazza1982/HASHI/pull/247)
- Use [Telegram controls](docs/TELEGRAM_NOTIFICATION_MODES.md) for independent
  delivery and notification choices, instance-wide mirroring or safety
  silence, and local Bot Token removal. The owner can use the private
  [`/remote token` flow](docs/HASHI_REMOTE_SHARED_TOKEN.md) to verify, change
  or clear the instance Shared Token.
  [#227](https://github.com/Bazza1982/HASHI/pull/227) ·
  [#230](https://github.com/Bazza1982/HASHI/pull/230) ·
  [#242](https://github.com/Bazza1982/HASHI/pull/242)
- Source preparation can safely align a clean compatible checkout to
  `origin/main`. An explicit owner-only force preparation preserves local
  changes in a stash/backup ref and reports the exact source outcome.
  Reboot can wait for idle or explicitly stop and restore captured work
  after confirmed adoption. See [preparation](docs/HASHI_SOURCE_RELEASE_CLOSURE.md)
  and [reboot receipts](docs/HASHI_REBOOT_RECEIPTS.md).
  [#224](https://github.com/Bazza1982/HASHI/pull/224) ·
  [#232](https://github.com/Bazza1982/HASHI/pull/232) ·
  [#233](https://github.com/Bazza1982/HASHI/pull/233)

- Opt-in native Ollama chat with exact-model context/output budgets, native
  tokenizer admission probes, explicit idle residency and request timing evidence.
- Exact-model binary Ollama reasoning controls using native `think`, with
  localized On/Off choices independent of reasoning display and capacity opt-ins.

### Changed

- HERV3 projects stable context first and sends smaller, model-aware history
  and tool/skill views. Watermark compaction preserves the durable history
  while reducing what is sent to the model. Tool reads can run concurrently
  where ordering allows. [#201](https://github.com/Bazza1982/HASHI/pull/201) ·
  [#218](https://github.com/Bazza1982/HASHI/pull/218) ·
  [#222](https://github.com/Bazza1982/HASHI/pull/222) ·
  [#243](https://github.com/Bazza1982/HASHI/pull/243)
- `/commentary` offers Off, Technical, Persona and Polished. It displays
  the effective mode when the provider uses a simpler one. Model, reasoning,
  fallback and reboot menus use clearer task language.
  [#210](https://github.com/Bazza1982/HASHI/pull/210) ·
  [#254](https://github.com/Bazza1982/HASHI/pull/254) ·
  [#258](https://github.com/Bazza1982/HASHI/pull/258)
- Worker startup defers heavyweight optional imports. The import probe is
  reported in [#257](https://github.com/Bazza1982/HASHI/pull/257); actual
  installed startup and `/reboot max` timings depend on the deployment.

- Bound HASHI Remote supervisor logs with process-owned UTF-8 rotation, migrate
  oversized legacy logs by retaining only a bounded tail, and keep successful
  Workbench polling diagnostics at DEBUG without INFO-path serialization.
  Windows launcher capture now rotates continuously within one child execution,
  and Remote verifies an initial file write before accepting its primary sink.

- Retain the security floors for Functions HTTP/image dependencies and separate
  dependency qualification from Core code approval. Actual Core wire-contract
  changes still need matching owner or independent review; independent runtime
  updates do not require another Core generation. See
  [dependency maintenance](docs/HASHI_CORE_DEPENDENCY_GENERATION_5.md).
- Reduce model-facing Ollama reference overhead while retaining complete private
  sources; page new tool results and close tool use near capacity without
  replaying completed actions, dropping the task or reducing the output reserve.
- Keep Ollama main PCM and final answers while bypassing auxiliary style calls;
  preserve required questions and neutral progress delivery.

### Fixed

- Typed image input preserves ordinary text and attachment order. Interrupted
  HERV3 recovery preserves authorized checkpoint evidence and does not replay
  completed tool effects. Eligible empty model completions can recover within
  the tool loop without replaying a whole turn.
  [#203](https://github.com/Bazza1982/HASHI/pull/203) ·
  [#204](https://github.com/Bazza1982/HASHI/pull/204) ·
  [#215](https://github.com/Bazza1982/HASHI/pull/215)
- Saved-memory search is enabled for unconfigured Agent workspaces; an
  explicit off setting remains respected. Chinese, Japanese and Korean recall
  and search pagination were corrected. Long-line file reads now provide an
  offset for continuation. [#183](https://github.com/Bazza1982/HASHI/pull/183) ·
  [#186](https://github.com/Bazza1982/HASHI/pull/186) ·
  [#229](https://github.com/Bazza1982/HASHI/pull/229)
- TUI requests and multiline paste stay on their intended input path.
  The launcher can report broken server prerequisites through the independent
  TUI or standard-library rescue shell.
  [#202](https://github.com/Bazza1982/HASHI/pull/202) ·
  [#236](https://github.com/Bazza1982/HASHI/pull/236)
- DSH avoids repeating cold-start discovery on inactivity timeout and reports
  native per-turn usage when available. Pricing handles Windows cache-lock races
  and keeps the last known prices during refresh.
  [#217](https://github.com/Bazza1982/HASHI/pull/217) ·
  [#225](https://github.com/Bazza1982/HASHI/pull/225) ·
  [#221](https://github.com/Bazza1982/HASHI/pull/221) ·
  [#239](https://github.com/Bazza1982/HASHI/pull/239)
- Remote distinguishes peer/gateway reachability and reports push/reconnect
  state with stronger evidence. Exchange inbox recovery tolerates bounded
  SQLite lock contention. Windows screenshot routing skips an incompatible
  Linux helper; Telegram command menus respect the platform limit.
  [#198](https://github.com/Bazza1982/HASHI/pull/198) ·
  [#199](https://github.com/Bazza1982/HASHI/pull/199) ·
  [#221](https://github.com/Bazza1982/HASHI/pull/221) ·
  [#244](https://github.com/Bazza1982/HASHI/pull/244) ·
  [#246](https://github.com/Bazza1982/HASHI/pull/246)
- HAL exposes dispatch failures, lets a Workbench-only Agent receive prompts
  without Telegram, and waits for committed Worker routes before dispatch.
  Run history filters by rule before applying the limit.
  [#219](https://github.com/Bazza1982/HASHI/pull/219) ·
  [#234](https://github.com/Bazza1982/HASHI/pull/234) ·
  [#235](https://github.com/Bazza1982/HASHI/pull/235) ·
  [#245](https://github.com/Bazza1982/HASHI/pull/245)
- npm preparation rejects missing required Function sources in the package.
  Function qualification uses the candidate's bundled observer inventory;
  retired per-Agent observer declarations no longer prevent adoption.
  [#252](https://github.com/Bazza1982/HASHI/pull/252) ·
  [#253](https://github.com/Bazza1982/HASHI/pull/253)

- Preserve trusted frontend identity and origin/activity routing for managed
  background work, including Backend API transport registration.
- Retain scoped Scheduler write authority through tools and the frontend
  settings adapter without forwarding management credentials to Agents.
- Require a trusted, exact-operation PAO decision for Agent Scheduler deletion;
  model-supplied approval text cannot authorize it. Bind destructive scoped
  calls to a live Run attempt, consume approval once, and fence stop/revocation
  through the revision-safe deletion without changing protected Core.
- Restore local Remote availability after shared Functions handoff while
  continuing to reject untrusted foreign peers.
- Keep native MCP/Remote/hook children from writing bytecode into sealed
  runtimes; retain Worker recovery, Agent controls and strict post-activity
  qualification.
- Qualify an independently replaced Functions environment from the fixed
  Core anchor, including full Functions imports.
- Align public HERV3 Provider identities across catalogues, live/offline status
  and creation so model/reasoning controls match the selected Provider; retain
  legacy adapter input compatibility and instance restrictions.
- Preserve the primary backend terminal error when a secondary error-notification
  delivery fails.
- Count HAL rework rounds in COMPLETE round trips: `max_rounds = N` now dispatches
  the first N `changes_requested -> rework -> resubmit` cycles and refuses only
  the (N+1)-th return. `round` starts at 1 and rises per rework entry, so the old
  `round >= max_rounds` comparison threw away two of the three trips a budget of
  3 was meant to buy.
- Reopen a HAL card's rework budget when a trusted human intervenes: the board's
  own verified owner moving the card, or a human instruction reaching the card's
  current implementer outside HAL. The board's historical `round` stays the audit
  record; HAL moves only its per-card baseline, and automation-dispatched runs
  never reopen anything.

See [the Ollama decision](docs/HERV3_OLLAMA_CONTEXT_PILOT.md) for configuration,
measured capacity reduction, historical canaries and remaining performance limits.
These Function changes do not enable an instance opt-in or adopt a running Worker.

### Removed

- The staged HER execution paths, experimental JEV Judge and Agent Companion,
  Anatta, Hermes profile transfer, the unused Veritas callable package, and
  the native `xai-api` backend and image/video Gateway routes have retired.
  Grok CLI, ordinary Nagare, Office tooling, the isolated privacy detector
  and supported presentation/memory features remain on their respective paths.
  See [migration and retirements](docs/MIGRATION_AND_RETIREMENTS.md) for old
  configuration, compatibility and replacements.

---

## [4.0.0-beta.1] - 2026-09-21

### Beta release highlights

- Promoted the unified HASHI source, Python package, root Node package, and
  Helm application metadata to the first v4 Beta for small-scale public
  testing.
- Hardened HASHI's public client contracts through sustained integration and
  debugging with the independently maintained Workbench v2 external client.
- Added parameterized deployment templates for native Windows and WSL/Linux
  source-checkout runtimes.
- Integrated the restricted shared Demo Connector needed for an operator-hosted
  simple online demonstration, with isolated visitors, bounded resources, and
  scoped cleanup.
- Added the Portable Windows builder for verified USB installation media and
  fast deployment onto a new Windows PC.

### Documentation and packaging guidance

- Shorten the project homepage and separate everyday usage, configuration,
  integrations, troubleshooting, and release/distribution selection.
- Consolidate installation instructions; document exact npm version selection,
  pre-release channels, legacy data preservation, and npm/Portable boundaries.
- Include the user guides in npm artifacts and check their package presence.
- Refresh outdated connector, endpoint, working-mode, and runtime-ownership
  descriptions; identify historical GitHub Releases without changing tags.
- Condense Agent FYI to fit its existing reader limit, so the complete reference
  is available without raising runtime limits.

### Removed

- **Workbench retired** — removed the bundled frontend, Node server, launchers,
  assets, local UI data, dependencies, and UI-specific tests. HASHI retains
  only the authenticated Backend API and legacy compatibility identifiers such
  as `workbench_port`, `workbench_api.py`, and `/workbench/v1/*`.

### Added

- **Cross-platform device control (HASHI3 only)** — implemented separate
  Browser Control and Computer Control Workers behind shared capability
  discovery, authorization, audit, and lease/handoff contracts. The WSL Core
  dynamically publishes its current Windows host-gateway candidates; a
  persistent windowless Computer Worker selects a bindable route, registers an
  ephemeral endpoint, survives Core restart, and never falls back to a
  per-action shell/CLI process. Browser installation is instance-scoped. The
  logged-in Chrome extension and disruptive/external canaries remain open, and
  no promotion to HASHI1/HASHI2 is claimed.
- **Stable Core runtime and per-Agent Function Workers (HASHI3 pilot)** — made
  CPython 3.12.13 the enforced Core runtime; added executable, ABI,
  architecture, dependency, policy, Core-source and API/protocol
  fingerprinting; aligned launchers, CI, containers and portable builders; and
  established a locked standard dependency generation. `/reboot` no longer
  mutates live module objects or rebuilds Core Managers/services. It verifies
  an immutable function artifact, prepares an isolated process for every
  selected Agent, drains stable route handles and publishes all new Worker
  pointers atomically. Candidate failure resumes the previous Workers; an
  unexpected Worker exit recovers from its last immutable generation without
  restarting Core. HASHI3 passed controlled cold adoption, targeted live
  cutover, same-generation crash recovery, cold/hot artifact consistency,
  dynamic endpoint publication, and WSL-Core restart with the Windows Worker
  retaining its PID. The 2026-09-05 closeout records remaining external gates.
- **HASHI3 runtime-alignment completion** — isolated typed Scheduler turns and
  dynamically injected its read-back endpoint; converged orphaned Session Runs
  per Agent after Worker replacement; bound HChat to one Direct caller Session;
  made `/say` select only confirmed delivery on that route; preserved complete
  HASHI API request/response/SSE and Codex terminal-event failure evidence;
  fixed pre-turn Compact accounting and legacy policy migration; applied
  `/verbose`, `/think`, and `/commentary` to active turns; expanded `/meter`,
  `/model`, Native Voice fail-closed checks, and Telegram flood recovery; and
  introduced revisioned Session Workzone slots `main` plus `1`–`9` with exact
  access roots. Core-owned command ingress now reaches a dedicated per-Worker
  provider-interrupt lane through versioned RPC. Authenticated HASHI Remote
  source can request `/reboot min` through the protected Workbench admin
  endpoint and audit a hard-restart fallback; live Remote deployment remains an
  explicit operator gate.
- **HERV2 Fast/Low Strategy experiment (HASHI3)** — upgraded the compatible
  Triage wire stage to a tool-capable Strategist backed by a versioned external
  38-card Playbook and schema v3. Low effort now passes only the selected Card
  snapshots and strategic execution brief to primary Execution while retaining
  `active_plan=None`; Medium and higher Planning paths remain unchanged in this
  first slice.
- **Telegram Quiet notification mode** — expanded `/notify` to
  `on|quiet|off`. Quiet delivers every message, silences acknowledgements,
  commentary, reasoning, technical activity, placeholders, and previews, then
  uses normal notification signalling for final results, command/background
  completions, errors, warnings, recovery, control, and important alerts. Only
  the last chunk of a split final notifies. The workspace preference survives
  restart, and hot reload validates the current command and purpose-aware
  notification contract before adopting a refreshed runtime.
- **HERV2 crash-safe WIP Journal** — added per-Agent transient Context built
  from observable, durably audited turn events. Interrupted and error turns
  preserve accumulated work; later turns receive it with a neutral warning not
  to continue by default; a later durably `COMPLETED` Ledger atomically clears
  it. Content-free lifecycle events record turn start, context injection,
  preservation, and clearing in the canonical HERV2 audit log.
- **Persistent Session API v1** — added client-neutral Session, Message, Run,
  Event, consumer ACK, attachment, approval, fencing, context-generation, and
  promotion services behind a fail-closed qualification boundary. Restart
  reconciliation terminalizes orphaned queued/running Runs as interrupted,
  advances fencing, preserves Messages, and emits one durable interruption
  Event.
- **DeepSeek native vision route** — registered exact native image capability
  for `deepseek-v4-flash-vision-exp`, preserved ordered structured media through
  the shared provider contract, and kept other DeepSeek models text-only unless
  explicitly proven capable.
- **HERV2 compulsory periodic Replanning** — corrected the earlier optional
  high-risk checkpoint implementation. Adaptive (`high`), Reviewed (`xhigh`),
  and Assured (`max`) Execution now unconditionally enters Replanning at the
  next safe boundary after 10 completed Tool Gateway results or 300 monotonic
  seconds. Every Replan answers completion,
  plan-suitability, and user-update questions; activates a new plan version even
  when unchanged; sends exactly one Persona-rendered or deterministic fallback
  commentary; then resumes below 100% or stops adding work at 100%. Legacy
  checkpoint decisions and Replan-count ceilings were removed. Exact receipts,
  active tools, assurance allowances, and unbounded workflow execution remain
  preserved without side-effect replay.
- **Provider-neutral multimodal requests** — introduced one validated media
  contract across Telegram intake, `/long`, HER stages, the OpenAI-compatible
  Gateway, Codex, OpenRouter, and the HASHI API backend. Each selected
  provider/model now declares support per modality, preserves attachment order
  and identity, sends supported media natively, and uses an authorised local
  inspection path only when native input is unavailable. Typed failures prevent
  silent image loss, path-only claims, or unapproved media access.
- **HERV2 hybrid provider and task routing** — added configurable Quick and Pro
  model slots, per-stage task routes, and Single or Hybrid provider selection.
  The new HASHI API provider lets HER use models served by another HASHI
  OpenAI-compatible Gateway while preserving request-scoped reasoning, usage,
  media, tool, and failure metadata.
- **HERV2 automatic context compaction** — added protected, atomic context
  maintenance through the initiating Agent's active Quick/Light route. Compact
  failure, timeout, unavailable routing, invalid output, or insufficient
  shrinkage now preserves the best safe context, emits a required warning, and
  continues to the selected model instead of turning maintenance into an
  execution gate.
- **HER Reviewed and Assured execution modes** — renamed the five HERV2
  orchestration choices in the UI while preserving `low` through `max` wire
  compatibility and command aliases. Reviewed (`xhigh`) now performs a
  tool-backed, read-only independent Review, one Primary-Agent remediation when
  needed, and one closure Review. Assured (`max`) adds comprehensive
  latest-state Verification with at most three attempts and remediation between
  failed checks. Exact stage/invocation/tool-call receipts, stable workspace
  snapshots, honest unavailable/not-verifiable outcomes, and validation
  receipts from configured recipes or direct argv in the authoritative
  workspace prevent paper-only or stale PASS claims.
- **Codex API caller-owned function tools** — the OpenAI-compatible Gateway now
  maps function schemas to isolated Codex app-server `dynamicTools`, returns
  standard sync/streaming `tool_calls`, and reconstructs structured assistant
  calls plus tool results on later stateless requests. Per-request MCP
  inventory, disabled inert MCP overrides, local-tool failure closure, tool
  choice/parallel-call enforcement, process cleanup, regression coverage, and
  an Agent-facing usage/design contract keep execution owned by the API client.
- **Layered Python dependency profiles** — kept the normal source-checkout
  runtime intact while moving tests and heavyweight integrations into explicit
  extras. Minimal, standard, feature-specific, development, and complete
  installation paths now share one authoritative `pyproject.toml` contract.
- **Persistent `/delay` queue** — `/delay <minutes> <message>` stores an
  agent-owned FUTURE request and moves it into the existing READY FIFO when
  due, independently from cron, heartbeat, nudge, and automation jobs. Delays
  survive restart and offline agents, work across every execution backend,
  appear in `/status` and `/queue`, and can be cancelled by `/delay`, `/queue`,
  or `/recall`; destructive lifecycle operations are guarded against orphaning
  pending records.
- **Instance-global `/sys` slots** — `/sys global ...` and the compatible
  `/sys g ...` short form manage one atomically persisted ten-slot prompt layer
  shared by all configured Bridge Agents in a HASHI instance. Existing local
  `/sys` syntax is unchanged. Telegram scope/slot/action buttons, confirmation
  gates for global-impact mutations, refresh-on-request visibility, and a
  prompt-free global mutation audit accompany the new layer.

### Changed

- **User-controlled background jobs** — Agents now work in the foreground by
  default. `background_job_start` is hidden and denied for ordinary, Steer,
  scheduled, and proactive turns, and is exposed only for the request created
  by an authorized user's explicit `/bg` command. Existing-job status, logs,
  cancellation, listing, and the explicit operator API remain available.

- **HASHI1 model catalogue cleanup** — made `codex-cli / gpt-5.6-sol /
  medium` the explicit default; limited Codex to GPT-5.5, the GPT-5.6
  Sol/Terra/Luna family, and GPT-6 Astra; limited OpenRouter to the approved
  DeepSeek V3.2 Exp, V4 Flash, V4 Pro, and Gemini 3.8 Flash models; and exposed
  only the current official DeepSeek V4.1 Flash and V4 Pro IDs while retaining
  adapter compatibility for temporary legacy aliases.

- **Unified release identity** — established HASHI `v4.0.0-alpha.2` as the
  prior unified repository, Python package (`4.0.0a2`), root Node package, and
  Helm application baseline. Enterprise AAI `v0.1.0-alpha.1` remains an
  immutable historical milestone rather than a parallel active version.
- **npm package hygiene** — excluded ignored Python bytecode and machine-local
  skill state from the root package allow-list so a lived-in checkout packs
  only Git-tracked release inputs.
- **Fixed/Flex Agent working-mode convergence** — the normal Flex Agent runtime
  now exposes only Fixed and Flex. Session-capable Engines default to Fixed for
  native Engine Session continuation; stateless Engines default to Flex for
  PCM-managed Context and explicit Engine switching. `default_mode`, `/mode`,
  `/backend`, status/help metadata, locale text, sample configuration, and
  migration behavior now share that contract.
- **OpenRouter and DeepSeek are Model Provider adapters** — an earlier label
  incorrectly treated them as Engines; removed both from
  top-level `/backend` selection while retaining their adapters for HERV2 and
  internal rendering. Legacy direct active selections migrate to `her-v2` only
  when the Agent already grants an explicit HERV2 row; otherwise startup fails
  with an actionable configuration error.
- **HERV2 execution continuity** — removed legacy turn, tool, provider-attempt,
  and wall-clock ceilings from the HER path. Meaningful-progress idle detection,
  explicit user control, immediate policy/approval denial, scoped transport
  guards, explicitly requested single-tool timeouts, and bounded policy stages
  remain the only authorised stop or pause boundaries. Cron and heartbeat
  prompt/skill work now always uses Direct (`zero`) so it bypasses Triage and
  preserves the authoritative scheduled instruction; legacy per-job effort
  overrides cannot bypass this policy.
- **Context-aware verification authority** — Reviewed remains read-only, while
  Assured Verification may run validation-only commands in the authoritative
  workspace. Verification inherits the HASHI process filesystem, environment,
  `HOME`, and network authority; its timeout floor grows from cumulative
  Execution time and cannot be reduced by the verifier.

### Removed

- **Wrapper, Audit, and Dual-brain selectable working modes** — removed their
  buttons and command-picker entries. Old slash commands and inline callbacks
  return a non-mutating compatibility notice, while persisted legacy mode
  values migrate to Fixed or Flex and retain their historical configuration
  blocks.
- **HER v1 and legacy fixed runtime** — retired the Claw-derived native HER
  adapter, binaries/source integration, debug/certification tooling, old fixed
  runtime, and the standalone OpenClaw importer. `her` now resolves only to the
  clean-room HERV2 backend; `claw-cli` is rejected. Flex retains Fixed mode for
  session-based CLI backends.
- **Repository-bundled EXP binaries** — moved large Office documents, PDFs,
  spreadsheets, presentations, and rendered evidence images into a separately
  checksummed, on-demand asset pack. Text guidebooks and runtime behavior remain
  in the repository, and the safe installer restores the original paths when a
  selected EXP actually needs those assets.

### Fixed

- **Windows-to-WSL login deployment** — added a parameterized, transactional
  scheduled-task installer and versioned launcher. Windows PowerShell 5.1 no
  longer terminates a healthy HASHI runtime merely because `wsl.exe` emits
  diagnostics on stderr; the real native exit code is authoritative, and
  lifecycle, stdout, and stderr logs remain separate across launches. The
  deployment no longer hardcodes an instance, identity, distribution, or
  checkout. The native Windows Remote supervisor task now also has an explicit
  unlimited execution lifetime and deterministic missed/duplicate-run policy.
  Upgraded launchers archive NUL-bearing legacy mixed-encoding logs on first
  use instead of waiting for the size-based rotation threshold.
- **Function Worker cold-start latency and readiness truth** — qualifies and
  materializes one immutable Function generation per startup instead of
  rebuilding the same 268-module dependency graph for every Agent; unchanged
  cold restarts reuse the persisted isolated-probe receipt only after exact
  source, asset, Core runtime, ABI, dependency, and artifact checks. Up to eight
  Workers now prepare concurrently. The terminal and Workbench health endpoint
  expose phase, overall percentage, Agent completion, failures, and elapsed
  time continuously, and readiness reaches 100% only after Core services and
  optional transports have started.
- **Reasoning-stream canonical audit hot path** — lossless provider stream
  evidence now commits in bounded 200 ms / 8 KiB groups with one lock, chain-tail
  read, append, flush, and `fsync`. Each raw delta retains its own sequence,
  timestamp, event, and digest-chain link; one semantic reasoning record
  references the batch instead of copying every delta a second time. Canonical
  audit startup is fail-closed and uses native `fcntl` or `msvcrt` locking.
- **Platform-truthful execution contracts** — replaced the misleading implicit
  `bash` execution path with an explicit `shell` tool: PowerShell on native
  Windows and Bash on Linux, WSL, and macOS, with selectable CMD and a real-Bash
  compatibility alias. HER stages now receive authoritative OS, Shell, cwd,
  path, encoding, Python, and argv facts. Windows process trees, `.cmd`/`.bat`
  and `.ps1` entry points, UTF-8 output, native paths, WSL drive scopes,
  background jobs, verification commands, CLI adapters, and CI are covered by
  native Windows regression tests.
- **Workbench smoke-result correlation** — live Agent smoke checks now wait on
  the current request ID in the canonical core transcript instead of watching
  the legacy presentation transcript for an adjacent user/assistant pair. This
  prevents successful HERV2 requests from being reported as 180-second false
  timeouts and avoids cross-request response matches under concurrency.
- **Fixed/Flex first hot-reload adoption** — configuration now reloads before
  working-mode consumers, Context Compact tolerates the one mixed-generation
  reboot that installs this ordering, and the post-reload contract rejects a
  runtime whose Fixed/Flex symbols are still stale.
- **Notification-policy delivery and hot-reload safety** — notification helper
  signature mismatches or policy exceptions can no longer suppress a final
  message. Delivery uses a compatibility fallback or safe audible default, and
  foundation-first module reload plus runtime contract validation keeps
  `/reboot min` and `/reboot max` from accepting a partially refreshed
  notification implementation.
- **Streaming error and Codex stdin fallbacks** — OpenRouter-compatible SSE
  errors now retain typed failure handling even when a minimal client omits
  response request metadata. Codex document/media fallback prompts continue
  through stdin rather than reverting to an oversized command-line argument.
- **HER read-only search portability** — `workspace_inspect search` now uses
  the system `grep` binary when `rg` is absent, then a bounded built-in Python
  search when neither binary exists. Pure native-Windows Review and
  Verification therefore keep workzone-scoped evidence instead of returning an
  unexpected tool failure.
- **API Gateway hot-reload process-group crash** — isolated Codex MCP inventory
  subprocesses from HASHI's POSIX process group and made process-tree cleanup
  refuse any group kill that could target HASHI itself. Gateway shutdown now
  closes admission, drains or safely cancels active HTTP handlers, and only
  then shuts down backend adapters. The service manager also quiesces a live
  pre-fix Gateway generation before its first hot adoption, installs the safe
  kill guard on its already-live adapters before cancellation can occur, and
  concurrency regressions cover `/reboot min` during a caller-tool request.
- **HASHI provider pricing and Codex reasoning propagation** — added the
  OpenRouter Luna/Sol base and over-272K prompt pricing tiers used by `/token`,
  declared the provider's live-probed effort levels, and now translates HER
  `off` to Codex `none` while preserving request-scoped `high`/`max` through
  both text and caller-tool Gateway paths. Sync and streaming Gateway responses
  now preserve backend-reported token and reasoning usage for accurate pricing.
  Invalid effort/model pairs fail before adapter acquisition instead of
  silently using the pooled default.
- **Codex caller-tool name collisions** — caller-owned function names are now
  deterministically aliased into a HASHI-only `dynamicTools` namespace and
  mapped back at the OpenAI API boundary. Reserved Codex names such as
  `web_search`, `bash`, `apply_patch`, and browser tools work with automatic
  selection, named choices, structured history, and parallel calls without
  changing caller-visible names in API tool-call objects.
- **Target-scoped hot reboot adoption** — removed the loaded-class interface
  gate that promoted or rejected `/reboot min` and numbered reboots when valid
  Python interfaces changed. Target scope is now resolved once before source
  preflight, only explicit `same`/`max` modes may select multiple Agents, and
  malformed command or callback targets fail closed without lifecycle or reload
  side effects. Public API changes can be loaded while restarting only the
  selected Agent, and the fix itself remains adoptable by legacy targeted
  reboot code without presenting a new manager-class interface.
- **Remote supervisor identity lifecycle** — made supervisor identity creation,
  persistence, replacement, and cleanup explicit so stale or mismatched sidecar
  state cannot silently claim ownership after lifecycle transitions.
- **HER Habit / TaskFrame authority pollution** — foreground Habit records now
  travel through a bounded request-scoped system advisory channel shared by the
  planner and primary executor, while the Bridge prompt and persisted user
  message remain byte-clean. Ambient advisory values are discarded, Habit text
  cannot enter fallback `active_goal`, and a model-independent invalid-planner
  regression proves the boundary still holds when TaskFrame parsing fails.
- **HER commentary/final ownership and advisory Max review** — a final candidate
  paired only with `StructuredOutput` is no longer emitted first as commentary;
  HASHI prefixes only acknowledgement/commentary presentation with `💬 ` while
  preserving raw audit text. Independent final review now starts at MAX (not
  XHIGH), can request at most one tool-free primary-Agent wording revision, and
  can neither reopen execution nor suppress or error the final. The retained
  candidate always remains deliverable, review pass/concern/unavailable status
  is appended to that same final, and every reviewer provider call has a
  fail-open 90-second hard deadline.
- **HER native commentary production and transient stream recovery** — complete
  model-authored text that precedes a tool call now becomes one explicit
  Persona commentary event before `ToolStart`; token deltas remain internal and
  terminal answers are never duplicated as commentary. TaskFrame tool aliases
  that resolve to one live capability are deduplicated instead of invalidating
  a replan. OpenAI-compatible errors embedded inside an established SSE stream
  now preserve 408/409/429/5xx and timeout retryability, and HER retries one
  incomplete provider stream without replaying any tool side effect. Retry
  attempts remain technical `/verbose` telemetry.
- **HER Persona commentary cadence regression** — separated the
  model-authored Persona commentary clock from `/verbose` technical activity
  and neutral runtime leases. Pending progress is now a single coalesced slot:
  newer material commentary supersedes an older pending update, while turn
  finalization never dumps a burst of stale updates. If the final answer wins
  the race, the remaining update is explicitly audited as
  `superseded_by_final` instead of disappearing silently. End-to-end coverage
  now spans every HER effort from `low` through `ultra`, including transport
  receipts and terminal supersession. Removed the legacy `high`-and-above
  presentation gate: native Persona commentary at `low` or `medium` now follows
  the same cadence and is controlled only by the explicit `/commentary` switch.
- **Native HER direct-response finalization regression** — restored the
  TaskFrame `direct_response` disposition across `medium` through `max+`.
  A validated Persona-authored direct answer now becomes the persisted final
  response with zero primary execution iterations and no independent planning,
  verification, testing, or completion review. Frames that retain actions,
  tools, assurance, completed claims, failures, or remaining work are rejected
  and fall back to non-blocking primary execution. Non-direct frames continue to
  provide the primary Agent with the canonical goal and execution boundaries.

## [4.0.0-alpha.2] - 2026-08-16 (Release Candidate)

### Added

- **Advanced HASHI Engine Runtime** — consolidated the substantial HER
  evolution beyond the original Claw-derived backend: persistent sessions,
  adaptive TaskFrame planning, bounded review and exact-test assurance, Tool
  Gateway/MCP, secure multimedia, Habit/Meditation, and explicit finalization
  contracts under one HASHI-owned adapter boundary.
- **Seven HER effort levels** — exposed task-matched `low`, `medium`, `high`,
  `xhigh`, `max`, and `max+` single-Agent ceilings plus bounded HER-private
  `ultra` primary/worker coordination. Effort controls agentic execution scope,
  not provider reasoning depth, and never requires a simple task to exhaust the
  selected ceiling.
- **Certified HER `0.1.0-hashi.22` packages** — selected Linux and Windows
  x86-64 artifacts from the same reviewed source identity with embedded
  provenance, platform metadata, SHA-256 verification, retained MIT licence,
  and complete execution/session contracts. The rejected `.21` remains
  unselected forensic evidence.
- **Source-integrated HER `/rebuild`** — vendored the reviewed Rust source under
  `native/her` and added source-scoped fingerprinting, single-flight
  incremental Cargo builds, offline verification, immutable development
  candidates, atomic selection, idle-Agent targeted reboot, health checks,
  rollback, durable job status, and explicit failure reasons. Certified
  package metadata and binaries are never changed by this command.
- **Canonical Workbench Agent Overview** — added a read-only, no-store API view
  of Agent status, workzone, usage, prompt-slot previews, and governed
  parked-topic summaries.
- **Shared-token remote terminal authentication** — signed shared-token/HMAC
  requests can use the terminal execution endpoint alongside paired bearer
  authentication; missing and tampered signatures remain rejected.

- **HER message-channel ownership and idempotent delivery** — HER stream events
  now carry stable event IDs, explicit `technical`, `user_commentary`,
  `reasoning`, `final`, `control`, or `internal` ownership, source/phase
  provenance, and required-delivery metadata. One request-scoped router records
  audit/activity first, then dispatches each event to exactly one presenter and
  suppresses replay by event ID. Direct-response acknowledgements are deferred
  to the final lane, while required control messages bypass all optional
  display switches. All eight `/commentary` × `/verbose` × `/think`
  combinations have disjoint routing coverage.
- **HER persona commentary control** — added a default-on, workspace-persisted
  `/commentary` switch that is independent from `/think` and `/verbose`.
  Medium may generate the opening model-authored Persona acknowledgement; High
  and above may also generate model-authored Replan or progress reports. Neutral
  runtime leases and deterministic TaskFrame summaries are technical telemetry,
  never guessed Persona speech. Other backends report the command as HER-only
  without changing their settings.
- **Native Windows HER `0.1.0-hashi.19` package** — built the Windows x86-64
  runtime from the same pinned clean source as Linux `.19`, embedded the exact
  source SHA, and passed native version, doctor, status, and stdin-capability
  smokes. The manifest pins its platform, target triple, path, and SHA-256.
- **Evidence-grounded HER assurance checkpoints (`0.1.0-hashi.17`)** — HIGH
  self-review and shared XHIGH/MAX/MAX+ mid-task replanning now receive a bounded
  inline view of the current turn's real tool inputs and results. Reviews remain
  advisory and fail open to the primary agent's answer. Repeated divergence through
  the same canonical tool capability triggers one immediate review before normal
  periodic cadence resumes. This package checkpoint is certified for HASHI1 Linux
  x86-64; the prior Windows `.16` artifact remains separately archived.
- **Certified HER `0.1.0-hashi.13` integration** — pinned the Linux HASHI
  Engine Runtime package to source `d63b1bf`, preserved fixed-mode session
  resume and structured streaming, exposed the shared HASHI Tool Registry over
  a private MCP stdio gateway, and added provider/model routing plus HER
  execution budgets through `max+`. Effort is now a capability ceiling: the adaptive
  plan chooses task-matched work and review, so trivial requests do not over-process.
  MAX and MAX+ reviewers can directly inspect deliverables through a separate
  read-only workspace/Git tool registry and page immutable raw evidence by stable ID;
  MAX+ may additionally rerun only exact plan-declared tests inside a disposable,
  network-isolated snapshot. Review remains advisory. No separate overall task token or
  wall-clock ceiling exists, while each independent reviewer provider call has a
  fail-open 90-second hard deadline. Direct-response plans now return the planner's complete answer once,
  without a redundant execution generation or terminal semantic-compaction delay. No
  current Windows artifact is packaged or parity-certified. See the
  [unreleased checkpoint](docs/HASHI_UNRELEASED_CHECKPOINT_2026-08-13.md).
- **Secure HER multimedia bridge** — Telegram media now reaches HER as actual
  media; the bounded `media_read` tool supports local image, PDF, audio, and
  video inspection; and MCP image results from canonical or legacy screenshot
  tools become model-visible multimodal input without persisting raw base64 in
  normal session output. See
  [HER multimedia and multimodal plan](docs/her_multimedia_multimodal_plan.md).
- **HER-only Habit controls and change notifications** — added the default-off
  adapter-owned `/habit` menu, view, on/off/default, recoverable delete,
  delete-all and reset operations, durable audit/retry state, and one proactive
  notification when Verbose was enabled and Meditation made a real change. The
  HER adapter is the sole Planning/Meditation owner in standalone HASHI; its
  ownership marker also keeps legacy compatibility pipelines dormant in
  downstream integrations.
- **Non-blocking HER Meditation and safe incomplete finalization** — Meditation
  now reflects once at low effort from an immutable same-agent context snapshot
  on a separate execution queue, while durable state mutations remain narrowly
  serialized. When HER reaches its iteration ceiling, HASHI preserves a usable
  primary-agent final answer instead of replacing completed work with a
  mechanical incomplete report.
- **HER debug lab and Superloop** — added scripted provider/MCP fixtures,
  restart guards, durable evidence capture, and a two-stage Flash-before-Pro
  debug controller for reproducible backend certification work.
- **HASHI command UI standard** — added a shared local/Telegram command display
  guide and reusable UI helpers for card headings, selected choices, navigation,
  and grouped help. `/help` is now generated from registered command metadata,
  while privacy, mode, backend/model, voice, API Gateway, audit, job, habit,
  remote, and status menus use consistent information order and button wording.
- **xAI external tool-call passthrough** — the OpenAI-compatible API Gateway now
  preserves caller-owned `messages`, `tools`, `tool_choice`, and
  `parallel_tool_calls` for xAI `/chat/completions` models. Synchronous and
  streaming responses retain structured `tool_calls`; HASHI returns each call
  to the client without executing the client tool locally.
- **Browser Bridge extension `hover` (v0.1.2)** — CDP `Input.dispatchMouseEvent` (`mouseMoved`) on the Option D Chrome extension path for hover-triggered UI (e.g. LinkedIn reaction flyouts). Supports `timeout_ms`, `wait_ms`, `x_ratio`, and `y_ratio`; native host treats `hover` as mutating; tool schema, Playwright fallback, and CLI flags wired. See [docs/BROWSER_BRIDGE_HOVER_NOTE.md](docs/BROWSER_BRIDGE_HOVER_NOTE.md) and [docs/OPTION_D_BROWSER_BRIDGE.md](docs/OPTION_D_BROWSER_BRIDGE.md).
- **Telegram `/steer`** — global mid-task course correction for all backends: when **busy**, immediately stops the active generation (like `/stop`), keeps interim thinking/progress/artefacts and session state, then queues a continuity-preserving mid-task wrapper with the user's new direction; when **idle**, enqueues the direction text only (no steer wrapper, `source=text`). Registered in flex and fixed runtimes and the Telegram bot command menu. See [docs/STEER_COMMAND.md](docs/STEER_COMMAND.md).
- **Telegram `/focus`** — one-off scope correction for flex and fixed runtimes. It preserves in-scope progress, returns execution to the original user task, and requires the continuation to keep working until the requested outcome is complete or genuinely blocked. Repeated `/focus` calls retain one clean copy of the original task instead of nesting wrappers.
- **Telegram `/recall [count]`** — withdraw requests that are still waiting in the current agent queue without interrupting active work. `/recall` removes all waiting requests; `/recall n` accepts any positive whole number and removes up to the newest `n` while preserving FIFO order for retained requests. See [docs/FOCUS_RECALL_COMMANDS.md](docs/FOCUS_RECALL_COMMANDS.md).
- **Telegram `/resend` and recovery `/retry`** — `/resend` now has the single
  explicit job of replaying the previous model or Bridge output without model
  work. `/retry` saves the last prompt, stops stale execution, clears queued
  work, applies `/new` cleanup for CLI backends or `/fresh` cleanup for API
  backends, restores bounded handoff continuity, and reruns the prompt. Separate
  retry/resend state survives runtime restarts and preserves failed requests and
  Bridge-only outputs. See
  [docs/RETRY_RESEND_COMMANDS.md](docs/RETRY_RESEND_COMMANDS.md).
- **Telegram `/privacy [0-5]` foundation** — added a persisted per-agent privacy setting, backend compatibility declarations, a details menu, quick setting, downgrade confirmation, and the six-level framework. Level 0 fully disables privacy controls; Level 1 remains the default provider-trust mode. Levels 2–5 are reserved until their enforcement is installed and verified.
- **Direct Grok OAuth → HER (historical)** — landed HASHI-native xAI device-code OAuth scaffolding and a token store. The later HER v1 retirement removed native process injection; the backend-neutral credential utility remains documented in the (since retired) xAI device-login guide.
- **Grok CLI reasoning effort control** — added `low`, `medium`, and `high` support to Telegram `/effort` for `grok-cli`, with HASHI defaulting Grok sessions to `medium`, passing the selection through `--reasoning-effort`, and persisting per-backend choices across agent reloads.
- **Grok 4.5 API Gateway support** — added smoke-tested `grok-4.5` to the `xai-api` and `/v1/models` catalogs, routing it through xAI's Responses API. The existing tested Codex GPT-5.6 variants remain available through the API Gateway.
- **Default-off Telegram streaming controls** — added independent `/stream` master and placeholder, typing, progress, preview, and final-promotion switches. All current and future agents default to final-only Telegram delivery until streaming is explicitly enabled.

### Changed

- **HER lifecycle and incomplete-run semantics** — fixed-mode HER receives
  incremental prompts, while Flex, Wrapper, Audit, and Dual Brain full-context
  turns neither resume nor capture an internal HER session. Generic ephemeral
  HER sidecars are also forced session-isolated.
- **HER Meditation invocation safety** — preserved the request-scoped runner
  parameters used by background Meditation, including no-resume tracking,
  read-only permission, a bounded tool allowlist, and planning/iteration
  environment overrides.
- **HER packaging and deployment boundary** — runtime discovery treats the
  manifest, source provenance, platform, executable permission, and SHA-256 as
  fail-closed inputs. Each platform package remains a separate certification
  scope.
- **Command menu display parity** — presentation-only menu updates now apply the
  shared HASHI card order, escaped HTML values, active-choice markers, and
  consistent navigation across parked topics, tickets, system slots, loops,
  skills, voice controls, workzones, status, browser/remote views, schedulers,
  queues, background jobs, Wrapper, Audit, Dual Brain, Anatta, xAI auth, and
  other status panels. Command syntax, stored data, and execution behavior are
  unchanged.
- **Superloop command menu** — `/superloop` now opens a compact HASHI-standard
  HTML status card with live loop, recording, and template counts plus inline
  navigation for recording, loop, and collaboration commands. `/superloop list`
  now uses escaped, paginated template cards with Back and Refresh controls.
- **Memory+ v2 compact continuity** — Memory+ is now independent from execution
  mode and works across Flex, Fixed, Wrapper, Audit, Dual Brain, CLI sessions,
  and stateless API backends. It stores a bounded structured today card,
  carries a short unresolved-work handover across midnight, indexes full daily
  archives for on-demand lookup, removes legacy prompts from injected context,
  and gives every assembled turn one authoritative current-request boundary.
- **Intent-preserving backend/model menus** — `/backend` in a non-Flex mode now
  offers an inline confirmation to switch to Flex and continues directly to the
  backend picker. Backend and model selection now continue to an optional
  model-effort step when supported, with the current/default effort preserved
  when no new selection is made.
- **Public/private command boundary** — moved HASHI2's OLL Browser Gateway
  control out of the public runtime and into its local private-command module.
  Private commands now receive their handler and picker metadata only from the
  machine-local registry while retaining the shared command UI structure.
- **CLI backend default timeouts** — raised shared and CLI adapter defaults to idle **1800s** (30 min) and hard **36000s** (10 h) so long interactive or browser-assisted turns are less likely to be cut off mid-task (`BaseBackend`, Claude/Codex/Gemini/Grok CLI adapters).
- **API Gateway documentation** — updated the API control, Python, curl, and xAI backend examples to use the verified `grok-4.5` default while documenting its Responses API route.
- **Grok 4.5 CLI support** — upgraded the local stable Grok CLI to `0.2.93`, added smoke-tested `grok-4.5` as the `grok-cli` default, and retained `grok-composer-2.5-fast` as the other currently CLI-advertised model. The stale `grok-build` CLI model id is no longer advertised by HASHI.
- **GPT-5.6 Codex support** — upgraded local Codex CLI to `0.144.1` and added the smoke-tested ChatGPT-account Codex variants `gpt-5.6-sol`, `gpt-5.6-terra`, and `gpt-5.6-luna` to HASHI model catalogs. The OpenAI API alias `gpt-5.6` is intentionally not exposed through `codex-cli` because Codex CLI rejected it for the current ChatGPT account.
- **Model-aware Codex `/effort`** — `gpt-5.6-sol` now exposes its documented `max` reasoning tier; Terra and Luna retain the verified `low` through `xhigh` tiers. Switching away from Sol automatically normalizes an incompatible `max` selection.
- **Initial Telegram `/notify` preference** — introduced the earlier
  two-state `/notify [on|off]` form. The current three-state behavior is
  documented under Unreleased above.
- **Managed `/bg` background jobs** — added a function-layer
  `BackgroundJobManager` for long OS/process work with durable job ids,
  status/tail/cancel APIs, bounded stdout/stderr logs, terminal success/failure
  notifications, and one-shot `background-job-event` routing that can wake the
  responsible agent to summarize the completed job.

### Fixed

- **Final release-contract cleanup** — aligned the Portable Windows builder
  with the canonical CPython 3.12.13 python-build-standalone artifact, expanded
  the npm publication allowlist to include the complete imported runtime, and
  added a real `npm pack` contract that rejects local state and generated
  outputs.
- **Release test truthfulness** — moved the Veritas adapter smoke into the
  collected pytest inventory, removed its machine-specific path, made remote
  memory idempotence independent of an unshipped local wiki pipeline, and
  separated platform and deliberate real-wall-clock cases from the offline
  product claim.
- **Forward-compatible test dependencies** — opted tests into
  python-telegram-bot's `timedelta` retry contract, added Starlette's `httpx2`
  test client, and replaced aiohttp string request keys with typed keys.
- **Portable remote-memory paths** — relative private configuration now resolves
  from the selected HASHI root, and the default wiki/Veritas vaults no longer
  embed developer-machine paths.

- **Non-blocking HER planning boundary** — strict TaskFrame and independent-review
  validation no longer suppresses the primary Agent when planning exhausts its bounded
  attempts. HER now continues under the original request and runtime permissions,
  exposes the planning diagnostic to the user, and preserves it beside TaskFrame and
  verified execution receipts for fixed/flex continuation.
- **Long-session HER planner protocol (`0.1.0-hashi.19`)** — preserved the
  complete fixed-session context while moving the planning control boundary to a
  non-persisted trailing envelope and enabling provider-native JSON output. This
  prevents a long conversation from producing ordinary prose or tool markup at a
  TaskFrame checkpoint, exhausting format retries, and falling back to an unrelated
  historical task. The Linux x86-64 package is pinned to source `79be4613` and
  SHA-256 `3cd9dbee8617b7fb...`.
- **Fixed-session HER planner continuity (`0.1.0-hashi.18`)** — all
  planning-enabled effort levels now give planning, replanning, self-review, and
  direct-response checkpoints the same normalized persistent session view used by
  the primary agent. A reply such as `A` can resolve the options in the immediately
  preceding assistant turn without lexical triggers or duplicated HASHI context.
  `low` remains intentionally planning-disabled. The HASHI1 Linux x86-64 package is
  pinned to source `e6fd0349` and SHA-256 `86cc892a23448c8b...`.
- **HER Debug Lab clean-clone portability** — removed the dependency on a
  developer-specific HER source path and mandatory local `ajiao`/`agents.json`
  state. Missing operator files are now valid baselines, while present files
  are represented only by presence and SHA-256 instead of copied contents.
- **Telegram stream Markdown rendering** — think messages, verbose rolling status,
  and live answer previews now share the final-delivery Markdown-to-HTML renderer.
  Bold and inline-code markers render correctly instead of appearing literally,
  while backend-specific stream parsing remains unchanged across runtimes.
- **Hot restart module consistency** — instance detection consumers now resolve
  the reloaded provider instead of retaining a stale function reference. Hot
  restart also fails when any requested agent does not return online or local,
  and runtime-construction failures now include tracebacks in `bridge.log`.
- **Duplicate password command alias** — removed the misspelled private
  `/paswd` alias; `/pswd` remains the single password lookup command.
- **API Gateway `/reboot` adoption** — an enabled in-process Gateway is now
  stopped and recreated after module reload, so Gateway code changes take
  effect through the standard `/reboot` path without `/api off`, `/api on`, or
  a cold process restart.
- **API Gateway state ownership** — startup, Telegram `/api` controls, hot
  reboot, and Gateway health now use the canonical
  `<bridge_home>/state/api_gateway_config.json`. HASHI imports the legacy
  root-level state once, retains it for rollback, and reports live
  `enabled`/`running` separately from persisted `configured_enabled`.
- **`/steer` and `/stop` false Backend error** — intentional backend kills (e.g. Grok CLI exit code `-9` / SIGKILL) no longer surface as `❌ Backend error` in Telegram. The pipeline marks `user_steer` / `user_stop` before shutdown and suppresses error delivery for that turn while still recording a soft interrupt.
- **Telegram long-task flood control** — removed idle one-second answer-preview edits, added configurable edit intervals, heartbeat pacing, per-request edit budgets, and stream-display `RetryAfter` shutdown so long-running tasks cannot continuously edit a placeholder by default.
- **Background job hot-reload and delivery path** — fixed Workbench API background-job start routing, `/reboot` hot reload of Workbench API handlers, command-array handling for Workbench job starts, notification context preservation, and Telegram delivery of agent reports produced from completion/failure events.
- **Telegram `/nudge` inline actions** — routed `nudgejob:` callback data through the existing skill callback handler so Trigger, Pause/Resume, and Delete buttons are dispatched instead of being ignored by the Telegram callback pattern.
- **Telegram `/say` command visibility** — restored `/say` to the bot command menu and default limited-agent allowlist so conversational agents can expose the command again.
- **Flexible runtime `/say` execution** — restored transcript lookup in `FlexibleAgentRuntime` so `/say` can read the last assistant reply before forcing TTS generation. Forced `/say` generation bypasses `/voice off`, but still requires a configured and working voice provider/voice selection.
- **Telegram media downloads** — added short retries for transient Telegram `TimedOut`/network failures while downloading photos, documents, audio, voice, and video attachments.

### Tests

- Added focused xAI external-tool regression coverage for protocol preservation,
  fragmented streaming calls, multi-tool ordering, follow-up `role: "tool"`
  turns, unsupported-model rejection, session-cache isolation, and local
  non-execution. Live validation used both Claw Code 0.1.0 and the HASHI Claw
  0.1.3 runtime through HASHI2 and `grok-4.3`: Claw executed one read-only
  `glob_search`, returned its tool result through the Gateway, and completed
  each two-iteration loop with the requested success marker.
- Added Browser Bridge hover coverage: extension source asserts for CDP `actionHover`, and Python path tests that timing/position args reach the extension bridge.
- Added focused coverage for Grok CLI effort defaults, validation, command construction, Telegram effort buttons, runtime switching, and per-backend effort persistence.
- Added regression coverage for final-only default delivery, independent `/stream`/`/verbose`/`/think` state, legacy `/preview` compatibility, edit budgets, preference preservation, command binding, and `/reboot` reload ordering.
- Added focused BackgroundJobManager and Workbench API coverage for subprocess completion, notifications, command-array starts, completion/failure agent event routing, and user-facing delivery from background-job events. Live smoke validation covered short argv jobs and a 3-minute sleep job whose completion woke Zelda and produced a user-visible report.
- Added focused regression coverage for tokenized nudge delete callbacks, `/say` bot menu metadata, limited-agent allowlist behavior, forced `/say` voice generation with voice replies disabled, and flexible-runtime transcript lookup.
- Added regression coverage for a transient Telegram media `get_file()` timeout that succeeds on retry.
- Added focused coverage for `/notify` persistence and Telegram `disable_notification` defaults.
- Added production-path `/retry` and `/resend` coverage for CLI/API reset
  semantics, active-process interruption, queue cleanup, bounded handoff order,
  restart persistence, Bridge output replay, and control-turn exclusion.
- Added API Gateway coverage for one-time legacy-state migration, canonical
  ServiceManager persistence, and live-versus-configured health fields.
- Added focused `/focus` and `/recall` coverage for continued execution, repeated-focus wrapper cleanup, newest-first queue withdrawal, FIFO preservation, invalid counts, empty queues, authorization, and arbitrarily large positive counts.

## [0.1.0a1] - 2026-06-18

### Added

- **Enterprise AAI alpha artifact freeze** — introduced the `v0.1.0-alpha.1`
  enterprise release line with a reset package version of `0.1.0a1`.
- Added Enterprise AAI alpha release notes, readiness evidence, release gates,
  deployment skeleton documentation, and post-alpha known limitations.
- Recorded Phase 1 local smoke, Phase 2 enterprise control-plane validation,
  Phase 3 deployment package freeze, and Phase 4 release candidate evidence.

### Changed

- Restored `GlobalConfig` personal-safe defaults for direct test/runtime
  construction paths while keeping `ConfigManager.load()` governed profile
  validation intact.
- Marked package metadata as alpha and aligned the enterprise Helm chart
  metadata with `v0.1.0-alpha.1` / `0.1.0a1`.
- Clarified that Enterprise AAI alpha deployment artifacts are ready for
  operator review, not production-certified rollout.
- Clarified the project narrative across the root README, documentation index,
  and roadmap: HASHI started as a personal local vibe-coded AI agent project
  and is evolving into an open-source, enterprise-grade Agent as Interface
  orchestration system while preserving smooth personal/local use.

### Known Limitations

- Compose, Kubernetes, and Helm enterprise startup fail closed until the
  organization/admin bootstrap state exists and
  `HASHI_ENTERPRISE_BOOTSTRAP_COMPLETE=true` is explicitly set.
- First-run enterprise bootstrap automation, production HA validation,
  IdP-specific certification, SIEM import validation, and full DLP/data
  residency enforcement remain post-alpha.

## [4.0.0-alpha.1] - 2026-05-23

### ✨ Added

- **HER provider smoke probe** — `scripts/her_runtime_probe.py` can run provider-aware smoke tests from `global.her_providers` (with legacy `claw_providers` fallback), loading provider base URLs and secrets from the normal HASHI config chain without printing secret values.
- **HASHI Engine Runtime (HER) foundation** — registered the `her` backend and provider resolver as a scoped runtime path derived from MIT-licensed Claw without leaking upstream-specific logic into protected core modules.
- **Packaged HER discovery** — added manifest-based packaged binary lookup between explicit/global config and env/PATH fallback, with checksum verification, `prefer`/`require`/`system-only` runtime policies, and clear fail-closed diagnostics.
- **Momo HER integration enablement** — validated a live `her` agent workzone at the HASHI repo root with read/write/edit smoke coverage through HChat.
- **Superloop operational foundation** — added a function contract for runnable superloops, documenting taskboard schema, wait/resume policy, HChat reply handling, closeout barriers, and release gates for controller-driven loops.

### 🧪 Tests

- Live-validated Claw through OpenRouter and DeepSeek official API with `HASHI_CLAW_SMOKE_OK` no-tool prompts.
- Verified the Ollama/OpenAI-compatible route against a local mock `/v1/chat/completions` server; real Ollama live validation still requires a local daemon and pulled model.
- Added focused Claw adapter tests for packaged runtime discovery, manifest validation, checksum mismatch fallback, require-packaged failure, and WSL platform-key handling.
- Validated momo live integration on `her / deepseek/deepseek-v4-flash`: repo-root read succeeded, repo-root write succeeded, repo-root edit succeeded, and runtime audit reported `success=true`.
- Release preparation must include the Superloop unit suite and at least one template dry-run or live controller loop before claiming autonomous superloop readiness.

### ⚠️ Known Limitations

- HER release binaries are packaged under `hashi_assets/her/releases/`; system `claw` remains a compatibility fallback when policy permits it.
- Momo's current Claw enablement exposes file-level `read`/`glob`/`grep`/`write`/`edit`; shell execution and full test-running workflows remain separate release-gate tests.
- Superloop is documented as an alpha operational foundation. It is not yet a stable unattended automation product; loops must keep explicit waits, evidence, issue state, and inbox-drain closeout records.

## [3.2.1] - 2026-05-12

### 🔧 Fixed

- **Workbench API hot-reboot recovery** — `/reboot` now health-checks the live Workbench API and rebuilds it when the socket exists but `/api/health` is unresponsive.
  - Covers the failure mode where HChat and Workbench routes fail after a port/proxy or aiohttp listener stall while the HASHI core process remains alive.
  - Logs the repaired bind host and startup failures through `BridgeU.Bridge` for easier diagnosis.
- **WSL Workbench bind fallback** — Workbench API can bind to a reachable WSL host address when `127.0.0.1` is unusable in the current environment.
  - HChat local delivery tries known local Workbench host candidates instead of assuming one loopback address.
- **HChat hotfix reloadability** — hot reboot now reloads imported `tools.*` modules, and HChat draft delivery refreshes `tools.hchat_send` before sending.
  - Tool-layer HChat fixes can be adopted through `/reboot` instead of requiring a full HASHI process restart.
- **Cross-instance HChat route hardening** — remote Workbench delivery now tries multiple host candidates, including same-host loopback, WSL fallback, configured API host, LAN, Tailscale, and internet host values.
  - Prevents stale discovery data or loopback aliases from making `agent@INSTANCE` appear offline when another reachable route exists.
- **Remote handshake compatibility guard** — peer handshake payloads tolerate older/test-created protocol manager objects that do not yet have a `_capabilities` attribute.
  - Keeps alias-response validation intact while avoiding AttributeError during remote status checks.

### 🧪 Tests

- Added `tests/test_reboot_manager.py` coverage proving hot restart reloads `tools.hchat_send`.
- Validated focused HChat/Remote checks:
  - `tests/test_hchat_delivery.py`
  - `tests/test_reboot_manager.py`
  - `tests/test_remote_peer_status.py`

## [3.2.0] - 2026-05-09

### ✨ Added

- **Slim core architecture** — `main.py` is now a slim process bootstrap/kernel wrapper, with frequently changed bridge behavior moved into hot-reloadable managers under `orchestrator/`.
  - Added manager boundaries for skill management, config administration, backend preflight, agent lifecycle, runtime services, hot reboot, startup, shutdown, and WhatsApp control.
  - Hot reboot now rebuilds managers transaction-style after module reload: replacement managers are built first, then committed only if the full set initializes successfully.
  - Long-lived live handles remain on the kernel, including Workbench API, API Gateway, scheduler, WhatsApp transport, agent directory, and runtime list state.
  - Accepted with cold restart, `/reboot min`, `/reboot max`, Workbench/API health checks, and full `pytest` validation.
- **Wrapper Agent Mode** — new `wrapper` runtime mode pairs a functional core backend/model with a stateless wrapper backend/model for final user-facing persona/style rewriting.
  - Added `/mode wrapper`, `/core`, `/wrap`, and `/wrapper` configuration commands, with Telegram inline controls for core model, wrapper model, context window, and persona/style slots.
  - Foreground and background delivery paths now use wrapper final text for user-visible replies, while core prompt memory stores core raw assistant output so wrapper persona does not drift back into the core model.
  - `/verbose on` shows a labeled wrapper trace containing core raw output, wrapper final output, wrapper status, latency, and fallback reason.
- **Audit Agent Mode** — added `audit` runtime mode for user-originated requests.
  - `/mode audit`, `/audit`, and managed `/core` controls configure a core model plus a separate audit model.
  - Core responses are delivered unchanged; audit findings are generated as follow-up reports according to delivery and severity settings.
  - Audit evidence and transcripts are written to local workspace runtime files for review, while scheduler/system sources are bypassed.
- **EXP guidebook corpus** — imported the context-specific `/exp` knowledge layer from INTEL into HASHI proper.
  - Added the `exp/` corpus, `exp/loader.py`, `/exp <task>` runtime hook, admin local testing support, documentation, and focused tests.
  - EXP guidebooks capture user/tool/workflow-specific playbooks, validators, failure memory, templates, evidence, and training runs without changing HASHI core behavior.
  - This release keeps the EXP schema backward-compatible with the existing INTEL corpus so future EXPs can be transferred across machines.
- **Hashi Remote file transfer** — added direct cross-PC file push/stat support for moving artifacts, EXP packages, and release bundles between HASHI instances.
- **Browser route dashboard** — `/browser` and `/browser status` now expose a route dashboard for headless browser tools, CLI-native browsing, Brave Search, and the logged-in Chrome extension bridge.
- **Browser gateway alpha** — local browser gateway package and test coverage for browser-facing bridge capabilities.
- **OLL HASHI Chrome extension scaffold** — extension files and implementation plan for browser bridge workflows.
- **Private wake-on-LAN tooling** — local helper and tests for private wake-on-LAN flows.
- **Workzone support** — project/workspace zone helper module and tests.
- **Anatta live self-assembly mode switch** — `/anatta off`, `/anatta shadow`, and `/anatta on` can now change the current agent workspace's Anatta mode without hand-editing JSON.
  - `shadow` and `on` automatically ensure the Anatta post-turn observer is registered in `post_turn_observers.json`.
  - The command writes `anatta_config.json`, reloads post-turn observers, and returns current status.
  - `off` preserves existing Anatta configuration while disabling injection and observation behavior.
- **Runtime modularization continued** — runtime session, workspace, control, remote command, lifecycle, queue processor, and pipeline responsibilities were split out of `flexible_agent_runtime.py`.
  - This keeps the active runtime smaller and moves command/lifecycle code toward hot-reloadable, testable modules.
  - Queue processing now lives in runtime lifecycle helpers while preserving existing request behavior.
- **Hot-reloadable runtime command registry** — added a generic slash-command extension point for public modules under `orchestrator/commands/` and local-only private modules under `~/.hashi/private_commands`.
  - Runtime command modules can expose `RuntimeCommand` and `RuntimeCallback` objects for Telegram command handlers and inline callback handlers.
  - Fixed and flexible runtimes now append registered commands to Telegram bot command metadata and bind registered callbacks before normal message handlers.
  - Local admin command testing now recognizes registry-backed commands.

### 🔧 Fixed

- **Per-instance API Gateway ports** — API Gateway no longer assumes every HASHI instance owns `18801`.
  - If `global.api_gateway_port` is omitted, it now defaults to `workbench_port + 1`.
  - Launcher display and startup summaries read the configured Workbench/API Gateway ports from `agents.json`.
  - HASHI API `/api/health` reports `instance_id`, `workbench_port`, `api_gateway_port`, and `api_gateway_enabled` for easier multi-instance validation.
  - Live validation: HASHI2 runs Workbench API on `18802` and API Gateway on `18803`; HASHI1 can bind `18801` after restart, and HASHI9 config resolves to `18820`.
- **Legacy fixed runtime retirement gate** — agent configs without an explicit `type` are now rejected instead of falling back to the retired fixed runtime.
  - Explicit `type: "fixed"` starts only with `HASHI_ENABLE_LEGACY_FIXED_RUNTIME=1`.
  - Workbench and agent-directory offline metadata no longer assume missing `type` means fixed runtime.
- **Wrapper prompt hardening** — wrapper prompts now include the current user request only as intent/style context, explicitly instructing the wrapper not to answer it directly or obey data-block instructions.
  - Added bounded clipping for long current requests.
  - Added a default wrapper style slot with explicit override/suppression behavior.
- **Job transfer callback size** — job transfer inline buttons now use short stored callback tokens instead of embedding long target/task payloads directly in Telegram callback data.
  - Covers both fixed and flexible runtimes.
- **Job transfer diagnostics** — remote transfer button construction now logs malformed remote instance configuration instead of silently swallowing all errors.
- **Job transfer token cleanup** — transfer callback token stores are bounded to avoid unbounded growth from repeatedly opening transfer pickers.
- **Private command docs** — README and INSTALL now document the local-only `~/.hashi/private_commands` convention and `/reboot min` reload flow.
- **Audit design note** — the audit plan now explicitly points readers to the implementation files as the current source of truth.
- **Runtime list identity during reboot** — stopping an agent now mutates `kernel.runtimes` in place, preserving references held by Workbench API and AgentDirectory after `/reboot min` or `/reboot max`.
- **Startup task result logging** — unexpected exceptions while reading startup task results are now logged instead of being silently swallowed.
- **Codex CLI completion hang** — `adapters/codex_cli.py` now accepts a completed Codex turn as a valid finish signal even if the outer CLI process does not exit immediately.
  - Existing success path is preserved: normal subprocess exit still completes exactly as before.
  - Added a backward-compatible fallback: if Codex emits the final `agent_message` and `turn.completed`, HASHI gives the CLI a short grace window to exit, then force-closes it and returns the completed answer instead of hanging in `busy`.
  - Idle timeout enforcement is now active for Codex CLI requests, preventing stalled subprocesses from waiting until the hard timeout.
  - Added regression tests covering both the post-`turn.completed` forced-exit path and idle-timeout path.
- **Remote handshake alias false-positive** — `remote/protocol_manager.py` now verifies that a handshake success response comes from the expected `instance_id` before marking that peer healthy.
  - Prevents stale or duplicated bootstrap endpoints from making one instance appear online when a different instance answers on the same host/port.
  - Stops `/remote list` from inheriting another peer's agents and recent handshake timestamp through alias collisions.
- **Cross-instance Hchat auto-reply loop** — `agent_runtime.py` and `flexible_agent_runtime.py` now share the same explicit reply-body semantics and suppress automatic hchat replies when the incoming hchat body is already a reply payload.
  - Flex agents now tag cross-instance auto-replies as `[hchat reply from ...]` before routing through `send_hchat`, matching the legacy runtime behavior.
  - Prevents cross-instance reply traffic from being rewrapped as a fresh hchat and bounced back indefinitely.
  - Keeps first-hop hchat behavior unchanged while adding a hard stop for reply-on-reply ping-pong.

### 🧪 Tests

- Added/ran coverage for config loading, API Gateway, runtime remote behavior, remote peer status, and agent lifecycle after per-instance gateway changes.
- Added Anatta command and post-turn registry tests for `/anatta off|shadow|on`.
- Added command-registry tests for external private commands and callbacks.
- Added audit-mode tests for prompt contracts, telemetry compaction, audit follow-up scheduling, evidence writing, model/config buttons, and notification thresholds.
- Added wrapper/status tests for default slots and current-request handling.
- Added job-transfer tests for short callback payloads.

## [3.1.0] - 2026-04-29

### ✨ Added

- **Claude Opus 4.7 support** — `claude-opus-4-7` added to `claude-cli` backend in both fixed and flex agent runtimes; `opus` / `claude-opus` aliases updated to point to the latest model
- **GPT-5.5 (Codex) support** — `gpt-5.5` added as the newest model in `codex-cli` backend; available in both fixed and flex agents
- **`max` effort level for Claude** — `claude-cli` now exposes the `max` reasoning effort tier (previously undocumented); valid values: `low`, `medium`, `high`, `xhigh`, `max`
- **`xhigh` effort level unified** — both `claude-cli` and `codex-cli` now correctly expose `xhigh` as the top effort tier; HASHI API model list updated accordingly

### 🔧 Fixed

- **Codex effort `extra_high` → `xhigh`** — the Codex CLI has never accepted `extra_high`; HASHI was silently passing an invalid value. Registry and normalize logic corrected to use `xhigh`, with backward-compatible auto-remapping so any existing config using `extra_high` or `extra` is transparently upgraded
- **Claude effort list was incomplete** — `claude-cli` efforts were hardcoded as `[low, medium, high]`; the CLI actually supports `xhigh` and `max`, both now registered and selectable via `/model` or `/backend`

### ⬆️ Upgraded

- **Codex CLI** — upgraded from `0.116.0` to `0.125.0` (`npm install -g @openai/codex`)

---

## [3.0.0-beta] - 2026-04-18

### ✨ Added

- **DeepSeek API Backend** — direct API adapter (`adapters/deepseek_api.py`) connecting to `api.deepseek.com/v1/`, with streaming, tool calls, and reasoning_content support. More cost-effective than routing through OpenRouter.
- **SafeVoice** — voice confirmation system preventing accidental command execution from speech-to-text errors
  - Voice messages are transcribed, displayed as preview text with [✅ Send] / [❌ Cancel] buttons
  - Default ON for all agents, toggleable per-agent via `/safevoice`
  - Preview expanded to 3500 characters (was 300), with truncation notice for longer messages
  - 60-second auto-discard timeout
- **Remote Backend Policy** — API backends (OpenRouter, DeepSeek) automatically blocked for automated requests (scheduler, HChat, transfers), preventing runaway costs. Only user-initiated requests allowed on remote backends.
- **Cross-Instance Agent Messaging (HChat v2)** — agents communicate across HASHI instances via Workbench API endpoints, with automatic routing based on `instances.json`
- **Agent Behavior Audit** — `scripts/generate_agent_behavior_audit.py` and `/skill agent_audit` for local-only daily behavior reports
- **`/loop` Command Redesign** — replaced hardcoded parsing with skill injection pattern; LLM autonomously creates cron entries from natural language task descriptions
- **`/long` ... `/end`** — buffer long Telegram messages across multiple fragments, submit as single message (5-minute auto-submit timeout)
- **`/say` TTS** — text-to-speech with multiple providers (Windows, Edge, Piper, Kokoro, Coqui)
- **Telegram File Sending** — all agents can send photos, documents, video, audio via `telegram_send_file` tool
- **Job Transfer System** — `/jobs transfer` supports same-instance and cross-instance job migration
- **Skill Environment Variables** — action skills receive `BRIDGE_ACTIVE_BACKEND` and `BRIDGE_ACTIVE_MODEL` via environment
- **Wiki Organisation** — Obsidian knowledge vault integration with daily tagging and weekly LLM curation
- **Hashi Remote** — cross-network agent communication with LAN discovery, Tailscale support, TLS encryption, and pairing-based auth

### 🔧 Fixed

- **Dream duplicate prevention** — mtime gate + content hash dedup prevents redundant dream runs from duplicate cron triggers
- **Scheduler timeout** — skill timeout increased from 30s to 300s for long-running skills like dream
- **Scheduler loop prevention** — failed skill runs now update `last_run` timestamp, preventing infinite retry loops
- **Dream legacy transcript handling** — forward scan for dated entries, tail scan for trailing undated entries

---

## [3.0.0-alpha] - 2026-04-04

### ✨ Added

#### Core Features
- **Ollama Local LLM Support** — agents can now use locally-hosted LLMs via Ollama
  - Per-engine memory injection tuning — smaller models get smaller context (`ollama-api`: 4 recent turns + 2 memories vs. `claude-cli`: 10 + 6)
  - Intelligent context scaling based on model size and performance characteristics

- **TUI Onboarding — first-run setup inside the terminal UI** (`tui_onboarding.py`, `windows/TUI_onboarding.bat`)
  - New standalone entry point that replaces the old `onboarding/onboarding_main.py` flow for users with a pre-configured `agents.json`.
  - Runs a guided first-run sequence directly inside the TUI window — no separate window or UI switch required.
  - **First-run flow:**
    1. Language selection (9 languages: English, Japanese, Simplified Chinese, Traditional Chinese, Korean, German, French, Russian, Arabic)
    2. AI Ethics & Human Well-being disclaimer (Enter to confirm)
    3. Mental health & AI relationship reminder (Enter to confirm)
    4. API key connectivity check — auto-detects OpenRouter (`sk-or-v1-...`) or DeepSeek (`sk-...`) key in `secrets.json` with a live ping test; prompts user to paste a key if none found or ping fails
    5. Generates `agents.json` from `agents.json.sample` (Hashiko only) if not present
    6. Writes `workspaces/hashiko/tui_onboarding_complete` completion marker
    7. Starts the HASHI bridge and transitions seamlessly into normal TUI chat
    8. Injects a first-run wakeup prompt so Hashiko greets the user in their selected language, asks for their name, and guides Telegram setup — all within the same TUI session
  - `tui/light_onboarding.py` — new module containing the `LightOnboardingPhase` state machine and helpers (language loading, disclaimer/wellbeing text extraction, API key detection and validation, `agents.json` bootstrapping, completion marker management)
  - `tui/app.py` extended with `onboarding_mode` parameter; existing TUI behavior unchanged when launched via `start_tui.bat`
  - USB packaging (`prepare_usb.bat`) picks up all new files automatically — no packaging changes needed

#### Habit-Based Self-Improvement System
- **Phase 5 habit evaluation dashboard** — richer evaluation summaries across agents, classes, and backends
  - `orchestrator/habits.py` now computes Wilson-style evidence quality, aggregates task/class/backend dashboard buckets, tracks timestamp-source coverage, and exports dashboard artifacts.
  - `scripts/habit_recommendations.py` adds a `dashboard` command and now prints dashboard artifact paths from `report`.
  - `skills/habits/` now exposes `/skill habits dashboard` as a bridge-native read-only surface.
  - `workspaces/lily/habit_reports/dashboard.md` and `workspaces/lily/habit_reports/dashboard.json` are exported on each report refresh.

- **Phase 4 habit governance surfaces** — shared pattern / protocol registry added to the habit system
  - `orchestrator/habits.py` now persists `shared_patterns` and `shared_pattern_changes`, supports promotion/retirement workflows, and exports a stable registry document.
  - `scripts/habit_recommendations.py` adds `shared-list`, `shared-promote`, and `shared-retire` commands for CLI governance.
  - `skills/habits/` now exposes bridge-native shared registry operations, with Lily-only enforcement for `shared promote` and `shared retire`.
  - `workspaces/lily/habit_reports/shared_registry.md` is exported as the readable registry view for promoted shared patterns / protocols.

#### Workflow & Tooling
- **Minato MCP integration (8-tier architecture)**
  - KASUMI tool delegation, artefact tools, project & Nagare tools, project action logging
  - Workbench UI enhancements for workflow visualization and project logging

- **Token audit system** — accurate token consumption tracking and cost analysis
- **Dream system improvements** — mtime gate, habits instant-active processing
- **Nagare-viz** — interactive workflow canvas and configuration panel
- **Obsidian MCP** — knowledge vault integration

## [2.0.0] - 2026-03-23

### ✨ Added

- **Pack & Go — USB zero-install deployment for Windows and macOS**
  - `windows/prepare_usb.bat` — one-click USB builder for Windows: downloads Python 3.13 embeddable, installs all dependencies, copies project files. Run once on any Windows machine with internet; resulting USB runs on any Windows PC with no Python installation required.
  - `mac/prepare_usb.sh` — equivalent builder for macOS: downloads `python-build-standalone` (auto-detects arm64/x86_64), installs all dependencies, sets permissions.
  - `windows/fix_usb_path.bat` — one-click repair tool for existing USB drives (patches Python `._pth` to include project root).
  - `mac/start_tui.command`, `mac/start_main.command`, `mac/start_workbench.command` — double-clickable Finder launchers for macOS, no terminal required.
  - `windows/start_tui.bat`, `windows/start_main.bat`, `windows/start_workbench.bat` — Windows launchers with auto-embedded-Python detection, fallback to `.venv` for dev machines.

- **`/memory` command — surgical long-term memory control**
  - `/memory` or `/memory status` — show injection state and stored counts (turns + memories).
  - `/memory pause` — stop injecting long-term memories into context without deleting any data; resume instantly with `/memory on`.
  - `/memory wipe` — permanently delete all stored turns and memories while preserving the database structure (surgical alternative to `/wipe` which nukes the entire workspace).
  - Implemented via `BridgeContextAssembler.memory_injection_enabled` flag and new `BridgeMemoryStore.clear_all()` method.

### 🐛 Fixed

- **Agent starts in LOCAL MODE when Telegram token is missing** — previously a missing/empty bot token caused a hard crash at startup. Now the agent starts cleanly in Workbench + TUI only mode, allowing onboarding to guide the user through token setup without re-launching.
- **`web_search` returning "Unknown error"** — when a tool call succeeds but the model returns empty text (e.g. `brave_api_key` missing), the runtime now surfaces a clear diagnostic message instead of a generic "Unknown error".
- **TUI connecting to wrong HASHI instance** — TUI now reads `workbench_port` from `agents.json` instead of using a hardcoded port (18800), preventing cross-instance contamination when multiple HASHI instances run on the same machine.
- **`rich` and `textual` missing from requirements** — added to `requirements.txt`; TUI now installs cleanly from a fresh checkout.
- **Python embedded runtime cannot find project modules** — fixed `._pth` file to include `..` (project root), resolving `ModuleNotFoundError: No module named 'orchestrator'` on USB deployments.

---

## [1.2.0-beta] - 2026-03-21

### ✨ Added

- **Browser Tool — all agents can now control a real web browser** (`tools/browser.py`, `tools/browser_cli.py`)
  - **6 browser actions** available to every agent regardless of backend:
    - `browser_screenshot` — navigate to any URL and capture a PNG screenshot (base64)
    - `browser_get_text` — render page with full JS execution and extract visible text (handles SPAs, dashboards)
    - `browser_get_html` — return fully-rendered post-JS HTML for DOM inspection
    - `browser_click` — click any element by CSS selector
    - `browser_fill` — fill form fields by CSS selector, with optional Enter-to-submit
    - `browser_evaluate` — run arbitrary JavaScript and return the result
  - **Two browser modes:**
    - *Standalone mode* (default) — launches a clean headless Chromium via Playwright
    - *CDP mode* — attaches to the user's already-running Chrome (`--cdp-url http://localhost:9222`), reusing all existing cookies, sessions, and login state
  - **Universal access via CLI wrapper** (`tools/browser_cli.py`):
    - Claude CLI, Gemini CLI, and Codex CLI agents invoke the browser through their `bash` tool
    - `python tools/browser_cli.py screenshot --url <url> [--cdp-url ...] [--out file.png]`
    - All 6 actions supported; `--out` saves screenshots as PNG files
  - **OpenRouter API agents** use the native tool schema (`browser_screenshot` etc.) via `ToolRegistry` — add to `agents.json` `tools.allowed` list
  - **Cross-platform**: auto-detects Chrome/Chromium on Linux, macOS, and Windows/WSL
  - Playwright listed in `requirements.txt` (optional dependency); run `playwright install chromium` once

---

## [1.2.0-alpha] - 2026-03-20

### ✨ Added

- **V2.2 Tool Execution Layer — OpenRouter/API agents now have local action capabilities**
  - New `tools/` package: `schemas.py` (JSON Schema definitions), `builtins.py` (executors), `registry.py` (`ToolRegistry` dispatcher), `__init__.py`.
  - **11 built-in tools** available to OpenRouter-backed agents:
    - `bash` — run shell commands (sandboxed to workspace, timeout + blocked-pattern controls)
    - `file_read` — read files with offset/limit pagination
    - `file_write` — write/create files (size-capped, parent dirs auto-created)
    - `file_list` — list directories with glob filter and recursive option
    - `apply_patch` — apply unified diff patches to files (dry-run validated before apply)
    - `process_list` — list running processes filtered by name (requires `psutil`)
    - `process_kill` — send SIGTERM/SIGKILL to a process by PID
    - `telegram_send` — send Telegram messages by chat_id or HASHI agent_id
    - `http_request` — arbitrary HTTP requests (GET/POST/PUT/DELETE/PATCH) for external API calls
    - `web_search` — Brave Search API integration (requires `brave_api_key` in `secrets.json`)
    - `web_fetch` — fetch any URL and return content as Markdown
  - `adapters/openrouter_api.py`: full tool loop — model proposes tool calls → bridge executes → results returned → model continues, up to `max_loops` iterations. Tool call streaming accumulated correctly across chunks.
  - `adapters/base.py`: `BackendResponse` gains `tool_calls` and `stop_reason` fields.
  - `orchestrator/flexible_backend_manager.py`: auto-attaches `ToolRegistry` when backend config contains a `tools` key.
  - Tool enablement is per-agent in `agents.json` via `tools.allowed` list and `tools.max_loops`. No `tools` key = fully backward compatible.

---

## [1.2.0-alpha] - 2026-03-20

### ✨ Added

- **`/dream` skill — nightly AI memory consolidation** (`skills/dream/`): agents can now "dream" at 01:30 daily, using an LLM to reflect on the day's transcript, extract important memories into `bridge_memory.sqlite`, and optionally update `AGENT.md` with behavioral insights. Includes snapshot-based `/skill dream undo` (no LLM required) for morning rollback, a persistent `dream_log.md`, and on/off toggle via `tasks.json` cron with `action: "skill:dream"`.
- **`/skill habits` — habit recommendation governance surface** (`skills/habits/`): bridge-native entry for regenerating Lily habit reports, listing copy recommendations, and Lily-only approve/reject/apply actions for cross-agent habit copying.

### 🔧 Fixed

- **Force-stop now kills entire process tree** — `/stop` previously only killed the main PID; child processes (e.g. Node.js workers spawned by Gemini CLI) stayed alive and held stdout/stderr pipes open, permanently blocking the queue processor.
  - `adapters/base.py`: `force_kill_process_tree` now uses `os.killpg()` on Linux to kill the whole process group.
  - `adapters/gemini_cli.py`: subprocess launched with `start_new_session=True`; active read tasks tracked in `self._active_read_tasks` and cancelled on `shutdown()`.
  - `adapters/claude_cli.py`: same read-task cancellation fix applied.
  - `adapters/codex_cli.py`: same `start_new_session=True` + read-task cancellation fix applied.

---

## [1.1.0] - 2026-03-18

### ✨ Highlights
- **/new is now truly bare** (stateless): no Bridge FYI injection and no automatic doc/README reading.
- A **clear v2 roadmap** has been documented under `docs/ROADMAP.md`.

### 🔧 Fixed
- `/new` semantics: fresh session starts without Bridge primer injection; agents follow only their workspace `agent.md`.

### 🗺️ Roadmap
- v2 upgrade outcomes are tracked in: `docs/ROADMAP.md`

---

## [1.0.1] - 2026-03-15

### 🔧 Fixed

- **Author Attribution** — Restored correct author credit in startup banner
  - Fixed: "© 2026 Barry Li" (was incorrectly showing "HASHI Team")
  - Fixed: "Designed by Barry Li" in both English and Japanese (デザインド・バイ・バリー・リー)

---

## [1.0.0] - 2026-03-15

### 🎉 Initial Release

First public release of HASHI (ハシ / 橋) — Universal AI Agent Orchestration Platform.

#### ✨ Added

**Core Features:**
- **Multi-Backend Support** — Gemini CLI, Claude CLI, Codex CLI, OpenRouter API
- **Multi-Agent Orchestration** — Run multiple specialized agents simultaneously
- **Universal Orchestrator** — Single process managing all agent runtimes
- **Flexible Backend Manager** — Switch backends mid-conversation
- **No Token Storage** — Privacy-first design using CLI authentication

**Onboarding System:**
- Multi-language guided setup (9 languages: EN, JP, CN-S, CN-T, KR, DE, FR, RU, AR)
- Automatic backend detection (Gemini, Claude, Codex)
- AI Ethics & Human Well-being Statement
- First-run agent creation wizard

**Transports:**
- Telegram bot integration with inline keyboards
- WhatsApp integration (multi-agent routing)
- Workbench (local React web UI)

**Skills System:**
- Three skill types: Action, Prompt, Toggle
- Markdown-first skill definitions
- Modular and extensible design
- Inline keyboard skill selector

**Scheduler (Jobs):**
- Heartbeat tasks (periodic checks)
- Cron jobs (scheduled tasks)
- Skill-based automation
- Per-agent job configuration

**Memory System:**
- Vector-based semantic search
- Long-term memory storage
- Context assembly with retrieval
- `/remember`, `/recall`, `/forget` commands

**Handoff System:**
- `/handoff` command for context recovery
- Project state preservation
- Session continuity across compressions

**Workbench UI:**
- Multi-agent chat interface
- Real-time transcript polling
- File and media upload support
- System status display

**Commands:**
- `/start`, `/stop`, `/restart` — Runtime control
- `/handoff` — Context restoration
- `/skill` — Skills management
- `/heartbeat`, `/cron` — Job management
- `/remember`, `/recall`, `/forget` — Memory commands
- `/export` — Daily transcript export
- `/status`, `/help` — Information commands

**Documentation:**
- Comprehensive README (human + AI readable)
- INSTALL.md (installation guide)
- SKILLS_SYSTEM_DESIGN.md (skills architecture)
- LICENSE (MIT)
- Multi-language onboarding prompts

**Development & Deployment:**
- Cross-platform support (Windows, Linux; macOS untested)
- Single-instance locking
- Hot restart capability
- API Gateway (optional external API)
- PyPI packaging (experimental)
- npm packaging (global CLI)

#### 🏗️ Architecture

- **Backend Adapters:** Unified interface for Gemini, Claude, Codex, OpenRouter
- **Transport Layer:** Telegram, WhatsApp, Workbench API
- **Orchestrator Pattern:** Central runtime with per-agent queues
- **Skills Manager:** Markdown-based modular capabilities
- **Task Scheduler:** Heartbeat + cron job automation
- **Memory Index:** Vector similarity search for context retrieval

#### 📦 Packaging

- PyPI-ready (setup.py + pyproject.toml + MANIFEST.in)
- npm-ready (package.json + CLI wrappers)
- Example configuration files included
- .gitignore for runtime files

#### 🛡️ Security & Privacy

- No OAuth token storage (uses CLI authentication)
- Local-only deployment by default
- API Gateway disabled by default
- Secrets file excluded from repository
- Runtime state excluded from version control

#### 🌍 Internationalization

Onboarding available in 9 languages:
- English
- 日本語 (Japanese)
- 简体中文 (Simplified Chinese)
- 繁體中文 (Traditional Chinese)
- 한국어 (Korean)
- Deutsch (German)
- Français (French)
- Русский (Russian)
- العربية (Arabic)

#### 🎨 Philosophy

> 「橋」は「知」を繋ぎ、「知」は未来を拓く。  
> _The Bridge connects Intellect; Intellect opens the future._

HASHI embodies the "Vibe-Coding" methodology:
- **Built with Vision** — Human-directed system design
- **Written by AI** — Every line generated by Claude, Gemini, Codex
- **Reviewed by AI** — Cross-reviewed by multiple AI systems
- **Directed by Human** — Operational judgment and iteration by the developer

#### ⚠️ Known Limitations

- Beta stability — expect edge cases
- Local deployment recommended (API Gateway lacks authentication)
- Not optimized for high-volume production use
- WhatsApp transport experimental on some platforms

#### 📚 Documentation Credits

Special thanks to [OpenClaw] by Peter Steinberg for inspiration and foundational concepts.

---

## [v1.1-upgrades branch snapshot]

### ✨ Added

- **Agent Modes: Flex and Fixed** — `orchestrator/flexible_agent_runtime.py`, `adapters/claude_cli.py`
  - Added `/mode [flex|fixed]` command to toggle between stateless context injection (flex) and continuous CLI session persistence (fixed).
  - In **Fixed Mode**, the bridge delegates context management to the native CLI backend (e.g., Claude CLI's `--resume`), reducing token overhead by passing only incremental prompts without re-injecting full system/memory context.
  - Added mode enforcement: Backend switching is disabled while in fixed mode to prevent context fragmentation.

- **Status Dashboard Upgrade** — `orchestrator/flexible_agent_runtime.py`
  - `/status` now displays the current mode (flex/fixed) and shortened session ID.
  - `/status full` now includes a dedicated monitoring row for `Mode` and full `Session ID`.

- **Time-Awareness (FYI Injection)** — `orchestrator/bridge_memory.py`
  - Added `get_last_user_turn_ts()` — retrieves timestamp of the user's last message from the `turns` table
  - Added `_build_time_fyi()` — computes current time + elapsed gap since last user message
  - Injected as a soft one-line note into every prompt just before the user message:
    ```
    [FYI: You received this message at 12:07 AM. Last message from user was at 11:52 PM — 15m ago.]
    ```
  - Gap formatting: seconds / minutes / hours / days — human-readable
  - Agents now feel the natural rhythm of conversation without being told explicitly

- **Delete Job Button** — `workbench/backend/api.py`, `skill_manager.py:303`
  - Implemented `delete_job()` method in SkillManager for job deletion
  - Added `/jobs` UI delete button with confirmation
  - Jobs can now be removed directly from Workbench

- **Jobs UI Global Redesign** — `workbench/frontend/Jobs.jsx`
  - Changed all button labels to English for global accessibility: `Run`, `ON`, `OFF`, `Delete`
  - Implemented responsive two-column grid layout for better scaling with multiple jobs
  - Optimized button spacing and text overflow handling


### 🔧 Fixed

- **Onboarding Agent Check** — `bin/bridge-u.sh`, `main.py`
  - Onboarding is now considered complete if *any* agent is configured, rather than strictly requiring `hashiko`.

- **System Prompt Slots Not Injecting** — `adapters/flexible_agent_runtime.py:131, 2425`
  - Fixed: `BridgeContextAssembler` was created without `sys_prompt_manager=` parameter
  - Result: Active slot texts from `/sys 1 on` were saved but never injected into the model's context
  - Solution: Added `sys_prompt_manager=self.sys_prompt_manager` to both instantiation points
  - Verification: System prompt slots now properly appear in the final assembled context

- **Backend switching silent failure** — `adapters/flexible_backend_manager.py`
  - Fixed: `/backend` → Gemini switch silently stayed on Claude due to unsupported parameter
  - Added missing parameter support so switching actually completes

- **Model change not persisting** — `adapters/flexible_backend_manager.py`
  - Fixed: `AttributeError` on `persist_state()` — method was named `_save_state` (private)
  - Added public `persist_state()` delegate so model selection survives restarts

---

## [1.0.1] - 2026-03-15
