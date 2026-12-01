# HASHI Persona-Context-Memory (PCM) System Design

*Architecture, current implementation, target design and known issues*

| **Document information** | **Value** |
| ------------------------ | --------- |
| Purpose | Define how HASHI maintains and distributes Persona, Context, and Memory to Engine (Harness) Providers while distinguishing current implementation, target design, and known gaps. |
| Status | Authoritative PCM module specification under the [HASHI System Architecture](../ARCHITECTURE.md). |
| Revision | 25 November 2026 — PCM 2.0: added `pcm_profile` (cloud/local) projection, per-profile content selection, lean HASHI-generated contracts, and incremental model-facing injection for persistent Engine Sessions. |

## 1. Overview

PCM is one of HASHI's four functional modules, alongside PAO, HERV3, and
Frontend Connectors. It owns the definition, authority order, retrieval,
assembly, versioning, and typed projection of Persona, Context, and Memory.

PAO owns Agent and Conversation Session control and selects an Engine Provider.
PCM supplies that Engine with a full authoritative projection at the required
bootstrap or rebase boundary and with typed deltas thereafter when the Engine
contract supports them. HERV3 consumes PCM inside its HER Engine Session but
does not become PCM authority.

PCM is held primarily in `agent.md` and is supplemented by runtime Context,
recent Conversation Session history, memory services, and authorised Skills
and Tools metadata. PCM describes capability; it does not grant permission or
execute a Tool.

## 2. agent.md

The file agent.md, written in lower case, is the default container for an agent’s persistent PCM configuration. Earlier versions allowed agent.md, AGENT.md or other names. From the release of this specification, the required file name is agent.md.

## 3. Persona

An agent’s persona is defined in a lower-case \[persona\] block in agent.md:

```text
[persona]
You are a helpful assistant named Lily.
[persona_end]
```

A persona should normally describe the agent’s name, role, tone, preferred form of address, default language and optional emoji use.

A PCM-compatible Engine may extract this block when it only needs Persona
information for message rendering or delivery. The Persona block supports
Persona-aware rendering before delivery. Telegram and Backend API Connectors do
not interpret the Persona themselves.

## 4. Context

Context is information that is neither persona nor memory but is still important to effective agent operation. HASHI may add the following context to an assembled request.

### 4.1 System prompts

System prompts have two layers.

#### Permanent system prompt

The permanent system prompt is stored in agent.md. This block is a new standard introduced by this specification:

```text
[sys]
Permanent system instructions.
[sys_end]
```

Content inside this block is treated as a system prompt by HERV3 and other
compatible Engines. It can only be changed by editing `agent.md` directly.

#### Dynamic system prompts

Dynamic system prompts are temporary or quickly configurable instructions managed through /sys. They are stored in JSON and remain after restart or /reset until they are manually disabled or deleted.

| **Scope**            | **Behaviour**                                                                                                                                                                                                                                                                                                                                                                       |
| -------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Agent-local /sys     | Each agent has ten local slots. They are stored in sys\_prompts.json in that agent’s workspace and affect only that agent. Saving a prompt does not enable it; the user must turn it on. Off disables the prompt without deleting it. Delete removes its content.                                                                                                                   |
| Instance-global /sys | Each HASHI instance has ten global slots, accessed through /sys global or /sys g. All configured Bridge Agents in the instance read active global prompts on their next request. Global prompts are not copied into agent workspaces. Global prompts precede and override conflicting local /sys prompts, but cannot override higher-level system permissions or safety boundaries. |

Confirmed frontend deletion of an Agent-local /sys slot carries an opaque
revision bound to the Agent, slot, complete text and active state. PCM compares
the confirmed snapshot and uses its existing revision-aware writer to reject a
concurrent slot change. Instance-global and permanent prompts are outside this
operation. The Backend API requires authenticated owner credentials and, in
Governed mode, Agent visibility and management authority; an explicit
confirmation field is not authentication. Older backends lack conditional
deletion and must fail closed.
The user authorized the supporting small Function change on 2026-10-28.
HASHI3 source and offline checks are separate from pending runtime adoption and
external-frontend verification.

### 4.2 Working environment

#### Workspace

Each HASHI agent has a native workspace configured during setup. By default, the agent may read from and write to that workspace. For example:

`<HASHI_ROOT>/workspaces/<agent_name>`

#### Workspace wipe and retained instructions

`/wipe CONFIRM` removes workspace-local memory rows and the old memory SQLite
database, including its WAL/SHM sidecars, together with ordinary workspace
files. It keeps the canonical `agent.md` file but removes its optional
`[memory]` and `[hcc]` blocks through the guarded PCM writer. The
`[persona]` and permanent `[sys]` text remain. All local `/sys` slot text
and active flags in `sys_prompts.json` remain; instance-global slots are
outside the Agent workspace and are untouched. `parked_topics.json` also
remains, so its saved summaries can still be loaded intentionally.

The memory store and index close their SQLite connections after each operation
so Windows can remove the old databases. A retry skips an already deleted
memory database. Workspace file links are removed without clearing the linked
database contents. A failed memory clear or file deletion is reported as
an incomplete wipe; it cannot produce the normal success receipt. Recreated
empty runtime databases after the wipe are new state, not retained memory.
Canonical audit and PAO Conversation history outside the workspace remain
under their own retention contracts.

#### Workzones

Workzones give an Agent access to, and focus on, one or more project folders. PAO owns ten owner/Agent-scoped slots, shared across Sessions: `main` plus `1` through `9`. Each Run freezes the admitted profile revision. `/workzone` without a number addresses `main`; `/workzone 1` through `/workzone 9` address attached roots.

  - An enabled `main` slot becomes the effective working directory and first inspection location.

  - Enabled numbered slots are attached task roots. They do not change the effective working directory.

  - Each slot may be enabled, disabled, replaced, reloaded or deleted independently. Reload revalidates and rebinds the saved directory; it does not clear it. Delete removes only the slot configuration and never deletes filesystem content.

  - Active available directories may be passed to native CLIs through repeated `--add-dir` or `--include-directories` arguments, according to backend support.

  - The HASHI Tool Registry receives the exact active roots. Multiple roots are not widened to their common parent.

  - Slot mutations carry an internal Agent profile revision so stale inline menus and delayed path replies cannot overwrite newer state. This revision is control metadata and is not rendered as user-facing menu text.

|                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Important** Workzone is primarily a focus and default execution location mechanism, not a security boundary by itself. Access restrictions are enforced jointly by the active backend and HASHI. Native backend sandboxes and permission modes remain applicable, while the HASHI Tool Registry and Tool Gateway enforce configured tool permissions, exact `access_roots` and other admission controls. Workzone does not override or weaken any of these controls. |

