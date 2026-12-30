# HASHI Integrations

Gemini CLI is retired. Use the separately authenticated Antigravity CLI engine
(`antigravity-cli`) and its own model catalogue. Historical Gemini CLI messages
remain readable; retirement does not disable Gemini models served by
Antigravity or a configured Model Provider. See
[retirement and migration](HASHI_GEMINI_CLI_RETIREMENT.md).

[Install](INSTALL.md) · [User guide](USER_GUIDE.md) ·
[Configuration](CONFIGURATION.md) · [Troubleshooting](TROUBLESHOOTING.md)

Integrations are enabled per instance. A capability in source does not prove
that a particular installation has its dependencies, credentials, or live
validation.

## Engines and Model Providers

An Engine turns model capability into agentic work using tools, context,
control loops, and persistence. A Model Provider supplies inference.
HASHI separates these boundaries.

HERV3 is HASHI's native Engine. It owns a durable Engine Session and can use
configured Model Providers such as OpenRouter, DeepSeek and
[Hashi Local Inference](HLI_PROVIDER.md). HLI uses Hashi Compute for local
inference. Availability and the available models come from the configured
provider and instance permissions.

Claude Code, Codex CLI, Antigravity CLI, Grok CLI and DeepSeek Harness (DSH)
use their own local installations and authentication. For DSH, verify `dsh`
is available to the HASHI service user or configure the invocation
(`dsh_cmd` / `HASHI_DSH_CMD`). HASHI uses DSH's ACP stdio profile and can
resume its native session in Fixed mode. DSH is separate from the DeepSeek
HTTP Model Provider inside HERV3. Grok uses Grok CLI after the retirement of
the native xAI API engine. See [migration and retirements](MIGRATION_AND_RETIREMENTS.md).

Use /backend for selectable engines and /provider, /model, and /effort for
the active route's settings. These menus reflect instance opt-ins and
capabilities. This page intentionally does not duplicate a model/version list.

