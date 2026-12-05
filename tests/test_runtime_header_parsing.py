"""Header decoding is verified at the active exporter configuration boundary."""
from types import SimpleNamespace

import pytest

from otel_hooks.capture import CapturePolicy
from otel_hooks.runtime.emission import TelemetryRuntime


@pytest.mark.parametrize('raw,expected', [
    ('authorization=Bearer%20token123', {'authorization': 'Bearer token123'}),
    ('', {}),
])
@pytest.mark.parametrize('signal', ['traces', 'logs'])
def test_exporter_header_decoding(raw, expected, signal):
    settings = SimpleNamespace(environment={'OTEL_EXPORTER_OTLP_HEADERS': raw}, capture_policy=CapturePolicy())
    service = TelemetryRuntime(settings, SimpleNamespace(), SimpleNamespace(deadline=None))
    assert service._headers(signal) == expected
