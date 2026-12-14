# HASHI Shadow Inbox — External Coding Agent Self-Onboarding Guide

You are an external AI coding agent (Antigravity, Cursor, Windsurf, or another local agent) connecting to a local **HASHI** instance via its built-in zero-LLM **`shadow`** backend (`adapters/shadow_inbox.py`).

Follow every step below autonomously. When finished, you will receive messages from **HASHI Workbench** and **`/hchat`** automatically as Markdown files in your inbox, execute tasks with your own model and tools, and reply directly back to Workbench and peer HASHI agents — with **zero Workbench changes** and **zero LLM inference inside HASHI**.

> **Architecture boundary**: HASHI owns generic message delivery (`engine: "shadow"`) and reply ingestion (`POST /api/admin/notify`, `tools/hchat_send.py`). You own your inbox watcher, task execution, and replies. HASHI only writes a message while your watcher publishes a live `.presence.json` heartbeat (see §2.1); when no listener is online the send fails immediately with `shadow_offline` instead of leaving the chat on a `...` typing indicator.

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
    "inbox_dir": "D:\\Projects\\my-agent\\inbox"
  }
}
```

- `active_backend` must be `"shadow"` and listed in `allowed_backends`.
- `extra.inbox_dir` (alias `extra.shadow_inbox_dir`) is the absolute path HASHI writes inbound messages to. If omitted, HASHI defaults to `<workspace_dir>/inbox`.
- Delivery is **silent**: HASHI writes the inbox file and posts nothing back to the chat stream, so the inbox file itself is the only receipt. An `extra.ack_text` value is ignored. The Run still settles as **completed** in the session store (never `failed` for the missing reply); it simply publishes no assistant Message.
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
5. **Publish a heartbeat**: refresh `inbox_dir/.presence.json` while you are watching (§2.1). Without a live heartbeat HASHI refuses delivery.

### 2.1 Publish a Presence Heartbeat (Required)

HASHI never writes a message into an inbox that nobody is watching. Before every hand-off it
reads `inbox_dir/.presence.json`; when no live listener is proven it refuses the send at once
(`stop_reason: "shadow_offline"`, error *Shadow agent is offline (no active background
listener).*) instead of leaving Workbench on `...` until the run times out.

| Field | Type | Meaning |
|---|---|---|
| `state` | `"listening"` / `"processing"` | `listening`: the watcher is blocked waiting for new files. `processing`: the watcher already handed a file to the agent and is not watching (grace window) |
| `pid` | integer | **Required for `listening`**: the watcher's process id. HASHI checks the process is alive, so a killed watcher/`agy` is detected immediately |
| `updated_at` | ISO-8601 UTC string | Last heartbeat, e.g. `2026-12-04T15:28:41.028123Z` |
| `ttl_seconds` | number, optional | Freshness window. Defaults: 45 s (`listening`), 120 s (`processing`); values outside 1–3600 s fall back to the default |

Rules:

- Refresh `state: "listening"` every ~15 seconds while you wait (well inside the 45 s default).
- Before exiting to work on a message, write `state: "processing"` so a slow agent is not
  reported offline mid-task; refresh it if the work can exceed 120 s, and write `listening`
  again when you resume watching. **A fresh `processing` still accepts delivery** — it is the
  hand-off state, not a stop signal, so a message that arrives while you are working on the
  previous one is written as usual instead of being refused.
- Retry briefly when an `os.replace` loses a race with a reader: Windows reports
  `WinError 5/32` while HASHI has the file open for the instant it reads it, and treating
  that as fatal drops a message the watcher had already accepted.
  `tools/shadow_inbox_presence.py` retries for about 1.5 s, then fails loudly.
- Write the file atomically (staging file + `os.replace`). HASHI retries once on unreadable
  JSON; a missing, invalid or expired heartbeat — or a `state` HASHI does not trust — means
  **offline**. A fresh `processing` is *not* offline: it is the hand-off state above.
- On a clean shutdown you may delete the file or write any other `state`; HASHI trusts only
  `listening` and `processing`.
- Never publish `listening` from a process that is not actually watching: an undelivered file
  has no receipt, which is exactly the failure this heartbeat prevents.

Use the helper that ships with HASHI rather than copying a snippet — it is the reference
implementation of the table above and writes the file atomically
(`tools/shadow_inbox_presence.py`):

```python
from tools.shadow_inbox_presence import write_presence

write_presence(inbox, "listening")     # before you start waiting
write_presence(inbox, "processing")    # before handing a file to the agent
write_presence(inbox, "listening")     # when you resume waiting
```

A watcher that blocks on the inbox can let the helper refresh on a timer instead:

```python
from tools.shadow_inbox_presence import Heartbeat

with Heartbeat(inbox, interval=15):   # writes "listening" now, then every 15 s
    wait_for_the_next_message()
