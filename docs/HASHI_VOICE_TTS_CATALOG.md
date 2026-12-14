# HASHI shared TTS catalogue

Status: adopted PAO Function design for `/voice` and `/call` synthesis.

## Decision

`/voice` and `/call` consume one validated service and voice catalogue. A service entry
selects a protocol adapter; it is not a Python registration for a vendor. New
OpenAI-compatible local, LAN, or cloud TTS services and their voices are added
through instance configuration, without editing Python.

The shipped defaults live in `orchestrator/voice_catalog.default.json`.
Instance additions and overrides live in the ignored root-level
`voice_catalog.json`. Both use version 1 of the same schema. The instance file
is merged by service ID and voice ID, so it can add, replace, or disable a row
without copying the shipped catalogue.

This removes the former `VOICE_PRESETS` and `PROVIDER_REGISTRY` ownership from
Python. `VoiceManager.VOICE_PRESETS` remains only as a derived compatibility
view for callers and tests. The former ElevenLabs- and Hashi Compute-specific
providers are removed. Hashi Compute, LAN Kokoro, or a vendor gateway is an
ordinary `openai_compatible` service declaration.

## Ownership and boundaries

- PAO owns the shared TTS catalogue, routing, adapters, fallback execution, and
  failure reporting. `/voice` and `/call` remain separate consumers and persist
  separate selections.
- TTS protocol adapters are replaceable Functions. Built-in operating-system
  adapters remain implementation adapters; remote service instances are data.
- `/call` remains a separate Workbench capability with its own profiles,
  segmentation, playback, interruption, and call state. It derives TTS
  services and voices from this catalogue and uses the same language routing,
  adapters, cooldowns, privacy filtering, and ordered fallback execution as
  `/voice`; it does not call the `/voice` command or share Agent voice state.
- Workbench `/voice` and `/say` return the generated Ogg asset to Workbench and,
  when an owner enables a registry-declared mirror, commit those same bytes to
  an independent FC media outbox in the Agent's hidden activity Session. This
  does not create a second Conversation row or couple speech to Telegram or a
  named optional frontend. `/call` keeps its separate lifecycle path.
- Optional mirror publication and delivery are fail-open: setup failure cannot
  prevent Workbench from receiving the generated speech asset. Workbench's
  ordinary reply player remains non-autoplay, so an enabled local presentation
  frontend is the sole automatic speaker on the same machine.
- A valid catalogue revision is loaded for new `/voice` requests and new calls
  without a Core restart. An active call retains the immutable catalogue
  snapshot with which it started. Configuration adoption and physical audio
  playback remain separate facts.

## Instance configuration

Start with `examples/voice_catalog.example.json`, copy it as
`voice_catalog.json` beside the instance's other configuration - in
`bridge_home` when that is configured (the code root may be mounted read-only),
otherwise in the repository root - and edit only the instance copy. An existing
`bridge_home/voice_catalog.json` always wins over `project_root`, which stays as
the compatibility fallback for single-root installs. Existing Agent
Workers safely refresh a changed valid revision before a new synthesis; new
calls freeze the revision they start with.

The path itself is re-probed, not just the file: the Agent Worker (`/voice`) and
the Call service resolve the catalogue again at every refresh and at every new
call, so an instance copy that is created or removed while they run takes effect
without a restart - creating it picks the `bridge_home` copy, removing it falls
back to the `project_root` compatibility copy rather than the builtin default. An
active call keeps the snapshot it started with. A corrupt instance copy is a Call
boundary error (`503 call_tts_catalog_invalid`): it no longer aborts the setup
write, so the Backend API still starts and only `/call` reports the fault. Each Agent still keeps its `/voice`
selection in its own revisioned `voice_state.json`, while Call stores its
selection in the separate Call profile.

Service fields:

- `id`: stable lower-case identifier.
- `adapter`: protocol adapter. Remote services use `openai_compatible`.
- `label` and `menu_label`: operator and compact UI names.
- `location`: `local`, `lan`, or `cloud`.
- `base_url`: the API root before `/audio/speech`.
- `model` and `audio_format`: protocol values; formats are `wav`, `mp3`, or
  signed 16-bit mono `pcm`.
- `credential_ref`: optional `env://NAME` or `secrets://name` reference.
- `request_options`: bounded extra OpenAI-compatible request fields.
- `fallbacks`: ordered service IDs. Missing or inactive platform services are
  ignored at runtime.
- `style_support`, `timeout_seconds`, `max_response_bytes`, and
  `pcm_sample_rate_hz`: declared capability and request bounds.

Voice fields:

- `id`: stable menu/persistence alias, limited to 48 ASCII characters so the
  Telegram callback remains within its transport limit.
- `service` and `voice_name`: catalogue service ID and protocol voice value.
- `label`, optional `display_names`, `language`, optional `language_labels`,
  `locale`, and `gender`: rendered metadata.
- `provider_options`: bounded per-voice request options.
- `other_languages_unsupported`: defaults to true and informs safe routing.
- `platforms`, `enabled`: optional visibility controls for services or voices.

