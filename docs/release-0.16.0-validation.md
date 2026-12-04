# 0.16.0 release validation

The release candidate addresses #97 and the capture, accounting and invocation
lifecycle findings from the review of PR #99. The telemetry schema remains 3.
The [upgrade checklist](upgrades.md#upgrading-from-0150-to-0160) lists consumer
query and protected-mapping migrations; standard fields need no custom mapping.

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