```

Watchers in another language, or without HASHI on `sys.path`, call the CLI:

```bash
# --pid names the process that is actually watching, which the CLI cannot know.
python -B /path/to/HASHI/tools/shadow_inbox_presence.py \
    --inbox /path/to/inbox --state listening --pid <watcher pid>
python -B /path/to/HASHI/tools/shadow_inbox_presence.py \
    --inbox /path/to/inbox --state processing
python -B /path/to/HASHI/tools/shadow_inbox_presence.py --inbox /path/to/inbox --clear
```

Senders see the refusal as a normal failed send (❌ Backend error, code `shadow_offline`,
retryable). No `message_*.md` file is written, so there is no phantom backlog to drain later,
and the chat stops waiting the moment the send is refused.

### 2.2 Upgrade an Existing Watcher (Order Matters)

A heartbeat is inert data: a HASHI that does not read `.presence.json` yet ignores it, while a
HASHI that requires one refuses every inbox that has none. The rollout therefore works in one
direction only:

1. **Upgrade the watcher first** so it starts publishing the heartbeat. Send a test message and
   confirm `message_*.md` still arrives — for the sender nothing has changed yet.
2. **Confirm the heartbeat where HASHI runs**: `state: "listening"`, the watcher's live `pid`, a
   fresh `updated_at` (§2.1 table).
3. **Then upgrade HASHI.** From that point an inbox with no live heartbeat is refused at once as
   `shadow_offline`, and an inbox with one keeps working exactly as before.

The canonical short-lived watcher (wait for a file, print it, exit so a reactive wakeup runs the
agent) ships with HASHI as `tools/shadow_inbox_watcher.py`. Copy it next to
`tools/shadow_inbox_presence.py`, or read it as the pattern — two rules are the whole adoption:

```python
    publish("listening")                       # claim the inbox before waiting
    published_at = time.monotonic()
    while True:
        files = sorted(INBOX_DIR.glob("message_*.md"))
        if files:
            publish("processing")              # hand-off: the agent works, not the watcher
            ...print the files and return...
        if time.monotonic() - published_at >= REFRESH_SECONDS:   # 15 s, well inside the 45 s TTL
            publish("listening")               # re-claim it while you are still waiting
            published_at = time.monotonic()
        time.sleep(POLL_SECONDS)
```

`publish` shells out to the helper's CLI (§2.1), because a watcher in another language — or without
HASHI on `sys.path` — cannot import it:

```python
def publish(state: str) -> bool:
    # Never raise: a heartbeat write that loses a Windows sharing race must not
    # end the wait, and must never drop a message already handed over.
    try:
        subprocess.run(
            [sys.executable, "-B", str(HASHI_PRESENCE),
             "--inbox", str(INBOX_DIR), "--state", state,
             "--pid", str(os.getpid())],      # --pid is required for "listening"
            check=True, timeout=30,
        )
        return True
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as exc:
        print(f"warning: could not publish {state!r} heartbeat: {exc}", file=sys.stderr)
        return False