An ElevenLabs deployment does not regain a vendor module. It is configured
through an OpenAI-compatible endpoint or gateway, with its key referenced from
instance secrets. The same rule applies to other vendors.

## Safety and failure contract

The complete default and instance documents are validated before use. Unknown
fields, duplicate IDs, unsupported adapters, unsafe endpoint/location pairs,
inline credentials, reserved request-field overrides, path escapes, excessive
sizes, and dangling references are rejected. Invalid instance JSON is never
rewritten. The Agent Worker can remain available, but `/voice` changes and
synthesis fail closed until the catalogue is repaired.

Remote requests disable environment proxies and redirects, use bounded time
and response sizes, and validate the returned audio signature before local OGG
conversion. Saved Agent state contains service and voice identifiers, not
endpoint URLs or credentials. Provider failures remain explicit and use the
existing bounded fallback and audit path.

Voice reply consumers preserve separate synthesis, asset preparation, publication,
and delivery outcomes. `/say` renders the safe cause and diagnostic reference;
a receipt from another endpoint cannot confirm this delivery. If publication or
delivery acknowledgement is lost, report the outcome as unconfirmed and do not
retry automatically. A confirmed delivery remains successful if later bookkeeping
fails. Cancellation remains cancellation, and disabled automatic replies remain
an ordinary no-op. This is a PAO Function/FC boundary, independent of model backend.

The `/voice` and `/call` menus derive their voices and localized labels from the
merged catalogue and paginate large catalogues. Selecting a voice persists the
exact service ID, voice alias, and declared per-voice options in the owning
consumer only.

The `/voice` panel opens in a simple view: one status line plus three buttons -
voice on/off, change voice, and pro mode. The status reports the voice actually in
effect: the TTS voice in text + TTS, the native voice (for example `ash`) while the
audio model answers. "Change voice" offers one ready default for Chinese, English
and Japanese; the full catalogue stays behind pro mode, which keeps every earlier
control and adds the way back to the simple view.

Everyday voices are TTS voices, so choosing one from the simple flow switches reply
mode to text + TTS. The simple button and the chooser hint say so before the tap,
and while native audio is in effect the chooser keeps a "keep native audio" choice
that returns without changing anything. A simple selection stays in the simple
chooser; the paginated catalogue is reachable only through pro mode. The simple
on/off switch records the generation mode in effect before switching off (native or
TTS, including voice state written before the resume field existed) and turns voice
back on in that same mode instead of resetting it to TTS.

Simple chooser buttons carry their own `voice:pick:<alias>` callback, so a selection
made in the new flow is unambiguous. That callback validates the preset first and
then writes the voice and the TTS mode in one atomic update: a stale or retired
alias reports the error and leaves the current voice and generation mode untouched.
The check reuses the chooser's own readiness predicate, so a voice that is still in
the catalogue but no longer usable on this machine (provider not installed, system
voice or model gone) is refused as well. Pro and legacy catalogue buttons keep
their previous semantics.

The paginated catalogue (pro mode and pre-upgrade messages) keeps the legacy
`voice:use:<alias>` callback, which only persists the TTS preset; the generation
mode chosen in pro mode stands, so an old catalogue button never silently switches
a native session to TTS.

Controls shared by both views carry a `:pro` mark on their callback so an action
replies in the view it came from; older untagged callbacks still open the simple
view.

Call evaluates the selected service followed by its configured fallback IDs.
Cloud candidates are skipped when the current privacy level disallows them.
After one segment falls back, the call keeps that effective service for later
segments; it does not oscillate between voices. The Call snapshot exposes both
selected and effective service labels so the initiating Call Window can render
one explicit downgrade notice. Agent Presence receives lifecycle events only
and never becomes a second Call audio output.

## Complete reply services (Functions candidate)

A qualified streaming service may explicitly set timeout_seconds,
max_response_bytes and max_input_chars to null. Omitted fields keep the existing
bounded defaults; this does not relax other services or credentials, redirects,
privacy routing, native resource admission or configured fallback policy.

For such a service, VoiceManager forwards the complete reply instead of inheriting
the historical saved 1200-character clipping. Explicit bounded consumers such as
Call segments retain their own max_chars override. The HTTP provider uses a file
sink with bounded buffering and a 10-second connection timeout plus a 120-second
read-idle timeout when the overall deadline is null. Audio is converted and
published only after normal EOF. Failure and cancellation remove processing
intermediates and partial conversion output.

A response-size or text-specific failure does not cool down an otherwise healthy
service. Protocol refusals preserve their real HTTP status; a 413 must not be
described as 403.

This is a PAO Functions and instance-configuration change, not protected Core.
Existing deployed catalogue validators reject null bounds. Adopt and verify the
new Functions at every actual consumer owner before changing an existing service
row through the revision-aware configuration writer. Preserve that row's
discovered endpoint/model, voice mapping, secrets references and fallback policy.
Do not copy a catalogue or overwrite unrelated instance/Agent settings.

