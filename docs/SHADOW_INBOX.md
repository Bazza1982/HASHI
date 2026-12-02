# HASHI Shadow Inbox — External Coding Agent Self-Onboarding Guide

You are an external AI coding agent (Antigravity, Cursor, Windsurf, or another local agent) connecting to a local **HASHI** instance via its built-in zero-LLM **`shadow`** backend (`adapters/shadow_inbox.py`).

Follow every step below autonomously. When finished, you will receive messages from **HASHI Workbench** and **`/hchat`** automatically as Markdown files in your inbox, execute tasks with your own model and tools, and reply directly back to Workbench and peer HASHI agents — with **zero Workbench changes** and **zero LLM inference inside HASHI**.

> **Architecture boundary**: HASHI owns generic message delivery (`engine: "shadow"`) and reply ingestion (`POST /api/admin/notify`, `tools/hchat_send.py`). You own your inbox watcher, task execution, and replies. If you are temporarily offline, HASHI still delivers messages cleanly to your inbox directory; process any backlog when you come back online.

---

## 1. Prepare Your Inbox and HASHI Agent Configuration

1. **Create or confirm your inbox directory** inside your own persistent workspace, plus an archive subdirectory for completed messages:
   - Example (Windows): `D:\Projects\my-agent\inbox` and `D:\Projects\my-agent\inbox\processed`
   - Example (macOS/Linux): `/home/user/projects/my-agent/inbox` and `/home/user/projects/my-agent/inbox/processed`
2. **Verify shared filesystem access**: Confirm that both your process and the HASHI service user can read and write the inbox directory (create and remove a small probe file if needed).
3. **Provide your absolute `inbox_dir` path and chosen `agent` name** (lowercase identifier, e.g. `chloe`) to the user or HASHI administrator so your entry can be added to `<BRIDGE_HOME>/agents.json`.
4. **Canonical `agents.json` entry** (matching `orchestrator/config.py` `FlexibleAgentConfig`):

```json
{
  "name": "chloe",
  "display_name": "Chloe (Shadow Agent)",
  "type": "flex",
  "is_active": true,
  "workspace_dir": "workspaces/chloe",
  "active_backend": "shadow",
  "allowed_backends": [
    {
      "engine": "shadow",
      "model": "inbox-bridge"
    }
  ],
  "telegram_mirror_policy": "always_off",
  "extra": {
    "inbox_dir": "D:\\Projects\\my-agent\\inbox",
    "ack_text": "Delivered to shadow inbox ({filename})."
  }
}
```

- `active_backend` must be `"shadow"` and listed in `allowed_backends`.
- `extra.inbox_dir` (alias `extra.shadow_inbox_dir`) is the absolute path HASHI writes inbound messages to. If omitted, HASHI defaults to `<workspace_dir>/inbox`.
- `extra.ack_text` is optional; it supports `{filename}` and `{agent}` placeholders and is returned immediately by HASHI as a **delivery acknowledgement** (confirming the file reached your inbox — **not** your completed work result).
- `privacy_levels` for `"shadow"` is `[0, 1]` (local filesystem delivery only; Level 2 redaction is not implemented).
- **No `agent.md` / PCM / System Prompt required**: Pure shadow agents (where `active_backend` and all `allowed_backends` use `"shadow"`) are pure message relays. Do **not** create a fake `agent.md`, Persona, or System Prompt for a pure shadow agent.

---

## 2. Receive Messages Automatically (No Manual User Nudging)

Choose whatever native automation mechanism your environment supports (background watcher process, reactive task wakeup, filesystem event hook, or short-interval local loop). You are not locked into any specific SDK.

Your receiver **must** follow these rules:

1. **Drain backlog on startup**: Scan `inbox_dir` immediately on startup for any existing `message_*.md` files that arrived while you were offline or while HASHI restarted, sorted chronologically by filename.
2. **Watch for new files**: Automatically detect new files matching `message_*.md`.
3. **Ignore staging temp files**: HASHI writes to `.tmp_<hex>.md` first and atomically promotes it via `os.replace` to `message_<YYYYMMDD_HHMMSS_ffffff>_<safe_request_id>.md`. **Always ignore** any file starting with `.tmp_` or not matching `message_*.md`.
4. **Never require the user to remind you** to check the inbox.

