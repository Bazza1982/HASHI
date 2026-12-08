# HASHI Supervision M1 (backend)

Status: implemented on the Backend API listener; no new service, port or process.

M2 (backend enforcement of a dispatched control policy, the file guard, the
clock-skew event and the local owner escape hatch) is described in
`docs/HASHI_SUPERVISION_M2.md`; the pairing and dispatch contracts below are
unchanged by it.

Supervision lets one machine (`Administrator`) look after other machines
(`Managed`) without becoming a control plane the managed machine depends on.
M1 delivers the backend closed loop: roles, three independent switches, one-time
pairing, field-level configuration dispatch and unmanage.

## Roles

| Role | Meaning |
| --- | --- |
| `standalone` | Default. No pairing, no peer routes, zero impact on the instance. |
| `administrator` | May invite machines, receive their reports and dispatch configuration. |
| `managed` | Holds one pairing credential, accepts apply/unpair and may report upstream. |

A `standalone` instance becomes `administrator` when it creates its first
invitation and `managed` only after a pairing handshake succeeds. `unmanage`
returns an instance to `standalone` from either role.

## The three switches

`administration`, `control`, `supervision` — independent boolean switches, all
**off** by default. Each one gates only its own operations:

* `administration` — creating invitations, accepting a pairing handshake.
* `control` — dispatching configuration (Administrator) and accepting it (Managed).
* `supervision` — accepting heartbeat/receipt/event reports.

`unpair` is deliberately **not** gated by `supervision`: a machine leaving the
pairing is a registry change, and refusing it would leave the administrator with
a stale entry for a machine that already returned to Standalone. Both `unmanage`
and `kick` work with every switch off.

## Pairing (one machine, one secret)

1. Administrator: `POST /api/v1/supervision/invite` → a one-time code, returned
   exactly once. Only its SHA-256 digest is stored, with a 15-minute expiry and
   a maximum of 8 live invitations.
2. Managed: `POST /api/v1/supervision/pair` with `{endpoint, code, local_endpoint}`.
   The instance calls the administrator's `peer/pair-confirm`.
3. Administrator verifies the digest, marks the invitation used and returns the
   pairing secret together with its policy version. The secret is stored on both
   sides in a separate, private document marked `managed`.
4. The managed instance verifies the pairing against the administrator's
   registry. When the acknowledgement fails and local rollback succeeds, it
   sends an authenticated `unpair` for the old pairing. If the link is still
   unavailable, the old credential is kept privately for that notice only.
   The next pairing attempt finishes the old removal before submitting its
   new invitation. An administrator that already removed the credential also
   completes the cleanup. Use the existing local unmanage operation to leave
   the old administrator while it is offline and pair with another one.

Direction is enforced by allowlists, not by key material:

* The administrator accepts only `heartbeat`, `receipt`, `event` and `unpair`.
* The managed instance accepts only `apply` and `unpair`.
* No read, administration, Workbench or HChat route accepts the peer credential,
  and the local surface still requires the normal owner authentication — a peer
  token presented alone receives `401`.

## Configuration dispatch (Apply)

`POST /api/v1/supervision/dispatch` with `{changes, instances?}`. Sections are
`model`, `credentials`, `compute_voice` and `agent`, each accepting only its
declared fields. Every dispatch carries one monotonic `policy_version` and one
`command_id`.

* Each target is attempted independently with a bounded timeout; an unreachable
  instance produces its own receipt and never blocks the others.
* The managed instance rejects a `policy_version` that is not newer than its own
  and a `command_id` it has already applied.
* Validation happens before anything is written. The overlay is published
  atomically through `orchestrator.config_json`; a publish that dies mid-write
  restores the previous revision, so a bad dispatch cannot brick the instance.

The overlay is a **separate document** from the instance's own model/Agent
configuration. Dispatch therefore cannot rewrite user configuration, and
unmanaging cannot lose it.

## Managed credentials

The `credentials` section accepts `{provider: {"api_key": ...}}` only. The
receiver stamps `managed: true` on every entry; a caller may not claim an entry
is user-owned. Status shows provider names with a 12-character fingerprint and
never the secret. The credential document is written private (`0600` on POSIX)
and is never returned by any endpoint.

