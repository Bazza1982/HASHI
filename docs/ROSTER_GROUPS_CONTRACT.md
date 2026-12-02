# ROSTER GROUPS CONTRACT

Display-only Agent groups persisted on the HASHI instance.

Workbench keeps its own groups by default. A Workbench operator may choose
"HASHI groups" in System Settings; from then on this instance is the single
authority, so every Workbench that opens the same instance sees the same
groups in the same order.

These groups are **display organisation only**. They are never an execution,
broadcast or permission grouping, and nothing here grants authority.

## Endpoints

Both routes require the authenticated owner context used by `/api/v1`.
Writing additionally requires [instance administrator authority](#authorization).
Workbench reaches the routes through the Remote gateway as
`/workbench/v1/proxy/api/v1/roster/groups`.

### `GET /api/v1/roster/groups`

```json
{
  "ok": true,
  "schema_version": 1,
  "revision": 3,
  "can_write": true,
  "groups": [
    { "id": "g1", "name": "Research", "members": ["yun", "may"] },
    { "id": "g2", "name": "Ops", "members": ["kqs"] }
  ],
  "ungrouped_members": ["rika"],
  "member_identities": { "yun": "@lifecycle/7c1d9f0a-..." }
}
```

A fresh instance answers `revision: 0` with empty arrays. Reading never creates
the file.

### `PUT /api/v1/roster/groups`

Full replacement, one atomic write:

```json
{
  "expected_revision": 3,
  "groups": [{ "id": "g1", "name": "Research", "members": ["yun"] }],
  "ungrouped_members": ["may", "kqs"],
  "member_identities": { "yun": "@lifecycle/7c1d9f0a-..." }
}
```

Success answers `200` with the stored document and `revision` incremented by
exactly one. Order of `groups`, of `members` and of `ungrouped_members` is
preserved as sent.

## Errors

| Status | `error_code` | Meaning |
|---|---|---|
| 400 | `roster_invalid` | Body is not the documented object shape |
| 400 | `roster_invalid_revision` | `expected_revision` missing or not a non-negative integer |
| 400 | `roster_invalid_id` | Group identifier invalid (empty, padded, too long, control characters) |
| 400 | `roster_invalid_name` | Group name empty, padded, longer than 80 characters, or containing control characters |
| 400 | `roster_invalid_member` | Member name invalid, or an identity naming something that is not a member of the document |
| 400 | `roster_invalid_identity` | A member identity is not a string, is longer than 512 bytes, or contains control characters |
| 400 | `roster_duplicate_group` | Repeated group identifier, or the reserved `__ungrouped__` |
| 400 | `roster_duplicate_member` | A member appears more than once across the whole document |
| 400 | `roster_unknown_member` | A member is not an Agent of this instance; `unknown_members` lists them |
| 409 | `roster_revision_conflict` | `expected_revision` is stale; `revision` carries the current one |
| 413 | `roster_limit` | More than 128 groups, more than 4096 member references, or more than 1 MiB of JSON |
| 503 | `roster_storage_unavailable` | No instance state directory, unreadable document, or write failure |

A refused write changes nothing: validation runs before any byte is written and
the file is replaced atomically (temporary file, `fsync`, rename), so a crash
cannot leave a half-written document behind.

## Membership

`members` and `ungrouped_members` carry **Agent names**, not Workbench member
identifiers. Workbench owns the mapping between its
`hashi:<scope>:<agent>` member ids and these names; the HASHI side knows only
the names.

An Agent that is not (or no longer) an Agent of this instance is refused with
`roster_unknown_member` rather than silently dropped: a silent drop would
delete somebody's group assignment without telling either side.

### Member identities

A name alone cannot say *which* Agent holds a membership: an Agent can leave and
another one can be created under the same name. `member_identities` carries, per
member name, the requesting frontend's own identity for that member (Workbench
sends `@lifecycle/<id>`, or `@unverified/<agent id>` when the instance reports
no lifecycle).

The instance stores the string and never interprets it. It is what makes two
frontends agree on the same Agent: a member recorded with an identity belongs to
that Agent only, so a later Agent created under the same name does not inherit
the group.

Rules, all of them backwards compatible with documents that predate the field:

- The map is **merged over** the stored one, not replaced wholesale. A writer
  that omits the field (an older client) keeps what is already recorded.
- A name in the map must be a member of the submitted document; otherwise the
  write is refused with `roster_invalid_member`.
- An empty string clears that member's identity — it goes back to a bare name
  reference, which is what a document without the field means.
- Entries for names that are no longer members are dropped.
- Values are opaque: at most 512 bytes, no control characters. Anything longer
  or otherwise unusable is refused with `roster_invalid_identity`.

## Storage

`state/roster_groups.json` under the instance root:

```json
{ "schema_version": 1, "revision": 3, "groups": [], "ungrouped_members": [],
  "member_identities": {} }
```

One document per instance, guarded by one in-process lock. The document is
display state only; it is not a scheduler or Agent configuration input.

## Authorization

Reading is owner-scoped, like the rest of `/api/v1`.

Writing is an **instance-administrator** action, because every frontend of this
instance reads the same document. The write path reuses the instance's existing
administrator judgement (`_check_admin_auth`): the enterprise administrator role
on a governed profile, the configured administrator token otherwise, and — on a
personal instance with no administrator token configured — the owner who already
passed the `/api/v1` authentication.

A caller that fails that check is refused with:

| Status | `error_code` | Meaning |
| --- | --- | --- |
| 403 | `roster_admin_required` | This credential may not change the instance's groups |

`GET` therefore reports `can_write` so a caller can disable its controls instead
of discovering the refusal on save:

```json
{ "ok": true, "schema_version": 1, "revision": 3, "groups": [],
  "ungrouped_members": [], "member_identities": {}, "can_write": true }
```

## Compatibility

Workbench treats this contract as optional: a connection whose instance does not
answer `GET /api/v1/roster/groups` must keep using Workbench-owned groups and
say so, rather than showing a silently empty group list. Choosing "HASHI
groups" against such an instance is refused with a readable reason, and the
previous choice is kept. A `can_write` of `false` is refused the same way
(`group_source_instance_admin_required` on the Workbench side).
