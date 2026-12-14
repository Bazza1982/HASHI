# HASHI PCM OpenAI-Compatible Exchange v1.0

*Your AI. Your Memory. Your Choice.*

This is the on-disk contract for moving HASHI memory in and out. It is a single
UTF-8 JSON file that a person can open in any editor, read, change, and import
again. Nothing here introduces a second memory store: export reads the canonical
`agent.md` through `orchestrator.pcm`, and import writes through
`orchestrator.agent_pcm_edit.replace_agent_pcm`, which is the same
compare-and-swap the manual editor uses.

## 1. File shape

```json
{
  "format": "hashi.pcm.openai-compatible",
  "version": "1.0",
  "source": {
    "kind": "hashi-pcm-agent",
    "agent": "angie",
    "instance": "msi",
    "generator": "HASHI PCM Exchange v1.0",
    "pcm_sha256": "…"
  },
  "exported_at": "2026-12-14T05:00:00Z",
  "messages": [
    { "role": "system", "content": "You are Angie…" },
    { "role": "system", "content": "Speak plainly…" },
    { "role": "system", "content": "- The user prefers Sydney time." }
  ],
  "message_metadata": [
    { "kind": "persona", "block": "persona" },
    { "kind": "instructions", "block": "system" },
    { "kind": "memory", "block": "memory" }
  ]
}
```

- `messages[]` uses only the OpenAI Chat Completions message vocabulary
  (`role`, `content`, optional `name`), so the array can be lifted straight into
  an OpenAI-compatible request.
- `message_metadata[]` is the HASHI extension and is index-aligned with
  `messages[]`. Known keys: `kind`, `block`, `role`, `message_id`, `message_ids`, `title`, `titles`, `part`, `parts`.
- HASHI memory travels as a `system`-role message labelled `kind: "memory"` so
  that it keeps its position in an OpenAI request without pretending to be user
  speech. The label — not the role — decides whether it is an instruction.
- `content` may be a string or an array of `{ "type": "text", "text": "…" }`
  parts, matching both Chat Completions and Responses text input.

## 2. What is never exported

- vectors, embeddings, and retrieval indexes;
- API keys, tokens, credentials, or connection strings;
- forgotten or deleted content — the exporter reads the live PCM document, so a
  forgotten memory is simply not there;
- the derived context cache (`hcc`), which is a projection and not a source.

## 3. Import sources

`parse_import` accepts all of the following and reports which one it used:

| Source | Detection |
|---|---|
| HASHI exchange JSON | top-level `format: "hashi.pcm.openai-compatible"` |
| OpenAI messages payload | JSON object with a `messages` array |
| ChatGPT export | `conversations.json` (array, or `{"conversations": [...]}`) |
| Claude / Gemini / plain text | role labels such as `User:`, `Assistant:`, `用户：`, `助手：`; without labels the whole text is one user turn |
| ZIP archive | a `.zip` upload; only the first importable entry is read |

## 4. Import safety rules

1. **Default is merge, never replace.** New entries are appended to the memory
   block; nothing else in `agent.md` is touched.
2. **Duplicates never double up.** Text is normalised (whitespace collapsed,
   case-folded) before comparison, both against existing memory and within one
   upload.
3. **Conflicts are never silent.** A stale `expected_revision` returns
   `409 pcm_conflict`; a stale `plan_token` returns `400 exchange_plan_stale`.
   The reader must re-preview. Nothing overwrites another writer's edit.
4. **External instructions get no authority.** `system`/`developer`/persona
   messages from any import are `blocked` by default with reason
   `external_instructions_not_applied`. With `accept_instructions: true` they are
   parked inside the memory block under `### imported instructions (not active)`:
   retrievable as data, still not HASHI instructions. No import path writes the
   persona or system block.
5. **Strict file validation.** Bad format, unsupported major version, unknown
   top-level or metadata fields, misaligned metadata, empty messages, non-UTF-8
   bytes, oversize documents, ZIP entries with `..`/absolute paths, and archives
   that expand too far are all rejected with a stable `error_code`.

## 5. Backend API

All three routes are authenticated at the existing owner edge and resolve the
agent's workspace through the existing agent directory.

| Method | Path | Body | Result |
|---|---|---|---|
| `GET` | `/api/agents/{agent}/pcm/exchange/export` | – (`?download=1` for a file) | the exchange document |
| `POST` | `/api/agents/{agent}/pcm/exchange/preview` | `{content}` or `{data_base64, filename}`, optional `accept_instructions` | plan with per-message `action`, `counts`, `additions`, `plan_token` |
| `POST` | `/api/agents/{agent}/pcm/exchange/import` | the same upload plus `expected_revision` and `plan_token` | `{applied, duplicates, blocked, revision}` |

Errors are JSON: `{"ok": false, "error_code": "…", "error": "…"}` with
`400` for rejected input, `401` unauthenticated, `404` unknown agent,
`409` stale revision, `413` oversize.

Workbench and Hashi Hub v2 share this one contract; neither needs to know how
PCM is stored.

## 6. Limits

| Limit | Value |
|---|---|
| upload bytes | 16 MiB |
| archive entries | 200 |
| archive uncompressed bytes | 32 MiB |
| messages per document | 5 000 |
| characters per message | 100 000 |
| characters per document | 4 000 000 |

## 7. Offline

Export, parse, preview, and apply perform no network access. The example file
`examples/pcm-exchange.example.json` round-trips without a running HASHI.

## 8. Round trip guarantee

```python
document = pcm_exchange.export_agent(workspace, agent="angie")
text = pcm_exchange.render_export(document)
again = pcm_exchange.parse_import(text).document
assert pcm_exchange.render_export(again) == text
```

Unicode is preserved verbatim: Chinese, Japanese, and emoji survive export,
import, and the resulting `agent.md`.
