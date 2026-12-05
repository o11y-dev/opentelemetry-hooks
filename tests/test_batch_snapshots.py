"""Generation delivery retires journals only from per-record export receipts."""
from collections import Counter
import json
from types import SimpleNamespace

from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from otel_hooks.runtime.application import RuntimeApplication
from otel_hooks.runtime.emission import ExportSnapshot
from otel_hooks.timing import PersistedIdGenerator


def runtime(tmp_path):
    config = tmp_path / 'config.json'
    config.write_text(json.dumps({'capture': {'mode': 'metadata_only'}, 'batch': {'on_stop': True},
                                  'local_spans': False}))
    app = RuntimeApplication(environment={'IDE_OTEL_HOOK_HOME': str(tmp_path / 'home'),
                                          'IDE_OTEL_CONFIG': str(config)})
    app._apply_config_env(app._load_config())
    assert app.telemetry.load()
    exporter = InMemorySpanExporter()
    provider = TracerProvider(id_generator=PersistedIdGenerator())
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    app.telemetry.trace.set_tracer_provider(provider)
    context = app._create_session_context('session', {'session_id': 'session'}, 'claude')
    for timestamp, event in [(10, 'UserPromptSubmit'), (20, 'PreToolUse'),
                             (30, 'PostToolUse'), (40, 'Stop')]:
        data = {'session_id': 'session', 'generation_id': 'generation',
                'request_model': 'synthetic-model', '_hook_provider_adapter': 'claude',
                '_hook_event_id': str(timestamp), '_hook_observed_time_ns': timestamp,
                '_hook_event_time_ns': timestamp}
        if event in {'PreToolUse', 'PostToolUse'}:
            data.update(tool_name='Read', tool_use_id='call')
        app._append_batch_event('generation', event, data)
    return app, context, exporter


def test_partial_batch_receipt_retries_only_unaccepted_records(tmp_path, monkeypatch):
    app, context, exporter = runtime(tmp_path)
    snapshots = []
    delivered = []
    emit = app.telemetry.emit

    def deliver(snapshot, budget=None):
        snapshots.append(snapshot)
        selected = snapshot.records[:2] if len(snapshots) == 1 else snapshot.records
        receipt = emit(ExportSnapshot(selected), budget)
        delivered.extend(record.span_id for record in selected)
        return SimpleNamespace(attempted_span_ids=tuple(record.span_id for record in selected),
            exported_span_ids=tuple(record.span_id for record in selected), sampled_out_span_ids=(),
            suppressed_span_ids=(), span_contexts=getattr(receipt, 'span_contexts', {}),
            traces_accepted=len(selected) == len(snapshot.records), logs_accepted=True, initialized=True)

    monkeypatch.setattr(app.telemetry, 'emit', deliver)
    assert not app._flush_generation_unlocked(app.trace.get_tracer('test'), 'generation', context, 'claude')
    assert snapshots
    assert app._load_batch_events('generation')
    first = {record.span_id: (record.trace_id, record.start_time_ns, record.end_time_ns)
             for record in snapshots[0].records}
    first_delivered = set(delivered)
    assert app.store.load_export_identity('generation')['accepted_span_ids'] == sorted(first_delivered)
    assert app._flush_generation_unlocked(app.trace.get_tracer('test'), 'generation', context, 'claude')
    assert first_delivered.isdisjoint(record.span_id for record in snapshots[1].records)
    assert all(first[record.span_id] == (record.trace_id, record.start_time_ns, record.end_time_ns)
               for record in snapshots[1].records)
    assert not app._load_batch_events('generation')
    assert all(count == 1 for count in Counter(delivered).values())
    assert len(exporter.get_finished_spans()) == len(first)
    app.telemetry.shutdown()


def test_flush_false_does_not_retire_a_rejected_batch(tmp_path, monkeypatch):
    app, context, _exporter = runtime(tmp_path)
    attempts = []

    def rejected(snapshot, budget=None):
        attempts.append(snapshot)
        return SimpleNamespace(attempted_span_ids=tuple(record.span_id for record in snapshot.records),
            exported_span_ids=(), sampled_out_span_ids=(), suppressed_span_ids=(), span_contexts={},
            traces_accepted=False, logs_accepted=True, initialized=True)

    monkeypatch.setattr(app.telemetry, 'emit', rejected)
    assert not app._flush_generation_unlocked(app.trace.get_tracer('test'), 'generation', context,
                                              'claude', flush=False)
    assert attempts and app._load_batch_events('generation')
    app.telemetry.shutdown()


def test_nested_batch_terminal_keeps_the_delegation_link(tmp_path):
    app, context, exporter = runtime(tmp_path)
    app.store.clear_batch('generation')
    context['agent_invocations'] = [{'agent_id': 'child', 'parent_agent_id': 'session', 'state': 'open'}]
    app._write_session_context('session', context)
    for timestamp, event in [(10, 'SubagentStart'), (20, 'SubagentStop'), (30, 'Stop')]:
        data = {'session_id': 'session', 'generation_id': 'generation', 'request_model': 'synthetic-model',
                '_hook_provider_adapter': 'claude', '_hook_event_id': str(timestamp),
                '_canonical_event_name': event, '_hook_observed_time_ns': timestamp,
                '_hook_event_time_ns': timestamp}
        if event != 'Stop':
            data.update(agent_id='child', parent_agent_id='session')
        app._append_batch_event('generation', event, data)
    assert app._flush_generation_unlocked(app.trace.get_tracer('test'), 'generation', context, 'claude')
    spans = exporter.get_finished_spans()
    child = next(span for span in spans if span.attributes.get('o11y.span.role') == 'subagent')
    terminal = next(span for span in spans if span.attributes.get('o11y.client.hook.event') == 'SubagentStop')
    assert terminal.links
    assert terminal.links[0].context.span_id == child.context.span_id
    app.telemetry.shutdown()


