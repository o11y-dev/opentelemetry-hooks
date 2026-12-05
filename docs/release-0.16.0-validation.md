# 0.16.0 release validation

Capture defaults to metadata-only spans, with hook logs disabled. Optional logs
require explicit enablement. Masking removes recognized credential patterns
before persistence and export; it is best effort. Schema 3, original size/hash
facts and stable replay identities are preserved. See the
[upgrade and rollback checklist](upgrades.md).

## Candidate verification

Candidate source: [`a38abf6`](https://github.com/o11y-dev/opentelemetry-hooks/commit/a38abf698750599b7992108edf756dccccd9b396).

| Verification | Result |
|---|---|
| Python suite with OpenTelemetry SDK 1.46.1 | 1,391 passed; three platform skips |
| Lint and Bun contracts | Passed; four Bun tests |
| Model and delivery regressions | Passed on SDK 1.45.3 and 1.46.0: operation identity, child correlation, durable callbacks and stable retries |
| Captured native callback replay | Passed on installed SDK 1.46.0: nested ancestry, resumed tool scopes and stable recovery, without synthetic callbacks |
| Wheel/source builds, package metadata and RECORD | Passed |
| Packaged runtime and installed assets | Source hashes matched: 37 Python/TypeScript assets and 34 runtime files on SDK 1.45.3/1.46.0 |
| Installed 0.15.0 upgrade matrix | All 15 scenarios passed |
| Fresh installation, upgrade and rollback | Passed; configuration and unrelated registrations preserved |
| Span-only install without the optional logging package | Passed on SDK 1.46.0: eight authenticated schema 3 spans, no logs |
| [PR CI](https://github.com/o11y-dev/opentelemetry-hooks/actions/runs/47447445970) | All six jobs passed |
| [Push CI](https://github.com/o11y-dev/opentelemetry-hooks/actions/runs/47447435484) | All six jobs passed |

Optional-log compatibility checks at
[`b54d929`](https://github.com/o11y-dev/opentelemetry-hooks/commit/b54d92956300656d5ea729f011d07db3d8ffbfb9)
verified typed JSON, nanosecond timestamps and native log delivery on SDK 1.45.3
and 1.46.0. Span-only installs retain their existing SDK dependencies. The
optional `logs` extra supplies the separate logging bridge where required;
`logs.enabled` defaults to false.

## Native coverage

Native results apply to the source revisions and harness versions recorded here.
The 53 supported cases for Claude, Codex, Copilot, Gemini, OpenCode and
Antigravity used
[`bc5903f`](https://github.com/o11y-dev/opentelemetry-hooks/commit/bc5903fc533d9795a93a6e0a69216db3249cc676)
and SDK 1.45.3. Candidate automated regression checks are recorded separately
above. The Cursor candidate native matrix remains incomplete on SDK 1.46.0;
recorded native callback replay is listed separately above.

The supported cases cover capture controls, original payload facts, schema and
client identity, trace ancestry, supported nested/async completion, long
generations, receiver failures and stable retries.

| Adapter | Native version | Verification |
|---|---|---|
| Claude | 2.1.336 | All ten supported cases passed |
| Codex | 0.174.0 | All 12 cases passed, including nested ancestry and resumed recovery |
| Copilot | 1.0.120 | All 12 cases passed, including late children and resumed recovery |
| Gemini | 0.72.0 | All ten supported cases passed, including repeated session-end observations in one trace |
| OpenCode | 1.19.6 | Two native turns and session deletion passed; session-end delivery and complete ancestry verified |
| Antigravity | 1.5.24 | All eight supported cases passed |
| Cursor | 2026.12.02-8b70b6c | Candidate native matrix incomplete; callback replay verified child ancestry and recovery |
| Windsurf | — | Outside this native validation scope |

Gemini 0.72.0 does not expose the nested or asynchronous local-agent contracts
needed for those cases. Synchronous agent-tool timing and background shell
completion were checked. Antigravity 1.5.24 exposes six hook events and no
`SessionEnd`; its idle-maintenance closure was checked with
`maintenance_timeout` and inferred missing-end markers.

Routing placeholders do not identify the served model. Native model coverage
depends on the callbacks exposed by the harness. Foreground Cursor child
completion inferred from an exact successful native child-tool result is marked
`native_tool_result`; a background launch does not prove completion. Late child
delegation context preserves committed trace identity and adds a delegation link.

[Machine-readable status](release-0.16.0-validation.json) mirrors these checks.
[Hook coverage](hook-coverage.md) describes event contracts and limitations.
Fixture replay is separate from native execution. SDK export success does not
establish per-record collector acceptance; inspect collector rejection metrics.
Callback timing samples are diagnostic, not a latency SLA. Hook coverage does
not guarantee complete model, token, billing or transcript data.

## Publication verification

Release readiness remains incomplete while Cursor native validation is pending.
The PR remains unmerged and 0.16.0 remains unpublished. After validation and
merge, verify GitHub/PyPI artifacts and repeat installation, the 0.15.0 upgrade
and rollback through the owning package manager against the published package.