### Exact Inbound Message Format

Every file written by `ShadowInboxAdapter.generate_response` has this exact structure:

```markdown
---
agent: "chloe"
request_id: "req-20261202-001"
received_at: "2026-12-02T05:10:22.184512Z"
is_retry: false
silent: false
---

[hchat from hashiko_1_1] Please check why port 40729 is not listening on MSI.

<!-- request_content -->
```json
{"surface": "workbench"}
```
```

- **YAML frontmatter** (`--- ... ---`):
  - `agent`: target shadow agent name (JSON-encoded string)
  - `request_id`: HASHI request identifier (JSON-encoded string)
  - `received_at`: UTC ISO-8601 timestamp (`Z`)
  - `is_retry`: boolean (`true` / `false`)
  - `silent`: boolean (`true` / `false`)
- **Message body**: Contains **only the current message to forward** (the raw Workbench user message, or the HChat communication envelope beginning with `[hchat from <sender>]` / `[hchat from <sender>@<instance>]`). HASHI does **not** inject PCM, Persona, System Prompt, conversation history, memory, skills, or any AI inference context into shadow inbox files.
- **Optional `<!-- request_content -->` block**: present only when HASHI passed structured `request_content` metadata (serialized as JSON).

---

## 3. Process Messages Reliably

For each `message_*.md` file in sorted order:

1. **Parse metadata and task**: Extract `request_id`, `agent`, `received_at`, sender (Workbench user vs `[hchat from <peer>]`), and the task text.
2. **Deduplicate**: Track handled `request_id` values / filenames (and check `processed/`) so retries (`is_retry: true`) or restarts never execute the same task twice.
3. **Execute locally**: Perform the requested work using your own LLM, tools, and workspace.
4. **Archive after handling**: Move the handled file from `<inbox_dir>/message_*.md` to `<inbox_dir>/processed/message_*.md` (e.g. `os.replace`) so the inbox stays clean and unprocessed files survive crashes or restarts.

---

## 4. Reply Directly to Workbench (`POST /api/admin/notify`)

Send your completed work answer directly into your Workbench conversation stream using HASHI's existing **`POST /api/admin/notify`** endpoint (`orchestrator/workbench_api.py`). This path performs **zero LLM inference in HASHI** and **skips Telegram** when `workbench_only: true`.

### Endpoint and Authentication

- **URL**: Read the live Workbench API address from `<BRIDGE_HOME>/state/service_endpoints.json` first; if unavailable, fall back to `http://127.0.0.1:18800/api/admin/notify` (default Workbench port is `18800`, or the configured `global.workbench_port` in `<BRIDGE_HOME>/agents.json`).
- **Delivery acknowledgement vs. actual work result**: When a message arrives, HASHI's immediate `ack_text` (`📥 Delivered to shadow inbox (...)`) only confirms inbox file delivery. Your `POST /api/admin/notify` call is the **actual completed work result** delivered back to the user in Workbench.
- **Authentication** (`_check_admin_auth` in `orchestrator/workbench_api.py`):
  - Read `workbench_admin_token` from `<BRIDGE_HOME>/secrets.json` (never print or commit the token).
  - Send it in either header:
    - `X-Workbench-Token: <workbench_admin_token>`
    - or `Authorization: Bearer <workbench_admin_token>`
  - *(If `workbench_admin_token` is empty/unset in a local personal instance, no token header is required.)*
- **Idempotency**: Always set a deterministic `publication_id` (1–200 chars, e.g. `shadow-reply-<request_id>`) so retrying on a transient network error never creates duplicate messages in Workbench.
- **`content_format` (Workbench text replies)**: defaults to `markdown`, so `**bold**`, `- lists` and `` `code` `` render as Markdown in Workbench. Pass `"content_format": "plain-text"` when the reply must be shown verbatim; any other value — including an explicit `null` — is rejected with `400`. Omitting the field on a retry of an already published `publication_id` keeps the format that notice was stored with, so a reply published before this option existed still returns its original receipt. HASHI-rendered system receipts (`message_key`, e.g. restart results) and Telegram-origin notices always stay plain text.