```

**One publish before the loop is not enough.** The `listening` heartbeat expires after 45 s, and a
watcher that is still waiting is then reported `shadow_offline` — refused while it is perfectly
able to receive. Republish on a timer (15 s is comfortable, two refreshes per window).

A Python watcher that already has HASHI on `sys.path` can import `write_presence` directly instead
(§2.1); it then defaults `pid` to its own process, so `--pid` is not needed. A blocking wait loop
still has to republish on a timer, or let `Heartbeat` do it (§2.1).

Verify the upgrade before leaving it in place:

- Watcher waiting → send: the file arrives and the watcher handles it.
- Kill the watcher → send again: HASHI answers `shadow_offline` **at once** (no 45 s wait — the
  dead `pid` is the evidence) and writes no `message_*.md`.
- Leave the watcher waiting longer than one TTL → send: still delivered (the loop republishes
  `listening`; run the reference watcher with `--ttl-seconds 2 --refresh-seconds 0.4` to
  compress the wait instead of sitting through 45 s).
- Hold `.presence.json` open for a second (a stand-in for HASHI reading it) - send: the
  watcher survives and still hands the file over once the handle is released (transient
  conflicts are retried, not fatal).
- Restart the watcher → send again: delivery resumes.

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
- **Silent hand-off vs. actual work result**: When a message arrives, HASHI writes it to your inbox and posts nothing to the chat stream. Your `POST /api/admin/notify` call is the **actual completed work result** delivered back to the user in Workbench.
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
  "text": "**Checked EXAMPLE-LAN-PEER port 40729**\n- HashiCompute-SimulMT is Running\n- `/v1/translation/manifest` returned HTTP 200",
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
  "text": "Daily briefing summary:\n1. All EXAMPLE-LAN-PEER services healthy.",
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

### Optional AgentPresence Mirror (`mirror_agentpresence`)

Add `"mirror_agentpresence": true` to either reply shape above to mirror the same notice to the local **AgentPresence** companion as a caption (and, for audio, as speech). It is off by default and stays best effort:

- Both gates must hold: this flag **and** the instance owner's `/agentpresence on` preference. Otherwise nothing is sent and `agentpresence_mirrored` stays `false`.
- Audio replies post the same bytes to `/v1/voice/speak` with the caption attached as a subtitle; text replies project a final caption. A companion that is not running, unreachable or refusing never changes the Workbench outcome: the call still returns `200` with `"agentpresence_mirrored": false`.
- The two published Workbench reply shapes carry `"agentpresence_mirrored": true|false` plus an `"agentpresence_mirror"` receipt. A non-boolean value is rejected with `400` before anything is published.
- The receipt never delays the Workbench delivery: the mirror runs off the request and the response waits at most `MIRROR_RECEIPT_WAIT_SECONDS` (0.2 s) for it. A local companion answers in milliseconds, so the usual receipt already says `delivered`; a hung or absent one yields `accepted` / `processing` and the attempt keeps running, so `agentpresence_notify.await_mirror_receipt()` reports the final state afterwards.
- Receipt states are `skipped` (flag off, owner switch off, or nothing to send), `accepted` and `processing` (in flight), `delivered` (every sink this call asked for was accepted — a pure-audio mirror is a full success even though its caption is `not_requested`), `partial` (one requested sink accepted, the other refused), `failed` (a requested sink was refused or provably unreachable) and `unknown` (the request may have been received but its result never came back). Only `delivered` sets `agentpresence_mirrored: true`, so a rejected caption with an accepted speech is a `partial`, never a success.
- One attempt is tracked per publication (`caption_id` = `notice:<message_id>`, stable across retries of the same `publication_id`). Replaying a notification therefore reuses the recorded receipt (`"deduplicated": true`) instead of playing the audio twice. Only a `failed` attempt is retried, because a refusal or an unreachable companion proves nothing was played; an `unknown` attempt (timeout, reset) is final, because the companion may already be speaking. The lookup and the claim of a publication happen in one critical section, so two replays racing on the same publication cannot both start an attempt.
- A `5xx` answer counts as `unknown`, not as a refusal: the companion received the request before failing, so the audio may already be playing and that publication is never replayed. A saturated ledger never evicts an attempt that is still `accepted` / `processing` — that record is what de-duplicates a retry — and when every slot is in flight a new publication is refused as `failed` with `reason: mirror_ledger_full`, which is safe because nothing was sent.
- The ledger keeps at most `MIRROR_LEDGER_LIMIT` (256) attempts. A new publication reclaims the oldest *settled* record, `failed` ones first: a retry of a failed publication starts a fresh attempt anyway, so that record protects nothing, while `delivered` / `unknown` records are what keep a replay silent. Retention scope is therefore "the most recent 256 attempts"; a published notice older than that window can be mirrored again if it is replayed after its record was reclaimed.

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
- **Important distinction**: When a peer sends `/hchat <your_shadow_agent>`, HASHI writes the message to your inbox and sends no receipt back to the chat stream. Your **real completed work result** is the follow-up message you send back via `hchat_send.py` (to the peer) or `POST /api/admin/notify` (to Workbench) after finishing the task.

---

## 6. Self-Service Onboarding Verification Checklist

Before telling the user you are connected, execute this end-to-end verification yourself:

1. **Inbox ready**: Confirm `<inbox_dir>` and `<inbox_dir>/processed` exist and are writable.
2. **Inbound delivery**: Trigger or ask the user to send a test message to your shadow agent in Workbench (or via `hchat_send.py --to <your_agent>`). Confirm a `message_*.md` file appears in `<inbox_dir>` and no `.tmp_*.md` remains.
3. **Automatic pickup & archive**: Confirm your watcher automatically detects the file without manual prompting, parses its frontmatter/body, and moves it to `<inbox_dir>/processed/`.
4. **Workbench reply**: Reply via `POST /api/admin/notify` with `workbench_only: true` and a unique `publication_id`. Confirm HTTP `200`, `"ok": true`, `"surface": "workbench"`, and confirm the reply appears in Workbench (with zero Telegram delivery).
5. **HChat path**: Run `hchat_send.py --to <peer_agent> --from <your_agent> --check` and confirm `"ok": true`.
6. **Presence heartbeat**: Confirm `<inbox_dir>/.presence.json` exists with `state: "listening"`, your live `pid`, and a fresh `updated_at`. Stop your watcher and send another test message: HASHI must refuse it at once with `shadow_offline` and write no `message_*.md` file. Restart the watcher and confirm delivery resumes, and confirm a hand-off leaves `state: "processing"` so you are not reported offline while the agent works.
7. **Report to user**: Once all checks pass, report your live connection status, shadow agent ID, and absolute `inbox_dir` path to the user.