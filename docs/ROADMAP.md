# HASHI — Roadmap

> Current direction followed by delivered milestones and design records.
> Historical feature descriptions below do not define current runtime behavior.

---

## Strategic Direction

HASHI is a local-first platform for persistent AI agents, with PCM,
provider-agnostic orchestration, the native HERV3 Engine, and Frontend
Connectors. Personal/local operation is the primary path; team and enterprise
governance remains available for environment-specific evaluation.

The current [v6 Beta source](RELEASE_NOTES_v6.0.0-beta.2.md) carries forward the v6
startup and recovery work and advances to broader validation.
The published v4 Beta was for small-scale public testing of installation and
upgrade reliability, external-client integration, Windows/WSL deployment,
restricted online demonstration, and portable installation media. Publication
and wider production acceptance remain separate decisions under the
[versioning policy](HASHI_VERSIONING_POLICY.md) and
[release checklist](RELEASE_CHECKLIST.md).

Current version-line interpretation:

- **HASHI `v6.0.0-beta.2` / Python `6.0.0b2`** is the development candidate.
- [Published releases and distribution options](RELEASES.md) include the
  [Beta 1 source release](RELEASE_NOTES_v6.0.0-beta.1.md).
- **Enterprise AAI `v0.1.0-alpha.1`** is a historical tagged milestone and no
  longer a parallel active package line.

---

## Enterprise AAI v0.1.0-alpha.1 (Historical Alpha Milestone)

HASHI AAI Enterprise `v0.1.0-alpha.1` froze the first enterprise
artifact-review line and reset its package metadata to `0.1.0a1`. That tag and
its release notes remain historical provenance; it does not track the current
unified source line.

This enterprise alpha includes governed profiles, identity/SSO/SCIM primitives,
policy/approval/audit, connector MVPs, authenticated Backend API surfaces, and
Compose/Kubernetes/Helm/systemd/SIEM deployment artifacts for alpha operator
review. It is not production-certified; customer-like enterprise server, IdP,
SIEM, and Kubernetes/cloud validation remain post-alpha.

## v4.0.0-beta.1 (Published Beta milestone)

The first v4 Beta opens HASHI for small-scale public testing. Its readiness is
driven by:

- sustained integration and debugging with Workbench v2 as an independent
  external client of HASHI's public APIs;
- hardened conversation, delivery, attachment, lifecycle, and recovery paths;
- parameterized native Windows and WSL/Linux deployment templates;
- a restricted shared Demo Connector for simple operator-hosted online demos;
  and
- verified USB installation media from the Portable Windows builder for rapid
  setup on another Windows PC.

The Beta does not declare general production readiness, a hosted public demo,
validated 200-user capacity, macOS packaging acceptance, or publication of a
matching GitHub Release, npm package, or binary artifact. See
[the Beta release notes](RELEASE_NOTES_v4.0.0-beta.1.md).

## v4.0.0-alpha.2 (Historical Release Candidate)

The development accumulated after the first v4 foundation alpha is now
consolidated as the `v4.0.0-alpha.2` release candidate:

- provider-neutral HERV2 as the then-current HER execution backend;
- Direct (`zero`), Strategic (`low`), and Planned (`medium`) production
  execution modes, independent from provider reasoning and tool-call count;
- persistent direct-conversation ordering, isolated scheduler execution,
  reply-target snapshots, explicit stream ownership, and idempotent delivery;
- explicit staged HERV2 orchestration, Tool Gateway/MCP, secure multimedia, and
  optional agent-local Habit/Meditation;
- deferred redesign of the retained but non-public Adaptive, Reviewed, and
  Assured implementation;
- provider-aware native/fallback multimodal routing, configurable Single/Hybrid
  Quick and Pro routes, and the HASHI API provider;
- automatic context maintenance that continues selected-model execution when
  compaction is unavailable or insufficient;
- caller-owned OpenAI function tools through the Codex app-server bridge;
- retirement of HER v1, native Rust source/packages, `/rebuild` machinery,
  `claw-cli`, the legacy fixed runtime, and the OpenClaw importer;
- canonical Backend API Agent Overview and shared-token-authenticated remote
  terminal execution;
- durable HER Engine Session recovery with WIP retained only as shadow
  compatibility evidence, HER-internal OpenRouter/DeepSeek Model Provider selection, and exact
  DeepSeek native
  vision capability;
- client-neutral persistent Session/Message/Run/Event services behind a
  fail-closed qualification boundary, plus restart reconciliation for orphaned
  Runs; and
