"""Sessionless callbacks retain their own identity until trace acknowledgment."""
import json
import os
import time
from dataclasses import replace
from pathlib import Path

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor

from tests.runtime_support import app as hook
from otel_hooks.runtime.application import RuntimeApplication
from otel_hooks import cli
from otel_hooks.timing import PersistedIdGenerator
from tests import test_release_review as sdk_contracts
from tests.test_closed_session_delivery import event_logs as event_logs


runtime = sdk_contracts.runtime
def _REAL_FORCE_FLUSH(*args, **kwargs):
    return RuntimeApplication._force_flush_provider(hook, *args, **kwargs)


def observe(monkeypatch, event='workspaceOpen', timestamp=42, *, provider='cursor', **fields):
    monkeypatch.setattr(hook, '_detect_ide', lambda data: provider)
    monkeypatch.setattr(hook, '_load_input', lambda: {
        'hook_event_name': event, 'timestamp_ns': timestamp, **fields,
    })
    assert hook.main() == 0


def pending():
    return sorted((Path(hook._SESSION_DIR).parent / 'closed-events').glob('*.json'))


def callbacks(exporter):
    return sdk_contracts.by_role(exporter, 'callback')


@pytest.mark.parametrize('batch', [False, True])
@pytest.mark.parametrize('event', ['workspaceOpen', 'sessionStart', 'beforeSubmitPrompt',
                                   'stop', 'sessionEnd', 'Notification'])
def test_sessionless_events_remain_standalone_callbacks(runtime, monkeypatch, batch, event):
    _, exporter, _, _ = runtime
    monkeypatch.setattr(hook, '_batch_enabled', lambda: batch)
    observe(monkeypatch, event)
    span, = exporter.get_finished_spans()
    assert span.attributes['o11y.span.role'] == 'callback'
    assert span.parent is None
    assert (span.start_time, span.end_time) == (42, 42)
    assert span.attributes['o11y.time.event_ns'] == 42
    assert span.attributes['o11y.timing.basis'] == 'observation'
    assert span.attributes['o11y.client.hook_schema_version'] == '3'
    assert not any(key in span.attributes for key in (
        'o11y.client.session_id', 'o11y.client.generation_id',
        'o11y.client.agent_id', 'gen_ai.conversation.id',
    ))
    assert not pending()
    assert not list(Path(hook._SESSION_DIR).glob('*.json'))


@pytest.mark.parametrize('batch', [False, True])
@pytest.mark.parametrize('raises', [False, True])
def test_initialization_failure_keeps_callback_for_a_later_scoped_hook(runtime, monkeypatch, batch, raises):
    _, exporter, send, _ = runtime
    monkeypatch.setattr(hook, '_batch_enabled', lambda: batch)

    def unavailable(*args, **kwargs):
        if raises:
            raise RuntimeError('synthetic initialization failure')
        return False

    monkeypatch.setattr(hook, '_init_tracing', unavailable)
    observe(monkeypatch, model_id='synthetic-model-a')
    path, = pending()
    record = json.loads(path.read_text())
    assert record['kind'] == 'standalone'
    assert 'session_id' not in record and 'session_span_id' not in record['context']
    assert not exporter.get_finished_spans()
    monkeypatch.setattr(hook, '_init_tracing', lambda *args, **kwargs: True)
    send('SessionEnd', 100, model='synthetic-model-b')
    replayed = [span for span in callbacks(exporter)
                if span.context.span_id == int(record['span_id'], 16)]
    span, = replayed
    assert span.parent is None
    assert span.context.trace_id == int(record['context']['trace_id'], 16)
    assert (span.start_time, span.end_time) == (42, 42)
    assert span.attributes['gen_ai.request.model'] == 'synthetic-model-a'
    assert not path.exists()