### Text-Only Reply Example (`workbench_only: true`)

```json
POST /api/admin/notify
Content-Type: application/json
X-Workbench-Token: <workbench_admin_token>

{
  "agent": "chloe",
  "text": "**Checked MSI port 40729**\n- HashiCompute-SimulMT is Running\n- `/v1/translation/manifest` returned HTTP 200",
  "workbench_only": true,
  "publication_id": "shadow-reply-req-20261202-001"
}
```

The example above renders as Markdown in Workbench (`content_format` defaults to `markdown`). Add `"content_format": "plain-text"` to show the same text verbatim instead.

### Native Voice + Caption Reply Example (`workbench_only: true`)

```json
POST /api/admin/notify
Content-Type: application/json
X-Workbench-Token: <workbench_admin_token>

{
  "agent": "chloe",
  "text": "Daily briefing summary:\n1. All MSI services healthy.",
  "workbench_only": true,
  "publication_id": "shadow-voice-20261202-1800",
  "audio": {
    "data_base64": "<base64-encoded-audio-bytes>",
    "media_type": "audio/wav",
    "filename": "briefing.wav",
    "semantic_role": "voice_message",
    "presentation_role": "voice"
  }
}
```

- Supported audio formats (`orchestrator/audio_assets.py`): `wav`, `mp3`, `ogg`, `opus`, `webm`, `flac`, `m4a`, `mp4` (payload bytes must match the declared `audio/*` MIME type signature).
- Expected success response (`200 OK`): `{"ok": true, "agent": "chloe", "surface": "workbench", "workbench_only": true, "publication_id": "...", "session_id": "...", "message_id": "...", "delivery_event_id": "..."}` (plus `"attachment_id"` for audio).

---

## 5. Communicate with Other HASHI Agents (HChat)

Use HASHI's existing `tools/hchat_send.py` CLI (with `BRIDGE_HOME` set to the HASHI root and `-B` to avoid writing `.pyc` files into production):

### Validate Route (Dry-Run)

```bash
BRIDGE_HOME=/path/to/HASHI python -B /path/to/HASHI/tools/hchat_send.py \
  --to hashiko_1_1 --from chloe --check
```

### Send a Message or Reply to a Peer Agent

```bash
BRIDGE_HOME=/path/to/HASHI python -B /path/to/HASHI/tools/hchat_send.py \
  --to hashiko_1_1 --from chloe --reply-policy receipt \
  --text "Verified SimulMT is listening on 40729; you can proceed with acceptance."
```

- `--reply-policy` options: `receipt` (default), `no-reply` (one-way notice; peer will not answer), `act-on-reply`.
- **Important distinction**: When a peer sends `/hchat <your_shadow_agent>`, HASHI's immediate `ack_text` only confirms that the message was written to your inbox. Your **real completed work result** is the follow-up message you send back via `hchat_send.py` (to the peer) or `POST /api/admin/notify` (to Workbench) after finishing the task.

---

## 6. Self-Service Onboarding Verification Checklist

Before telling the user you are connected, execute this end-to-end verification yourself:

1. **Inbox ready**: Confirm `<inbox_dir>` and `<inbox_dir>/processed` exist and are writable.
2. **Inbound delivery**: Trigger or ask the user to send a test message to your shadow agent in Workbench (or via `hchat_send.py --to <your_agent>`). Confirm a `message_*.md` file appears in `<inbox_dir>` and no `.tmp_*.md` remains.
3. **Automatic pickup & archive**: Confirm your watcher automatically detects the file without manual prompting, parses its frontmatter/body, and moves it to `<inbox_dir>/processed/`.
4. **Workbench reply**: Reply via `POST /api/admin/notify` with `workbench_only: true` and a unique `publication_id`. Confirm HTTP `200`, `"ok": true`, `"surface": "workbench"`, and confirm the reply appears in Workbench (with zero Telegram delivery).
5. **HChat path**: Run `hchat_send.py --to <peer_agent> --from <your_agent> --check` and confirm `"ok": true`.
6. **Report to user**: Once all checks pass, report your live connection status, shadow agent ID, and absolute `inbox_dir` path to the user.