A dispatched key never lands on the user's own slot: it is stored beside it as
`supervision:<slot>` in `secrets.json`, and the runtime resolves that prefixed
slot first at the one place backends read keys
(`FlexibleBackendManager._resolve_api_key_and_slot`). Dropping the prefix *is*
the entire override, so unmanaging hands the user's own key back
byte-identical and no managed value can shadow it afterwards.

## Removal

* `DELETE /api/v1/supervision/management` (managed) — returns to Standalone,
  clears the pairing, the overlay and the policy version, and best-effort tells
  the administrator. It also clears a pending rollback notice, including
  when the instance is already Standalone. The old administrator may retain
  its registry entry if it could not be reached. The local instance can then
  pair with an online administrator. **Only** `supervision.json`,
  `supervision_credential.json` and the `supervision:` slots this instance
  wrote into `secrets.json` are touched: Agents, memory, chat history and the
  user's own credential slots are byte-identical afterwards. If that cleanup
  cannot finish, the call answers `supervision_unmanage_incomplete` (500)
  instead of leaving the user's key shadowed; repeating the removal finishes
  it.
* `POST /api/v1/supervision/managed/{instance}/removal` (administrator) — drops
  one machine and best-effort releases it to Standalone.

## Offline autonomy

M1 has no scheduler and no polling. Nothing on the managed instance calls the
administrator on a request path, so an offline Administrator changes nothing
locally: status, apply (if already delivered), unmanage and every other feature
keep working. Reports are explicit calls; a failed report raises
`peer_unreachable` and changes no local state.

## Routes

Local (owner-authenticated): `GET /api/v1/supervision`,
`POST …/switches`, `POST …/invite`, `POST …/pair`, `POST …/dispatch`,
`POST …/report`, `DELETE …/management`, `POST …/managed/{instance}/removal`.

Peer (pairing credential in `X-HASHI-Supervision-Token`):
`POST …/peer/pair-confirm`, `…/peer/report`, `…/peer/apply`, `…/peer/unpair`.

The same backend serves every entry point (`/admin`, `/managed`,
`/supervised`); M1 adds no per-entry backend.

## State

`<bridge_home>/state/supervision.json` — role, switches, pairing metadata,
overlay, policy version, bounded replay window. No secret.
`<bridge_home>/state/supervision_credential.json` — the pairing credential,
marked `managed` and published private. A pending rollback notice in that file
stores the administrator endpoint and the old pairing credential until the
administrator confirms removal, no longer recognises the old pairing, or the
local owner explicitly unmanages the instance.

## M1 non-goals

Public relay (v1.0 reuses routes the instance already reaches: LAN, VPN or a
configured tunnel), automatic heartbeats, per-Agent granularity inside the
overlay, and any reverse read of a managed machine.

## Verification

`tests/test_supervision.py` runs two real Backend API listeners on loopback and
covers: independent switches and their gating, one-time/expiring invitations,
pairing, upstream reports with allowlist filtering, duplicate-report
suppression, reverse-access refusal, dispatch receipts including an unreachable
instance, stale/duplicate policy rejection, pre-write validation, rollback of a
failed publish, managed credential marking/redaction, unmanage preserving user
data, kick, and offline autonomy. A fresh invitation also succeeds after a
pairing acknowledgement timeout, including when the cleanup connection is
still down or the cleanup response is lost.

## Where a dispatch actually lands (round 2)

A dispatch is not stored only in Supervision: `peer_apply` writes each section
through the entry the runtime itself reads, and only then records the receipt.
A section whose write fails rolls back everything already written for that
dispatch, so an `applied` receipt cannot arrive before the configuration. The
Agent-document undo expects the revision the dispatch *published*, not the one
it read - the latter can never match, which is how a managed prompt survived a
failed dispatch. If an undo step still fails, the receipt answers
`rollback_incomplete` (500) rather than claiming a clean rollback.