When at least one slot is enabled, HASHI emits one protected `working_environment.workzones` runtime-context section. It lists only enabled slots, marks `main` as primary and numbered slots as attached, and treats every path and label as data rather than instructions. Disabled slots are retained in the Agent profile but omitted from PCM.

For locating local material without a user-specified location, PCM projects the
enabled Run Workzones and this Agent's own workspace as relevant candidates.
An explicit location overrides the default candidates. PAO supplies home read
access separately from writable roots; PCM is not a capability writer and never
promises access through a stronger denial. See [scoped search](HERV3_SCOPED_SEARCH.md).
When all Workzones are off, HASHI omits the WORKZONES section and restores the
working directory to Agent home. Default discovery still starts there rather
than at the widest configured access root.

#### High-permission or “YOLO” mode

HASHI does not currently provide a single cross-Engine YOLO switch or a shared
`yolo_mode` state. High-permission operation depends on the Engine Provider and
is a security permission strategy rather than a PCM working-environment
feature.

When an Engine is configured for high-permission operation, an Agent may be
able to navigate outside its workspace and Workzone, including across the
computer and internet. This creates inherent risk. Native CLI permissions
remain Engine-owned. For HASHI-provided Tools, PAO also enforces the configured
Tool Registry, Tool Gateway, `access_root`, and request-admission controls;
these controls are separate from Workzone.

| **Engine Provider**  | **Current mechanism**                                                                       |
| ------------ | ------------------------------------------------------------------------------------------- |
| Antigravity CLI | \--dangerously-skip-permissions                                                          |
| Codex CLI    | \--dangerously-bypass-approvals-and-sandbox                                                 |
| Claude CLI   | \--dangerously-skip-permissions                                                             |
| Grok CLI     | Uses bypassPermissions and --always-approve by default, subject to configuration            |
| HERV3       | Uses its own Tool Gateway, tool permissions and permission\_mode                            |
| API Engine adapters | Depend on PAO-provided Tool catalogues and permissions; there is no common YOLO parameter |

### 4.3 Time information

HASHI injects accurate time information into the top-level request assembled
for each external user turn. This gives the model a reliable sense of time and
supports time-based questions. HERV3 receives it in the one foreground
main-model request; separate Planning, Review, and Finalisation calls do not
exist in the HERV3 foreground path.

The current projection includes local date, seconds, named time zone, UTC
offset, and relevant previous-message timing.

### 4.4 Skills catalogue

HASHI has a standard Skills system. PCM may include a concise catalogue
containing only names and metadata after PAO has filtered availability for the
current Agent, Run, stage, Workzone, and permission scope. The catalogue
describes what is available; it does not grant capability and does not include
full Skill instructions unless a selected Skill contract requires them.

### 4.5 Tools catalogue

HASHI has a standard Tool package. PCM may include a concise catalogue when
PAO permits Tool use. PAO owns registry, permission, invocation, and execution
authority; an Engine owns only its internal decision to request an available
Tool and its Engine-level evidence. Catalogue metadata never grants access.

| **Catalogue**    | **Current implementation status**                                                              | **Target treatment**                                                         |
| ---------------- | ---------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------- |
| Skills catalogue | Available to the HERV3 main-model loop when permitted; not supplied to every Engine on every turn. | Expose a concise HASHI-level catalogue to all permitted Agents and Engines. |
| Tools catalogue  | Available to the HERV3 main-model loop when permitted.                                          | Expose a concise HASHI-level catalogue to all permitted Agents and Engines. |

### 4.6 Cross-session context

PAO allows an Agent to switch between permitted Engine Providers. When binding
to a fixed Engine, the user may choose whether PCM sends cross-Session Context.
This Context consists of the last ten completed user-assistant exchanges and is
sent at the applicable bootstrap boundary rather than repeatedly as flat
history. A fixed Engine such as HERV3 thereafter receives authoritative PCM
deltas while preserving its Engine Session.

Flex Engine invocations do not receive a separate cross-Session package because
PCM already injects the applicable previous exchanges on each external user
turn.

Recent-history and handoff payloads are bounded. Non-HER Engines use
Engine-specific assembled-request budgets, while the current handoff builder
also applies a limit of approximately 6,000 words. When a limit requires
reducing conversation history, PCM must remove the **oldest complete chat
entries first**. It must preserve the newest chats ahead of older chats and
must not discard the current user request or higher-authority PCM sections to
retain older history. HERV3 continues to use its own context-capacity and
Compact controls.

When omitted exchanges are represented by a continuity capsule, each source
receipt and its timestamps remain intact. If the capsule still exceeds a
non-HER budget after raw history is removed, PCM shortens only its bounded
excerpts. It does not trim the current request, higher-authority text or the
canonical history. Protected content and minimum continuity metadata can still
form an irreducible budget floor.

|                                                                                                                                                                                          |
| ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Known issue** The current `/backend +` process rebuilds a handoff file and sets a one-time prompt, but may not send the handoff content to the selected Engine. This remains to be resolved. |

## 5. Memories

### 5.1 Raw agent memory

HASHI retains complete user-model activity as canonical raw audit evidence.
This includes chats, Tool-call identifiers, Tool names, complete arguments,
complete results, operation and lifecycle logs, delivery events, and model
reasoning output when an Engine/Model Provider path makes that output
available. If a Model Provider does not expose reasoning, HASHI does not
reconstruct or fabricate it.

The canonical raw evidence layer does not redact or truncate sensitive fields. Large or binary results may be retained as immutable content-addressed artifacts, provided that the audit record preserves a verifiable reference, digest and provenance rather than losing the original evidence. Sanitised or shortened operational views may be produced as derivatives for display, but they do not replace the canonical record.

Because this layer may contain secrets and other sensitive information, raw evidence is access-controlled audit data. It is not automatically injected into ordinary PCM requests, embedded into searchable memory, consolidated into the Wiki or exposed through catalogues. Any such use requires an explicit authorised retrieval path and must preserve provenance.

|                                                                                                                                                                                                                                                                                                                                                                        |
| ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Known implementation gap** Current transcripts mainly preserve delivered user and assistant text, while Tool audit records redact secrets and truncate arguments or outputs. HASHI does not yet retain every operation or all provider-available reasoning in one lossless audit layer. The next PCM implementation must add this canonical raw evidence layer without removing the existing sanitised operational views. |

### 5.2 Searchable embedding memory

Raw memory is embedded at different stages to support vector search.

#### Immediate local processing

Each agent’s local bridge\_memory.sqlite creates a 256-dimensional token-hash embedding when turns or memories are written. This provides immediate, lightweight local retrieval without running a neural network. If the local sqlite-vec dimensions match, the vector is also written immediately to the vector index.

