# Contributing to HASHI

For bugs and proposals, use the [issue forms](https://github.com/Bazza1982/HASHI/issues/new/choose). Report vulnerabilities through the [security policy](SECURITY.md). Keep credentials, private logs, machine names, and customer data out of issues, patches, and test fixtures.

The canonical engineering rule is:

> Design for high cohesion, low coupling, a single source of truth, and
> localized change.

Agents start with [`AGENTS.md`](AGENTS.md). Enable the fast local staged checks
once with `python scripts/install_engineering_hooks.py`; custom hooks are preserved.

Before editing, read [`ARCHITECTURE.md`](ARCHITECTURE.md), the Level 0 system
architecture. It defines the four functional modules, canonical terminology,
authority boundaries, and the rule that every capability has one functional
owner and one engineering-layer placement. Then read
[`docs/HASHI_LAYERED_RUNTIME_BOUNDARIES.md`](docs/HASHI_LAYERED_RUNTIME_BOUNDARIES.md)
for the four engineering layers, current fact owners, hot-change contract, and
protected process core.

## Change rules

1. Put behavior in the narrowest existing owner. Do not copy model lists,
   command metadata, manager construction, workspace state writers, instance
   identity, ports, or process-lock paths.
2. Keep UI, behavior, persistence, bootstrap, platform adaptation, and local
   instance adoption separate.
3. Prefer a small direct module over a speculative framework. Add abstraction
   when it removes present duplication or protects a real boundary.
4. Treat a small change spanning many unrelated files as Shotgun Surgery.
   Establish one owner and derive compatibility views before adding the feature.
5. Agent Function changes adopt through scoped `/reboot`; shared Functions
   use their separate replacement operation. Process-bootstrap changes must
   declare the required Core migration.
6. Never infer instance identity from a directory name. Read local
   `agents.json` / `instances.json`.
7. Never use a computer-wide HASHI process lock or process-name kill scan.
   Resolve the configured instance's PID and lock paths through
   `orchestrator.pathing`.
8. Keep private machine paths out of tracked runtime and adapters. Local tools
   take paths from instance config, command arguments, or environment variables.
9. Qualify `Provider` as Engine/Harness Provider or Model Provider whenever the
   category is ambiguous. Use `Engine` as the canonical term for an agentic
   Harness, and qualify HASHI Conversation Session versus Engine Session.
10. Keep PAO, PCM, HERV3, and Frontend Connector ownership distinct. A
    compatibility filename or command location does not transfer domain
    authority.

## Required checks

Use the smallest test layer that can disprove the change. The canonical rules,
selection table, and escalation triggers are in
[`docs/TESTING_POLICY.md`](docs/TESTING_POLICY.md).

```bash
python scripts/check_protected_core_changes.py --validate-manifest
python scripts/check_protected_core_changes.py
python -m pytest -q tests/test_<owning_component>.py
git diff --check
```

Bare `python -m pytest -q` is the bounded core gate. It is appropriate after a
shared runtime or registry change, but it does not replace the focused test.
`python -m pytest -q tests -m "not contract and not live and not platform and
not real_wall_clock"` is the explicit offline product suite and is reserved for
release candidates and genuinely cross-cutting changes. Running every item
with `python -m pytest -q tests` is limited to collection or shared
test-infrastructure audits. Contract, platform, and live checks are separate;
live checks require explicit authority.

Protected Core edits are admitted only as an explicitly user-authorized major-
version migration with focused regression tests. The pull request must raise
the product major version relative to its base, reset minor and patch to zero,
carry the `core-change-approved` label, and add a matching independent review
record under `docs/core-reviews/`. The implementer and reviewer must differ.
Use `python scripts/check_protected_core_changes.py --print-core-digest` when
preparing that record; see the directory README for its schema.

The Core guard checks unstaged, staged and untracked changes by default. Commit
hooks check the index, and branch checks include the baseline's protected paths.
`--authorized` only acknowledges explicit authorization already given for this
change and no longer bypasses the major-release gate. A permitted migration is
checked with `--authorized --major-version-change --base <ref>`. Never install
a permanent authorization environment variable.

Keep decision status scoped: approved design, source implementation, offline
validation and live adoption are distinct. Record evidence in the owning decision
instead of treating test counts or a merged document as live verification.
See [Engineering safeguard decision](docs/ENGINEERING_SAFEGUARDS_2026-09-07.md).
