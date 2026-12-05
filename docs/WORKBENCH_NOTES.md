# Legacy bundled Workbench and Workbench V2

Architecture: [HASHI Frontend Connector Architecture](HASHI_FRONTEND_CONNECTOR_ARCHITECTURE.md)

The original Workbench bundled with HASHI was retired. Workbench V2 is the
separately maintained client; its operators use its own documentation and
release process.

The retired component's frontend, Node server, build assets, launchers, local
data, dependencies, and UI-specific tests have been removed from this
repository. HASHI startup, onboarding, packaging, and release checks no longer
start or build Workbench.

Any successor graphical frontend is developed in a separate repository. It may
consume HASHI's generic Connector and API contracts, but it is not part of the
HASHI program or this architecture.

## Workbench v2 integration boundary

Workbench v2 is an independently maintained external client. It is not the
retired bundled Workbench and is not packaged, started, upgraded, or owned by
HASHI.

The HASHI v4 Beta readiness work included sustained Workbench v2 integration
and debugging against HASHI's Backend API and Persistent Session API. That work
hardened shared conversation, delivery, attachment, lifecycle, and recovery
contracts used by all compatible clients. It is integration evidence for the
public HASHI interfaces, not a transfer of frontend state or product ownership
into HASHI.

## Compatibility Names

Some established internal names remain to avoid breaking HASHI deployments and
API consumers:

- `global.workbench_port` is the HASHI Backend API port.
- `orchestrator/workbench_api.py` implements the Backend API.
- `workbench_admin_token` and `X-Workbench-Token` remain compatibility names
  for existing Backend API authentication.
- `/workbench/v1/*` remains a compatibility route family in Hashi Remote.

The compatibility proxy keeps its generic bounded transport timeout, but an
authenticated `POST /api/agents/{agent}/active` relay uses the PAO Agent
lifecycle request budget. Worker generation can legitimately take longer than
the generic gateway budget; a frontend timeout therefore means outcome unknown
until the Backend API Agent projection confirms the requested terminal state.
Clients must reconcile by reading state and must not replay the mutation merely
because their shorter presentation deadline expired.

These identifiers do not mean that Workbench is still included. New HASHI
documentation and user-facing status text call the service **Backend API**.

## Runtime Semantics

Telegram, TUI, scheduler jobs, HChat, and authenticated Backend API clients use
the same in-process agent runtimes, queues, sessions, memory, and transcripts.
Gateway and Backend API contract tests remain in HASHI because they protect
those public runtime interfaces, not the retired Workbench UI.

## Offline Agent identity in `/api/agents`

A roster client matches saved grouping seats by each Agent's persisted
`agent_lifecycle_id`. The Backend API publishes it for Agents with a running
Worker and equally for Agents it knows only from `agents.json` (offline,
failed, inactive, stopped, starting). The value is read from the persisted
configuration and is never minted or sent as an empty string: a configuration
without a valid identity keeps omitting the field and the client falls back to
its own unverified member label.

Two rules keep that projection honest. Only an identity the configuration
loader itself accepts is published, so a row whose top-level and legacy
``extra`` values conflict (or whose legacy value is malformed) is reported
without the field instead of exposing an identity the loader rejected. And for
a running Agent the Worker's own identity wins: the configuration read is a
fallback used only when the Worker projection carries none, so a live Agent is
never relabelled from disk.
