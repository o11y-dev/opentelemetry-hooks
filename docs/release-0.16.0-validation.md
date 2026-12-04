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


## Native follow-up: verified inference and remaining gates

This follow-up supersedes the earlier missing-binding/model-access blocker.
The resumed instance reports its managed `OPENAI_API_KEY` binding ready, the
variable is present, and OpenAI API access is permitted. Model discovery and a
bounded tool-capable `gpt-4.1-mini` inference succeeded. Isolated LiteLLM 1.112.1
then served genuine Claude Code 2.1.336 Messages/tool inference. Only credential
presence was inspected; no key value was printed or persisted and no internal
Codex credential was used. Native clients used a local proxy credential rather
than the vault key. These are genuine native clients with an OpenAI upstream;
no Anthropic or Google model inference is claimed.

### Native findings and fixes

Commit `89a859f` resolves native identity before capture filtering can remove
discriminating evidence. Claude `MessageDisplay` carries a shared `turn_id` and
a transcript path; filtering the path had allowed that turn ID to be treated as
another provider's evidence. Only the resolved canonical identity is persisted,
without retaining omitted transcript paths. Buffered/streaming retries preserve
that value, and explicit native identities/wrappers retain precedence. Codex CLI
fallback identity is also preserved. Seventeen new identity cases cover capture
policies, native precedence, private-field spoofing and retry stability.

The same commit fixes recognized assignments inside native tool-error prose:
a harmless label such as `followed by:` could previously consume a subsequent
sensitive assignment during matching. The scan now examines overlapping starts,
including large nested-label input. Seven additional cases cover matching,
actual SDK span/log and persisted-state surfaces, and old-policy isolation.
Redaction revision 3 isolates earlier unpublished candidate queues; existing
files remain preserved for review. Masking remains best effort. Schema 3,
durability and SDK startup/dependency validation are unchanged.

Native depth-two work at `89a859f` exposed another defect. Claude
`SubagentStart` omitted both the parent-agent ID and launch-tool ID, and the
inner scope attached to the wrong branch. Resolved OTLP parent IDs alone had
not established correct nesting. The historical aggregate explicitly records
`all_required_native_gates_passed=false` and
`nested_subagent_parent_verified=false`.

Commit `9169bcf` conservatively correlates a native Claude subagent only with
exactly one eligible open `Agent` launch, preserving its parent/generation and
recording correlation provenance. Ambiguous launches remain unmatched; explicit
parent evidence is respected. The same commit repairs OpenCode's Bun shell
stdin delivery using buffered Blob redirection. The previous unsupported
`.stdin(json)` call could fail silently; the payload stays out of command
arguments. Four Bun tests, including a real child-process stdin/output
regression, exercise the plugin path. Nineteen additional lifecycle/SDK cases
cover native launch correlation, four buffered/streaming and batch-mode replays,
explicit parents, ambiguity, TTL behavior, private input and duplicate controls.

### Source and installed validation

Clean source `89a859fc20b6256f6609b1f5c44e90c1bfd8b28a` passed the complete
serial Linux suite: **845 passed, three platform skips**, five SDK deprecation
warnings, 339.34 seconds. Its wheel SHA-256 is
`6be1788a7059f7593ca1a65437a08a51a495703010d0fee6e8c926493e6cb295`;
its source archive SHA-256 is
`98673a46bef16f3575f0cca18d6cb69b3c2b2d000d1591148663da9d52ec4842`.
Its 15 installed upgrade scenarios passed with maximum observed callback time
0.530 seconds. These results apply to that source, before the nesting/stdin fix.

The final runtime source is
`9169bcfee7c36e34a6dd3cbe0a5f151b5c84b478`. Its clean-source wheel SHA-256 is
`05f95fb9d2139115822ab708ddaa5e7b3048f5b9ff7a63bab2f9495582aaed34`;
its source archive SHA-256 is
`6f57458b21c7f31c01f8b338d8a92875a29c3de1d2e4d1bcaae94fa93f82fbad`.
Wheel/source builds and `twine check` passed. Packaged Python files and both
packaged OpenCode TypeScript assets match the recorded source. Its installed
0.15.0 upgrade matrix passed **all 15 scenarios**, preserving configuration,
registrations, authentication, setup idempotence and unrelated settings. Maximum
observed callback time was 0.497 seconds; these diagnostic samples establish no
p95 or latency SLA.

Both `9169bcf` CI runs failed only an outdated shell-setup test that expected
the old plugin command string; the Python CI suite reported 863 passed, one
failed, three skips and five SDK warnings. The complete local serial run also
reported 863 passed, one failed, three skips and five warnings in 344.72 seconds;
it is not counted as a passing suite. Plugin tests, lint, Windows and macOS
managed checks passed. Test-only commit
`a46e37e7c739ff7906c9bf61eb633fdda06d3ba2` replaces that syntax assertion with an
installed-plugin/source equality check; its targeted test passed in 6.88 seconds.
Runtime source is unchanged from `9169bcf`, so the wheel and native evidence
above remain applicable.