def test_callback_appended_during_export_survives_without_replaying_accepted_ids(tmp_path, monkeypatch):
    app, context, exporter = runtime(tmp_path)
    emit = app.telemetry.emit
    snapshots = []

    def append_during_export(snapshot, budget=None):
        snapshots.append(snapshot)
        receipt = emit(snapshot, budget)
        if len(snapshots) == 1:
            app._append_batch_event('generation', 'Notification', {
                'session_id': 'session', 'generation_id': 'generation', '_hook_event_id': 'late',
                '_hook_provider_adapter': 'claude', '_hook_event_time_ns': 50, '_hook_observed_time_ns': 50})
        return receipt

    monkeypatch.setattr(app.telemetry, 'emit', append_during_export)
    assert not app._flush_generation_unlocked(app.trace.get_tracer('test'), 'generation', context, 'claude')
    assert any(entry['data']['_hook_event_id'] == 'late' for entry in app._load_batch_events('generation'))
    accepted = {record.span_id for record in snapshots[0].records}
    assert app._flush_generation_unlocked(app.trace.get_tracer('test'), 'generation', context, 'claude')
    assert accepted.isdisjoint(record.span_id for record in snapshots[1].records)
    assert len(snapshots[1].records) == 1
    assert not app._load_batch_events('generation')
    counts = Counter(span.context.span_id for span in exporter.get_finished_spans())
    assert all(value == 1 for value in counts.values())
    app.telemetry.shutdown()


def test_unfinished_child_handoff_is_durable_before_delivery(tmp_path, monkeypatch):
    app, context, exporter = runtime(tmp_path)
    app.store.clear_batch('generation')
    context['agent_invocations'] = [{'agent_id': 'child', 'parent_agent_id': 'session', 'state': 'open'}]
    app._write_session_context('session', context)
    for timestamp, event in [(10, 'UserPromptSubmit'), (20, 'SubagentStart'), (30, 'Stop')]:
        data = {'session_id': 'session', 'generation_id': 'generation', '_hook_event_id': str(timestamp),
                '_hook_provider_adapter': 'claude', '_canonical_event_name': event,
                '_hook_event_time_ns': timestamp, '_hook_observed_time_ns': timestamp}
        if event == 'SubagentStart':
            data.update(agent_id='child', parent_agent_id='session')
        app._append_batch_event('generation', event, data)
    emit = app.telemetry.emit

    def inspect_before_export(snapshot, budget=None):
        durable = app._load_session_context('session')
        assert durable['batch_handoffs']['generation']['installed']
        assert any(scope['data'].get('agent_id') == 'child' for scope in durable['stream_scopes'])
        return emit(snapshot, budget)

    monkeypatch.setattr(app.telemetry, 'emit', inspect_before_export)
    assert app._flush_generation_unlocked(app.trace.get_tracer('test'), 'generation', context, 'claude')
    generation = next(span for span in exporter.get_finished_spans()
                      if span.attributes.get('o11y.span.role') == 'generation')
    durable = app._load_session_context('session')
    child = next(scope for scope in durable['stream_scopes'] if scope['data'].get('agent_id') == 'child')
    assert child['parent_span_id'] == f'{generation.context.span_id:016x}'
    assert all(span.attributes.get('o11y.span.role') != 'subagent' for span in exporter.get_finished_spans())
    app.telemetry.shutdown()


def test_sampled_out_child_retains_actual_context_without_retry(tmp_path):
    from opentelemetry.sdk.trace.sampling import ALWAYS_OFF

    app, context, exporter = runtime(tmp_path)
    app.telemetry.tracer_provider.sampler = ALWAYS_OFF
    app.store.clear_batch('generation')
    context['agent_invocations'] = [{'agent_id': 'child', 'parent_agent_id': 'session', 'state': 'open'}]
    app._write_session_context('session', context)
    for timestamp, event in [(10, 'SubagentStart'), (20, 'SubagentStop'), (30, 'Stop')]:
        data = {'session_id': 'session', 'generation_id': 'generation', '_hook_event_id': str(timestamp),
                '_hook_provider_adapter': 'claude', '_canonical_event_name': event,
                '_hook_event_time_ns': timestamp, '_hook_observed_time_ns': timestamp}
        if event != 'Stop':
            data.update(agent_id='child', parent_agent_id='session')
        app._append_batch_event('generation', event, data)
    assert app._flush_generation_unlocked(app.trace.get_tracer('test'), 'generation', context, 'claude')
    assert not app._load_batch_events('generation')
    assert not exporter.get_finished_spans()
    invocation = app._load_session_context('session')['agent_invocations'][0]
    assert invocation['start_trace_flags'] == '00'
    app.telemetry.shutdown()