The encoder tokenises only \[a-zA-Z0-9\_\]+. Pure Chinese text therefore usually produces a zero vector and does not receive useful semantic embedding. Local retrieval can still use full-text keyword matching, a recent-memory candidate window and importance weighting. For Chinese content, useful local results are therefore currently driven mainly by candidate recency rather than semantic similarity.

The current scorer does not apply true timestamp-based recency decay. The target scorer must add an explicit, configurable time-decay component so that otherwise comparable memories lose recency weight monotonically as they age. Selecting the 60 most recent candidates is a retrieval bound and is not a substitute for recency scoring. Vector similarity, full-text relevance, importance and time decay must remain separately observable in retrieval diagnostics.

#### Overnight central processing

A central memory management agent runs an overnight batch job for agents that have opted in through memory synchronisation. The job copies new memories and transcript turns into the central consolidated\_memory.sqlite database and creates 1,024-dimensional multilingual BGE-M3 embeddings.

![Current immediate and overnight memory processing flow](assets/hashi-pcm-system-design/image1.png)

Figure 1. Current immediate and overnight memory processing flow

The figure records the current deployment flow. The named consolidation actor is deployment-specific and is not a requirement of the generic HASHI PCM architecture.

The two search paths are not currently connected. Normal Flex and HERV3 prompt retrieval mainly searches each agent’s lower-quality local hash memory. It does not automatically query the central BGE-M3 memory store.

  - retrieve\_memories() searches the agent’s own bridge\_memory.sqlite.

  - It does not query the configured central consolidated\_memory.sqlite.

  - The central BGE-M3 data is mainly used by the central memory-management workflow, the Wiki pipeline and the standalone query\_memory.py script.

  - Completion of overnight BGE embedding does not mean that agents automatically receive stronger long-term memory retrieval on the following day.

This separation is intentional at the processing level: the 256-dimensional hash is fast and immediately available, while the 1,024-dimensional BGE-M3 embedding is more comprehensive but is more expensive to maintain and is produced while the system is free. The remaining gap is to expose the high-quality central search through a standard agent interface.

| **Layer**                | **Purpose**                                       | **Timing**                          | **Characteristics**                                                                      |
| ------------------------ | ------------------------------------------------- | ----------------------------------- | ---------------------------------------------------------------------------------------- |
| 256-dimensional hash     | Immediate local retrieval                         | When each turn or memory is written | Fast, lightweight and immediately searchable; limited semantic and multilingual accuracy |
| 1,024-dimensional BGE-M3 | High-quality semantic retrieval and consolidation | Overnight while the system is free  | Multilingual and more accurate, with higher maintenance cost                             |

### 5.3 Consolidated shared memory: Wiki

During the overnight consolidation process, the memory agent discovers topics, merges related information and publishes a central knowledge base. One current deployment uses an Obsidian vault. Permitted agents may use configured shared knowledge through /wiki.

The target `/wiki` contract is a generic HASHI command. PAO owns the command,
capability, and permission boundary; PCM owns the standard retrieval Context;
an instance-configured knowledge-source adapter owns retrieval integration. It
does not bundle, inspect, publish, or reveal any instance-specific Wiki
content, filesystem path, credential, or deployment convention. This is a
Functions-layer capability, not a reason to enlarge Core.

`/wiki` is not itself a standalone search program, Tool, or Skill. It prepares
Context that instructs the active Agent to search the knowledge source
configured for that HASHI instance. The Agent may use permitted file, shell,
database, or knowledge-source retrieval Tools. If no knowledge source or
suitable retrieval capability is configured, the command must fail clearly
without guessing a local setup. A private Wiki deployment may plug into this
interface, but its data and configuration remain outside HASHI.

### 5.4 Memory+ Notebook

Memory+ is an optional continuity layer that improves medium- and long-term
working continuity. It addresses limits created by Engine Context compression
and the default injection of only ten recent completed exchanges.

  - Complete chat history is long and noisy.

  - Working state can be lost when switching Engines, using `/new`, or crossing midnight.

  - Recent conversation alone does not reliably highlight goals, decisions, incomplete tasks and important pointers.

Memory+ is an Agent-owned notepad containing structured, limited working state.
It is not a chat log, a second long-term Memory database, an Agent working mode,
or a HERV3 reasoning setting. It can be enabled independently in Fixed or Flex
and with any HERV3 Provider/model reasoning value.

Notes remain available throughout the business day. When Memory+ is next loaded or updated after the local calendar date changes, HASHI performs a deterministic rollover. It archives the previous structured state and derives a bounded carryover from completed items, decisions, state changes, unresolved items and pointers according to fixed rules. This is not a scheduled night-time model call and the agent does not independently generate a free-form overnight summary.

## 6. PCM Retrieval Mechanisms

### 6.1 Persona retrieval

Compatible Engines may locate the `[persona]` block in `agent.md` and retrieve
it for Persona-aware message rendering.

### 6.2 Context retrieval

  - System prompts: HASHI automatically adds the permanent \[sys\] prompt and active global and local /sys prompts to the assembled request.

  - Working environment: HASHI adds enabled Session Workzones to one protected runtime-context section. When all slots are off, no WORKZONES section is generated.

  - Time information: HASHI automatically adds time information. There is no on/off switch.

  - Cross-Session Context: PCM sends this once when the user chooses continuation while switching to a fixed Engine. The `/handoff` command may also pass the previous ten completed exchanges when starting a new Engine Session and continuing earlier work.

### 6.3 Memory retrieval

Memory may be retrieved passively or proactively.

Saved Agent memory search is on by default for a full Context projection,
including a stateless Engine invocation. An explicit `/memory search off`
preference survives later Context assembly and process replacement. Stateless
describes the Engine Session; it does not itself isolate saved Agent memory.

Local fallback retrieval uses meaningful query terms rather than treating a
shared conversational phrase as proof of relevance. It supports Chinese and
mixed-script text but is lexical, so it cannot promise to recognize every
semantic paraphrase. If an active BGE encoder or vector index fails, memory
storage and text retrieval remain available and status reports degradation.
Vectors retain the identity of the encoder that produced them; a generation
change during indexing disables that derived index until it can be rebuilt.

#### Passive retrieval: persistent Engine Sessions

At the start of a persistent Engine Session, PCM may provide the ten most recent
completed exchanges as bootstrap Context. The Engine is then expected to
maintain its logical continuity without depending on provider-native thread
state. HERV3 implements this boundary through its durable HER Engine Session.

After bootstrap, the Fixed working mode uses delta PCM on every external user
turn. HASHI sends:

  - the current user message; and

  - the current authoritative PCM sections, including system prompts, long-term memory, time, active Workzones, permitted skills and tools catalogues, and persona.