At `a46e37e`, the complete Linux CI suite passed **864 tests with three platform
skips and five SDK deprecation warnings** in 63.56 seconds, using Python 3.12.16
and pytest 9.2.0. All six jobs passed in
[push CI](https://github.com/o11y-dev/opentelemetry-hooks/actions/runs/47346925394).
When this record was written,
[PR CI](https://github.com/o11y-dev/opentelemetry-hooks/actions/runs/47346938395)
was awaiting its macOS/build jobs; Linux, plugin, Windows and lint had passed. This is CI suite evidence, not a new completed local serial run.
The final ten-case native Claude aggregate passed its assertions; this does not
establish all release gates. Any subsequent documentation commit still needs
its own required checks.

### Native evidence and adapter status

The historical Claude matrix at `89a859f` produced 99 callbacks, 114 received
spans and 83 logs across ten cases. Every hook exited zero with the required
passive stdout and empty stderr. Received client identities/schema, log contexts,
resolved parents and nonnegative durations passed; maximum observed callback
time was 0.482 seconds. Metadata/logs-off, masked full capture, masked native
error text, a fake-only unmasked control, exclusions with masking disabled,
a 35-second tool generation, unavailable receiver/quarantine after two attempts,
collector rejection and async completion after the root generation were checked.
Depth-two nesting failed as described above, so the matrix did not pass all gates.

The deliberate acknowledged partial rejection rejected ten spans/eight logs
while the SDK reported success and local delivery drained. Collector rejection
metrics remain required. The unavailable receiver retained masked records in
policy-local quarantine. Successful received cases had no remaining pending
batches/outbox/quarantine. The native CLI's warning about the local model alias
is distinct from hook stderr; its alias cost estimates are not billing evidence.

On the final `9169bcf` wheel, all ten Claude native cases passed their assertions:
102 callbacks, 118 received spans and 86 logs, with a maximum observed callback
time of 0.492 seconds. Every callback exited zero with correct passive stdout
and empty stderr. Received identities/schema, parent IDs, correlated log contexts
and nonnegative durations were checked. Native depth-two work now has the correct
direct subagent parent and canonical parent relationship; async work completes
after its root generation. The long generation lasted 38.740 seconds. Metadata
capture emitted no logs; masked normal/error content omitted the fake credential;
the explicitly unmasked control retained it; exclusions omitted it even with
masking disabled. The unavailable receiver quarantined masked evidence after two
attempts. Deliberate collector rejection of ten spans/eight logs still produced
SDK acknowledgment/drained local state, as documented. All received successful
cases left no pending/outbox/quarantine state.

OpenCode 1.19.6 also completed genuine metadata-only tool inference and hook
delivery with the final `9169bcf` wheel: seven callbacks, five spans, no logs,
all callback exits zero with empty hook stderr, correct OpenCode identity/schema,
and maximum callback time 0.370 seconds. The native CLI run emitted `Stop` but
no `SessionEnd`; supported session deletion succeeded while the receiver remained
active and still delivered no `SessionEnd`. One generation parent remains
unresolved and two policy-local session/root files remain retained, with no
quarantine/outbox. Complete-session ancestry and lifecycle delivery therefore
remain an explicit OpenCode gate. This smoke validates the repaired stdin path,
not the complete native matrix.

Codex, Copilot and Gemini metadata-only smokes below used the **89a859f wheel**
`6be1788a7059f7593ca1a65437a08a51a495703010d0fee6e8c926493e6cb295`.
They are limited native tool/delivery evidence, not the full per-adapter matrix
or validation of the later `9169bcf` wheel.

| Adapter | Latest native evidence | Remaining gate |
|---|---|---|
| Claude Code 2.1.336 | All ten native case assertions passed on `9169bcf`, including corrected depth-two parenting | Remaining PR/final-head CI and distribution gates |
| Codex 0.174.0 | Metadata-only: six callbacks, eight spans, no logs at `89a859f` | Current-wheel rerun and complete capture/failure/nesting/long-generation matrix |
| Copilot 1.0.120 | Metadata-only: eight callbacks, ten spans, no logs at `89a859f` | Current-wheel rerun and complete native matrix; BYOK itself does not require GitHub login |
| Gemini 0.72.0 | Metadata-only: 16 callbacks, 18 spans, no logs at `89a859f` | Current-wheel rerun and complete native matrix; supported custom-base-URL auth was used |
| OpenCode 1.19.6 | Final `9169bcf` metadata tool smoke: seven callbacks/five spans; stdin delivery fixed | Native SessionEnd absent after run/delete; one unresolved parent/two retained root files; complete native matrix |
| Cursor | Official archive download from `downloads.cursor.com` still returned CONNECT 403 | Effective archive-host grant and native installation/account/model access; published configuration/change attempts did not establish connectivity or authentication |
| Windsurf / Devin | Fresh `cli.devin.ai` installer request returned CONNECT 403; native binary absent | Select the target native version and current contract, obtain installer/vendor access, run native matrix |
| Antigravity | Fresh native installer request returned CONNECT 403; native binary absent | Establish current native contract/registration and vendor access; compatible-runner fixtures are insufficient |

The three completed metadata smokes had zero callback exits/errors, correct
provider identity/schema, no unresolved parents or negative durations, and no
remaining pending/outbox/quarantine state. Their full capture, nesting, long
work and failure/rejection controls remain open. Reflect and global settings
were preserved through isolated project/per-CLI configuration.

The current release gates are the remaining adapter canaries or precise
blockers and required CI on the final pushed PR head. Cursor still lacks genuine
native validation. After those gates pass,
merge and use the existing release workflow, verify GitHub and PyPI artifacts,
then complete published installation, 0.15.0 upgrade and rollback through the
owning package manager. A read-only distribution check still found GitHub's
latest release at `v0.15.0` and the PyPI 0.16.0 version endpoint returned HTTP
404. PR #99 remains unmerged and 0.16.0 unpublished.