@pytest.mark.parametrize('batch', [False, True])
@pytest.mark.parametrize('known', [False, True])
def test_failed_trace_retry_keeps_identity_model_and_observation_times(runtime, monkeypatch, batch, known):
    tracer, exporter, send, _ = runtime
    monkeypatch.setattr(hook, '_batch_enabled', lambda: batch)
    monkeypatch.setattr(hook, '_force_flush_provider', lambda **kwargs: False)
    observe(monkeypatch, **({'model_id': 'synthetic-model-a'} if known else {}))
    original, = callbacks(exporter)
    path, = pending()
    record = json.loads(path.read_text())
    assert record['attempts'] == 1
    monkeypatch.setattr(hook, '_force_flush_provider', lambda **kwargs: True)
    monkeypatch.setenv('CLAUDE_MODEL', 'synthetic-model-b')
    send('SessionEnd', 100, model='synthetic-model-b')
    copies = [span for span in callbacks(exporter) if span.context == original.context]
    assert len(copies) == 2
    assert all((span.parent, span.start_time, span.end_time, dict(span.attributes)) ==
               (original.parent, original.start_time, original.end_time, dict(original.attributes)) for span in copies)
    assert original.attributes.get('gen_ai.request.model') == ('synthetic-model-a' if known else None)
    assert not pending()
    hook._drain_closed_session_observations(tracer, 'cursor')
    assert len([span for span in callbacks(exporter) if span.context == original.context]) == 2


@pytest.mark.parametrize('upstream', [False, True])
def test_standalone_parent_is_explicit_and_never_inherited_from_ambient_span(runtime, monkeypatch, upstream):
    tracer, exporter, _, _ = runtime
    if upstream:
        monkeypatch.setenv('TRACEPARENT', '00-' + '1' * 32 + '-' + '2' * 16 + '-01')
        monkeypatch.setenv('TRACESTATE', 'synthetic=state')
    with tracer.start_as_current_span('ambient') as ambient:
        observe(monkeypatch)
    callback, = callbacks(exporter)
    if upstream:
        assert callback.context.trace_id == int('1' * 32, 16)
        assert callback.parent.span_id == int('2' * 16, 16)
        assert callback.parent.trace_state.get('synthetic') == 'state'
    else:
        assert callback.parent is None
        assert callback.context.trace_id != ambient.context.trace_id


@pytest.mark.parametrize('batch', [False, True])
def test_masked_typed_logs_and_payload_facts_survive_standalone_retry(runtime, event_logs, monkeypatch, batch):
    tracer, exporter, _, directory = runtime
    monkeypatch.setattr(hook, '_batch_enabled', lambda: batch)
    monkeypatch.setattr(hook, '_CAPTURE_POLICY', replace(hook._CAPTURE_POLICY, exclude=('prompt',)))
    monkeypatch.setattr(hook, '_force_flush_provider', lambda **kwargs: False)
    observe(monkeypatch, prompt='excluded synthetic prompt', message='API_KEY=synthetic-secret',
            model_id='synthetic-model-a', details={'count': 7, 'enabled': True})
    path, = pending()
    record = json.loads(path.read_text())
    serialized = '\n'.join(p.read_text() for p in directory.rglob('*.json*'))
    assert 'synthetic-secret' not in serialized
    assert 'excluded synthetic prompt' not in serialized
    assert record['data']['_hook_model_identity']['model'] == 'synthetic-model-a'
    assert record['data']['_hook_model_exported'] is True
    original, = callbacks(exporter)
    monkeypatch.setattr(hook, '_force_flush_provider', lambda **kwargs: True)
    hook._drain_closed_session_observations(tracer, 'cursor')
    copies = callbacks(exporter)
    assert len(copies) == 2 and copies[0].context == copies[1].context
    logs = [item.log_record for item in event_logs.get_finished_logs()]
    assert len(logs) == 2
    assert all(isinstance(log.body, dict) and log.body['details'] == {'count': 7, 'enabled': True}
               and 'prompt' not in log.body for log in logs)
    assert logs[0].body == logs[1].body
    assert all(log.trace_id == original.context.trace_id and log.span_id == original.context.span_id
               and log.timestamp == 42
               and log.observed_timestamp == record['data']['_hook_observed_time_ns'] for log in logs)
    assert not path.exists()