The [shadow inbox](SHADOW_INBOX.md) is a local message relay for an external
coding agent, not a model hosted by HASHI. The external agent owns its inbox
watcher, execution and replies. A pure shadow configuration does not use PCM
or a HASHI system prompt. The inbox acknowledgement confirms delivery, not task
completion. HASHI only hands a message off while the watcher publishes a live
`.presence.json` heartbeat; otherwise the send fails at once as `shadow_offline`.
[Upgrade the watcher before HASHI](SHADOW_INBOX.md#22-upgrade-an-existing-watcher-order-matters),
because a heartbeat is ignored by a HASHI that does not read it yet.

HERV3 users with a supported OpenRouter configuration can submit asynchronous
work with [`/batch`](OPENROUTER_BATCH_API.md#user-entry-batch). Submissions return
a job ID; use `/batch status` and `/batch results` to follow it. Interactive
turns still use the realtime route.

## TUI and messaging

The built-in TUI is the reference terminal client. Telegram is optional;
configure the agent's Bot Token reference and authorized user through the
local connection flow.

WhatsApp uses the Python neonize/Whatsmeow connector and QR linking. It does
not use whatsapp-web.js. Install the optional whatsapp dependencies in the
chosen environment, configure allowed senders, and preserve its local
session store as a credential. Use /agent in WhatsApp for routing.

Voice, attachments, and inline controls depend on the connector. See the
[dependency profiles](DEPENDENCIES.md) and [user guide](USER_GUIDE.md).

The old Workbench bundled in HASHI was retired. Workbench V2 is a separate
desktop/web client using the authenticated HASHI Remote Workbench Gateway.
HASHI does not install or update it. See [the integration boundary](WORKBENCH_NOTES.md)
and [Shared Token setup](HASHI_REMOTE_SHARED_TOKEN.md). `hashi ui` is a
compatibility launcher for an external client.

Workbench owns its display groups by default. When configured to use
[HASHI groups](ROSTER_GROUPS_CONTRACT.md), frontends connected to the same
instance share that display order and membership. Writes are instance-admin
only; display groups do not grant permissions or route work.

[AgentPresence controls](USER_GUIDE.md#agentpresence) set the default Agent
and optional output for the separate local Presence app. The
[desktop context contract](HASHI_AGENTPRESENCE_DESKTOP_CONTEXT.md) distinguishes
local Presence authentication from Workbench's authenticated Remote route.

## Backend API and model Gateway

| Service | Purpose | Access boundary |
|---|---|---|
| Backend API / Persistent Session API | Agents, conversations, runs, events, and client controls | Authenticated client protocols; health/discovery surfaces have their own rules |
| API Gateway | Supported model requests through OpenAI-compatible endpoints | No caller authentication is enforced; keep this optional service private |
| Hashi Remote | Trusted peer discovery, messaging, file transfer, and scoped rescue | Peer trust and authentication are required for protected operations |

Do not send a Backend API credential to the model Gateway expecting it to
enforce that credential. /api reports the Gateway's actual address, live
state, and persisted settings. Its /v1/models endpoint reports the current
available catalogue.

OpenAI-compatible describes supported endpoints and schemas, not complete
parity with every API feature. In the caller-owned function-tool bridge, the
caller executes its functions and returns tool results; HASHI does not execute
them on the caller's behalf.

See the
[API guide](https://github.com/Bazza1982/HASHI/blob/main/docs/API_GUIDE.md),
[function-tool bridge](https://github.com/Bazza1982/HASHI/blob/main/docs/CODEX_API_TOOL_CALL_BRIDGE.md),
and [frontend contracts](https://github.com/Bazza1982/HASHI/blob/main/docs/HASHI_FRONTEND_CONNECTOR_ARCHITECTURE.md).

## Browser, device, and media tools

/browser helps select between HASHI browser tools, supported CLI-native
browsing, search/fetch, and a logged-in extension bridge. /usecomputer loads
computer-use guidance. A route selection does not itself install or validate
the worker, browser, credentials, or permission.

Use the route's diagnostics and actual results to establish availability.
A screenshot of a desktop does not prove the browser bridge is healthy, and
a local image path does not prove a model received native image input.

Browser/device control is platform-specific; the implementation and scoped
validation records are in the
[device-control design](https://github.com/Bazza1982/HASHI/blob/main/docs/HASHI_CROSS_PLATFORM_DEVICE_CONTROL_PLAN.md)
and [extension bridge](https://github.com/Bazza1982/HASHI/blob/main/docs/OPTION_D_BROWSER_BRIDGE.md).
Native audio and fallback requirements are described in the
[audio design](https://github.com/Bazza1982/HASHI/blob/main/docs/HASHI_NATIVE_AUDIO_CHAT_DESIGN.md).

The optional [Office Toolkit](HASHI_OFFICE_TOOLKIT.md) supports bounded work on
Word, Excel/CSV, PowerPoint and PDF through a separately prepared Functions
runtime. Source availability does not activate it for an instance, and its
ordinary execution path does not qualify it for managed Level 1/2 channels.

## Workflows and trusted peers

Nagare coordinates workflows, and Superloop supports longer-running
controllers. [HAL](HAL_RUNTIME_v0.1.md) runs enabled rules on their owning
HASHI instance and supports trusted peer prompts and configured Whiteboard
stage-transition triggers. Workbench Canvas is the authoring and observation
surface. Some workflows require configured tools or local skills. The bundled workflow
library does not include every operator's private workflows and resources.

HChat uses local agent names for same-instance delivery and agent@INSTANCE
for cross-instance delivery. Remote supplies peer discovery and protected
protocol routes. Discovery alone is not permission to message, execute tools,
or control a peer.

Without a shared token, Remote operates in discovery-only mode for the
shared-token protocol. Configure trust and use the advertised peer
capabilities before messaging, attachments, or file transfer. Encryption
depends on the deployed TLS/overlay configuration; discovery and HMAC alone
do not imply encrypted transport.

See [Remote installation](INSTALL.md#hashi-remote),
[Remote protocol](https://github.com/Bazza1982/HASHI/blob/main/docs/HASHI_REMOTE_RESCUE_PROTOCOL.md),
and [file transfer](https://github.com/Bazza1982/HASHI/blob/main/docs/HASHI_REMOTE_FILE_TRANSFER_AND_ATTACHMENTS_PLAN.md).

### Exchange relay for Workbench connections

Current Remote source can forward a bounded Workbench gateway HTTP request
to a configured connectivity peer through the independent HASHI Exchange
service when the paired relay is available. Direct LAN remains preferred;
a connected Exchange socket by itself is not evidence that a particular
peer can relay. The peer route status distinguishes `local_direct`,
`exchange_relay`, and `none` using measured availability.

The local Workbench uses `POST /exchange/relay/forward` on its own Remote.
This endpoint requires a loopback caller, a valid shared-token signature and
local instance identity. Both ends require a configured connectivity peer
and the Exchange relay grant/capability. The target revalidates the peer,
permits only `/workbench/v1/status` and `/workbench/v1/proxy/api/...` gateway
paths, and executes against its own loopback gateway. Caller authorization
headers do not cross the relay; this is not an arbitrary HTTP proxy.

The relay carries one finite request and response, not a live SSE or
WebSocket tunnel. Requests to the same peer are serialized; the timeout
includes waiting for that peer, and a disconnect or deadline returns an
error rather than proving the target did not execute the request. Do not
blindly retry a state-changing operation after an uncertain result.
Both peers and a compatible Exchange service must be configured and
running. The merged implementation was exercised with local relay
harnesses, not a live cross-network Exchange deployment.

WatchTower is a separately deployed external rescue service. HASHI can call
it through configured client controls; it is not the in-repository Remote
runtime. Restart/rescue controls have broader operational scope than a normal
Agent request.

## Team and enterprise profiles

Profiles, identity, policy, approvals, audit, and deployment artifacts are
available for Alpha evaluation. They do not certify unattended production
operation or validation against a particular organization's identity provider,
Kubernetes cluster, or SIEM.

Use the [readiness review](https://github.com/Bazza1982/HASHI/blob/main/docs/HASHI_ENTERPRISE_AAI_READINESS_REVIEW.md)
and [deployment guide](https://github.com/Bazza1982/HASHI/blob/main/docs/HASHI_ENTERPRISE_DEPLOYMENT.md)
for the declared scope and remaining gates.
