# 0.16.0 release validation

Capture defaults to metadata-only spans, with hook logs disabled. Optional logs
require explicit enablement. Masking removes recognized credential patterns
before persistence and export; it is best effort. Schema 3, original size/hash
facts and stable replay identities are preserved. See the
[upgrade and rollback checklist](upgrades.md).

## Release verification

Release source: [`f84f1cf`](https://github.com/o11y-dev/opentelemetry-hooks/commit/f84f1cfbb04743c35e2cfa1eb54f7416524addb6).
Installed-package and replay checks use synthetic callbacks unless native execution
is explicitly identified. Earlier checks retain their source revisions below and
in the machine-readable record.

| Verification | Result |
|---|---|
| Python suite with OpenTelemetry SDK 1.46.1 | 1,716 passed; three platform skips |
| Lint and Bun contracts | Passed; four Bun tests |
| Release publication policy | 148 focused checks passed; Cursor-only advisory scope, other native statuses, fingerprint, CI, source and tag gates verified |
| Cursor Task compatibility | 179 focused checks passed on each of SDK 1.45.3, 1.46.0 and 1.46.1; strict result schema, masking, tool names and ownership preserved |
| Installed Task delivery | Twelve authenticated schema 3 spans and eight typed logs; ancestry, original facts, masking and nanosecond timestamps passed |
| Runtime replay parity | All 48 cases across eight adapters, three capture modes and both delivery modes matched responses, state and telemetry: 501 spans and 192 logs |
| Model and delivery regressions | Passed on SDK 1.45.3, 1.46.0 and 1.46.1: operation identity, child correlation, durable callbacks, provider isolation and stable retries |
| Captured native callback replay | Passed on installed SDK 1.46.0: recorded ancestry, an original tool-input hash and resolved model attribution |
| Runtime performance checks | Latency and memory checks passed; encoded OTLP sizes unchanged; CLI help does not load the SDK |
| Wheel/source builds, package metadata and RECORD | Passed |
| Packaged runtime and installed assets | Source hashes matched: 58 Python/TypeScript assets, 55 runtime files and 96 packaged source assets |
| Installed 0.15.0 upgrade matrix | All 15 scenarios passed |
| Fresh installation, upgrade and rollback | Passed; configuration and unrelated registrations preserved |
| Span-only install without the optional logging package | Passed on SDK 1.46.0: twelve authenticated schema 3 spans, no logs; metadata-only defaults and model attributes verified |
| Hash-locked managed Linux bundle | Offline installation passed on SDK 1.45.1; eight schema 3 spans and no logs |
| [PR CI](https://github.com/o11y-dev/opentelemetry-hooks/actions/runs/48059334476) | All six jobs passed |
| [Push CI](https://github.com/o11y-dev/opentelemetry-hooks/actions/runs/48059502133) | All six jobs passed |

Runtime replay and recorded-callback checks use
[`e0a9e9a`](https://github.com/o11y-dev/opentelemetry-hooks/commit/e0a9e9ae7fe9ac0accbabd3f10e6c6f6ba424ef9).
Cursor Task compatibility checks use `b283b36`; published-package delivery checks
above use the tagged release. Earlier SDK compatibility checks at `bf7933b` passed
852 targeted checks on SDK 1.46.0.

Runtime checks at
[`4d540ec`](https://github.com/o11y-dev/opentelemetry-hooks/commit/4d540ec86ecc1a9edbe5b5401db7100d0dfbbd18)
verified typed JSON and nanosecond timestamps across SDK 1.45.3, 1.46.0 and
1.46.1, with native log delivery on 1.46.0. Span-only installs retain their existing SDK dependencies. The
optional `logs` extra supplies the separate logging bridge where required;
`logs.enabled` defaults to false.

## Native coverage

Native results apply only to the listed source revisions and harness versions.
Claude capture and recovery checks use `4d540ec` and SDK 1.46.0. Metadata-only
capture and native root, child and grandchild completion were also verified at
[`c88c47a`](https://github.com/o11y-dev/opentelemetry-hooks/commit/c88c47a80f9d19e4dce92f3aed7da84a839754d1)
with SDK 1.46.0. Codex, Copilot, Gemini, OpenCode and
Antigravity checks use
[`bc5903f`](https://github.com/o11y-dev/opentelemetry-hooks/commit/bc5903fc533d9795a93a6e0a69216db3249cc676)
and SDK 1.45.3. Cursor Auto model observations use
[`c88c47a`](https://github.com/o11y-dev/opentelemetry-hooks/commit/c88c47a80f9d19e4dce92f3aed7da84a839754d1)
and SDK 1.46.0; candidate recorded callback replay uses `e0a9e9a`. Current
automated candidate checks are recorded separately above. Unverified native
obligations are excluded from passed-case counts.

The supported cases cover capture controls, original payload facts, schema and
client identity, trace ancestry, supported nested/async completion, long
generations, receiver failures and stable retries.

| Adapter | Native version | Verification |
|---|---|---|
| Claude | 2.1.336 | Eleven profile requirements passed across the listed revisions: capture controls, optional logs, background completion, long tools, receiver recovery and native root-to-child-to-grandchild ancestry |
| Codex | 0.174.0 | All 12 cases passed, including nested ancestry and resumed recovery |
| Copilot | 1.0.120 | All 12 cases passed, including late children and resumed recovery |
| Gemini | 0.72.0 | All ten supported cases passed, including repeated session-end observations in one trace |
| OpenCode | 1.19.6 | Two native turns and session deletion passed; session-end delivery and complete ancestry verified |
| Antigravity | 1.5.24 | All eight supported cases passed |
| Cursor | 2026.12.02-8b70b6c | Auto model attribution verified on eight callback and eight generation spans with logs off; complete native end-to-end validation remains incomplete |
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

For 0.16.0, Cursor's native canary is advisory. Its complete native matrix remains
unverified and excluded from passed-case counts. Publication still requires the
matching runtime fingerprint, successful native status for the other required
adapters, current default-branch CI and matching release tags.

[v0.16.0](https://github.com/o11y-dev/opentelemetry-hooks/releases/tag/v0.16.0)
was published from `f84f1cf` by the successful
[release workflow](https://github.com/o11y-dev/opentelemetry-hooks/actions/runs/48060763832)
and is available on [PyPI](https://pypi.org/project/opentelemetry-hooks/0.16.0/).
Both registries' wheels and source archives passed Twine, metadata and tagged-source
checks; wheel RECORD hashes passed. All 15 installed upgrade scenarios passed
with authenticated HTTP/gRPC delivery. Fresh installation, the 0.15.0 upgrade and
rollback through uv passed, preserving configuration and unrelated registrations.

The published package also passed exact-name PyPI installation and SDK 1.46.0
span-only and optional-log checks listed above. Installed-package delivery checks
use synthetic callbacks; native coverage remains scoped to the revisions above.