def test_trace_ack_does_not_replay_when_only_optional_logs_fail(runtime, event_logs, monkeypatch):
    tracer, exporter, _, _ = runtime
    monkeypatch.setattr(hook, '_force_flush_provider', _REAL_FORCE_FLUSH)
    monkeypatch.setattr(hook, '_flush_signal', lambda provider, signal, timeout: signal == 'traces')
    observe(monkeypatch)
    assert not pending()
    hook._drain_closed_session_observations(tracer, 'cursor')
    assert len(callbacks(exporter)) == 1


def test_repeated_identical_callbacks_have_distinct_observation_ids(runtime, monkeypatch):
    _, exporter, _, _ = runtime
    observe(monkeypatch)
    observe(monkeypatch)
    spans = callbacks(exporter)
    assert len(spans) == 2
    assert spans[0].context != spans[1].context
    assert spans[0].attributes['o11y.client.hook.event_id'] != spans[1].attributes['o11y.client.hook.event_id']


def test_standalone_exhaustion_uses_existing_policy_quarantine(runtime, monkeypatch):
    tracer, exporter, _, _ = runtime
    monkeypatch.setattr(hook, '_CAPTURE_POLICY', replace(hook._CAPTURE_POLICY, max_export_attempts=2))
    monkeypatch.setattr(hook, '_force_flush_provider', lambda **kwargs: False)
    observe(monkeypatch)
    original, = callbacks(exporter)
    hook._drain_closed_session_observations(tracer, 'cursor')
    assert not pending()
    quarantine, = Path(hook._BATCH_DIR).glob('*.quarantine.json')
    record = json.loads(quarantine.read_text())
    assert record['reason'] == 'export_attempts_exhausted'
    assert record['policy_id'] == hook._CAPTURE_POLICY.fingerprint
    assert record['record']['attempts'] == 2
    assert record['record']['span_id'] == f'{original.context.span_id:016x}'
    hook._drain_closed_session_observations(tracer, 'cursor')
    assert len(callbacks(exporter)) == 2


def test_acknowledgment_does_not_remove_a_concurrent_standalone_append(runtime, monkeypatch):
    tracer, exporter, _, _ = runtime
    monkeypatch.setattr(hook, '_init_tracing', lambda *args, **kwargs: False)
    observe(monkeypatch)
    first, = pending()
    data = json.loads(first.read_text())['data']

    def append_during_flush(**kwargs):
        hook._queue_standalone_observation('cursor', 'WorkspaceOpen', {
            **data, '_hook_event_id': 'new-observation', '_hook_event_time_ns': 100,
            '_hook_observed_time_ns': 101,
        })
        return True

    monkeypatch.setattr(hook, '_force_flush_provider', append_during_flush)
    hook._drain_closed_session_observations(tracer, 'cursor')
    retained, = pending()
    assert retained != first and not first.exists()
    assert len(callbacks(exporter)) == 1
    monkeypatch.setattr(hook, '_force_flush_provider', lambda **kwargs: True)
    hook._drain_closed_session_observations(tracer, 'cursor')
    assert not pending() and len(callbacks(exporter)) == 2


def test_pending_callback_is_isolated_from_a_different_capture_policy(runtime, monkeypatch):
    tracer, exporter, _, directory = runtime
    monkeypatch.setattr(hook, '_force_flush_provider', lambda **kwargs: False)
    observe(monkeypatch)
    first, = pending()
    original = first.read_bytes()
    for name, folder in (('_SESSION_DIR', 'sessions'), ('_BATCH_DIR', 'batches'), ('_LOCK_DIR', 'locks')):
        monkeypatch.setattr(hook, name, str(directory / 'another-policy' / folder))
    monkeypatch.setattr(hook, '_force_flush_provider', lambda **kwargs: True)
    hook._drain_closed_session_observations(tracer, 'cursor')
    assert first.read_bytes() == original and len(callbacks(exporter)) == 1