- three-state Telegram notification control with a Quiet mode that silences
  interim activity while keeping final, error, warning, recovery, and important
  messages attention-bearing.

The local Python, architecture, documentation, and publication-hygiene gates
must be rerun against each outgoing `main` tip. Wider runtime rollout and release
tagging remain separate operator-controlled actions rather than implicit effects
of a source push.

See [the release notes](RELEASE_NOTES_v4.0.0-alpha.2.md) for the delivered scope
and alpha boundaries. The
[2026-08-27 checkpoint](HASHI_UNRELEASED_CHECKPOINT_2026-08-27.md) records an
earlier integrated implementation and publication boundary. The
[2026-08-24 checkpoint](HASHI_UNRELEASED_CHECKPOINT_2026-08-24.md) and
[2026-08-13 checkpoint](HASHI_UNRELEASED_CHECKPOINT_2026-08-13.md) remain
historical records of earlier integration states.

---

## v4.0.0-alpha.1

HASHI v4 alpha is the broader platform foundation line. It is focused on:

- **HER mode foundation** — `her` is integrated as a scoped backend with
  provider routing, packaged runtime discovery, checksum-checked manifest
  metadata, and live repo-root read/write/edit validation.
- **Grok CLI backend support** — `grok-cli` is integrated into the flex backend
  ecosystem with local CLI authentication, Grok 4.5 as the current default,
  `streaming-json` parsing, guarded empty-answer retry, and live
  controlled-probe validation. Empty-answer retry recovery is unit-covered;
  the post-reboot live probe did not naturally trigger that path.
- **Superloop operational foundation** — long-running controller loops now have
  an explicit function contract for taskboards, waits, HChat replies, evidence,
  issue handling, and closeout barriers.
- **Enterprise AAI strategy** — HASHI Enterprise is now framed around
  Agent as Interface: a governed, auditable, open-source control plane for
  human-AI work orchestration. The enterprise direction keeps one codebase with
  `personal`, `team`, and `enterprise` profiles: `personal` preserves the
  current one-owner model, while enterprise `individual_user` is a governed
  identity role rather than a top administrator. See
  [HASHI_ENTERPRISE_AAI_VALUE_PROPOSITION.md](HASHI_ENTERPRISE_AAI_VALUE_PROPOSITION.md),
  [HASHI_ENTERPRISE_AAI_PRD.md](HASHI_ENTERPRISE_AAI_PRD.md), and
  [HASHI_ENTERPRISE_PROFILE_ADR.md](HASHI_ENTERPRISE_PROFILE_ADR.md). The
  ready-to-implement phase plan is tracked in
  [HASHI_ENTERPRISE_AAI_IMPLEMENTATION_ROADMAP.md](HASHI_ENTERPRISE_AAI_IMPLEMENTATION_ROADMAP.md).

Limitations recorded at the v4 alpha tag (later work is tracked in the
unreleased checkpoint above):

- Packaged `hashi-her` release binaries are not yet shipped.
- Claw Tool Gateway/MCP parity is planned, not complete.
- Claw shell/test execution and browser/web parity require later gates.
- Superloop is not yet a stable unattended automation product; alpha loops must
  preserve explicit waits, evidence, issue state, and inbox-drain closeout.

---

## v1.1 (Completed)

- `v1.1-debugging` is now considered **completed** (stabilization + semantics fixes).

---

## v2 Upgrade Roadmap — ALL COMPLETED ✅

> All v2 target outcomes have been delivered as of 2026-03-20.

### V2.1 — CLI-first continuity for execution backends ✅
- CLI backends (Gemini/Claude/Codex) now rely on their own continuous sessions for continuity.
- Bridge sends incremental prompts by default; no large compressed context blocks.
- Role/habits defined via CLI-native system mechanisms (`GEMINI_SYSTEM_MD`, `claude.md`, etc.).
- Bridge-managed transcript/handoff remains available but is explicit (user-triggered).

### V2.2 — Toolbox for OpenRouter/API agents ✅
- Full tool execution layer implemented for OpenRouter-backed agents.
- Model proposes tool calls → bridge executes locally → results returned → model continues.
- **11 built-in tools:**
  - `bash` — run shell commands (sandboxed, timeout + blocklist controls)
  - `file_read` — read files with offset/limit pagination
  - `file_write` — write/create files (size-capped)
  - `file_list` — list directories with glob filter and recursive option
  - `apply_patch` — apply unified diff patches (dry-run validated)
  - `process_list` — list running processes by name (requires `psutil`)
  - `process_kill` — send SIGTERM/SIGKILL to a process by PID
  - `telegram_send` — send Telegram messages by chat_id or HASHI agent_id
  - `http_request` — arbitrary HTTP calls (GET/POST/PUT/DELETE/PATCH)
  - `web_search` — Brave Search API (requires `brave_api_key` in `secrets.json`)
  - `web_fetch` — fetch any URL and return content as Markdown
