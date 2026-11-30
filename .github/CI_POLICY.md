# CI execution policy

## PR verification

- Each PR runs focused checks for the changed behavior and direct consumers.
  Record what ran, actual results, and any unverified scope in the PR.
- Docs/metadata alone use focused static checks.
- Global dependency or interpreter changes, unbounded impact, shared test
  infrastructure and stable cross-domain release candidates can justify a full
  CI request. Regular PR updates and small releases use focused checks.
- Preserve native/browser qualification for their actual platform boundaries.
- Feature branches use PR checks; default-branch pushes still verify direct
  updates. Cancel obsolete runs for the same workflow and PR/ref.
- Unknown product impact expands; missing baselines and selected failed,
  cancelled, timed-out or missing results fail. They are never green skips.
- Preserve required Core/authority, privacy and source-publication guards.
- Reuse earlier results only when code/combined tree, dependencies, tests and
  environment still match; matching head SHA alone is insufficient proof.
- Report local verification and provider-bound required statuses accurately.

## Full CI and runner selection

- A designated CI Agent schedules and records full CI. Run routine full CI on
  the default branch at most once per repository per day.
- Before a major version release, run full CI once against the exact release
  candidate. Reuse a passing full result for that same candidate when the
  test inputs and environment still match. If the day's routine run tested a
  different candidate, schedule a separate release verification.
- Outside those runs, submit a request on the existing Whiteboard task card.
  Include the repository, PR or commit, why focused checks are insufficient,
  the risk to verify, and when verification is needed. The designated CI Agent
  approves, schedules, runs, and records the result. Other Agents must not
  trigger or rerun full CI, including through a workflow input or PR label.
- For public repositories, run full CI on GitHub Actions.

Additive leaf Node test aliases and append-only component test registrations
are checked statically and do not imply a global runtime upgrade. Owning tests
remain selected from actual source changes; missing registered test files fail.
Changes to dependencies, entry points, runtime versions or test options retain
their qualification requirements.