PCM does not repeatedly inject the previous ten completed exchanges during
ordinary persistent-Session operation. Recent history is injected again only
at an applicable bootstrap, rebase, or explicit continuation event such as
cross-Session Context or `/handoff`. Engine Adapters that do not yet support the
same delta contract must declare their full-projection behaviour explicitly.

When a Compact capsule replaces fixed-Session history, PCM identifies a
contiguous covered Engine-history prefix using the Session's completed PAO Runs
and the capsule's verified source-turn hashes. HERV3 checks the exact Session,
boundary and prefix digest before excluding those turns from the model context.
Timestamps alone never establish coverage. If identity or content cannot be
verified, HERV3 retains the original history; this can reduce the space saved
until coverage is established. Compact does not delete the durable raw turns.

#### Passive retrieval: stateless or per-turn Engine invocations

When an Engine Adapter has no durable Engine Session, PCM sends the current user
message and the applicable previous completed exchanges on every external user
turn. Each exchange is labelled with sequence and timestamp information so the
Engine can distinguish newer from older Context.

The Engine may determine which exchanges are relevant. This is necessary
because a user's intention may span several exchanges and the latest message
may only say, for example, “go ahead and do it”. PCM provides bounded recent
Context but does not itself perform task reasoning. The number of exchanges is
adjustable.

Timeline ordering is host-independent. Absolute timestamps are normalized to
aware UTC instants before comparison; presentation receives an explicit IANA
timezone and includes that identity. A legacy naive timestamp is interpreted
only when the instance has an explicit source timezone, otherwise it is marked
unavailable. PCM never uses the build or runtime host's implicit local timezone
to infer historical order.

|                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Size management** PCM applies Engine-specific assembled-request limits to non-HER Engines; handoff restoration is also bounded to approximately 6,000 words. The target remains up to ten recent completed exchanges, but limits may reduce that number. Pruning must operate on complete exchanges and remove the oldest exchanges first, preserving newer exchanges, sequence labels and timestamps. The current user request and higher-authority PCM sections are protected. PCM must audit any omitted history instead of silently keeping old exchanges while dropping newer ones. HERV3 uses its own capacity controller and Compact policy. |

#### Long-term memory stored in agent.md

agent.md may contain stable long-term or permanent memory:

```text
[memory]
Long-term memory content.
[memory_end]
```

A compatible Engine can isolate this block and use it as relevant Context. It
should not unnecessarily duplicate the Persona. It may contain user
information, preferences, background information, or other persistent content.
Its practical influence depends on the receiving model and surrounding request.

#### Proactive retrieval

##### Local memory search

An agent may invoke the memory search skill to search its local bridge\_memory.sqlite store. The skill appears in the skills catalogue on each permitted turn. Current accuracy is limited by the quick 256-dimensional hash encoder, especially for multilingual retrieval.

##### Central BGE-M3 memory search

High-quality 1,024-dimensional BGE-M3 search already exists at script level. Overnight consolidation combines opted-in agent memories in consolidated\_memory.sqlite and supports semantic similarity search across consolidated records, with result limits and filters for agent and date.

This capability is not yet registered as a standard skill, tool or Telegram command that all agents can discover and call directly. Productising this interface is a target improvement identified by this design.

##### Wiki search

The user may enter /wiki or explicitly ask an agent to search the Wiki. The generic core command builds the standard retrieval prompt against an instance-configured knowledge provider. It contains no local Wiki data or deployment-specific paths. The agent uses only tools permitted for the current request, and the command reports an unavailable configuration instead of inferring one.

##### Memory+ Notepad search

/notepad find \<query\> searches Memory+ content across today’s notes, carryover notes and the archive index. It is user initiated, supports task continuity and works only when Memory+ is enabled and notes exist for the agent.

##### Raw transcript and log search

An appropriately authorised agent or audit workflow may search canonical raw evidence through an explicit retrieval path. General file or shell access is not by itself permission to disclose sensitive audit evidence. Raw audit records are not a normal long-term-memory source and are never automatically published to the Wiki or embedding stores. Cross-Agent consolidated-memory search is initiated through the explicit `/memory raw <instance> <agent> <query>` command; HASHI binds the exact target and purpose to that request, so model-generated Tool arguments cannot manufacture user authorisation.

## 7. PCM Authority and Conflict Resolution

Assembly order controls presentation. Authority order controls how conflicting instructions are resolved. Older conversation turns, memory and retrieved content must not be treated as equal to the current user request or system prompts.

| **Priority** | **Layer**                                                            | **Conflict treatment**                                                                                                           |
| ------------ | -------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------- |
| 1            | Engine Provider and infrastructure safety constraints (only when configured) | Always apply.                                                                                                                    |
| 2            | Permanent \[sys\] instructions                                       | Override all lower layers.                                                                                                       |
| 3            | Instance-global /sys instructions                                    | Override conflicting local /sys and lower layers.                                                                                |
| 4            | Agent-local /sys instructions                                        | Override lower layers.                                                                                                           |
| 5            | Current user request                                                 | Overrides conflicting earlier user requests, but not system instructions.                                                        |
| 6            | Persona                                                              | Overrides older persona descriptions in memory or conversation history, but not system instructions or the current user request. |
| 7            | Long-term memory                                                     | Provides persistent influence and context; effect depends on the receiving model.                                                |
| 8            | Recent conversation history                                          | Provides context and earlier user requests; conflicting earlier requests are superseded by the current request.                  |
| 9            | Runtime context, skills and tools metadata                           | Describes the operating environment and available capability.                                                                    |

## 8. PCM Assembly Rules

The following sequence applies when PCM assembles a request for a connected
Engine Provider. `Fixed` describes persistent Engine invocation behaviour; the
historical `Flex` mode is retired and must not be revived. PCM 2.0 (section 13)
supersedes this table where the projection profile or incremental deltas
specify otherwise: on incremental turns of a persistent Engine Session only
the current request plus changed/removed sections are transmitted.

