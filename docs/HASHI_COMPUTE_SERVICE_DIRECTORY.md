# HASHI Compute Service Directory

Status: accepted PAO/Function decision; v1 consumer interface implemented on
HASHI3 `debug-deepseek` on 2026-10-17. The HERV3 visual-fallback consumer and
`hashi-compute.manifest` compatibility were implemented on HASHI3
`debug-issues-oct` on 2026-10-18. Runtime adoption and each downstream consumer
migration remain separate facts.

## Decision

HASHI treats model execution as a configured compute service, independently of
whether it is on the same machine, on a trusted LAN host, or on the internet.
PAO owns one replaceable Function-layer directory. HERV3, Call, speech, vision,
embedding, and future consumers resolve the same immutable snapshots instead
of copying URLs, model lists, limits, or availability rules.

The directory does not add a new Engine and does not force every service
through chat completions. A service advertises the interfaces it actually
implements, such as OpenAI chat, transcription, speech, native Ollama,
embeddings, realtime audio, expressive speech, voice listing, or direct voice
sample playback.

Protected Core owns none of this behavior. The current human-facing Hashi
Compute page remains independent; HASHI reads the machine manifest.

## Instance configuration

The instance-local `compute_services.json` document is revisioned with
`orchestrator.config_json` and is ignored by Git. Version 1 contains a `nodes`
array. Each node has:

- a stable `id` and optional label;
- `location`: exactly `local`, `lan`, or `internet`;
- a plain origin-only `base_url`;
- a configurable absolute `manifest_path` and optional `health_path`;
- an optional secret reference, never an inline credential; and
- enablement and a bounded discovery timeout.

`local` accepts loopback only. `lan` accepts a literal RFC 1918 IPv4 address
only. `internet` requires HTTPS and rejects local/private addresses. Embedded
credentials, redirects, queries, fragments, and base URL paths are rejected.
The configured location is authoritative: a manifest cannot relabel or widen
the privacy boundary.

Example (illustrative address only):

```json
{
  "version": 1,
  "nodes": [
    {
      "id": "studio-gpu",
      "label": "Studio GPU",
      "location": "lan",
      "base_url": "http://192.168.1.50:19446",
      "manifest_path": "/.well-known/hashi-compute",
      "health_path": "/health",
      "enabled": true
    }
  ]
}
```

## Machine manifest v1

The normative machine-readable shape is
`specs/compute/v1/manifest.schema.json`, identified by:

```json
{
  "schema": "hashi.compute.capabilities",
  "schema_version": 1
}
```

The default discovery path is `/.well-known/hashi-compute`. It is deliberately
separate from `/v1/capabilities`, which may remain a model-specific business
endpoint (for example, voice-model capability lookup). An instance can override
the manifest path for a transitional or differently hosted service; the current
Hashi Compute compatibility entry uses `/api/overview` explicitly.

The manifest declares service version, configuration revision, privacy
location, a lightweight JSON health endpoint, global and per-service
concurrency, current in-flight/busy state, and services/models. Every model
declares:

- input and output modalities;
- typed interfaces, HTTP method, relative path, and streaming modes;
- image count, per-image bytes, total bytes, and accepted formats;
- audio input/output formats;
- tool calling, thinking, and context length; and
- service status and capacity.

An image-capable model must provide positive official image limits and at least
one format. An audio input/output must list its formats. Unknown values for a
modality the model does not support are represented by `null` or an empty list;
HASHI never invents a lower local limit.

Interface paths are always relative to the configured node origin. Absolute
URLs from a manifest are rejected. This intentionally prevents a compromised
or mistaken manifest from redirecting a LAN selection elsewhere. Template
paths may contain named parameters, for example:

```json
{
  "id": "sample",
  "protocol": "hashi.voice.sample",
  "method": "GET",
  "path": "/v1/voices/{voice_id}/sample",
  "streaming": ["none"]
}
```

Consumers render that URL and play the returned service sample directly; they
must not synthesize a local substitute and call it the provider's sample.

## Compatibility and truthfulness

The directory also reads Hashi Compute's typed
`format=hashi-compute.manifest`, version 1 response. It maps each advertised
model, modality, relative interface, image limit, audio format,
tool/thinking capability, runtime readiness and capacity into the same immutable
catalogue. It verifies `privacy.client_access_location` against the configured
node and ignores the service's advertised base URL. Unreported values such as a
total image-byte limit remain unknown rather than being inferred.

