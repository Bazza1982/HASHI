# HASHI v6.0.0-beta.1 source candidate

The unified HASHI source advances to Beta after stable internal use reported by
the repository owner. Beta means the local-first product is ready for broader
validation; it does not mean stable production release or enterprise deployment
acceptance.

- Product and npm source metadata: `6.0.0-beta.1`.
- Python package metadata: `6.0.0b1` (the equivalent PEP 440 form).
- This stage change does not change the Core generation, Worker contracts, or
  deployment configuration. Enterprise chart metadata follows the application
  version for this source candidate; no chart or image is published by it.
- This source milestone does not create a release tag, npm package, installer,
  or deployment. See [Releases and Distributions](RELEASES.md) for publication
  status and [the release checklist](RELEASE_CHECKLIST.md) before distributing
  artifacts.

For why Core moved to generation 6 and the startup/recovery changes carried
forward, see the [v6 Alpha recovery notes](RELEASE_NOTES_v6.0.0-alpha.1.md).
Before replacing an older installation, check the
[migration and retirements guide](MIGRATION_AND_RETIREMENTS.md). Workbench is
independently versioned; adoption of one product does not update the other.