- Tool access is per-agent via `tools.allowed` in `agents.json`. No `tools` key = backward compatible.

### V2.3 — Mode switching (fixed ↔ flexible) ✅
- `/backend` command switches an agent between fixed CLI backends and flex OpenRouter backends.
- Backend switching is atomic: not committed until a valid model is selected.
- Rollback exists: previous backend restored if new one fails to initialize.
- Flex backend state (active backend, selected model, effort level) persists in `state.json`.

### V2.4 — Interactive TUI wrapper ✅
- `tui.py` launcher provides a split-panel terminal UI wrapping `main.py` as a subprocess.
- Host log panel (upper ~25% by default): real-time stdout/stderr streaming with
  auto-scroll; balanced and hidden-log layouts remain available.
- Chat panel (lower ~75% by default): sends messages to agents via Backend API.
- Five-row slash-command palette with prefix completion and local rejection of
  unknown commands.
- Local bilingual chrome plus optional sent/received message sounds.
- Agent selector and status bar (agent name, backend, uptime, gateway reachability).
- Built with [Textual](https://github.com/Textualize/textual); `main.py` unchanged.
- Graceful degradation when API Gateway unavailable.

---

## Additional Features Delivered (v1.2-alpha)

### /dream — Nightly Memory Consolidation
- Agents “dream” at 01:30 daily: LLM reflects on the day’s transcript, extracts memories into `bridge_memory.sqlite`, optionally updates `AGENT.md` with behavioral insights.
- Snapshot-based `/dream undo` for morning rollback (no LLM required).
- Persistent `dream_log.md` and on/off toggle via `tasks.json` cron.

### Process-Tree Force Stop
- `/stop` now kills the entire subprocess tree (not just the main PID) via `os.killpg()`.
- Prevents zombie child processes from holding stdout/stderr pipes open.

### Recovery Retry and Resend
- `/resend` replays the last model or Bridge output without inference.
- `/retry` persists the last retryable prompt, stops stale execution, creates a
  clean CLI/API context, restores recent handoff continuity, and reruns that
  prompt. Retry and resend state survive runtime restarts. See
  [RETRY_RESEND_COMMANDS.md](RETRY_RESEND_COMMANDS.md).

---

## Design Status

### Wrapper Agent Mode (historical, retired)

Status: **implemented in v3.2.0; retired from the product surface in v4.0.0-alpha.2**.

Wrapper Agent Mode historically let a strong core model do the actual work
while a separate stateless wrapper model rewrote the final user-facing
tone/persona. HASHI now exposes only Fixed and Flex. Old mode state migrates to
the configured default, and the saved wrapper blocks remain only as historical
compatibility data.

Historical implemented scope:

- Merge-safe `state.json` writes preserve `core`, `wrapper`, and `wrapper_slots`.
- The former `/mode wrapper`, `/core`, `/wrap`, and `/wrapper` product controls now return a retirement notice.
- Foreground/background responses, listeners, transfer suppression, handoff, project chat, voice replies, and HChat reply summaries use wrapper-visible output where appropriate; active `bridge:hchat` sends remain bypassed until the delivery-boundary HChat pipeline is implemented.
- `/verbose on` shows compact wrapper status, latency, and fallback details without exposing raw answer drafts.
- `/reset CONFIRM` preserves wrapper configuration and prompt slots, matching `/sys` preservation behavior.

Design and acceptance record:

- `docs/WRAPPER_AGENT_MODE_PLAN.md`
- `docs/HCHAT_DELIVERY_BOUNDARY_PLAN.md`

### Background Jobs

Status: **local Phase 1 implemented; remote and enterprise hardening pending**.

Background Jobs is HASHI's durable, session-aware execution primitive for
long-running operating-system work. The current function-layer implementation
is not a core rewrite and is not a scheduler shortcut.

Agents and operators can start long-running local jobs, receive a durable job id
immediately, monitor stdout/stderr, cancel safely, and receive completion
notifications without blocking the conversation.

Key product boundaries:

- **Not cron/heartbeat/nudge** — scheduled triggers may launch a job, but the
  process instance is owned by Background Jobs.
- **Not LLM `background_mode`** — detached model generation remains separate
  from OS process supervision.
- **Not `/terminal/exec background=true`** — Remote background work requires a
  dedicated `background_jobs_v1` capability and target-instance policy.
- **Not generic `bash` with longer timeout** — jobs need durable state, bounded
  logs, ownership, cancellation, recovery, and audit.

Implemented local shape:

- Layer 2 `BackgroundJobManager` as a function-layer service with a minimal
  kernel handle.
- SQLite-backed local job store for Phase 1.
- Per-agent partitions with cross-agent admin visibility.
- Explicit `/reboot` and full-restart recovery semantics.
- Backend job APIs, `/bg` commands, and Agent-facing start/status/tail/cancel/list
  tools.

Remaining roadmap:

- Remote support through `background_jobs_v1`, using the target
  instance's policy and durable notification retry.
- Enterprise hardening for project scoping, approval, audit, retention,
  quotas, and SIEM/webhook export.

This capability supports the broader HASHI AAI direction by turning HASHI from a
chat-driven agent runtime into a more reliable work orchestration control plane
while preserving personal/local use.

Design record:

- `docs/HASHI_BACKGROUND_JOBS_DESIGN.md`

---

## Deferred Research Items

### Standby Native Presence

Status: **deferred / future development**.

Standby is HASHI's native ambient-presence mode: under an explicitly confirmed
profile it would observe permitted audio and visual input, use one shared Judge
to decide whether an event deserves action, and then record, notify, wake an
existing agent, or perform a bounded authorized action.

Current state: the repository contains the control plane, profile and
configuration, authenticated operation routes, and shared media-lease storage
delivered by PR #127. Live media wiring, the shared Judge, temporary execution,
observation records and notes, and real-device/8-hour qualification are not
implemented.

Decision (2026-11-25): defer Standby development. Keep the existing
control/lease code and its tests; do not start, ARM, or run Standby acceptance
tests. Standby will be developed in the future as a separate roadmap item, and
must complete the staged S2-S5 work plus real-device and 8-hour acceptance
before it can be enabled.

### Telegram Bot API 10.1 Rich Messages

Status: **deferred / wait for stable client-library support**.

Telegram Bot API 10.1 added `sendRichMessage` in June 2026, including native
GitHub-Flavored Markdown and HTML tables. HASHI currently sends persistent chat
output through the established `sendMessage` plus basic HTML path; that path
cannot render Markdown tables, and the installed `python-telegram-bot 22.6`
release does not expose the new rich-message methods.

Current decision:

- Do not replace or destabilize the proven `sendMessage` path merely to gain
  early table support.
- Wait for a stable public `python-telegram-bot` integration, unless a stronger
  product need later justifies a small audited direct Bot API adapter.
- Treat valid model-generated Markdown tables as a transport capability gap,
  not as a model failure.

Future upgrade target:

- Add `sendRichMessage` as an optional Telegram transport capability shared by
  all Flex Agent execution modes, while retaining `sendMessage` as the
  universal fallback.
- Route compact structured content to `rich_message.markdown`; convert
  narrative or mobile-unfriendly wide tables into readable vertical cards.
- Preserve delivery ordering, retry/failover, notification policy, exact
  generated-text audit, transport receipts, and truthful failure reporting.
- Use persistent `sendRichMessage` first; consider ephemeral
  `sendRichMessageDraft` streaming only as a separate later enhancement.
- Add capability probing and end-to-end tests for native table delivery,
  unsupported-library/API fallback, long-cell adaptation, and Telegram receipt
  verification before rollout.

Revisit when the Python client exposes Bot API 10.1 Rich Messages through a
stable public API, or when Telegram table readability becomes important enough
to justify a maintained direct adapter.

Official reference:
[Telegram Bot API — Rich Messages](https://core.telegram.org/bots/api#rich-messages).

---

### Complete Structured Audit Log For Slash Commands

Status: **deferred / revisit later**.

Current state:

- HASHI can audit many queued model-backed requests through existing sources such as `token_audit.jsonl`, transcript files, and runtime logs.
- Telegram slash commands are registered through command handlers, so command usage is not yet captured as one complete, durable, command-level audit stream.
- This means some command-derived activity can be inferred later, but exact usage statistics for all slash commands are not guaranteed today.

Deferred target:

- Add a structured audit event for every slash command invocation with at least:
  - `timestamp`
  - `agent`
  - `command`
  - `args`
  - `user`
  - `outcome`
- Make this audit path apply to every supported Flex Agent execution mode.
- Keep the log durable and machine-readable so command-frequency reports, unused-command reports, and per-agent command analysis can be generated exactly rather than inferred.

Why deferred:

- This is observability and audit hardening work, not an immediate functional blocker.
- It should be designed once at the command-binding/runtime boundary rather than added piecemeal to individual commands.
- It should land together with a clear reporting contract so future statistics are exact and stable.

Revisit when:

- We want exact slash-command usage statistics across the system.
- We are ready to standardize a command audit schema and retention location.
- We want product-grade reporting for command adoption, dead commands, and operator behavior.

---

### WhatsApp Real-Time Voice Calls For HASHI

Status: **deferred / revisit later**.

We investigated adding a real WhatsApp call interface to HASHI, using the already-linked WhatsApp account on HASHI1 rather than WhatsApp Business or OpenAI Realtime.

What we explored:

- A local WhatsApp Desktop call bridge on HASHI1.
- A Windows-native helper process because HASHI runs in WSL2 while WhatsApp Desktop UI and audio devices live on Windows.
- Incoming-call detection through:
  - Windows UI Automation,
  - window-title/process probing,
  - screenshot diagnostics,
  - OCR fallback,
  - missed-call evidence.
- A future audio path with VB-CABLE/VoiceMeeter, local VAD/STT/TTS, and existing HASHI agent routing.

What we learned:

- WhatsApp Desktop can receive the real incoming call on HASHI1.
- Current WhatsApp Desktop call detection is not reliable enough for a stable HASHI feature.
- UI Automation mostly sees the WhatsApp WebView shell, not the useful call/chat content.
- Screenshot/OCR can help with diagnostics, but it still depends on an unlocked interactive Windows desktop.
- Lock screen, minimized/background behavior, app updates, and WebView layout changes make this route fragile.
- The current WhatsApp message bridge cannot be simply extended into a call bridge. WhatsApp voice calls require a different real-time calling stack, including WebRTC/media/signaling/encryption behavior, and self-implementing that is not a practical HASHI roadmap item.

Current decision:

- Do **not** continue WhatsApp Desktop real-time calls as a near-term implementation path.
- Keep the research and experimental code as a reference for later.
- Treat the current route as a possible future playground/demo only, not a production-grade unattended call feature.

Revisit when:

- HASHI has spare development time for experimental local desktop automation.
- WhatsApp Web/Desktop exposes more stable browser-call controls that can be handled through Chrome/CDP.
- A suitable official WhatsApp call media API becomes available for the intended account type.
- We choose to use ordinary phone numbers through a provider such as Twilio Programmable Voice.

Preferred future direction:

- For reliable unattended voice calls, use a normal phone number and a voice provider transport.
- Keep HASHI's voice runtime transport-agnostic so WhatsApp, phone, local microphone, or future official call APIs can share the same VAD/STT/TTS/agent pipeline.

---

### Stable Public Tunnel for OLL Browser Bridge (`oll.barryli.phd`)

Status: **deferred / revisit later**.

We set up a Cloudflare Tunnel (`hashi-oll`) to expose the OLL browser gateway at `oll.barryli.phd`, pointing to `http://127.0.0.1:8876` on HASHI1. DNS was fully propagated and the tunnel was verified working.

What we completed:

- Cloudflare Tunnel `hashi-oll` created (ID: `e04e2f57-d337-4a6c-96b8-144a77e23c5a`).
- DNS CNAME `oll.barryli.phd` → tunnel, confirmed propagated on public resolvers.
- `barryli.phd` nameservers moved to Cloudflare (achiel/val).
- `cloudflared` successfully ran as a background process on HASHI1 with `http2` protocol fallback.
- Blog (`barryli.phd`) verified unaffected throughout.

What still needs to be done:

- `cloudflared` tunnel credentials were not persisted; the process stopped after WSL restart.
- Re-authenticate: run `cloudflared login` to regenerate `~/.cloudflared/cert.pem`, then retrieve the permanent token via `cloudflared tunnel token hashi-oll`.
- Set up `cloudflared` as a persistent systemd/openrc service on HASHI1 so it survives restarts.
- Start `browser_gateway` (port 8876) as a persistent service alongside HASHI instead of a manual background process.

Revisit when:

- There is time to properly set up `cloudflared` as a system service.
- OLL browser bridge usage is needed for stable off-LAN access.

---

## Notes
- This roadmap is outcome-based; implementation details live in dedicated design docs.
- Design docs: `docs/V2.2_TOOL_EXECUTION_PLAN.md`, `docs/HASHI_VOICE_BRIDGE_PLAN.md`, `docs/WRAPPER_AGENT_MODE_PLAN.md`, `docs/HASHI_BACKGROUND_JOBS_DESIGN.md`