For older deployments, the directory can still read `/api/overview`. That
compatibility adapter derives only semantics explicit in the service kind or
advertised endpoint: STT is audio-to-text, TTS is text-to-audio, vision is
text/image-to-text, and Ollama chat is text-to-text. It accepts declared
tool/thinking flags and context length. Missing image limits, formats, streaming
details, and maximum concurrency remain unknown.

The compatibility adapter ignores each service's internal `base_url` (for
example, a server-side `127.0.0.1` worker) and routes only through the
configured public node origin. Compatibility is visible as
`source_format=legacy_overview` or `source_format=hashi_compute_manifest`;
neither is represented as compliance with the separate normative
`hashi.compute.capabilities` schema.

An explicitly unavailable compatibility model may report `unknown` modality,
image, tool, or thinking support. The directory retains that model only as a
disabled, non-authorizing observation instead of rejecting otherwise healthy
services from the same manifest. An available model remains subject to the
strict capability checks above.

## Resolution and availability

A durable consumer selection is the structured tuple `node_id`, `service_id`,
and optional `model_id`. Model IDs are not embedded in a delimiter string, so
IDs containing slashes or colons remain exact.

Resolution checks the exact reference, requested modalities, protocols,
features, minimum context, privacy location, health, service state, concurrency,
and busy flag. For the Hashi Compute compatibility gateway, an explicit boolean
`at_capacity` is the admission signal: `busy` reports activity, so a camera
request must not exclude an idle VideoTTS offering on the same node. Numeric
`in_flight >= max_in_flight` still rejects admission. Older gateway manifests
without a boolean `at_capacity` retain the conservative `busy` fallback;
formal manifests and each model's own capacity checks remain unchanged.
A mismatch fails closed. Capability matching can return an
ordered candidate list, but it never chooses one or crosses a privacy boundary
for the caller. Cloud fallback therefore remains an explicit consumer policy
and user choice.

Discovery is bounded, JSON-only, credential-reference-aware, proxy-independent,
and never follows redirects. Refresh publishes an immutable catalogue
atomically. A transient refresh failure retains the previous snapshot only for
diagnosis and marks it unreachable, so stale health cannot authorize a request.
Deleting or disabling a node removes it on the next refresh.

## Adoption boundary

`orchestrator.compute_services` is the shared consumer interface. Existing
inline Call STT/vision and Engine endpoint declarations remain supported while
their selections are migrated deliberately. Call TTS no longer owns a copied
target/voice list; it consumes the shared voice catalogue described below. This
change does not rewrite saved
profiles, create a Workbench page, start a polling daemon, or adopt a running
Worker by itself. Each consumer migration must preserve its own persistence,
failure, and live-acceptance tests.

### Ordinary `/voice` TTS consumer

Ordinary `/voice` owns a separate, validated `voice_catalog.json`. A Hashi
Compute speech model can be declared there as an ordinary
`openai_compatible` local/LAN service; no Compute-specific TTS provider or
Python registration is required. The Compute directory remains the discovery
and capability owner and is not silently copied into the voice catalogue.

The Agent's revisioned voice state stores only the selected catalogue service
ID, voice value, and bounded voice options. It stores no endpoint or credential
and does not silently select another model, node, or cloud provider. See the
[voice TTS catalogue decision](HASHI_VOICE_TTS_CATALOG.md).

Speech responses are requested as bounded configured audio from the declared
service with redirects and environment proxies disabled. HASHI validates the
audio signature, then uses the instance-owned media executable to produce the
ordinary OGG voice asset. A catalogue, service, voice, response, or conversion
failure is explicit and does not become a successful voice reply.
Runtime adoption and device playback remain separate acceptance facts.

### Call TTS consumer

Call persists its own selected service and voice alias, but derives every TTS
target and voice from the same `voice_catalog.json` used by `/voice`. It invokes
the shared language-routing, adapter, cooldown, and ordered-fallback execution
path. New calls freeze one catalogue revision; existing calls are not rewritten
by a later configuration edit.

Fallback remains consumer policy declared by service ID. Call first attempts the
saved service, then same-node or other configured services in order. Its privacy
level filters candidates before any request; a cloud service is never contacted
when that level forbids it. The first successful downgrade is fixed for the
remaining call and is projected to Workbench as selected/effective labels.
Call's STT, vision, segmentation, playback, and lifecycle remain independent.

### Call VideoTTS consumer

Optional Call AV resolves an exact directory reference with text/image input and
audio/video output. Vendor-neutral async-job and direct-MP4 protocols deliver a
complete audiovisual file to the negotiated external presenter. AP supplies the
reference image; HASHI owns service invocation, privacy, job cancellation and
presentation fencing. See [Call AV](HASHI_CALL_AGENTPRESENCE_VIDEO.md).
No service URL, visual library or implicit provider fallback is copied into AP.

