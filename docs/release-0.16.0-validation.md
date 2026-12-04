# 0.16.0 release validation

The release candidate addresses #97 and the capture, accounting and invocation
lifecycle findings from the review of PR #99. The telemetry schema remains 3.
The [upgrade checklist](upgrades.md#upgrading-from-0150-to-0160) lists consumer
query and protected-mapping migrations; standard fields need no custom mapping.

## Verified candidate

The code at `11f06bc` passed the complete serial Linux suite: **812 passed,
3 platform skips**, plus Ruff, three OpenCode contract tests, 20 release-metadata
checks, wheel/source builds and `twine check`. The independent final review's
masking, snapshot handoff, nested/retry delivery, completeness, identity and
original-fact findings have failing-then-passing SDK regressions. SDK startup
and dependency validation are unchanged.

The installed **0.15.0 → 0.16.0** receiver matrix passed **15 scenarios**, including
escaped/JSON-encoded Copilot arguments, both OTLP transports and mask/unmask
controls. The tested wheel SHA-256 is
`45c168dbda33f4402e65f67fd9c532bd33b0d6beb2f27d13ca6e94714762ff25`.
[Raw aggregate results and provenance](release-0.16.0-validation.json) distinguish
the tested wheel from the controller checkout.

The synthetic callback maxima range from 0.302 to 0.524 seconds except one
unmasked Copilot/gRPC outlier of 4.089 seconds. These samples establish no p95 or
whole-callback SLA; the live canary must assess terminal latency on target hosts.

## Follow-up verification on 2026-12-04

At the start of this follow-up, PR head `8d5a3b6` was fetched; no newer changes
were present. Both [PR CI](https://github.com/o11y-dev/opentelemetry-hooks/actions/runs/47248637697)
and [push CI](https://github.com/o11y-dev/opentelemetry-hooks/actions/runs/47248629038)
passed all six jobs at that head: lint, plugin contracts, Python 3.12, Windows,
macOS managed deployment and builds. These results apply to that commit; any
subsequent commit still needs its own required checks.

A fresh isolated 0.16.0 install, wheel/source builds, `twine check`, Ruff and
122 focused contract, capture, release-review, timing and release-metadata tests
passed. The rebuilt wheel SHA-256 is
`9285a2b3147f0a5da231a9599dabd02fb228e5beb869b2462ee877608b1975e9`.
This is a separate build from the original 15-scenario upgrade evidence above.

The requested environment/credential preflight **did not pass**. The selected
machine reported no secret bindings, `OPENAI_API_KEY` was absent, and the enforced
network policy did not include `api.openai.com`. A Reflect repository on disk
does not verify selection of the intended Reflect environment. Only key presence
was checked; no credential value was printed or persisted, and no internal Codex
credential was used. The guarded model probe stopped before querying models or
requesting inference. No successful live model inference or native live canary
is established by this follow-up.

Official Claude Code 2.1.336 and LiteLLM 1.112.1 were installed in separate
disposable environments. Project-only Claude registration installed 31 event
registrations, and isolated local auth status reported unauthenticated. Neither
installation nor registration establishes Anthropic-message translation, tool
calling or native hook delivery through LiteLLM. Accessible models must be queried
with the managed credential before selecting a small tool-capable model; the
earlier `gpt-4.1-nano` 404 remains unresolved.

### Eight-adapter status

All eight adapters passed the source contract fixtures in the focused suite.
**None has a successful native live inference in this environment.** Official
CLI version/help checks are installation evidence only. Each native canary still
needs its own callbacks, receiver inspection and capture-policy controls.

| Adapter | Isolated native tooling | Remaining native gate |
|---|---|---|
| Claude | Official Claude Code 2.1.336; project registration passed | Managed key, accessible model, LiteLLM message/tool compatibility and live canary |
| Codex | Official `@openai/codex` 0.174.0; version/help passed | Isolated provider setup and managed-key live canary; internal Codex credentials must not be used |
| Cursor | CLI absent; official installer request denied CONNECT 403 | Installer/network access, vendor account/model access and live canary |
| Gemini | Official `@google/gemini-cli` 0.72.0; version/help passed | Gateway/provider protocol compatibility and managed-key live canary |
| Copilot | Official `@github/copilot` 1.0.120; version/help passed | BYOK provider configuration and managed-key live canary |
| OpenCode | Official `opencode-ai` 1.19.6; version/help passed | Custom provider/plugin loading and managed-key live canary |
| Windsurf | Native binary absent; installer request denied CONNECT 403 | Select/install target native version, verify its hook contract and vendor access |
| Antigravity | Native binary absent; installer request denied CONNECT 403 | Native contract/registration and vendor access; current manual compatible-runner adapter is not native proof |

Copilot 1.0.120 explicitly supports BYOK without GitHub authentication; do not
report GitHub login as an unconditional blocker. Gemini's installed source also
supports gateway authentication with a custom base URL. These paths still require
live model/protocol validation. Supported per-CLI config directories and project
registrations were used for isolation; Reflect and global hook settings were not
reconfigured. No vendor login was attempted.

### Copilot/gRPC latency repeat

Ten unmasked and three masked synthetic installed-CLI sessions sent 208 callback
processes to a real loopback gRPC receiver. All exited 0 with empty stderr and
the passive Copilot response `{"continue": true, "local_spans": true}`. The receiver
accepted 234 distinct spans and 208 logs, with no unresolved parents/log contexts,
negative durations, pending batches or quarantines after completion. The runtime
used OpenTelemetry SDK/exporter 1.45.3 and grpcio 1.86.0.

Observed callback times were 0.246–1.194 seconds (median 0.321 seconds). The old
4.089-second outlier did not recur; its cause is **not established**. These are
synthetic diagnostic samples on a shared host, not native Copilot measurements,
a whole-callback p95 claim or an SLA. The loopback receiver accepted every record;
this does not establish acceptance by a production collector/backend.

### Unavailable and rejecting receiver diagnostics

Another 19 synthetic Copilot/gRPC callbacks exercised a 0.1-second export timeout,
`batch.max_export_attempts=2`, full capture with masking, and enabled logs. All
exited 0 with the passive response and empty stderr (maximum 0.489 seconds).
The first failed terminal retained its generation batch/identity. The second
attempt retained the masked events, IDs and timestamps in policy-local quarantine.
Recovery before exhaustion exported the same generation identity and drained the
session after `SessionEnd`. The fake credential was absent from persisted JSON
state.

A deliberate gRPC `partial_success` response rejected eight spans and six logs.
The SDK returned success; the hook acknowledged/drained batches and recorded
successful delivery health. This confirms the documented limitation: SDK success,
empty queues and green local health **do not prove collector acceptance**. Inspect
collector rejection metrics during the native canary and production pilot. These
synthetic failure checks do not replace the native unavailable-receiver canary.

## Streaming identity follow-up fix

Installed receiver replay exposed a real defect in the candidate: streaming
Claude `Stop` and Gemini `AfterAgent` callbacks had the right client identity,
but their reconstructed generation spans were labeled Cursor. The streaming
planner had inserted its internal generation key into provider payload evidence,
where the native Cursor identity heuristic then consumed it.

Commit `1de135d` keeps the generated scope key on the durable generation record
and emits its canonical generation attribute separately. Original native identity
evidence remains available, including Windsurf trajectory/action provenance and
explicit client/engine precedence. Global identity matching, masking policy,
schema 3 and SDK startup/dependency validation are unchanged.

Nine new real-SDK regression cases cover Claude/Gemini with and without prompts,
native Cursor wrappers, native Windsurf/explicit identity precedence and replay
with stable span IDs/timestamps/generation keys. The original four Claude/Gemini
cases failed before the fix and passed afterward. The complete serial Linux suite
at `1de135d`, with this wheel's installed CLI on PATH and a clean temporary root,
passed **821 tests with three platform skips** in 339.80 seconds. Three warnings
are SDK `LoggingHandler` deprecations. Ruff, wheel/source builds and `twine check`
also passed. An earlier run contaminated by temporary project-root markers was
interrupted and is not counted as a completed validation run.

Already pending records from
earlier **unpublished** 0.16.0 candidates remain unchanged and may retain their old
client inference on replay; preserve/review their policy-local state. Published
0.15.0 has no streaming planner state requiring migration.

A clean source archive of `1de135d` produced a wheel with SHA-256
`5d251b7c77a4f68f9fc66e280bb2f08d31dec143585faf71d7ba05e7c8271805`.
Its installed HTTP/protobuf replay passed one fixture for each of the eight
adapters (10 spans, eight logs), with **every** span's client identity checked
against its expected provider. Separate three-callback Claude and Gemini
lifecycles produced eight spans and six logs with correct generation attribution.
All callbacks exited 0 with empty stderr and provider-appropriate passive stdout;
the authenticated loopback receiver rejected no records. No pending delivery
batches/outbox or quarantine remained. These are synthetic fixture/lifecycle
replays, not native inference or complete adapter-session coverage.

The committed upgrade harness was rerun against that fixed wheel and the official
0.15.0 baseline: **all 15 scenarios passed** over authenticated HTTP/protobuf and
gRPC receivers. Config/registration preservation, setup idempotence, unrelated
settings, masking/unmasking controls, exclusions and original hashes passed again.
Observed per-case callback maxima were at most 0.506 seconds; the previously seen
4.089-second Copilot/gRPC sample did not recur in this matrix either.

All six jobs also passed at `1de135d` in both
[PR CI](https://github.com/o11y-dev/opentelemetry-hooks/actions/runs/47297229820)
and [push CI](https://github.com/o11y-dev/opentelemetry-hooks/actions/runs/47297219427),
including Windows, macOS and builds. Later evidence-only commits need their own
required checks before merge.

## Installed upgrade and receivers

`scripts/validate_release_upgrade.py` installs the published 0.15.0 wheel and then
the candidate into a disposable virtual environment. It uses separate CLI
processes outside the checkout and real loopback HTTP/protobuf and gRPC trace/log
receivers with synthetic authentication and credential fixtures.

It checks original credential exposure as a baseline, config and unrelated
registration preservation, setup idempotence, exporter authentication, metadata
privacy, masked full capture, explicitly unmasked full capture, exclusions and
original input hashes. The checked candidate has no fixture credentials in
masked trace or log protobuf payloads; the unmasked control retains them.

Run with an SDK-enabled controller Python and a disposable runtime environment
containing the package dependencies:

```bash
python scripts/validate_release_upgrade.py \
  --python /tmp/upgrade-runtime/bin/python \
  --baseline-wheel /tmp/wheels/opentelemetry_hooks-0.15.0-py3-none-any.whl \
  --candidate-wheel dist/opentelemetry_hooks-0.16.0-py3-none-any.whl \
  --output /tmp/upgrade-evidence
```

The output directory must not exist. `summary.json` contains results and callback
durations; `received.json` contains decoded synthetic OTLP records. Measurements
from this harness are diagnostic samples, not a live-agent latency guarantee.

## Remaining distribution checks

Required CI must pass on the final PR commit, including Windows installed-wheel
tests and macOS managed-deployment checks. The runs above satisfy that gate for
their cited commits, not later documentation or code commits.

First attach/verify the intended Reflect environment, its ready vault-backed
`OPENAI_API_KEY` binding and permitted OpenAI API access. Query accessible models,
perform a bounded inexpensive tool-capable inference, then configure isolated
LiteLLM and verify native Claude message/tool compatibility. Run the documented
live Claude/Cursor canary with metadata-only capture, masked full capture,
synthetic unmasked controls, exclusions and fake credential tool calls. Include
nested/async completion after root completion, long generations, unavailable
receivers and collector rejection, inspecting OTLP identities/parenting, callback
stdout/exits/latency and policy-local queues/quarantine. Complete the other
adapter canaries or document exact native version/vendor-access blockers.

After live validation and required checks pass, merge and use the existing
release workflow for 0.16.0. Verify GitHub **and** PyPI artifacts, then perform
published install, 0.15.0 upgrade and rollback checks through the owning package
manager. The PR remains unmerged and 0.16.0 unpublished. Synthetic replay,
installation, doctor or proxy readiness cannot substitute for these gates.
