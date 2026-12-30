# HASHI v6.0.0-beta.1

The [GitHub source pre-release](https://github.com/Bazza1982/HASHI/releases/tag/v6.0.0-beta.1) was published on 16 December 2026
from [8584061d](https://github.com/Bazza1982/HASHI/commit/8584061d1ee778186acfaf83b023e6c4ac0067b4). It is intended for local testing. Production deployment
and enterprise acceptance remain unverified.

- Product and npm source metadata: `6.0.0-beta.1`.
- Python package metadata: `6.0.0b1` (the equivalent PEP 440 form).
- This stage change does not change the Core generation, Worker contracts, or
  deployment configuration. Enterprise chart metadata follows the application
  version. This release includes no image, chart, installer or registry package.
- [Architecture boundaries](https://github.com/Bazza1982/HASHI/actions/runs/49651080416)
  and [Windows runtime contract](https://github.com/Bazza1982/HASHI/actions/runs/49651080440)
  passed on the tagged commit. Full-suite results for that commit are unconfirmed.
- See [Releases and Distributions](RELEASES.md) for package selection and
  [the release checklist](RELEASE_CHECKLIST.md) before distributing artifacts.

For why Core moved to generation 6 and the startup/recovery changes carried
forward, see the [v6 Alpha recovery notes](RELEASE_NOTES_v6.0.0-alpha.1.md).
Before replacing an older installation, check the
[migration and retirements guide](MIGRATION_AND_RETIREMENTS.md). Workbench is
independently versioned; adoption of one product does not update the other.
