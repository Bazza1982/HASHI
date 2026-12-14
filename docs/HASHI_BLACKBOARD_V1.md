# Blackboard v1 (M1 backend)

Owner: Functions / platform (`orchestrator/blackboard.py`). Optional, zero
coupling: nothing imports it at global scope, and the Backend API registers its
routes inside one guarded try/except, so a broken install loses only Blackboard.

## What M1 ships

* Persistence: one JSON document per Blackboard.
* Three Agent tools: `blackboard_show`, `blackboard_observe`, `blackboard_update`.
* Backend API: list, detail, state report, TTS, source update, deletion and audio playback.
* A short Skill (`skills/blackboard/SKILL.md`).
* Speech through the shared TTS platform with a local CPU Kokoro fallback.

A compatible Workbench exposes the board view. The backend described here
still does not capture screenshots or start an Agent Turn directly from a board.

## Tool names carry no dot

The PRD writes `blackboard.show`; the exposed tool name is `blackboard_show`.
OpenAI-compatible providers reject dots in a function name, and HASHI already
sanitises them for Codex. The Skill and every description use the underscore
form so a model never sees two names for one tool.

`blackboard_show` and `blackboard_update` return the board path as `url` and a
ready-to-send `markdown_link` for the conversation. Use the returned Markdown
as-is; it is scoped to the instance and does not require a guessed hostname.

## Storage

`<bridge_home>/state/blackboards/<owner-sha256-16>/<bb_id>.json`

* `bb_id` is `bb_` + 16 hex characters. A new board is a new file, so creation
  never overwrites an older board.
* The record keeps `owner`; `public()` strips it. Records are partitioned by an
  owner hash directory **and** re-checked on read, so a foreign id is a 404.
* Writes are `write tmp` + `os.replace`, so a crash cannot leave a half board.
* Every `BlackboardStore` over the same directory shares one process-wide lock
  keyed by the resolved path **and** takes an OS-level lock on
  `<state>/blackboards/.boards.lock` for the duration of each read-modify-write.
  A Tool call runs in the Agent's Worker process while the Backend API runs in
  the Core process, so a threading lock alone let the two interleave and drop one
  of the updates. The wait is bounded (30 s) and surfaces as
  `blackboard_busy` (503) rather than blocking a handler.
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
DELETE /api/v1/blackboards/{bb_id}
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

`DELETE` returns `{"ok": true, "deleted": "<bb_id>"}` for a board owned by the
authenticated caller, or `404` for a missing or foreign board. It removes the
board and clears only its cached narration. In-flight narration cannot
recreate a deleted board’s audio cache.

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

Board writes (`POST`, `PATCH`, `POST /state`) run in a worker thread
(`asyncio.to_thread`). They take a cross-process file lock, and that wait is
blocking: a Worker holding the lock while it writes would otherwise freeze the
whole event loop, so every other Backend API request - chat included - would
stall behind this optional module. Reads never wait on the lock and stay inline.

## Speech selection

1. The Agent's own TTS provider and voice, taken **only when the Agent really
   selected one**. The selection is not `VoiceManager.get_state()`: that answer
   always names a provider because the shipped defaults and the instance
   catalogue seed one. `VoiceManager.explicit_selection()` reads the Agent's own
   voice file, which is exactly the distinction `_normalise_state` already makes,
   and the Worker RPC exposes it as `voice_selected`.
2. Local CPU Kokoro: `zf_xiaoxiao` (`lang_code=z`) for Chinese, `af_bella`
   (`lang_code=a`) for everything else, matching the shipped catalogue entries.
   With no explicit selection this is the first and only choice, not a fallback.
   It is requested as an explicit `voice` on the same speech RPC, so it runs on
   the shared platform instead of a second private synthesizer.
3. The audio is kept only if it reports the requested language (or none). The
   shared platform may answer in another language on its own; such an answer does
   not pre-empt the contract voice. The platform can also satisfy the language by
   **switching voice** while reporting the requested language; the answer then
   carries `adapted_from_voice` / `adaptation_reason`, which is the platform
   admitting the Agent's own voice did not speak. That evidence falls back to the
   contract voice too. An unadapted answer in the asked language is kept.
