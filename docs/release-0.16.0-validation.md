# 0.16.0 release validation

Capture defaults to metadata-only spans, with hook logs disabled. Optional logs
require explicit enablement. Masking removes recognized credential patterns
before content persistence and export; it is best effort. Schema 3, original
size/hash facts and stable replay identities are preserved. See the
[upgrade and rollback checklist](upgrades.md).

## Candidate verification

Validated source: [`b54d929`](https://github.com/o11y-dev/opentelemetry-hooks/commit/b54d92956300656d5ea729f011d07db3d8ffbfb9).

| Verification | Result |
|---|---|
| Python suite with OpenTelemetry SDK 1.46.0 | 1,116 passed; three platform skips |
| Lint and Bun contracts | Passed; four Bun tests |
| Wheel/source builds, package metadata and RECORD | Passed |
| Packaged runtime and installed assets | Source hashes matched |
| Installed 0.15.0 upgrade matrix | All 15 scenarios passed |
| Fresh installation, upgrade and rollback | Passed; configuration and unrelated registrations preserved |
| Span-only install without the optional logging package | Passed on SDK 1.46.0; eight schema 3 spans, no logs |
| Optional logs on SDK 1.45.3 and 1.46.0 | Typed JSON, nanosecond timestamps and native delivery passed |
| [PR CI](https://github.com/o11y-dev/opentelemetry-hooks/actions/runs/47406100053) | All six jobs passed |
| [Push CI](https://github.com/o11y-dev/opentelemetry-hooks/actions/runs/47406085146) | All six jobs passed |

Span-only installs retain their existing SDK dependencies. The optional `logs`
extra supplies the separate logging bridge where required; `logs.enabled` still
defaults to false.

## Native coverage

The 53 supported native cases cover capture controls, original payload facts, schema and
client identity, trace ancestry, supported nested/async completion, long
generations, receiver failures and stable retries. These contract checks used
SDK 1.45.3; the corresponding capture and lifecycle implementations match the
validated source. Optional logging compatibility is checked separately above.

| Adapter | Native version | Verification |
|---|---|---|
| Claude | 2.1.336 | All ten supported cases passed |
| Codex | 0.174.0 | All 12 cases passed, including nested ancestry and resumed recovery |
| Copilot | 1.0.120 | All 12 cases passed, including late children and resumed recovery |
| Gemini | 0.72.0 | All ten supported cases passed, including repeated session-end observations in one trace |
| OpenCode | 1.19.6 | Two native turns and session deletion passed; session-end delivery and complete ancestry verified |
| Antigravity | 1.5.24 | All eight supported cases passed |
| Cursor | — | Native validation pending |
| Windsurf | — | Outside this native validation scope |

Gemini 0.72.0 does not expose the nested or asynchronous local-agent contracts
needed for those cases. Synchronous agent-tool timing and background shell
completion were checked. Antigravity 1.5.24 exposes six hook events and no
`SessionEnd`; its documented idle-maintenance closure was checked with
`maintenance_timeout` and inferred missing-end markers.

[Machine-readable status](release-0.16.0-validation.json) mirrors these checks.
[Hook coverage](hook-coverage.md) describes event contracts and limitations.
Fixture replay is separate from native execution. SDK export success does not
establish per-record collector acceptance; inspect collector rejection metrics.
Callback timing samples are diagnostic, not a latency SLA. Hook coverage does
not guarantee complete model, token, billing or transcript data.

## Publication verification

Release readiness remains incomplete while Cursor native validation is pending.
The PR remains unmerged and 0.16.0 remains unpublished. After validation and
merge, verify the GitHub/PyPI artifacts and repeat installation, the 0.15.0
upgrade and rollback through the owning package manager against the published
package.
