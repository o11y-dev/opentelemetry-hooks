"""Runtime invocations own their settings, paths and telemetry state."""
import json
import os

from otel_hooks.runtime.application import RuntimeApplication
from otel_hooks.runtime.context import HookInvocation


def application(tmp_path, name, **environment):
    home = tmp_path / name
    config = tmp_path / (name + '.json')
    config.write_text('{}')
    return RuntimeApplication(environment={
        'IDE_OTEL_HOOK_HOME': str(home), 'IDE_OTEL_CONFIG': str(config), **environment,
    })


def test_reused_application_does_not_inherit_prior_configuration_aliases(tmp_path, monkeypatch):
    current = application(tmp_path, 'reused')
    config = {'capture': {'mode': 'full'}, 'logs': {'enabled': True}}
    policies = []
    def observe():
        current._apply_config_env(config)
        policies.append(current.context.settings.capture_policy)
        return 0
    monkeypatch.setattr(current, 'main', observe)
    assert current.run(HookInvocation(source='claude')) == 0
    config.update(capture={'mode': 'metadata_only'}, logs={'enabled': False})
    assert current.run(HookInvocation(source='cursor')) == 0
    assert policies[0].logs_enabled
    assert not policies[1].logs_enabled
    assert current.context.invocation.source == 'cursor'


def test_resource_encoding_is_resolved_before_explicit_provider_attributes(tmp_path):
    current = application(tmp_path, 'resource', IDE_OTEL_LOCAL_SPANS='true',
                          OTEL_RESOURCE_ATTRIBUTES='team=platform%2Cinfra,tag=a+b')
    current._apply_config_env({})
    assert current._init_tracing('claude')
    try:
        attributes = current.telemetry.tracer_provider.resource.attributes
        assert attributes['team'] == 'platform,infra'
        assert attributes['tag'] == 'a+b'
        assert isinstance(attributes.get('service.instance.id'), str)
    finally:
        current.telemetry.shutdown()


def test_configuration_is_local_to_each_application(tmp_path, monkeypatch):
    monkeypatch.delenv('IDE_OTEL_ENABLE_LOGS', raising=False)
    first = application(tmp_path, 'first')
    second = application(tmp_path, 'second')
    first._apply_config_env({'capture': {'mode': 'full'}, 'logs': {'enabled': True}})
    second._apply_config_env({'capture': {'mode': 'metadata_only'}})
    assert first.context.settings.capture_policy.mode == 'full'
    assert second.context.settings.capture_policy.mode == 'metadata_only'
    assert first.context.paths.session_dir != second.context.paths.session_dir
    assert first.context.settings.capture_policy.logs_enabled
    assert not second.context.settings.capture_policy.logs_enabled
    assert 'IDE_OTEL_ENABLE_LOGS' not in os.environ


def test_constructor_does_not_create_runtime_files(tmp_path):
    current = application(tmp_path, 'unused')
    assert not (tmp_path / 'unused').exists()
    assert not current._OTEL_MODULES_LOADED


def test_trace_provider_is_application_owned(tmp_path):
    first, second = application(tmp_path, 'first'), application(tmp_path, 'second')
    provider = object()
    first.trace.set_tracer_provider(provider)
    assert first.trace.get_tracer_provider() is provider
    assert second.trace.get_tracer_provider() is None


def test_invocation_options_do_not_leak_between_runs(tmp_path, monkeypatch):
    current = application(tmp_path, 'invocations')
    seen = []
    monkeypatch.setattr(current, '_configure_logging', lambda: None)
    monkeypatch.setattr(current, '_cleanup_state', lambda: None)
    monkeypatch.setattr(current, '_load_input', lambda: {'hook_event_name': 'Stop'})
    monkeypatch.setattr(current, '_process_callback', lambda **kw: seen.append(kw) or 0)
    assert current.run(HookInvocation(source='codex', event='Interrupt')) == 0
    assert current.run(HookInvocation(source='claude', event='Stop')) == 0
    assert [item['ide'] for item in seen] == ['codex', 'claude']
    assert [item['raw_event'] for item in seen] == ['Interrupt', 'Stop']


def test_diagnostics_do_not_expose_exporter_credentials(tmp_path):
    current = application(tmp_path, 'diagnostic', OTEL_EXPORTER_OTLP_HEADERS='Authorization=private-value')
    snapshot = current.diagnostics(HookInvocation(source='claude'))
    assert 'private-value' not in json.dumps(snapshot.to_dict())


def test_injected_runtime_exports_a_session_with_instance_provider(tmp_path, monkeypatch):
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    from otel_hooks.timing import PersistedIdGenerator

    current = application(tmp_path, 'session')
    current._apply_config_env(current._load_config())
    assert current._load_otel_modules()
    exporter = InMemorySpanExporter()
    provider = TracerProvider(id_generator=PersistedIdGenerator())
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    current.trace.set_tracer_provider(provider)
    monkeypatch.setattr(current, '_configure_logging', lambda: None)
    monkeypatch.setattr(current, '_cleanup_state', lambda: None)
    monkeypatch.setattr(current, '_flush_stale_sessions', lambda tracer: None)
    monkeypatch.setattr(current, '_init_tracing', lambda *args, **kw: True)
    monkeypatch.setattr(current, '_force_flush_provider', lambda **kw: True)
    monkeypatch.setattr(current, '_resolve_repository_context', lambda *a, **kw: {})
    for index, event in enumerate(('SessionStart', 'UserPromptSubmit', 'Stop', 'SessionEnd')):
        monkeypatch.setattr(current, '_load_input', lambda event=event, index=index: {
            'hook_event_name': event, 'session_id': 'isolated', 'timestamp_ns': index + 10,
            'event_id': event, 'model': 'synthetic-model',
        })
        assert current.run(HookInvocation(source='claude')) == 0
    spans = exporter.get_finished_spans()
    assert any(span.attributes.get('o11y.span.role') == 'generation' for span in spans)
    assert all(span.attributes.get('o11y.client.session_id') == 'isolated' for span in spans)
    provider.shutdown()