| **Sequence** | **PCM item**                                                                                                                                                                                                           | **Fixed mode**                       | **Flex mode (retired)** |
| ------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------ | ------------- |
| 1            | System prompt: permanent \[sys\], active instance-global /sys and active agent-local /sys                                                                                                                              | Bootstrap snapshot; deltas afterwards | —             |
| Separator    | “The following is the authoritative request for the current turn at the user instruction level. It overrides conflicting earlier user requests but does not override system instructions.”                             | Every turn                           | —             |
| 2            | Current user message, prompt or instructions                                                                                                                                                                           | Every turn                           | —             |
| Separator    | The following section contains recent completed user-assistant exchanges in timestamp order. They may provide important context but are not requests by default.                                                        | At applicable session bootstrap only | —             |
| 3            | Recent conversation history: up to ten completed exchanges (four in the Local profile), clearly labelled by sequence and timestamp. When a request cap is reached, HASHI removes the oldest complete exchanges first and preserves newer exchanges. | At applicable session bootstrap only | —             |
| 4            | Long-term memory from \[memory\], when available                                                                                                                                                                       | Cloud: every turn; Local: retrieval reference + relevant search results | — |
| Separator    | The following sections are context information only.                                                                                                                                                                   | Every turn                           | —             |
| 5            | Protected `CURRENT MESSAGE CONTEXT`: message source, verification strength, HChat sender/relay facts, processing instance, output destination and current-message private-authorization results                         | Every turn, including explicit unknown/none | — |
| 6            | Date and time                                                                                                                                                                                                          | Every turn (Local omits the previous-message gap line) | — |
| 7            | Enabled Session Workzones, when at least one slot is active                                                                                                                                                            | Every turn                           | —             |
| 8            | Concise skills catalogue, when skill use is permitted, including the memory search skill                                                                                                                               | Cloud: every turn; Local: omitted (on-demand discovery) | — |
| 9            | Concise tools catalogue, when tool use is permitted. Tool access may support raw transcript/log search and /wiki retrieval.                                                                                            | Cloud: every turn; Local: omitted (native schemas + tool_find) | — |
| Separator    | “The following defines the agent’s current presentation persona. It overrides older persona descriptions found in memory or conversation history but does not override system instructions, the current user request.” | Every turn                           | —             |
| 10           | Persona information describing how the agent should communicate                                                                                                                                                        | Every turn                           | —             |

### 8.1 Current-message provenance and authorization projection

PAO freezes the provenance fields of one `hashi.current-message-context`
version 1 snapshot at admission and stores the same current snapshot on the
user Message and Run. Before that snapshot exists, PAO resolves the Session and
freezes one `hashi.run-delivery-route` version 1 object for the Run. PCM projects
only its primary surface, mirror surfaces, and automatic-delivery intent; it
never receives private Connector channel keys. `automatic=true` means the
ordinary final response will be handled by the listed Connector route, so an
Agent must not call a send tool merely to duplicate the current reply. It does
not mean the response has already been delivered.

PAO may atomically replace only its authorization result
after mandatory attempt-start revalidation. The verification-only
`idempotent_revalidation` observation is excluded from that snapshot: repeating
the same signed request must retain the original admission digest and Run.
Revocation and changed scopes remain authorization facts and are rechecked.
PCM renders the resulting snapshot
under the fixed `current_message_context` section key with
`runtime_context` authority and protected metadata. It never derives source,
identity, or authorization from message text, Session names, history, Persona,
or Memory. Fixed Engines receive an explicit upsert on every Turn, including
`message_source=unknown` and an empty authorization list, so a previous Turn
cannot leak forward through delta omission.

The source contract keeps the legacy routing/media `source` separately. Built-in
IDs are `tui`, `telegram`, `whatsapp`, `hchat`, `workbench`, `api`, and
`unknown`; `hashi.` is reserved for runtime sources. An external Connector may
declare any otherwise-unused lower-case ASCII ID matching the published
capability schema. A declared name is provenance, not proof of a person or
client identity. HChat facts distinguish the original sender claim,
authenticated immediate peer, relay chain, origin evidence, recipient, and
processing instance.

Scheduler, background-job, heartbeat, and proactive events use the reserved
`hashi.internal` source and `sender.kind=system`, regardless of whether their
automatic destination is Telegram. HChat uses `sender.kind=agent` even without
an optional private-authorization proof; proof state changes disclosure scope,
not the sender category. Connector success, failure, retry, and partial-mirror
results remain Run events and are not backfilled into the pre-response PCM.

Private authorization results are current-message facts supplied only after
PAO runtime verification. PCM receives credential ID, state, group, scopes,
resources, proof ID, and expiry as applicable, but never the secret or raw proof.
Only `state=success` grants the listed receiver-configured scope. This remains a
model-visible disclosure instruction boundary, not programmatic information-flow
control or a change in instruction authority.

## 9. Known Implementation Gaps

| **Area**                  | **Gap**                                                                                                      | **Required treatment**                                                                                                                         |
| ------------------------- | ------------------------------------------------------------------------------------------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------- |
| Cross-Engine delta parity | HERV3 supports full bootstrap/rebase plus typed PCM deltas, while not every Engine Adapter exposes an equivalent delta contract. | Preserve HER's implemented contract and add conformant delta or explicit full-projection semantics per Engine Adapter without duplicating PCM ownership. |
| Cross-Session handoff     | `/backend +` may prepare but not send the handoff content.                                                   | Complete and verify one-time delivery to the selected fixed Engine.                                                                             |
| Context size management   | Non-HER prompt budgets may clip flat context instead of pruning complete conversations by age.               | Preserve the current request and higher-authority PCM; remove the oldest complete chat entries first, preserve newer entries and audit omission. |
| Skills and Tools          | Catalogues are not consistently provided across all Engines.                                                | Expose concise HASHI-level catalogues on each permitted Turn.                                                                                   |
| Raw audit completeness    | Current transcripts and sanitised Tool audit views are incomplete or redacted.                               | Add a lossless, access-controlled canonical evidence layer for complete events, sensitive fields and available reasoning.                       |
| Local recency scoring     | Recent candidates are included, but the score has no true timestamp-based decay.                             | Add configurable time-decay scoring with observable vector, text, importance and recency components.                                            |
| Local multilingual memory | The token-hash encoder does not provide useful semantic vectors for pure Chinese text.                       | Retain fast local search while offering the central multilingual search interface.                                                             |
| Central memory interface  | BGE-M3 search exists only as a script-level capability.                                                      | Register it as a discoverable standard skill, tool or command.                                                                                 |
| Memory search integration | Local and central search paths are not connected.                                                            | Define routing or selection between immediate local retrieval and central semantic retrieval.                                                  |
| Wiki command              | The current `/wiki` behaviour is supplied by a deployment-specific private command.                         | Add a generic PAO/PCM Functions-layer command and knowledge-source adapter contract without bundling or exposing local Wiki configuration or data. |

## 10. Accepted Implementation Decisions

The following decisions were accepted on 26 August 2026. They are normative and resolve any ambiguity in earlier sections of this document.

