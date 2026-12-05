"""The application delegates SDK ownership and delivery to its telemetry service."""
import json
import os
from dataclasses import replace

from otel_hooks.runtime.application import RuntimeApplication
from otel_hooks.runtime.context import HookInvocation


def application(tmp_path, **extra):
    config = tmp_path / 'config.json'
    config.write_text('{}')
    current = RuntimeApplication(environment={
        'IDE_OTEL_HOOK_HOME': str(tmp_path / 'home'), 'IDE_OTEL_CONFIG': str(config),
        'IDE_OTEL_LOCAL_SPANS': 'true', **extra,
    })
    current._apply_config_env(current._load_config())
    return current


def test_application_uses_service_provider_and_preserves_sdk_default(tmp_path):
    from opentelemetry import trace
    before = trace.get_tracer_provider()
    current = application(tmp_path)
    assert current._init_sdk_tracer_provider({'service.name': 'instance-only'}, True)
    assert current.trace is current.telemetry.trace
    assert current.trace.get_tracer_provider() is current.telemetry.tracer_provider
    assert trace.get_tracer_provider() is before
    current.telemetry.shutdown()


def test_file_delivery_uses_service_owned_exporter_state(tmp_path):
    current = application(tmp_path)
    assert current._init_sdk_tracer_provider({'service.name': 'file-only'}, True)
    path = str(tmp_path / 'spans.jsonl')
    current._enable_file_exporter(path, expected_session_key='owner')
    with current.trace.get_tracer('test').start_as_current_span('callback') as span:
        span.set_attribute('o11y.client.session_id', 'owner')
    assert current.telemetry.flush(authoritative_signal='traces')
    assert path in current.telemetry.file_exporter_paths
    assert len([json.loads(line) for line in open(path)]) == 1
    current.telemetry.shutdown()


def test_service_reconfigured_only_when_effective_settings_change(tmp_path):
    current = application(tmp_path)
    original = current.telemetry
    assert original.initialize({'service.name': 'first'}, True)
    current._apply_config_env({})
    assert current.telemetry is original
    current._apply_config_env({'capture': {'mode': 'full'}})
    assert current.telemetry is not original


def test_tracing_initialization_does_not_change_environment(tmp_path, monkeypatch):
    monkeypatch.delenv('OTEL_RESOURCE_ATTRIBUTES', raising=False)
    current = application(tmp_path)
    before = dict(os.environ)
    assert current._init_tracing('claude')
    assert dict(os.environ) == before
    assert 'OTEL_RESOURCE_ATTRIBUTES' not in current.context.settings.environment
    current.telemetry.shutdown()


def test_streaming_delivery_retries_the_same_committed_snapshot(tmp_path, monkeypatch):
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    from otel_hooks.timing import PersistedIdGenerator

    current = application(tmp_path, IDE_OTEL_BATCH_ON_STOP='false')
    service = current.telemetry
    assert service.load()
    exporter = InMemorySpanExporter()
    provider = TracerProvider(id_generator=PersistedIdGenerator())
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    service.trace.set_tracer_provider(provider)
    snapshots = []
    accept = [True]
    emit = service.emit

    def deliver(snapshot, budget=None):
        snapshots.append(snapshot)
        receipt = emit(snapshot, budget)
        return receipt if accept[0] else replace(receipt, traces_accepted=False)

    monkeypatch.setattr(service, 'emit', deliver)
    monkeypatch.setattr(current, '_configure_logging', lambda: None)
    monkeypatch.setattr(current, '_cleanup_state', lambda: None)
    monkeypatch.setattr(current, '_flush_stale_sessions', lambda: None)
    monkeypatch.setattr(current, '_resolve_repository_context', lambda *a, **kw: {})
    for event, timestamp in [('SessionStart', 10), ('UserPromptSubmit', 20), ('Stop', 30)]:
        accept[0] = event != 'Stop'
        monkeypatch.setattr(current, '_load_input', lambda event=event, timestamp=timestamp: {
            'hook_event_name': event, 'session_id': 'retry', 'event_id': event,
            'timestamp_ns': timestamp, 'request_model': 'synthetic-model',
        })
        assert current.run(HookInvocation(source='claude')) == 0
    assert snapshots
    pending = current._load_session_context('retry')['stream_outbox']
    assert pending
    identities = {(record.trace_id, record.span_id, record.start_time_ns, record.end_time_ns)
                  for record in snapshots[-1].records}
    accept[0] = True
    assert current._emit_streaming_event('retry', 'Stop',
                                        {'_replay_only': True}, 'claude', None)
    assert not current._load_session_context('retry')['stream_outbox']
    assert {(record.trace_id, record.span_id, record.start_time_ns, record.end_time_ns)
            for record in snapshots[-1].records} == identities
    assert any(span.attributes.get('gen_ai.request.model') == 'synthetic-model'
               for span in exporter.get_finished_spans())
    service.shutdown()


def test_scope_only_record_has_no_log_or_callback_only_os_attributes(tmp_path):
    current = application(tmp_path, IDE_HOOK_ATTACH_OS_PER_SPAN='1')
    assert current.telemetry.load()
    data = {'session_id': 'scope', '_hook_event_time_ns': 10, '_hook_observed_time_ns': 10,
            '_hook_log_body': {'typed': [True, 3]}}
    common = dict(name='scope', trace_id='1' * 32, span_id='2' * 16, start_time_ns=10,
                  end_time_ns=20, event_name='PreToolUse', data=data, ide='claude', role='tool')
    scope, _ = current._prepare_span_record(**common, scope_only=True)
    callback, _ = current._prepare_span_record(**common)
    assert scope.event_name is None
    assert 'os.type' not in scope.attributes
    assert callback.event_name == 'PreToolUse'
    assert 'os.type' in callback.attributes


def test_streaming_callback_drains_each_signal_once(tmp_path, monkeypatch):
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    from otel_hooks.timing import PersistedIdGenerator

    current = application(tmp_path, IDE_OTEL_BATCH_ON_STOP='false')
    service = current.telemetry
    assert service.load()
    provider = TracerProvider(id_generator=PersistedIdGenerator())
    provider.add_span_processor(SimpleSpanProcessor(InMemorySpanExporter()))
    service.trace.set_tracer_provider(provider)
    drains = []
    flush = service._flush_signal

    def drain(provider, signal, timeout_millis, budget):
        drains.append(signal)
        return flush(provider, signal, timeout_millis, budget)

    monkeypatch.setattr(service, '_flush_signal', drain)
    monkeypatch.setattr(current, '_apply_config_env', lambda config: None)
    monkeypatch.setattr(current, '_init_tracing', lambda *args, **kwargs: True)
    monkeypatch.setattr(current, '_configure_logging', lambda: None)
    monkeypatch.setattr(current, '_cleanup_state', lambda: None)
    monkeypatch.setattr(current, '_flush_stale_sessions', lambda: None)
    monkeypatch.setattr(current, '_load_input', lambda: {
        'hook_event_name': 'Notification', 'session_id': 'single-drain', 'timestamp_ns': 10,
    })
    try:
        assert current.run(HookInvocation(source='claude')) == 0
        assert drains == ['traces', 'logs']
    finally:
        service.shutdown()
