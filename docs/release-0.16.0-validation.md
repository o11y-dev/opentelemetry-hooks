# 0.16.0 release validation

This candidate addresses capture, identity and lifecycle correctness while
preserving telemetry schema 3. Capture defaults to metadata only, with hook logs
disabled. When enabled, masking removes recognized credential patterns before
content persistence and export; it is best effort. Original size/hash facts and
stable replay identities are preserved. See the [upgrade and rollback
checklist](upgrades.md).

## Candidate verification

The final source revision must pass the complete test, package and installed
upgrade checks before merge. Results below distinguish completed candidate
checks from verification of the final source.

| Verification | Status |
|---|---|
| Final source revision | Pending |
| Python suite, lint and Bun contracts | Final-source verification pending |
| Wheel/source builds and package metadata | Candidate checks passed; final-source verification pending |
| Packaged runtime and installed assets | Candidate checks passed; final-source verification pending |
| Installed 0.15.0 upgrade matrix | All 15 scenarios passed; final-source verification pending |
| Fresh installation, upgrade and rollback | Candidate cycle passed; final-source verification pending |
| Required CI | Final-source verification pending |

## Native coverage

The native matrix covers metadata-only capture, masked content, a synthetic
unmasked control, exclusions, session ancestry, supported nested/async completion,
long generations, unavailable receivers and collector rejection. Checks inspect
client identity, schema, parents, correlated logs, passive callback responses and
retained delivery state. Unsupported native events are documented as coverage
limits. Fixture replay is separate from native execution.

| Adapter | Candidate verification |
|---|---|
| Claude | Final-source verification pending |
| Codex | Capture and receiver recovery checked; nested ancestry recheck pending |
| Copilot | Supported native matrix passed; final-source verification pending |
| Gemini | Capture and receiver controls checked; terminal closure recheck pending |
| Cursor | Native validation pending |
| OpenCode | Session-end delivery and trace ancestry checked; final-source verification pending |
| Antigravity | Supported native matrix passed; final-source verification pending |
| Windsurf | Outside this native validation scope |

[Machine-readable status](release-0.16.0-validation.json) mirrors these checks.
[Hook coverage](hook-coverage.md) describes each adapter's event contract and
limitations.

SDK export success does not establish per-record collector acceptance; inspect
collector rejection metrics. Callback timing samples are diagnostic, not a
latency SLA. Hook coverage depends on the events each harness exposes and does
not guarantee complete model, token, billing or transcript data.

## Publication verification

The PR remains unmerged and 0.16.0 remains unpublished. After validation and
merge, verify the GitHub/PyPI artifacts and repeat installation, the 0.15.0
upgrade and rollback through the owning package manager against the published
package.