@pytest.mark.parametrize('native_session', [False, True])
@pytest.mark.parametrize('upstream', [False, True])
def test_standalone_local_file_is_isolated_when_a_scoped_callback_retries_it(
    runtime, monkeypatch, native_session, upstream,
):
    _, exporter, send, _ = runtime
    provider = TracerProvider(id_generator=PersistedIdGenerator())
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer('standalone-local-file')
    monkeypatch.setattr(hook.trace, 'get_tracer', lambda *args, **kwargs: tracer)
    monkeypatch.setattr(hook.trace, 'get_tracer_provider', lambda: provider)
    monkeypatch.setattr(hook, '_FILE_EXPORTER_PATHS', set())
    monkeypatch.setattr(hook, '_local_spans_enabled', lambda: True)
    if upstream:
        monkeypatch.setenv('TRACEPARENT', '00-' + '1' * 32 + '-' + '2' * 16 + '-01')
    monkeypatch.setattr(hook, '_force_flush_provider', lambda **kwargs: False)
    try:
        if native_session:
            # Explicit native evidence survives even when no lifecycle owner
            # can yet be established. The later root uses the same native ID.
            observe(monkeypatch, 'notification', provider='copilot', session_id='s', agent_id='unknown-child')
        else:
            observe(monkeypatch)
        original, = callbacks(exporter)
        assert hook._STANDALONE_FILE_IDENTITY.get() is None
        monkeypatch.setattr(hook, '_force_flush_provider', lambda **kwargs: True)
        send('SessionEnd', 100)
        assert hook._STANDALONE_FILE_IDENTITY.get() is None
        standalone_rows = [json.loads(line) for line in Path(hook._local_span_path(None)).read_text().splitlines()]
        assert len(standalone_rows) == 2
        assert all(row['span_id'] == f'{original.context.span_id:016x}'
                   and row['trace_id'] == f'{original.context.trace_id:032x}' for row in standalone_rows)
        scoped_rows = [json.loads(line) for line in Path(hook._local_span_path('s')).read_text().splitlines()]
        assert scoped_rows
        assert all(row['span_id'] != f'{original.context.span_id:016x}'
                   and row['attributes']['o11y.client.session_id'] == 's' for row in scoped_rows)
        assert original.attributes.get('o11y.client.session_id') == ('s' if native_session else None)
        assert (original.parent.span_id if original.parent else None) == (int('2' * 16, 16) if upstream else None)
        assert not pending()
    finally:
        provider.shutdown()


@pytest.mark.parametrize('mutation', [
    {'kind': 'unknown'}, {'kind': None}, {'session_id': 'invented'},
    {'context': {'trace_id': '1' * 32, 'session_span_id': '2' * 16}},
    {'context': {'trace_id': '1' * 32, 'upstream_parent_span_id': 'invalid'}},
])
def test_standalone_record_kind_and_parent_are_validated(runtime, monkeypatch, mutation):
    tracer, exporter, _, _ = runtime
    monkeypatch.setattr(hook, '_init_tracing', lambda *args, **kwargs: False)
    observe(monkeypatch)
    path, = pending()
    record = {**json.loads(path.read_text()), **mutation}
    path.write_text(json.dumps(record))
    hook._drain_closed_session_observations(tracer, 'cursor')
    assert not path.exists() and Path(str(path) + '.invalid').exists()
    assert not exporter.get_finished_spans()


def test_persistence_failure_is_passive(runtime, monkeypatch):
    _, exporter, _, _ = runtime

    def unavailable(*args, **kwargs):
        raise OSError('synthetic unwritable state')

    monkeypatch.setattr(hook, '_atomic_write_json', unavailable)
    observe(monkeypatch)
    assert not exporter.get_finished_spans()


def test_doctor_counts_pending_callbacks_and_their_age(runtime, monkeypatch):
    _, _, _, _ = runtime
    monkeypatch.setattr(hook, '_init_tracing', lambda *args, **kwargs: False)
    observe(monkeypatch)
    path, = pending()
    old = time.time() - 120
    os.utime(path, (old, old))
    summary = cli._pending_state_summary(hook)
    assert summary['callbacks'] == 1
    assert summary['sessions'] == 0 and summary['batches'] == 0
    assert summary['oldest_pending_age_seconds'] >= 119
    assert any('1 callbacks' in line for line in cli._doctor_human_lines({'state': summary}))