| **ID** | **Accepted decision** | **Required implementation consequence** |
| ------ | --------------------- | --------------------------------------- |
| PCM-DEC-001 | The standard recent-history unit is one completed user-assistant exchange. The default maximum is ten completed exchanges. | The current user request is not counted as a completed historical exchange. Fixed bootstrap, Flex history and handoff use the same exchange unit. Capacity pruning removes the oldest complete exchanges first. |
| PCM-DEC-002 | HASHI PCM uses exactly the lower-case `agent.md` file in the Agent workspace. The PCM file is strictly structured. | Require exactly one `[persona]` block and one `[sys]` block, allow zero or one `[memory]` and zero or one `[hcc]` block, and reject substantive content outside recognised blocks. Only optional HCC may be explicitly empty; its body is temporary reference data, not system instructions. Retire arbitrary HASHI `system_md` paths after a one-time validated migration of configured Agents. External systems with their own filename conventions are unaffected. |
| PCM-DEC-003 | A Skills or Tools catalogue may advertise only capabilities that the Agent can actually invoke in the current request scope. Uniform HASHI Tool access for supported fixed CLI Engines is part of this upgrade. | Resolve availability after Agent, Engine, stage, and permission filtering. Catalogue metadata never grants permission. Connect supported fixed CLI Engines to the PAO-owned HASHI Tool Gateway through MCP or an equivalent native bridge, and do not advertise a capability until that connection is available and authorised. |
| PCM-DEC-004 | Canonical raw audit evidence has indefinite retention and no automatic expiry. | Preserve complete unredacted audit evidence across `/reset`, `/new`, backend switches, process reloads and ordinary workspace maintenance. Use encryption at rest where supported together with strict least-privilege access controls. Archival or tiered storage may move evidence but may not discard it. Deletion is permitted only through a separately scoped, explicitly confirmed destructive audit-wipe operation; ordinary reset or wipe behaviour must not silently delete it. Backups inherit the same retention and access requirements. |
| PCM-DEC-005 | Central BGE-M3 raw-memory search is scoped to the current HASHI instance and Agent by default. | `memory_sync` permits ingestion but does not grant cross-Agent read access. Shared knowledge is delivered through the curated Wiki. Searching another Agent’s raw consolidated records requires explicit user authorisation, an auditable purpose and provenance-preserving results. `/wiki` never exposes the underlying raw cross-Agent memory store. |
| PCM-DEC-006 | Unfinished work is transient Context, not Agent Memory. HERV3's canonical Engine Session control plane owns durable recovery evidence; the former WIP Journal is shadow compatibility evidence only. | Interrupted work is reconstructed from canonical typed Turn, Tool, side-effect, and checkpoint evidence. Later HER Turns receive quoted recovery Context with visible uncertainty where required. Provider requests and raw assembled envelopes are excluded. `/compact` operates on settled Session history. Memory+ is not responsible for crash recovery. |
| PCM-DEC-007 | Natural-language referents are resolved by the Engine from the current user message and chronologically ordered Conversation history, not by PAO/PCM hard binding. | Preserve ordinary user text verbatim, including bare choices such as `3` and words such as `continue`. Out-of-session results may enter Context only as timestamped, read-only user-assistant history. Do not infer a reply target from prose, rewrite the current request, synthesize option wording, or create Connector reply controls. Explicit typed slash/control operations retain their own contracts. |
| PCM-DEC-008 | PCM transports context and resource facts but never decides which historical topic or attachment is relevant to the current conversation. | Bind each attachment projection to its originating Message/Turn. Present only the current Message's attachments as current references; keep attachments from completed Turns inside their chronologically ordered historical exchanges, and never promote resources from failed or cancelled Turns. A cumulative Engine Session resource registry is transport/audit state, not a current-request or relevance selector. |
| PCM-DEC-009 | A provider-hosted live voice session is an ephemeral transport for the same Agent and Conversation Session, not a Persona-only assistant or a second memory owner. | Put `[sys]`, both active `/sys` layers, HCC usage rules and Persona into formal provider instructions. Project complete enabled HCC, `[memory]`, enabled Memory+ and same-Session role-preserving recent messages as provider-neutral history; the qualified adapter encodes that history and applies its declared limits. Persist live transcript fragments to the HASHI Session as they arrive, derive later history and the visible call card from those fragments, keep provider storage disabled, and fail visibly instead of clipping HCC or an utterance. Express the user's subject and concrete outcomes in their effective language and Persona, with complete useful answers. PAO triggers the once-per-call opening only after media readiness; its wording is generated from these effective instructions and existing context, never a shared hardcoded name or relationship. |
| PCM-DEC-010 | An authenticated owner may ask an Agent to forget a bounded time interval while retaining protected audit copies. | Require an owner-scoped, expiring preview and explicit confirmation; process records traceable to that interval across the Agent's Sessions, preserve Persona/system and audit, then start a fresh Engine and Conversation Session. Leave summaries without reliable lineage unchanged and disclose that they may retain interval content. Incomplete operations fail closed. Implementation and adoption remain independently qualified; see [development decision](HASHI_PCM_FORGET_2026-10-28.md). |

For Live Phone capacity pruning, a completed Run's final answer enters recent
history at its actual completion time. An earlier user request must not anchor
that later answer before newer speech and cause a fresh report to be evicted.
Chronological presentation and whole-message capacity limits still apply.

### Live Phone foreground initiation correction (2026-10-01)

The voice model is the foreground for the current call; the selected HASHI
Agent performs delegated work in the background. This is one Agent identity,
not two independent assistants. At the opening turn, PCM must project the
effective instructions, Persona, configured memory and HCC, recent
conversation, and completed Agent activity including cron/job results. A
completed result needed for an immediate answer must remain available with
its subject, status, provenance, and full original content. A shortened
reference must identify itself as such and retain an addressable original;
it may not silently masquerade as the whole result. Capacity fitting must not
silently remove all access to a relevant completed result. If the required
foreground facts cannot be made available, initiation reports that limitation
instead of asking the Agent to guess or re-run completed work.
The index is an address book, not answer material. A question about completed
work, including a summary or count, resolves to its canonical original before
the foreground answers. Whether an excerpt happens to look sufficient is not
a routing decision.

This clarification supersedes the earlier rule that the entire recent
activity reference simply yields before conversation history. A privacy-safe
inclusion manifest must show which PCM sections and completed-result references
were actually supplied to the provider, which were omitted, and why. A Session
record or visible chat card alone does not prove foreground model access.

PAO selects completed final Messages from the active Conversation and this
Agent's activity Session under the current owner and instance. PCM puts an
explicitly excerpted, addressable result index beside HCC and configured
memory in the mandatory opening context. The provider fitter may discard
oldest conversation units but may not discard that index; if mandatory
content does not fit, initiation fails with a capacity reason. The index
identifies omitted older entries, and the full saved original remains
available by scoped result ID. A later request for details reads that
original instead of admitting another Run.
For activity entries, the index carries the completed final Message but omits
the scheduled task's input prompt. Only a Conversation user's request may
identify a result in that way.

