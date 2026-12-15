# Agent model availability

Owner: PAO configuration and effective Agent choices, Functions layer. Frontend
Connectors derive controls; adapters observe native Engine catalogues. Core is
unchanged.

## Decision

An enabled backend grants all models in its qualified compatibility catalogue,
plus observed native choices and Agent-local opt-ins. Selecting `model` does
not restrict the Agent to that model. `models` remains additive. No frontend or
Agent needs its own copy of the default model/effort catalogue.

An explicit `available_models` array on an `allowed_backends` row restricts
that Agent to the listed known models. An empty array denies all model choices;
malformed arrays are rejected. An unregistered opt-in is declared in `models`
before it can be included in the restriction. Model commands, callbacks and
adapter construction honor the restriction. A saved/configured selection
outside the restriction blocks adapter construction; it never silently grants
the model or overwrites the user's choice.

`orchestrator.runtime_effort_options` resolves models and reasoning efforts.
Explicit `model_efforts` overrides remain authoritative, including empty
arrays. Its public `backend_model_view` is derived metadata, not configuration
to write back. Configuration publication retains the owner's read revision
through `orchestrator.config_json`.

## HERV3 creation and Provider policy

The Agent creation template snapshots model selection policy, not tool,
filesystem or standalone Engine permission. A concrete Provider such as Ollama
can also be a selectable Engine. Selected/restricted HERV3 creation preserves
that Provider's sanitized selection row in
`allowed_backends[].her_v2.provider_policies` instead of granting its Engine or
discarding its `available_models` and exact-model `model_efforts`.

These rows use the same selection fields as ordinary backend policy. They are
scoped by `v3_provider_allowlist`; invalid or out-of-allowlist policies are
rejected. Provider model menus, effort validation, saved-state restoration and
live/offline metadata derive from `runtime_effort_options`. Direct Engine
selection never expands this nested policy into an Engine grant. Reusing the
created Agent as a template retains the sanitized policy.

Codex is a standalone Engine. HERV3 excludes all Codex adapter names from
Provider choices and rejects attempts to save them. On startup, a persisted
active HERV3 selection with a Codex adapter is incompatible by construction.
When the configured default Engine is selectable and allowed, the manager
logs the repair, removes that selection, its preflight and stale model/Provider
overrides, and restores the configured Engine and its normal default model.
An HERV3 default uses its configured main target. Privacy checks, model limits
and independent effort settings still apply. A valid saved selection, a
missing Provider identity or an initialization failure (including credentials
and network errors) never triggers this repair. A concurrent state change
prevents publication and aborts stale startup.

For HLI, live effort choices and the value saved during a Provider switch
resolve through the configuration used to open that Provider's adapter.
Discovered ladders belong to the endpoint that reported them. Explicit
Provider or endpoint policies apply to that selection, and a lookup with
multiple possible endpoints uses qualified defaults when it lacks an exact
ladder.

Shared HERV3 catalogue choices derive from
`global.her_providers.providers.<provider>`. Register verified exact-model
`model_efforts` there when the Provider has no qualified reasoning baseline.
Agent policy can narrow these choices, including an explicit empty list; a
shared declaration must never override such a denial. Unknown Ollama models
do not receive a blanket reasoning capability. An empty shared effort list can
hide an external client's control even if the creation template offers choices;
validate the shared, creation and effective Agent catalogues together.

The creation contract covers selected/restricted creation, second-generation
templates, binary effort persistence, explicit model/effort denials and offline
projection. Existing Agents with missing policy require a revision-aware
configuration repair. Passing offline tests does not establish adoption by
running Workers or an external UI.

## Codex CLI discovery

`adapters.codex_models` reads the bounded `models_cache.json` maintained by the
installed CLI, from its inherited absolute `CODEX_HOME`, otherwise its user's
default Codex home. Only `visibility: list` choices and their reasoning levels
are projected. Identity, credentials and hidden review models are not exposed.
No CLI or model request is started for discovery.

When the selected model offers `persistent`, the Codex adapter passes it as
`-c model_reasoning_effort="persistent"` for that request. The configured
default effort stays unchanged.

The observation augments the qualified baseline rather than removing it. File
revision changes refresh the view. Missing, unreadable, oversized or malformed
cache data falls back to the baseline and explicit opt-ins; it never removes
an explicit restriction. A relative CLI home is not guessed using another
Agent's working directory. External execution may still reject a stale choice;
the cache is discovery evidence, not proof of a completed model request.

The same resolver feeds `/model`, actual model selection, Agent metadata,
Backend API catalogue and ordinary Agent creation. Workbench consumes the
Agent's `available_models` projection, preserving explicit empty restrictions.
It does not add the current model or custom opt-ins back around a restriction.

## Approval, implementation and verification

2026-10-05: the user requested adding a missing native Codex model and made
all available models the default for an enabled backend. Implementation is
qualified on `fix/default-backend-models`; Workbench's projection change is
qualified separately on `fix/herv3-workbench-controls`. No Core migration or
operational reboot authorization is implied by that feature approval.

Focused red evidence: the real command menu and Backend API catalogue omitted
the native model before the fix. The Agent restriction test also demonstrated
that adapter construction ignored a restriction. The Workbench policy test
demonstrated that a restriction was lost while merging the catalogue.

Green evidence covers menu selection and persisted restoration, native effort
levels, explicit effort overrides, restrictions and empty denial, hidden cache
entries, cache revisions, malformed/missing cache fallback and Agent creation.
Running Worker adoption and external model calls are separate evidence; offline
validation does not establish them.


## FYI v1 migration clarifications

The following operational constraints were relocated intact from the prior bootstrap during the FYI v2 migration. They remain within this document's existing ownership and authority; they are not a new state owner or proof of deployment. Future behavior changes update their owning contract and tests, not the bootstrap or this migration checklist.

### FYI v1 026 Instance opt-ins and shared model compatibility

配置管身份/端口/Workzone/端点/模型，勿外泄秘密/路径。实例opt-in用`allowed_backends`/runtime effort，共享兼容用合格registry。
能力/价格未知不等于不支持/免费；选择须持久化。HERV3继承[Provider策略](HASHI_MODEL_AVAILABILITY.md)，不继承Engine授权。