### HERV3 visual fallback consumer

For an image-bearing stage, HERV3 resolves routes before the first Model
Provider call:

1. use the selected exact model when it has a verified native image route;
2. otherwise temporarily use the first configured, allowed image-capable model
   from the same Model Provider, provided it also satisfies the stage's tool and
   remaining-media contract;
3. if that Provider has no usable visual model, resolve a LAN-only
   text+image-to-text service through this directory and project the image to
   derived text; and
4. if none is available, retain the typed modality error.

“Same Provider” means the configured Provider engine, not a model-vendor name.
The temporary choice never persists or changes the Agent default. It never
silently selects another cloud Provider. LAN projection removes raw image parts
before the selected cloud model is called; that model receives the derived text
and original request. The required user warning states both facts and is emitted
at most once per request. If it cannot be delivered, the downstream cloud call
does not start.

Canonical attachment identity, authorized path, size and digest are validated
before either fallback. LAN projections are cached for the request so later
HERV3 stages do not re-run the vision model for the same image. Raw image bytes
remain transient and are not written to PCM, configuration or the catalogue.
See [the owning repair decision](repairs/HERV3_VISUAL_FALLBACK_20261018.md).

Focused validation covers the formal schema, current overview compatibility,
privacy-boundary validation, no-redirect/bounded discovery, exact capability
resolution, busy rejection, refresh failure fencing, direct sample URL
rendering, and revisioned configuration. A live read from Hashi Compute proves
only discovery interoperability, not downstream model execution.


## Shared incoming speech configuration

All ordinary voice/audio ingress uses the shared PAO transcriber, including
future Agents. The optional revisioned instance file
`state/platform/transcription.json` may select:

```json
{"provider":"compute","compute":{"node_id":"configured-node","service_id":"stt","model_id":"selected-model"}}
```

The node origin and manifest remain in `compute_services.json`. Each new
transcription rereads this selector, discovers and resolves that exact local/LAN
audio-to-text service and POSTs multipart audio to its advertised
`openai.audio.transcriptions` interface. There is no internet/local Whisper
fallback after an explicit Compute selection. Each Compute upload stays within 8 MiB.
For recordings larger than that or a definitive HTTP 413 on a smaller
recording, PAO streams a local FFmpeg decode into mono 16 kHz WAV parts.
It cuts near quiet points at most 29 seconds apart (shorter for a lower
advertised limit). The two-hour recorder retains the standard 64 MiB
asset boundary. Allow one second for final recorder padding. Errors or
cancellation stop the decoder without publishing a partial transcript.
Only the ordered, joined transcript enters Safe Voice once. No raw PCM is
staged on disk. A disconnected or suspended browser cannot guarantee capture. Redirects, malformed JSON,
oversized responses and invalid text fail closed. Cancellation propagates.
Missing configuration preserves the existing isolated/local transcription
contract. No native transcription dependency is installed in Core.

`/call` continues to resolve its own STT/vision slots and the shared voice
catalogue. Configure the instance `default_profile` for future owner/Agent
pairs; saved profile choices remain independent and must be deliberately
migrated when changing existing Agents. Input camera frames retain existing
call/session and camera-off fences.


## FYI v1 migration clarifications

The following operational constraints were relocated intact from the prior bootstrap during the FYI v2 migration. They remain within this document's existing ownership and authority; they are not a new state owner or proof of deployment. Future behavior changes update their owning contract and tests, not the bootstrap or this migration checklist.

### FYI v1 019 Compute discovery and saved speech choices

- Compute：PAO[目录](HASHI_COMPUTE_SERVICE_DIRECTORY.md)精确选择local/LAN服务，转写设置逐请求重读，失败不静默跨网或回退本地。
  TTS `default_voice`仅补未保存选择，不启用语音、不改已存策略；服务输入上限约束实际请求。Call独立profile共享[TTS目录](HASHI_VOICE_TTS_CATALOG.md)。
  属Functions/实例配置；Core、源地址和运行采用独立验收。

### Hosted Workbench speech

A provisioned HASHI_HUB_VOICE_ORIGIN binds transcription to the guest's
msi-compute node and its account gateway. Only this exact origin receives
the current guest credential. Native WebM, MP4 and other supported recordings
are decoded in the guest into bounded mono 16 kHz WAV parts. The hosted
limit is ten minutes with a one-second encoder tolerance. A rejected part
fails the whole request. Standalone Compute selection remains unchanged.
