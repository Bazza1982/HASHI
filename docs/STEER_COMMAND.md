# Typed `/steer` — mid-task course correction

**Status:** Implemented; source, runtime adoption, and live acceptance are recorded separately
**Updated:** 2026-12-30

## Ownership

Workbench, Telegram, and Session API submit the same typed `/steer` operation.
Frontend Connector owns ingress and presentation, PAO owns Run identity and the
receipt, and the selected Engine owns its in-flight execution. HERV3 owns its
private Provider recovery context.

A frontend must not emulate steer with `/stop` followed by an ordinary message.
That loses the typed relationship and cannot produce an authoritative receipt.

## Behavior

`/steer <direction>` adds a course correction to active work while preserving
valid progress and current authority. The execution path depends on what the
selected Engine can actually do:

| State and Engine | Execution | Run relationship | Queue |
| --- | --- | --- | --- |
| Live Codex App Server Turn | Send native `turn/steer` with the active Thread and expected Turn | The same HASHI Run and Provider Turn continue in place | Clear READY for this Session; preserve FUTURE |
| HERV3 or another Engine without native in-flight steer | Mark the old Turn `STEERED`, interrupt it, and enqueue a linked successor | PAO marks the old Run `superseded`; the new Run records it as parent plus continuation evidence | Clear READY for this Session; preserve FUTURE |
| Idle | Enqueue the direction as an ordinary request | A normal new Run | Existing queue rules |

Native steer is used only when the Codex adapter can prove that a real App Server
Turn is still active. An absent, stale, rejected, or timed-out native operation
falls back to the durable successor path.

## Body and attachments

`/steer` is one opaque sentence, never a word list. The whole body travels as a
single argument, so its length, punctuation, newlines and spacing do not depend
on the tokenized-command ceilings (64 arguments, 4096 characters per argument)
or on the 16384-character command-line default. Its own direction ceiling is
65536 characters; an oversized or control-character body is a typed rejection
(413/400), never an unknown execution outcome.

`/steer` accepts screenshot and file attachments through the Backend API's
`/api/chat` upload entry: `/steer <direction>` plus a
screenshot and a bare `/steer` plus a screenshot both stay the command. The
uploads are admitted into the Session attachment store and carried by the new
Turn; the direction sentence becomes the first attachment's caption. Native
`turn/steer` carries text only, so an attachment always uses the interrupt and
linked-successor path. A bare `/steer` with an attachment is not a usage error.

The authenticated Session API is the inbound path the Workbench actually uses
for messages that carry files. A `/api/v1/sessions/{id}/runs` request whose
content holds `/steer` or `/steer <direction>` plus committed attachments runs
the same command: the new Turn keeps the very attachments the Session has
already committed, and the usual acceptance receipt reports the new Run. A
rejected body (413 oversized, 400 control characters) is reported as itself on
the `/api/chat` entries and the Session API entry alike, and an upload staged
for a rejected command is removed instead of being left behind.

For a Session API steer with committed attachments, an unconfirmed Session
transfer or stale `session_context_generation` is rejected with HTTP 409.
A repeated `Idempotency-Key` for an already admitted Run returns that Run
rather than interrupting again. Context-generation and idempotency checks
run again under the command lock, including when a Function Worker owns it.
These are source contracts; verify runtime adoption separately.

## Codex App Server mapping

The adapter sends the documented App Server operation:

```json
{
  "method": "turn/steer",
  "params": {
    "threadId": "<active-thread>",
    "input": [{"type": "text", "text": "<direction>"}],
    "expectedTurnId": "<active-turn>"
  }
}
```

The response must acknowledge that exact Turn ID. HASHI does not report native
success from a write, click, interrupt, or newly started Turn.