| Section | Runtime entry | Fields |
| --- | --- | --- |
| `model` | the Agent row in `agents.json` (published through the Agent-config publisher) | `agent`, `default_model` → row `model`/`default_model` and the active backend row, `effort` |
| `agent` | the Agent's canonical document (`[sys]` block) and its own `skill_state.json` | `agent`, `prompt`, `skills` |
| `compute_voice` | the Agent's `voice_state.json` (`VoiceManager.explicit_selection`) | `agent`, `voice_provider`, `voice_name` |
| `credentials` | `secrets.json`, the supervised slot `supervision:<provider slot>` (resolved before the user's slot) | `<provider>.api_key` |

Contract change: every Agent-scoped section now names `agent`. Earlier the
overlay was keyed by section only, so a dispatch could not say *which* Agent it
meant; guessing a target would edit the wrong one. `allowed_backends` and
`preferred_gpu` are gone: the Agent row stores backend objects, not engine
names, and HASHI has no GPU-preference entry outside Hashi Compute.

## Concurrency, authorization and transport

* Every publication is a compare-and-swap on the revision that was read;
  `SupervisionStore.transaction` re-reads and re-applies a change when another
  writer won, so invitation consumption, the policy-version check and the
  version assignment can no longer lose an update. A permanent race answers
  `state_conflict` (409) instead of overwriting.
* Instance-level management routes (`switches`, `invite`, `pair`, `dispatch`,
  `kick`, `report`, `unmanage`) reuse the instance's own administrator
  predicate (`_check_admin_auth`) and answer `administrator_required` (403)
  otherwise. Reads stay available to any authenticated owner so the page still
  renders. A server without that predicate is the personal profile.
* Pairing state and pairing credential are two documents, so the credential is
  published only after the state transaction commits: a conflicted or retried
  pairing can no longer leave a credential for a managed row that was never
  published. If the credential write itself fails, the pairing is released
  (row removed, invitation reusable) and the call answers
  `supervision_pairing_incomplete` (500), so a half-completed pairing is
  neither hidden nor left to guesswork.
* Nothing sensitive travels in the clear. Plaintext HTTP is accepted only on
  loopback, where no packet leaves the machine; every remote origin must be
  `https`, a private LAN address included.
* Pairing, dispatch and reports only use an *authorised* channel: a remote
  origin must be listed in `trusted_endpoints`, and an empty list authorises
  nothing (`endpoint_not_authorized`, 403). A configured list narrows it
  further (`endpoint_not_trusted`), and dispatch re-checks every stored
  endpoint before sending.
* Peer answers are attributed, not assumed: a dispatch requires the responder to
  name itself as the paired instance and a report requires the administrator to
  do the same (`peer_identity_mismatch` otherwise). Refusal happens before the
  request, so no credential or API key is sent.
* Dispatch fans out with bounded concurrency (4 workers, per-instance timeout),
  keeps receipts in target order, and a hung instance only costs its own
  timeout. A dispatch that no instance accepted does not consume a policy
  version.

### Round 4: one file, two slot identities, one lifecycle, no redirects

* **The supervised slots live where the dispatch wrote them.** secrets.json
  may sit outside the bridge home (global_config.secrets_path). The service
  now carries that path, and cleanup removes supervision:<slot> from it, so
  unmanaging hands the user's own key back instead of leaving the override in
  place. An inbound unpair that cannot finish the cleanup answers
  supervision_unmanage_incomplete (500) rather than unpaired.
* **The two credentials bind separately.** A batch job is bound to the slot it
  was admitted against: the user's slot hashes the bare name, the supervised
  slot hashes supervision:<name>. A job admitted with the user's key keeps
  the user's key even after a dispatch lands a supervised value under the same
  name, and a job admitted with a supervised key fails with
  "The original credential for this batch is unavailable" once the
  administrator withdraws it, instead of silently spending the user's key.
* **Confirmation, removal and the credential publication are one lifecycle.**
  peer_pair_confirm, kick, the upstream unpair report and the detach step
  of unmanage share one lock, so a removal can no longer land between the
  managed row commit and the credential write and leave an orphan credential.
  kick reports credential_released.
* **A redirect is never followed.** The transport installs a redirect handler
  that refuses to build the follow-up request: urlopen would replay the whole
  request, pairing credential header included, at an origin that never passed
  the trusted-endpoint check. A 3xx now surfaces as peer_redirect_refused
  (502) and the redirect target receives nothing.

### Round 5: the whole pairing lifecycle, in both directions

* **The outbound pairing commits state and credential as one step.** `pair()`
  took no lifecycle lock: a concurrent `unmanage()` could detach the instance
  while the credential write was still pending, and the pairing then published
  a live credential for a machine that had just returned to Standalone. The
  state commit, the credential publication and the rollback now run under the
  same lock `unmanage()` takes, so the two operations serialise and both sides
  agree afterwards (Standalone, no credential, administrator row gone).
* **A removal reads the credential it is about to delete inside that
  lifecycle.** `kick()` snapshotted the peer credential before taking the lock,
  so when a confirmation was still publishing its credential the snapshot was
  empty: the row was removed, the credential deleted, and the unpair notice was
  never sent (the peer kept believing it was still managed). The snapshot is
  now taken inside the lock, after any in-flight pairing has finished, and the
  notice goes out with the credential that was actually released.
* **`unmanage()` composes its notices from the same snapshot.** Role,
  endpoints and credentials are read inside the lock before the detach, so a
  pairing that completes just as this instance leaves is still announced
  upstream instead of leaving a stale row on the administrator.

### Round 6: a confirmation is worth what the registry still says

* **A delivered confirmation must be acknowledged, not assumed.** The
  credential only proves what the administrator issued. A removal can land
  between the administrator's commit and the delivery of that
  `pair-confirm` response, so the peer would end up Managed while the
  administrator holds no row for it. `pair()` now posts one
  `peer/report` with `kind: "hello"` (report kind `PEER_ACK_KIND`) after it
  stores the credential: the administrator authenticates the new token,
  requires the row to exist, records nothing and answers with the same
  envelope as every other peer call. A refusal rolls the local pairing back
  to Standalone and raises `pairing_revoked`; if a concurrent local removal
  had already cleared it, `pair()` reports the Standalone outcome it
  produced instead of an error for a pairing nobody holds.
* **The acknowledgement is not supervision data.** `"hello"` is answered
  with every switch off (the factory default) and writes nothing to the
  instance row, so confirming a fresh pairing never requires enabling a
  supervision surface. It is not part of `REPORT_KINDS`, so the managed-side
  `report()` surface cannot be used to send one by hand.
* **Cleanup precedes the notice; the documents stay whole until it works.**
  `unmanage()` detached the instance and then announced the removal
  upstream, and only afterwards looked at whether the credential and the
  supervised slots were actually released. A failed cleanup therefore left
  a Standalone instance whose supervised key survived while the
  administrator had already deleted the machine — and nothing left to retry
  with. The order is now cleanup → detach → notice. `_release_credentials()`
  purges the supervised secret slots **first** and clears the pairing
  credential last, so a refused secret write leaves the credential (the only
  thing that still names the administrator) intact and a retry finishes the
  same removal and composes its notice. `peer_unpair()` follows the same
  order for the inbound side.

* **A rollback has three outcomes, and only two of them are terminal.**
  `_rollback_pairing()` used one `False` for both "a concurrent local removal
  already cleared the pairing" and "the rollback write failed", so `pair()`
  answered `ok: true, role: standalone` while the document still said Managed
  and the pairing credential was still on disk. It now returns
  `ROLLBACK_DONE` / `ROLLBACK_ALREADY` / `ROLLBACK_FAILED`: only the first two
  report a Standalone outcome, and the third raises
  `pairing_rollback_incomplete` (500) naming the role actually on disk and
  pointing at `unmanage` as the recovery.
* **The detach commits before the credential is dropped.** Clearing the
  credential first meant that a `state_conflict` on the following commit left
  a Managed instance with no credential — the retry then had nothing to
  authenticate the unpair notice with, and the administrator kept listing a
  machine that had already left. The order is now purge → detach → clear
  (`_purge_supervised_slots()` / `_detach` / `_clear_pairing_credential()`),
  for `unmanage()` and the inbound `peer_unpair()` alike. When the final
  credential clear fails, the state snapshot is written back so the retry sees
  the same removal to finish; the whole sequence stays under the lifecycle
  lock, with the notice sent outside it.