The mandatory index also derives a bounded outline of explicit numbered
sections from each saved original. This is navigation metadata, not a second
summary or permission to answer from an excerpt. In Sunny's early report, an
introductory sentence describes two themes while the numbered “今日重点” section
contains three entries; the index must preserve that distinction and the
individual entry titles. The automatic opening is greeting-only. A
substantive continuation needs a separate answer turn with the complete
source; a report excerpt cannot silently become that turn.
Prior Phone assistant speech remains in chronological conversation history,
but PCM labels its transcript provenance when projecting it to a new provider
session. Such speech is conversational context, not evidence that a saved
report's claims or counts were verified. The source-derived outline and the
addressable original retain their separate provenance.

The WIP Journal remains temporarily as a bounded shadow/legacy compatibility
projection while canonical HER recovery is validated. It must not be re-ingested
when canonical recovery is available and must not become a competing authority.
See [HERV3 upgrade](HERV3_UPGRADE.md) for the current contract and the archived
[HERV2 Fixed-Session Control Plane](HER_V2_SESSION_CONTROL_PLANE.md) and
[HERV2 WIP Journal](HER_V2_WIP_JOURNAL.md) for legacy
inspection boundary.

## 11. Upgrade Test Contract

The accepted assertion migration, retained-test boundaries and minimum
historical 24-function baseline plus HCC acceptance cases are defined in
[HASHI_PCM_UPGRADE_TEST_PLAN.md](HASHI_PCM_UPGRADE_TEST_PLAN.md). The upgrade is
not complete merely because existing tests remain green; the Engine-neutral
PCM contract in that plan must also pass.

### Portable Agent continuity

`orchestrator.pcm_transfer` owns the exact local continuity export plan used by
Agent transfers. It selects canonical identity, bridge memory, canonical
transcripts, saved system/context/observer state, and registered Memory+ state,
index, notepad and archive paths. Arbitrary Markdown and project directories do
not become memory by filename resemblance. Missing optional paths are normal;
links and junctions are never followed by the continuity inventory. PAO consumes
this scope and owns packaging, checksums, target verification and deletion.


## 12. HCC: proactively refreshed temporary context (September 2026)

HCC is an optional `[hcc]` / `[hcc_end]` block in the same canonical `agent.md`.
`/hcc on|off` persists a current-Agent flag in existing `state.json` (default OFF).
When ON, the Cloud profile reads the entire latest block every external turn,
independent of Memory flags, incremental mode and request wording; the Local
profile projects a bounded excerpt plus a retrieval reference to the full block
in `agent.md#hcc`. No classifier, TTL eviction, query routing or on-demand
source lookup is introduced. The model judges relevance.

Trusted `hcc_usage` instructions and reference-data `hcc` have separate typed
authorities. Stable sections replace rather than accumulate; OFF/empty/absent
explicitly remove both from active HER Fixed PCM. Unchanged wire deltas may omit
the bytes without omitting HCC from the model's materialized context. This is not
retrospective erasure of provider history or raw audit.

Existing user-configured Cron jobs use `skill:hcc-refresh`; the helper updates only
a named entry under a shared cross-process transaction, rejecting stale entry
revisions. No new scheduler or cache database exists. Frequency/content length
remain user-controlled. Protected Core is unchanged. See
[HCC implementation and verification](HASHI_HCC_IMPLEMENTATION.md) for publication,
capacity, tests, adoption and rollback boundaries.


## Nightly Phone external-context synchronization

The shared PCM handoff consumes durable role-preserving Phone fragments for
fixed incremental and stateless Engines. Provider-native text history does not
prove that an external Phone connection has been received. Successful Turns
advance the durable consumer checkpoint; failed Turns do not. Frozen action
prefixes and post-call tails retain source identity. See
[the owning contract](HASHI_PHONE_CONTEXT_HANDOFF.md).

## Current-Run attachment consumption on Windows and POSIX

Session attachment grants authorize only the exact committed files of the
current running Run, with its owner, Message, Session, context generation and
fencing token checked against durable state. Grants are task-local and do not
add tool roots or CLI directories. POSIX opens each parent through directory
descriptors without following links. Native Windows pins every parent with
read-access handles that exclude write and delete sharing, rejects reparse
points, and transfers the similarly pinned final handle to the byte reader.
The frozen ancestor/file identities and intake hash are checked again at
consumption. Unsupported platforms fail closed for outside-root grants.
Released Codex voice transcripts retain the same-Run durable confirmation
gate; ordinary audio and HER native input retain their existing routing.

A safe-open OS failure is unavailable media, not proof of changed content.
Grant/identity, length and digest mismatches remain integrity failures. Both
fail closed, with sanitized phase, reason and numeric OS codes in the error log
and per-request diagnostics; file paths and contents are not included.
Explicit request diagnostics scan a bounded older ledger window; any omitted,
corrupt or uncertain evidence remains incomplete and cannot prove a safe retry.
Development validation on HASHI5 is separate from Worker adoption and production.

## External Agent document editing

A management-authorized owner may export the selected Agent's canonical PCM
document to an existing device application and explicitly import the edited
file. The owning PCM Function validates the document and checks the original
content revision under the existing writer lock before publication. A changed
document is never overwritten, and an uncertain response is not retried
automatically. The transfer does not grant a filesystem path or choose another
Agent. Running requests keep their admitted context; later assemblies read PCM
again. Development validation, Worker adoption and frontend use are distinct.

The Backend API dispatches both synchronous PCM reads and revision-checked
replacements through `asyncio.to_thread`. File I/O and writer-lock waits stay
off the API event loop, so an Agent document transaction cannot hold up unrelated
API requests. Authorization, revision validation and publication rules are
unchanged.

The revision covers the entire canonical document, including HCC. If an HCC
refresh changes only temporary context while the owner edits an exported copy,
import deliberately returns HTTP 409 (`pcm_conflict`) and preserves the current
document. This is a current usability limitation: reopen the latest document,
review the refreshed context and reapply the intended edits before explicitly
importing again. Automatic merging, ignoring HCC in the revision and automatic
write retries are outside this change.


## FYI v1 migration clarifications

The following operational constraints were relocated intact from the prior bootstrap during the FYI v2 migration. They remain within this document's existing ownership and authority; they are not a new state owner or proof of deployment. Future behavior changes update their owning contract and tests, not the bootstrap or this migration checklist.

### FYI v1 012 Task-local system prompts and parked deletion