OpenAI reference:
[Codex App Server](https://developers.openai.com/codex/app-server.md).

## HERV3 continuation

HERV3 API Providers do not expose Codex App Server's native operation. Their
steer path therefore creates a successor Run and preserves continuity at safe,
auditable boundaries:

- complete Provider messages are checkpointed privately after a complete
  Provider response or a complete Tool batch;
- before accepting the successor Turn, HERV3 rebinds only a durable steer
  receipt that resolves to the same open HERV3 Session and matches the full
  HASHI instance, Agent, owner, conversation, generation, and Workzone binding;
- the receipt also binds the source PAO Run ID, attempt, fencing revision,
  input digest, Provider, model, and effort. A process restart may reuse that
  exact attempt, but evidence from an older attempt is diagnostic only;
- immediately before adoption, PAO must still report the source Run as
  `superseded` and the distinct successor as `running` with that exact source
  Run as its parent. Ordinary reconnects and terminal successors cannot adopt
  private continuation state or dispatch another Provider call;
- exposed Provider reasoning fields and completed Tool results remain part of
  that private context;
- replay requires the same Provider, model, and HERV3 stage;
- partial streamed or uncommitted reasoning is never treated as replayable;
- PCM, visible messages, and steer receipts contain only boundary metadata,
  digests, and evidence references, never raw private reasoning.

The successor still receives a fresh Triage decision. Earlier plans and goals do
not remain authoritative merely because their Provider context was retained.

## Receipt contract

Every accepted busy steer returns a typed `hashi.steer-receipt` with:

- `old_run`: the active request and Run;
- `new_run`: either the parent-linked successor or the same Run with
  `relationship=continued_in_place` and `created=false`;
- `continuation`: the Provider Turn acknowledgement or HERV3 recovery evidence.

For a reconstructed steer, `new_run` and `continuation` both carry the old and
new Run relationship. The command wrapper must return this value unchanged so
Workbench and Session API receive the same receipt that Telegram renders. The
successor keeps the same HASHI Session. Its command surface remains the primary
Connector destination. An authenticated Telegram destination inherited from
the parent remains a mirror for a Workbench command and remains primary only
when the command itself came from Telegram.

A native receipt must not invent a new Run. A reconstruction receipt must not
claim success until the successor request and its Run identity exist.

## Fallback prompt

When reconstruction is required, `build_steer_prompt()` supplies the new
direction, the bounded original task, and explicit continuity rules. It keeps
workspace artefacts, completed Tool results, and valid progress, but it grants
no new authority and does not revive a cancelled action.

Intentional backend termination is marked before shutdown so its process exit is
not presented as an unexpected Backend error.

## User-visible expectations

A native steer acknowledgement states that the same Run continued in place and
shows the Old Run, New Run, and continuation evidence reference. A reconstructed
steer acknowledgement shows the distinct old and new Run identities and the
evidence linking them.

An empty `/steer` without attachments shows usage. When idle, the direction is
delivered unchanged without a mid-task wrapper.

## Implementation map

| Piece | Location |
| --- | --- |
| Shared command behavior and typed receipt | `orchestrator/runtime_control.py` |
| Native App Server operation | `adapters/codex_app_server.py` |
| Codex backend delegation | `adapters/codex_cli.py` |
| HERV3 private checkpoint and successor handoff | `orchestrator/her_v2/session_store.py`, `adapters/her_v2.py` |
| Provider boundary capture and replay | `adapters/openrouter_api.py`, `adapters/her_v2_provider.py` |
| Frontend command binding | `orchestrator/runtime_command_binding.py` |
| Opaque body contract | `orchestrator/steer_command_contract.py` |
| Tests | `tests/test_steer_body_and_attachments.py`, `tests/test_codex_api_tool_bridge.py`, HERV3 Provider/control tests |

## Acceptance

1. All frontends reach the same typed operation.
2. Native Codex steer targets the exact active Turn and creates no second Run.
3. Unsupported native steer uses the linked successor path.
4. HERV3 preserves complete private Provider context, fences it to the exact
   PAO source/successor attempts, and does not expose raw reasoning.
5. Receipts identify old Run, continuing/new Run, and continuation evidence.
6. READY is cleared only for the affected Session and delayed FUTURE work remains.
7. Runtime adoption and live frontend delivery are verified separately from
   source and offline tests.

## 2026-10-21 PAO attempt-fencing correction

- Approval: the user authorised the HASHI main-audit repair on the isolated
  HASHI3 repair branch, with independent testing before any main integration.
- Implementation: HERV3 continuation checkpoints now include effective effort
  and bind the private recovery receipt to the canonical PAO source attempt.
  Adoption re-reads both source and successor Runs and fails closed before a
  Turn or Provider call when the attempt, fence, digest, relationship, state,
  Provider, model, or effort is stale.
- Runtime adoption and external frontend acceptance remain separate from this
  source/offline correction and are not claimed here.

## 2026-10-18 HASHI3 correction record

- Approval: the user authorized work on HASHI3 branch `debug-herv3`, a HASHI3
  hot reboot, and live Workbench acceptance.
- Implementation: the branch restores a verified HERV3 Session binding before
  accepting the linked successor and keeps Workbench as the primary Connector
  when a parent Telegram mirror channel is recovered.
- Offline verification: the focused HERV3, steer, message-context, and request
  visibility suites passed (166 tests). The curated Core gate passed 860 tests
  with 1 conditional skip.
- Runtime adoption: the authorised HASHI3 Functions hot reboot completed with
  11 Agents online. The current generation contains the same corrected HERV3,
  PAO, message-context, and delivery-route sources as this branch.
- Live Workbench acceptance: DeepSeek Flash/off and Pro/max were each assigned
  a file-backed task and then steered only after the original Turn had recorded
  its tool result. Both successors returned the exact retained marker, created
  one linked child Run, consumed recovery context once, and made no new tool
  call. Flash/off completed in about 2.3 seconds and Pro/max in about 5.5
  seconds after successor acceptance. A foreground Workbench repeat displayed
  the final and cleared the working preview automatically in about 5.2 seconds.
- Delivery boundary: Workbench remained the primary destination and completed.
  The configured optional Telegram mirrors for these Workbench-only Agents
  failed truthfully because their Telegram connectors were disconnected; this
  is not a steer recovery or primary-delivery success claim.
## 2026-11-19 steer continuation correction record

- Approval: the user authorised implementing the /steer hard-stop/continue
  repair in the isolated D non-production environment; this PR is review-only
  and does not merge or deploy.
- Problem: adopting a steered Turn was gated on safe_to_resume == 1 and a
  recovery_disposition whitelist. A hard stop of a busy non-read-only Tool
  IS an unresolved side effect, so steering a busy run always ended with
  "The /steer continuation receipt is invalid or no longer resumable." A
  Turn steered before any private provider checkpoint had no adoption
  evidence at all, and an interrupted pending Tool batch was handed back to
  the provider to resume (replay) instead of being closed.
- Implementation: HERV3 adoption now requires only the authoritative steer
  terminal state (Turn steered, recovery terminated) plus the existing
  PAO Run-chain, digest, session and binding verification. safe_to_resume
  keeps its crash-recovery meaning. A steered Turn without a private
  provider checkpoint still yields adoption evidence bound to the canonical
  PAO source Run; the successor continues without private provider context.
  For a /steer successor, an interrupted pending Tool batch is closed with
  synthetic "/steer interrupted" Tool results instead of
  resume_pending_tools; crash recovery keeps its resume-pending behavior.
- New instruction delivery: when the recovered checkpoint ends at the
  ready_provider_request boundary, a /steer successor appends the new
  steering instruction as the final user message (the original request stays
  historical context only); ordinary crash recovery reuses the checkpointed
  messages as-is and never duplicates the original prompt.
- Private context provenance: a checkpoint whose producer Run claim is
  missing, malformed, or conflicting is never claimed as verified and is
  never inherited by a successor. Such a successor continues through the
  degraded, context-free path bound to the canonical PAO source Run. Only a
  checkpoint with an intact, digest-matching producer claim for the
  canonical source Run is inherited. A stale source attempt or a wrong
  successor parent chain still rejects adoption.
- Safety: attempt/fence/digest binding, the open-session check and the full
  instance/Agent/owner/conversation/generation/Workzone binding are
  unchanged. Unresolved side effects stay on the source Turn ledger and are
  surfaced in the successor's recovery context for investigation; they are
  never replayed automatically and unknown outcomes remain recorded as
  unknown.
- Validation: six new focused tests with red/green evidence; the owning
  control-plane, adapter, steer-command, session-store and permission-park
  suites passed (242 tests); the deterministic Core gate passes with one
  conditional skip.
- Runtime adoption and live frontend acceptance remain separate from this
  source/offline correction and are not claimed here.

## 2026-12-30 body and attachment contract

- Approval: the owner required that `/steer` mean nothing more than steering,
  independent of body length, and that it carry attachments such as
  screenshots; Workbench PR #103 already removed the frontend ceiling and sends
  `/steer` through the `/api/chat` multipart path.
- Implementation: `/steer` is parsed as one opaque argument with a 65536
  character direction ceiling and typed rejections; the 64-argument and
  4096-character command-argument ceilings no longer apply to it. The
  `/api/chat` multipart and JSON attachment entries route a `/steer` command
  with uploads to the command instead of a media caption. `cmd_steer` admits
  those uploads into the Session attachment store and carries them into the new
  Turn; native `turn/steer` is skipped when an attachment is present.
- Verification: focused offline tests cover long bodies, typed rejections,
  sentence plus screenshot, bare `/steer` plus screenshot, the busy interrupt
  path, and both `/api/chat` upload entries. Runtime adoption and external
  frontend acceptance are not claimed here.
- Correction (review round 1): the Workbench sends a message with files through
  the authenticated Session API (`/api/v1/sessions/{id}/runs`), not `/api/chat`,
  so the command now also runs there, reusing the attachments that Session has
  already committed. Oversized and control-character bodies coming through
  `/api/chat` are typed 413/400 responses instead of a server error, and a
  rejected command no longer leaves its upload behind. Focused offline tests
  cover both Session API variants (bare and with a sentence), the busy
  interrupt through that entry, and the typed rejections with upload cleanup.
- Correction (review round 2): that Session API `/steer` sits behind the same
  admission protection as an ordinary message before anything is interrupted.
  The transfer fence is read first (an unconfirmed transfer is a 409), then a
  stale `session_context_generation` is a 409, and an `Idempotency-Key` that
  already admitted a Run returns that Run instead of steering twice; the steer
  continuation is queued under the caller's key so a retry resolves to it.
  Focused offline tests cover the retried key, the previous generation, and the
  unconfirmed transfer.
- Correction (review round 3): those two checks are judged again inside the
  command lock, before the handler can interrupt or queue anything. The Session
  is re-read there, so a same-key retry that overlapped the first request
  replays the one Run it admitted instead of interrupting twice, and a
  generation switch that landed while the request waited for the lock is still
  a 409. Focused offline tests cover both overlaps.
- Correction (review round 4): when the Agent runs in a Function Worker the
  command lock lives in the Worker, so the Workbench's own re-check cannot run
  under it. The admission facts (`_hashi_expected_context_generation` and the
  `Idempotency-Key` besides the Session id and owner) now travel in the
  command's Session metadata, and the Worker judges them again with the same
  `admit_session_steer` rule once it owns the lock; its `SessionConflict`
  crosses the RPC as the 409 it is. Focused offline tests cover the same-key
  retry and the generation switch across a real `AgentRuntimeHandle` and
  `FunctionWorkerHost`.
