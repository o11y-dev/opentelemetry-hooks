"""Journal retirement follows the attempted immutable export receipt."""
from dataclasses import replace

import pytest

from otel_hooks.runtime.application import RuntimeApplication
from otel_hooks.runtime.emission import DeliveryReceipt


@pytest.fixture
def delivery(tmp_path, monkeypatch):
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    app = RuntimeApplication(environment={'IDE_OTEL_HOOK_HOME': str(tmp_path)})
    app._apply_config_env({})
    app._load_otel_modules()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(InMemorySpanExporter()))
    app.trace.set_tracer_provider(provider)
    monkeypatch.setattr(app, '_force_flush_provider', lambda **kwargs: True)
    monkeypatch.setattr(app.telemetry, 'emit', lambda snapshot, budget=None:
                        DeliveryReceipt(tuple(record.span_id for record in snapshot.records), False, True))
    yield app, provider.get_tracer('snapshot-delivery')
    provider.shutdown()


def test_session_flush_does_not_acknowledge_rejected_snapshot(delivery):
    app, tracer = delivery
    context = {'session_id': 's', 'session_span_id': '1' * 16, 'trace_id': '2' * 32,
               'start_time_ns': 10, 'end_time_ns': 20, 'ide': 'claude'}
    assert not app._flush_session(tracer, 's', context, 'claude')


@pytest.mark.parametrize('standalone', [True, False])
def test_observation_failure_retains_the_exact_journal_and_identity(delivery, standalone):
    app, tracer = delivery
    context = {'trace_id': '2' * 32}
    record = {'ide': 'claude', 'context': context, 'span_id': '3' * 16,
              'event': 'Notification', 'data': {}, 'timestamp_ns': 20}
    if standalone:
        record['kind'] = 'standalone'
    else:
        context['session_span_id'] = '1' * 16
        record['session_id'] = 's'
    observation = app.store.queue_observation(record)
    app._drain_closed_session_observations(tracer, 'claude')
    batch = app.store.observation_snapshots('claude')
    assert observation.path.exists()
    assert batch.observations[0].record['span_id'] == record['span_id']
    assert batch.observations[0].record['timestamp_ns'] == 20
    assert batch.observations[0].record['attempts'] == 1


def test_successful_snapshot_does_not_depend_on_legacy_flush_seam(delivery, monkeypatch):
    app, tracer = delivery
    original = app.telemetry.emit
    monkeypatch.setattr(app.telemetry, 'emit', lambda snapshot, budget=None:
                        replace(original(snapshot, budget), traces_accepted=True))
    monkeypatch.setattr(app, '_force_flush_provider', lambda **kwargs: False)
    context = {'session_id': 's', 'session_span_id': '1' * 16, 'trace_id': '2' * 32,
               'start_time_ns': 10, 'end_time_ns': 20, 'ide': 'claude'}
    assert app._flush_session(tracer, 's', context, 'claude')