- Task/local /sys + parked deletion: auth/revision checked; retain causes and unknown writes;
  /sys excludes global/permanent, parked needs guarded Worker, keeps chat.
  [PAO](HASHI_PAO_SYSTEM_DESIGN.md), [PCM](HASHI_PCM_SYSTEM_DESIGN.md).

### FYI v1 036 Typed message identity and current authorization

CURRENT MESSAGE CONTEXT separates source/assurance/authority/destination. Only
successful current private_authorization grants scope. HChat separates claimed
sender/verified peer/relay/target; cross-instance requires authenticated
[Remote](HASHI_REMOTE_PROTOCOL_SPEC.md).


## 13. PCM 2.0 — Lean, Incremental and Model-Aware PCM (November 2026)

This section supersedes earlier assembly statements where they conflict. PCM 2.0
separates **canonical storage** from **effective projection**: information that
is stored permanently is no longer injected permanently.

### 13.1 Projection profile

`pcm_profile: cloud | local` is one simple projection setting owned by the
existing Provider/model configuration (`backend.extra.pcm_profile`). It is a
context-projection preference, not a new Agent Working Mode, a new Session, or
a permission change. Resolving it never deletes memory or data.

- Defaults: HLI → `local`; Ollama → `local`; known cloud Providers → `cloud`;
  custom/future Providers are configurable through the existing mechanism.
- The effective profile is resolved from the **actual inference target**,
  including HERV3 model/Provider switching. Explicit per-Provider
  configuration (`pcm_profile` on the selected HERV3 Provider option) wins
  over engine defaults; the backend-level `extra.pcm_profile` wins over both.
  Local/cloud status is never inferred from model names, parameter counts,
  endpoint addresses or API keys.
- `cloud` is generous, not wasteful. It keeps richer relevant memory, HCC and
  history but applies the same removal of redundant instructions, metadata,
  catalogues and duplicate injections.
- `local` means the absolute minimum necessary effective context: native tool
  schemas plus on-demand discovery replace full catalogues, optional
  references stay small, and HASHI-owned fixed instructions target roughly
  200–400 tokens (excluding user-authored Persona and task content).

### 13.2 Content selection by profile

| Content | cloud | local |
| ------- | ----- | ----- |
| Persona, permanent `[sys]`, global/local `/sys` | full | full (unchanged) |
| Permanent `[memory]` | full block | bounded deterministic relevance projection (units sharing terms with the request, in document order) plus a `file_read` retrieval reference; relevant search results only |
| Saved-memory search | limit 6, relevance-based | limit 3, fewer and shorter high-value results |
| HCC | full block + usage rules | bounded deterministic relevance projection of named entries plus a retrieval reference; full block remains readable and explicitly requested full HCC is still supported |
| History | up to 10 recent completed exchanges | same injection as cloud; actual model capacity and managed history/Compact remain authoritative (no profile hard cap) |
| Skills/tools catalogues | concise catalogues | omitted; native tool schemas are primary, HLI's compact starter tool set + `tool_find` cover discovery |
| Time/Workzone/provenance | current facts | current facts only (no previous-message gap line) |

Projections are lexical and deterministic (no classifier, embedding, router
call or new storage). When relevance excludes unmatched units, or the budget
cuts selected units, the projection says so and carries a short usable
retrieval reference (`file_read` on `agent.md` / `agent.md#hcc`). When the
actual inference route has no usable file-read capability — checked against
the same tool catalogue that advertises tools to the model, and for HERV3
against the selected model's existing `model_tool_support` configuration —
the necessary `[memory]` and HCC content stays inline instead, and the lean
projection is used only on tool-capable routes. Omitted memory and context
always remain retrievable through the existing authorized retrieval/read
mechanisms, and necessary inline context is never replaced by an unavailable
tool reference. Omission never moves, rewrites or deletes user-authored
memories.

### 13.3 Incremental model-facing injection

Persistent Engine Sessions send the necessary PCM snapshot at session start and
**current request + necessary deltas** afterwards:

- Initial session: full snapshot.
- Subsequent turns: current request plus sections whose content changed and
  explicit removal notices. Unchanged Persona, system instructions, memory,
  HCC, skills and tool catalogues are not re-transmitted to an Engine that
  already holds them.
- The baseline is scoped **per Engine Session** and only advances after a
  successful delivery, so a section that changes and later reverts (A→B→A)
  is still re-sent, failed turns re-send their deltas, and sessions that
  interleave on one backend cannot pollute each other's baseline. The
  pending (not-yet-delivered) snapshot is request-scoped, so concurrent
  Sessions cannot overwrite each other's pending state.
- Direct persistent CLI paths (codex-cli, claude-cli, grok-cli, dsh-cli,
  antigravity-cli) now emit the delta prompt instead of re-assembling the
  static PCM into every outgoing prompt.
- HERV3 keeps its durable `open_session` / `append_turn` transport; the
  model-facing prompt is re-materialized per turn, and stateless Model APIs
  receive a reconstructed effective context without duplicate copies.
- Changed persistent sections supersede their earlier effective state.
  Engines that cannot literally retract prior messages use the existing
  supersession semantics; removals are announced, never presented as erased
  history.
- Restart/resume and HERV3 internal model switching do not trigger an
  unnecessary full PCM bootstrap. A genuinely new Engine Session or lost
  session state may require a new initial snapshot.
- The retired Flex working mode is not revived.

### 13.4 Budgets

The generic non-HER 64K token budget is a cloud fallback, not a universal
operating budget. For Local engines the actual model capacity
(`resolve_capacity_profile`, including HLI per-slot context and output
headroom) supplies the prompt budget; the 16K table entry remains only a
soft fallback when no capacity is known. Local budgets are projection
targets, never a rejection: unresolved pressure is recorded in the audit and
the actual Provider capacity handling decides what is sent, whereas the
cloud HCC budget retains its existing strict contract. The budget reduces
redundant generated content first, then irrelevant references, catalogues
and older history; existing Compact is the last resort and is never used to
compensate for avoidable injection.

### 13.5 HASHI-generated contracts

The HERV3 `MAIN_CONTRACT` is split into a trimmed cloud contract and a short
`MAIN_CONTRACT_LOCAL`. Removed from all profiles: the "Bridge-managed PCM
follows…" envelope boilerplate, redundant authority/context explanations,
repeated section wrappers and empty sections. Authority distinctions remain,
expressed once and concisely. User-authored Persona and system prompts are
never rewritten.

### 13.6 Acceptance

Cloud and Local profiles work through the existing routes; Local materially
reduces actual model input; Cloud eliminates avoidable duplication; persistent
Engine Sessions send incremental PCM; Profile/Provider switches preserve
logical continuity; omitted memory and context remain retrievable; user
instructions, active work and tools still function; changed or disabled PCM
does not remain falsely effective.
