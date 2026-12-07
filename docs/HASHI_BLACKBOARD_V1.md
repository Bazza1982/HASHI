# Blackboard v1 (M1 backend)

Owner: Functions / platform (`orchestrator/blackboard.py`). Optional, zero
coupling: nothing imports it at global scope, and the Backend API registers its
routes inside one guarded try/except, so a broken install loses only Blackboard.

## What M1 ships

* Persistence: one JSON document per Blackboard.
* Three Agent tools: `blackboard_show`, `blackboard_observe`, `blackboard_update`.
* Backend API: list, detail, state report, TTS, source update and audio playback.
* A short Skill (`skills/blackboard/SKILL.md`).
* Speech through the shared TTS platform with a local CPU Kokoro fallback.

Not in M1: screenshot capture, Agent Turn from a board, the Workbench board view.

## Tool names carry no dot

The PRD writes `blackboard.show`; the exposed tool name is `blackboard_show`.
OpenAI-compatible providers reject dots in a function name, and HASHI already
sanitises them for Codex. The Skill and every description use the underscore
form so a model never sees two names for one tool.

## Storage

`<bridge_home>/state/blackboards/<owner-sha256-16>/<bb_id>.json`

* `bb_id` is `bb_` + 16 hex characters. A new board is a new file, so creation
  never overwrites an older board.
* The record keeps `owner`; `public()` strips it. Records are partitioned by an
  owner hash directory **and** re-checked on read, so a foreign id is a 404.
* Writes are `write tmp` + `os.replace`, so a crash cannot leave a half board.
* Bounds: `html` 2 MB, `state` 64 KB, `title` 200 chars, `libraries` 32,
  `narration` 64 lines, one state report carries at most 20 events and the board
  keeps the last 20.

## Source versus state

`html` replaces the rendered source. `state`/`narration`/`title` are parameter
updates: they bump `version` and leave the source untouched. A board that only
moves a slider therefore never re-sends its HTML.

## API (existing authentication, no new port)

```
GET   /api/v1/blackboards?agent=&session_id=&limit=
POST  /api/v1/blackboards                     {instance?, agent, session_id, title, html, libraries, narration, state?}
GET   /api/v1/blackboards/{bb_id}
PATCH /api/v1/blackboards/{bb_id}             {html?, state?, narration?, title?}
POST  /api/v1/blackboards/{bb_id}/state       {state?, events?, request_reply?}
POST  /api/v1/blackboards/{bb_id}/tts         {text, language?}
GET   /api/v1/blackboards/{bb_id}/audio/{audio_id}.ogg
```

`POST` and `PATCH` are additive to the shared contract: the tool needs a create
and a source-update entry, and inventing a second service for them would break
the zero-coupling rule.

`GET` always returns `screenshot: null`. `POST /state` records `request_reply`
as an event and answers `agent_turn: null`: a board never starts a Turn, because
Turn authority belongs to the chat ingress.

`POST /tts` returns either `{"ok": true, "audio_url": ...}` or a degraded
payload `{"ok": false, "degraded": true, "code": "tts_unavailable"}` with HTTP
200. A TTS outage never blocks the page and never surfaces a fatal error.

## Speech selection

1. The Agent's own TTS provider and voice (`synthesize_reply(force=True)`), which
   already performs language routing and the shared fallback chain.
2. Local CPU Kokoro: `zf_xiaoxiao` (`lang_code=z`) for Chinese, `af_bella`
   (`lang_code=a`) for everything else, matching the shipped catalogue entries.
3. Content-addressed cache under `<state>/blackboards/audio/<sha256[:32]>.ogg`
   plus a `.json` sidecar; a repeated line is never synthesized twice.

Japanese narration uses the English Kokoro fallback voice; the catalogue ships
no Japanese CPU fallback voice.

## Security boundaries

* Every route uses the existing Backend API owner authentication; there is no
  second token and no anonymous path.
* An id from another owner is 404, never a filtered 200.
* Board documents are data only: `html` is returned to a viewer, never executed
  by HASHI, and `state` is bounded and JSON-serialised.
* Tool errors are JSON (`ok: false`), so a broken optional module degrades one
  answer instead of a Run.

## Verification

`tests/test_blackboard.py` covers persistence, owner isolation, event windows,
the three tools through the real `ToolRegistry`, the API handlers with real
aiohttp responses, route registration on a real `WorkbenchApiServer`, TTS
fallback and cache reuse, and TTS degradation. No GPU, provider or live server
is required.