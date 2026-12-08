---
name: blackboard
description: Publish and update an interactive Blackboard page with the blackboard_show / blackboard_observe / blackboard_update tools, then hand back its relative deep link. Use when the user should see a board, chart, diagram or interactive view instead of a long chat dump.
allowed-tools: blackboard_show, blackboard_observe, blackboard_update
---

# Blackboard

Blackboard is optional. If `blackboard_show` is not in the current tool
catalogue, this Agent does not have it: say so plainly and answer in chat.
Never invent a `blackboard_*` tool.

## The three tools

| Tool | Purpose | Returns |
| --- | --- | --- |
| `blackboard_show(title, html, libraries=[], narration=[])` | Create one new board | `blackboard_id`, `version`, relative `url` |
| `blackboard_observe(blackboard_id, include_screenshot=False)` | Read persisted state and recent meaningful events | full board; `screenshot` is always `null` |
| `blackboard_update(blackboard_id, html=None, state=None, narration=None, title=None)` | Change source and/or state | full board plus `url` |

## Rules

1. **One call, one board.** `blackboard_show` always creates a new board and
   never overwrites an earlier one. Re-using an old board is
   `blackboard_update`.
2. **Source versus state.** Supplying `html` replaces the rendered source; a
   state-only update bumps `version` and leaves the source untouched. Do not
   re-send the whole HTML just to move a slider.
3. **No hard-coded hosts.** The deep link is relative:
   `/blackboard/<instance>/<blackboard_id>`. Never prefix a domain, port or
   `http://localhost`; the same board is opened from Workbench, a phone or a
   Remote.
4. **No screenshots on demand.** `observe` returns `screenshot: null` in M1 and
   never blocks. Do not poll it in a loop to wait for a picture.
5. **Libraries are names, not URLs.** `libraries` lists expected library names
   (for example `three@0.160`); the board host resolves them. Never put a
   script tag with a remote domain in `html` and never assume the page can
   reach the public internet.
6. **Speech is the board's job.** Put short spoken lines in `narration`. The
   board synthesizes them through the instance TTS (the Agent's own provider
   first, local CPU Kokoro as fallback). Never synthesize audio yourself and
   never block the board on a TTS failure.

## Bridge API (for a frontend, not for the model)

All routes use the existing Backend API authentication; no extra token.

```
GET  /api/v1/blackboards?agent=<agent>&session_id=<session>
GET  /api/v1/blackboards/<bb_id>
POST /api/v1/blackboards/<bb_id>/state     {"state": {...}, "events": [...], "request_reply": false}
POST /api/v1/blackboards/<bb_id>/tts       {"text": "...", "language": "zh"}
PATCH /api/v1/blackboards/<bb_id>          {"html": "...", "state": {...}}
GET  /api/v1/blackboards/<bb_id>/audio/<audio_id>.ogg
```

`state` reports are throttled by the caller. `request_reply` only records the
request: M1 never starts an Agent Turn from a board, because Turn authority
belongs to the chat ingress.

TTS answers `{"ok": true, "audio_url": ...}` or a degraded payload
`{"ok": false, "degraded": true, "code": "tts_unavailable"}`. A degraded board
stays fully usable: show the text, skip the audio, never surface a hard error.

## Boundaries

- Boards are per-owner. An id from another owner answers 404; never try another
  id to "see if it works".
- `html` is capped at 2 MB, `state` at 64 KB, `narration` at 64 lines. Split a
  huge board instead of pushing one enormous document.
- Never put credentials, tokens, local absolute paths or private file contents
  into `html`, `state` or `narration`: a board is a persisted, shareable page.