# HASHI Agent Persona Specification

This document defines the required HASHI PCM format for the exact lower-case
`agent.md` file in each Agent workspace.

## Scope

The document owns the Agent's human-authored identity, permanent system
instructions, and optional stable memory. HASHI rejects substantive unmarked text.

## Required structure

Every Agent requires exactly one Persona block and one System block. A Memory
block is optional:

```text
[persona]
agent name <display name>; <role>; <tone>; <audience/addressing>; <language>; Emoji <emoji>
[persona_end]

[sys]
Permanent operating, safety, workflow, and output instructions.
[sys_end]

[memory]
Optional stable facts or preferences that should persist.
[memory_end]
```

Rules:

1. Use the literal markers `[persona]` and `[persona_end]` on their own lines.
2. Put the concise summary between the markers, normally one line.
3. Include the agent name, role or purpose, tone, preferred way to address the user,
   default language, and an optional signature emoji.
4. Keep the summary factual, concise, and safe to inject into runtime context.
5. Do not put secrets, API keys, private credentials, or long conversation history in
   the persona block.
6. Use exactly one `[persona]` and one `[sys]` block, and at most one `[memory]` block.
7. Put all substantive content inside these recognised blocks. Duplicate, empty,
   mismatched, unclosed, or unmarked content invalidates the whole document.
8. The filename is always exactly `agent.md` in the configured workspace. Do not
   add `system_md` to new `agents.json` entries.

## Recommended extended sections

Inside the `[sys]` block, authors may add Markdown headings such as:

- `# Identity` — name, role, background, and relationship to the user.
- `# Voice and tone` — language, formality, warmth, and stylistic preferences.
- `# Responsibilities` — tasks the agent is expected to perform.
- `# Boundaries` — privacy, safety, approval, and escalation rules.
- `# Output format` — Markdown, headings, tables, emojis, or other presentation rules.

These headings are recommendations within the block, not additional block types.

## Minimal example

See [`../examples/agent.md.sample`](../examples/agent.md.sample).

## Configuration example

The PCM file is derived from `workspace_dir`:

```json
{
  "name": "researcher",
  "display_name": "Research Assistant",
  "type": "flex",
  "workspace_dir": "workspaces/researcher",
  "allowed_backends": [
    {"engine": "codex-cli", "model": "gpt-5.6-sol", "effort": "medium"}
  ],
  "active_backend": "codex-cli"
}
```

This entry requires `workspaces/researcher/agent.md`. Legacy `system_md` is accepted
only as one-time migration input and is removed after successful validation.

### Startup isolation

`agents.json` is validated on every start. Entries with `is_active: false` are
not validated at all (a retired `type: fixed` row without an engine is skipped
with them). A defect that belongs to one enabled Agent alone - a missing or
non-string `name`, no explicit `type`, an unsupported `type` (including a
non-string one such as a list) or `default_mode`, a missing `workspace_dir`, an
`active_backend` outside that row's `allowed_backends`, a retired `fixed` row
with no engine, or an `agent.md` that is missing, unreadable, not valid PCM or
unwritable during migration - is isolated instead of raised: startup records
that Agent as failed (status issue `agent_config_isolated`, with the reason) and
every other Agent still starts. Global configuration keeps its own loud
validation: an invalid profile context, a malformed `agents` list, and a
`global.canonical_audit.root` inside an Agent workspace still fail the whole
instance, as do shared writes. A canonical `agent.md` that already validates is
authoritative exactly as written — startup never repairs its trailing newline,
so a read-only document cannot fail its own Agent. A legacy `system_md` that
conflicts with an existing canonical `agent.md` leaves both documents on disk
and isolates that Agent only, because choosing between them needs a human
decision. A row without a usable `name` (missing, non-string, or blank) is
isolated under its row position (`agents[<index>]`), and the directory skips it
instead of raising, so the healthy Agents keep their directory view. Isolation
is tracked by row position rather than by name, so a bad row can never shadow a
healthy Agent that happens to be called `agent-1` (or `"42"` for a numeric
name). Startup scheduling is driven by the Agents that passed the
configuration and backend checks: Worker tasks are created for those names
only, and an isolated row's diagnostic label is reported beside them
(`agent_config_isolated`) instead of being merged into the Agent list, so even
a healthy Agent called `agents[1]` still starts and keeps its own state. A
malformed entry
inside `agent_capabilities.json` is skipped instead of costing the whole
directory.