4. Content-addressed cache under `<state>/blackboards/audio/<sha256[:32]>.ogg`
   plus a `.json` sidecar; a repeated line is never synthesized twice. The key
   includes the owner, the board and the Agent's voice identity - the selected
   provider **and voice** (`voice_provider` / `voice_name` from
   `runtime.tui_voice_state`), never the semantic style profile: one profile can
   be served by different voices, and a style-keyed cache replays audio recorded
   in the voice the Agent no longer uses. The sidecar
   records the owner and the board, so cached audio stays attributable to the
   board that produced it. A hit requires a readable sidecar naming both, plus a
   non-empty file: audio whose sidecar was never published is a miss, so a retry
   republishes it instead of answering a success that playback would reject.

### Worker wiring

A Core runtime is an `AgentRuntimeHandle`. Its `voice_manager` is a
`_RemoteVoiceManagerView`, which has no `get_state`, `synthesize_reply` or
`synthesize_configured` at all, so speech goes through the existing Worker speech
RPC (`AgentRuntimeHandle.synthesize_tui_speech` → `runtime.tui_speech`). Two
optional arguments extend that call for this consumer only:

* `voice` — speak with this explicit provider/voice instead of the Agent's own
  choice (the contract Kokoro). Omitted, the call behaves exactly as before.
* `publish` — `false` keeps a narration out of the owner's mirrored conversation.
  A Blackboard line is board audio, not a chat voice reply, so the default
  publication is skipped rather than filling the owner's chat with each reading.

An in-process VoiceManager is still accepted for embedded runtimes, which keeps
one implementation for both wirings.

## Screenshots on demand

`blackboard_observe` takes an optional `include_screenshot: true`. Only that
call asks the Workbench front-end that is showing the board for one picture
(`POST /api/v1/blackboards/{bb_id}/capture`, the single-shot route); the
address comes from the published `workbench_frontend` endpoint, falling back to
`global.workbench_frontend_url`. No new service and no background capture are
involved, and an ordinary observe never waits on rendering.

* With a page showing the board, the Agent tool answer carries a native
  **image content block** plus the JSON status text (`ok`, board `state`,
  `screenshot: null`, `screenshot_attached: true`). The model sees the picture;
  the data URL is never pasted into the transcript.
* When there is no picture the answer stays text only, with `screenshot: null`
  and `screenshot_reason` naming why (`board_not_open`, `not_capturable`,
  `too_large`, `capture_failed`, `workbench_unavailable`,
  `workbench_unreachable`, `screenshot_unavailable`).
* A missing, malformed or unreachable front-end address only disables capture:
  the Backend API still starts and observe still returns the board state and
  events.
* Only a loopback front-end address (`127.0.0.1`, `localhost`, `::1`) is
  ever asked: the Workbench origin guard refuses LAN-addressed requests,
  and the admin token is attached only to that expected loopback endpoint. A
  redirect answer is refused instead of followed, so the credential is never
  replayed at another host.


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

The round-2 findings are pinned with the real classes rather than stand-ins:

* a real `AgentRuntimeHandle` (its remote voice view cannot synthesize) speaks
  through the Worker speech RPC, and the call is silent (`publish: false`);
* an Agent with no selection asks that same RPC for the contract Kokoro voice,
  and an answer in the wrong language falls back with a second call;
* `VoiceManager` on a fresh workspace reports a provider from `get_state()` but
  `explicit_selection()` stays `None` until the Agent's own voice file names one;
* two separate processes updating one board (title and state) both survive with
  `version == 3`, using a widened read-then-write window so an unserialised edge
  is visible instead of lucky;
* audio whose sidecar publish failed is not a cache hit: the retry republishes it
  and the served file is playable (200, not a 404 behind an `ok: true`).
