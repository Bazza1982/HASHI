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
* Every `BlackboardStore` over the same directory shares one process-wide lock
  keyed by the resolved path. A Tool call and an HTTP request each build their
  own Store, so a per-instance lock let their read-modify-write cycles
  interleave and drop one of the two updates.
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

Every route resolves the caller through the Backend API's strict entry
(`_strict_authenticated_owner`), not through `_v1_owner_id`: the loose lookup
hands a personal instance request the configured owner even when no credential
was presented, and the listener middleware only gates the whole listener.

`GET` always returns `screenshot: null`. `POST /state` records `request_reply`
as an event and answers `agent_turn: null`: a board never starts a Turn, because
Turn authority belongs to the chat ingress.

`POST /tts` returns either `{"ok": true, "audio_url": ...}` or a degraded
payload with HTTP 200: `code: "tts_unavailable"` when no provider could speak,
`code: "tts_cache_unavailable"` when the audio cache could not be written. A TTS
outage never blocks the page and never surfaces a fatal error; the handler also
catches anything unexpected and answers the same degraded shape instead of 500.

`GET .../audio/{audio_id}.ogg` loads the board first (a foreign board is 404)
and then requires the audio sidecar to name both that board and that owner. The
audio cache is shared across boards, so the file alone is not proof of access.

## Speech selection

1. The Agent's own TTS provider and voice (`synthesize_reply(force=True)`), which
   already performs language routing and the shared fallback chain. This path is
   taken **only when the Agent actually selected a provider or a voice**, and its
   answer is kept only if the asset reports the requested language (or none).
   The shared platform may answer in another language on its own; such an asset
   does not pre-empt the contract voice.
2. Local CPU Kokoro: `zf_xiaoxiao` (`lang_code=z`) for Chinese, `af_bella`
   (`lang_code=a`) for everything else, matching the shipped catalogue entries.
   With no explicit selection this is the first and only choice, not a fallback.
3. Content-addressed cache under `<state>/blackboards/audio/<sha256[:32]>.ogg`
   plus a `.json` sidecar; a repeated line is never synthesized twice. The key
   includes the owner and the board, and the sidecar records both, so cached
   audio stays attributable to the board that produced it.

Japanese narration uses the English Kokoro fallback voice; the catalogue ships
no Japanese CPU fallback voice.

## Security boundaries

* Every route uses the existing Backend API **strict** authentication entry;
  there is no second token and no anonymous path. Audio playback additionally
  proves the audio belongs to the addressed board of the authenticated owner.
* Tools run inside an admitted Run and file the board under that Run's
  `owner_id` and `hashi_session_id`; the instance default owner and the Agent's
  primary session are only fallbacks for a call that carries no Run identity.
* An id from another owner is 404, never a filtered 200.
* Board documents are data only: `html` is returned to a viewer, never executed
  by HASHI, and `state` is bounded and JSON-serialised.
* Tool errors are JSON (`ok: false`), so a broken optional module degrades one
  answer instead of a Run.

## Verification

`tests/test_blackboard.py` covers persistence, owner isolation, event windows,
the three tools through the real `ToolRegistry`, the API handlers with real
aiohttp responses, route registration on a real `WorkbenchApiServer`, TTS
fallback and cache reuse, and TTS degradation. It also pins the round-1 review
findings: the routes use the strict entry (a credential-less personal request is
401), tools follow the Run's owner and session, a Tool update and an HTTP update
interleaved on one directory both survive, playback of another board's audio is
404, an unselected voice goes straight to Kokoro (and a wrong-language answer
falls back), and an unwritable cache degrades instead of raising. No GPU,
provider or live server is required.