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
tests and macOS managed-deployment checks. Run the documented live Claude/Cursor
canary on an authenticated target environment, including nested/async work,
long generations and an unavailable receiver. Vendor CLIs are unavailable in the
Linux validation environment; synthetic CLI replays do not substitute for that
canary. After those checks pass, use the existing release workflow for 0.16.0,
verify the published artifacts, and smoke-test the published installation.