The bounded synchronous TUI/IPC and Remote audio envelopes remain bounded.
Workbench long speech must use short authenticated segments and short HTTP
delivery operations; removing a local API check alone merely moves the failure
to the next hop. Native /say uses VoiceManager independently of Workbench.

Focused red/green checks and isolated real 2000/5000-Han synthesis are component
evidence. The native /say command, adopted Workers and the user's actual
Workbench entry require separate live receipts. No source-only or local-only
result is a claim of deployed end-to-end recovery.

## Fixed character voices

A service may declare optional `language_voices`, a map from `zh`, `en`
and `ja` to catalogue voice IDs. Every mapped voice must be enabled on this
platform, belong to that service and declare the matching language. An explicit
voice already native to the detected language is retained with its options.
Otherwise this language default precedes generic English compatibility and
catalogue order, preserving character changes between languages without
overriding a user's same-language selection.
The existing language assessment still chooses one voice per spoken segment;
the input locale resolves Han-only ambiguity after a Japanese segment.

A dedicated character service keeps this policy separate from other voices.
Its declared fallback list controls outages; an empty list preserves the
requested voice and reports failure rather than selecting another character.

Call supports optional `agent_defaults` profiles keyed by Agent ID. A saved
owner/Agent profile takes precedence, followed by the Agent default and then
the instance default. VideoTTS may set `voice_source: "call_tts"` to derive
each utterance's voice from that same frozen Call catalogue and profile.
AP supplies reference images and presents AV; it does not select voices.
The default `voice_source: "configured"` preserves existing video services.

Instance-specific adoption and service availability are recorded separately
in [Hashiko language voices](HASHIKO_LANGUAGE_VOICES.md).

## Validation contract

Focused tests cover catalogue merge and schema rejection, configuration-only
service creation, menu selection and pagination, missing credentials,
no-redirect/no-proxy HTTP requests, bounded audio validation, routing and
fallbacks, Call fallback locking and privacy filtering, structured Call Window
degradation, owner-mirror byte identity and failure isolation, and wire
compatibility. Core protection and the applicable offline product suite remain
release gates. A real endpoint test proves only that endpoint; Function adoption
and device playback are separate live checks.


## Instance defaults for existing and future Agents

An optional top-level `default_voice` names an active preset alias in the
merged catalogue. It seeds the provider, voice and provider options only when
an Agent has no saved provider selection. It never enables automatic speech;
saved reply policy, explicit provider/voice choices and other Agent settings
remain authoritative. Unsaved defaults refresh with the catalogue revision.
An invalid/disabled default is rejected without rewriting configuration.

OpenAI-compatible services may declare a positive `max_input_chars` (up to
100000). The provider applies the smaller of this advertised input limit and
the caller's speech limit before building its actual request. This also bounds
new Agents and Call speech, rather than only a one-time Agent state migration.

### Call bootstrap and a catalogue with no selectable voices

A split deployment may legitimately disable every builtin service. Call setup
then still writes its initial declaration so the Backend API starts: the
declaration carries the speech-to-text and vision targets and **no** text-to-
speech slot, and the diagnosis surfaces at the Call boundary as
`call_tts_catalog_empty` (503) rather than as a startup failure.

The derived Call default follows the instance catalogue. When a declaration was
bootstrapped while the catalogue was unreadable, it names the builtin cloud TTS;
an instance served from its own catalogue does not offer that target, so the
default is re-derived from the catalogue at read time instead of failing every
new Call with `call_target_unavailable`. Only the derived `default_profile`
follows the catalogue: `agent_defaults` entries and saved per-Agent profiles
keep whatever was chosen explicitly, and the bootstrapped value stays in the
file as the recorded history of that write.


### Call default repair follows only bootstrapped values

A default derived at read time repairs a declaration that was bootstrapped without
a usable catalogue: no `tts` slot, or still exactly the slot the bootstrap writes
(`openrouter-gemini-tts` with voice `Achernar` and no options) **while the
declaration still carries the bootstrap marker this code writes**
(`"bootstrap": {"tts": true}`). Content equality alone cannot prove provenance:
`examples/call_profiles.openrouter.example.json` names exactly that slot, and an
administrator who copies the example into an instance is making configuration, not
leaving a bootstrap remnant, so the repair leaves it alone. A different voice or
options on the same provider is an administrator's choice too, so when its service
leaves the catalogue a new Call reports `call_target_unavailable` (409) instead of
silently speaking through a service nobody chose.

Saving one Agent's profile reads the declaration twice: once to validate the
revision the form carries, once to write the revision document rather than the
read-time projection. A write that lands between the two reads invalidates the
validated revision, so the save fails `call_configuration_changed` (409) instead of
overwriting the concurrent change.

### Managed guest voice choices

When the Hub sets HASHI_HUB_VOICE_ORIGIN, a loaded instance catalogue
offers the guest's provisioned Kokoro service and voices only. The endpoint
must match that origin before using the guest credential. Standalone
catalogues still combine the shipped and configured services. A retained
transcription service error in /status describes the earlier attempt. It
does not measure current availability or trigger an inference.
