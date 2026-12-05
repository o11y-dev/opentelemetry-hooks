"""Accepted-root callback delivery must isolate unrelated or invalid records."""
from tests.runtime_support import use_log_handler
from tests.runtime_support import set_trace_delivery, use_trace_provider, use_tracer
import json
import logging
from pathlib import Path

import pytest
from opentelemetry.sdk._logs import LoggerProvider
from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter, SimpleLogRecordProcessor
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor

from tests.runtime_support import app as hook
from otel_hooks.capture import CapturePolicy
from otel_hooks.serialization import CallbackLogTimeMixin, get_logging_handler
from otel_hooks.timing import PersistedIdGenerator
from tests import test_release_review as sdk_contracts


runtime = sdk_contracts.runtime


@pytest.fixture
def event_logs(runtime, monkeypatch):
    class Handler(CallbackLogTimeMixin, get_logging_handler()):
        pass

    exporter = InMemoryLogRecordExporter()
    provider = LoggerProvider()
    provider.add_log_record_processor(SimpleLogRecordProcessor(exporter))
    logger = logging.Logger('closed-session-delivery', level=logging.INFO)
    logger.addHandler(Handler(logger_provider=provider))
    monkeypatch.setattr(hook, '_CAPTURE_POLICY', CapturePolicy(mode='full', mask=True, logs_enabled=True))
    monkeypatch.setenv('IDE_OTEL_ENABLE_LOGS', 'true')
    monkeypatch.setattr(hook, '_LOGS_INITIALIZED', True)
    use_log_handler(hook, logger, provider)
    yield exporter
    provider.shutdown()


def _accepted_root(runtime, monkeypatch):
    tracer, exporter, send, _ = runtime
    monkeypatch.setattr(hook, '_detect_ide', lambda data: 'gemini')
    send('SessionStart', 10)
    send('BeforeAgent', 20)
    send('AfterAgent', 30)
    send('SessionEnd', 40)
    roots = sdk_contracts.by_role(exporter, 'session')
    assert len(roots) == 1
    assert hook._load_session_context('s') is None
    context = hook._load_closed_session('s', 'gemini')
    assert context['session_span_id'] == f'{roots[0].context.span_id:016x}'
    return tracer, exporter, context, roots[0]


def _queue(context, provider, name, timestamp):
    directory = Path(hook._SESSION_DIR).parent / 'closed-events'
    before = set(directory.glob('*.json'))
    data = {'session_id': context['session_id'], '_hook_event_time_ns': timestamp,
            '_hook_observed_time_ns': timestamp + 1, '_hook_event_id': name}
    hook._queue_closed_session_observation(context['session_id'], provider, context, 'SessionEnd', data)
    path, = set(directory.glob('*.json')) - before
    record = json.loads(path.read_text())
    target = directory / (name + '.json')
    path.rename(target)
    return target, record


def _assert_delivered(exporter, root, record):
    callbacks = [span for span in sdk_contracts.by_role(exporter, 'callback')
                 if span.attributes['o11y.client.hook.event_id'] == record['data']['_hook_event_id']]
    assert len(callbacks) == 1
    callback = callbacks[0]
    assert callback.context.trace_id == root.context.trace_id
    assert callback.context.span_id == int(record['span_id'], 16)
    assert callback.parent.span_id == root.context.span_id
    assert (callback.start_time, callback.end_time) == (record['timestamp_ns'], record['timestamp_ns'])
    assert len(sdk_contracts.by_role(exporter, 'session')) == 1
    assert hook._load_session_context('s') is None


def test_foreign_provider_backlog_cannot_starve_accepted_root_callback(runtime, monkeypatch):
    tracer, exporter, context, root = _accepted_root(runtime, monkeypatch)
    foreign = {**context, 'ide': 'claude', 'session_id': 'foreign-session',
               'session_span_id': '1' * 16, 'trace_id': '2' * 32}
    retained = {}
    for index in range(16):
        path, _ = _queue(foreign, 'claude', f'000-foreign-{index:02}', 50 + index)
        retained[path] = path.read_bytes()
    target, record = _queue(context, 'gemini', 'zzz-current-provider', 100)

    hook._drain_closed_session_observations(tracer, 'gemini')

    assert not target.exists()
    assert all(path.read_bytes() == original for path, original in retained.items())
    _assert_delivered(exporter, root, record)


@pytest.mark.parametrize('invalid', ['{', '[]', '{"ide":"gemini"}'])
def test_invalid_queue_record_cannot_block_valid_callback(runtime, monkeypatch, invalid):
    tracer, exporter, context, root = _accepted_root(runtime, monkeypatch)
    target, record = _queue(context, 'gemini', 'zzz-valid', 100)
    invalid_path = target.parent / '000-invalid.json'
    invalid_path.write_text(invalid)

    hook._drain_closed_session_observations(tracer, 'gemini')

    assert not target.exists()
    assert not invalid_path.exists()
    assert any(path.is_file() and path.read_bytes() == invalid.encode()
               for path in invalid_path.parent.glob('000-invalid*'))
    _assert_delivered(exporter, root, record)


def test_late_callback_retried_by_another_session_reaches_its_own_file(runtime, monkeypatch):
    _, exporter, context, root = _accepted_root(runtime, monkeypatch)
    target, record = _queue(context, 'gemini', 'late-from-earlier-session', 100)
    monkeypatch.setattr(hook, '_local_spans_enabled', lambda: True)
    monkeypatch.setattr(hook, '_FILE_EXPORTER_PATHS', set())
    provider = TracerProvider(id_generator=PersistedIdGenerator())
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    use_trace_provider(hook, provider)
    use_tracer(hook, provider.get_tracer('closed-session-file-delivery'))
    monkeypatch.setattr(hook.trace, 'get_tracer_provider', lambda: provider)
    current_path = Path(hook._local_span_path('another-session'))
    hook._enable_file_exporter(str(current_path), expected_session_key='another-session')
    try:
        hook._drain_closed_session_observations(provider.get_tracer('closed-session-file-delivery'), 'gemini')
    finally:
        provider.shutdown()

    assert not target.exists()
    own_path = Path(hook._local_span_path(context['session_id']))
    rows = [json.loads(line) for line in own_path.read_text().splitlines()]
    assert len(rows) == 1
    assert rows[0]['span_id'] == record['span_id']
    assert rows[0]['parent_span_id'] == f'{root.context.span_id:016x}'
    assert rows[0]['trace_id'] == f'{root.context.trace_id:032x}'
    assert rows[0]['attributes']['o11y.client.session_id'] == context['session_id']
    assert current_path.read_text() == ''
    _assert_delivered(exporter, root, record)


@pytest.mark.parametrize('batch', [True, False])
def test_deferred_callback_append_after_root_snapshot_survives_ack(runtime, event_logs, monkeypatch, batch):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    _, exporter, _, directory = runtime
    monkeypatch.setattr(hook, '_detect_ide', lambda data: 'gemini')
    monkeypatch.setattr(hook, '_batch_enabled', lambda: batch)
    inputs = threading.local()
    monkeypatch.setattr(hook, '_load_input', lambda: inputs.payload)

    def observe(event, timestamp, **fields):
        inputs.payload = {'session_id': 's', 'hook_event_name': event, 'timestamp_ns': timestamp,
                          'event_id': f'{event}:{timestamp}', **fields}
        return hook.main()

    assert observe('SessionStart', 10) == 0
    assert observe('BeforeAgent', 20) == 0
    assert observe('AfterAgent', 30) == 0
    set_trace_delivery(monkeypatch, hook, lambda **kwargs: False)
    assert observe('SessionEnd', 40) == 0
    original = sdk_contracts.by_role(exporter, 'session')[-1]
    set_trace_delivery(monkeypatch, hook, lambda **kwargs: True)

    before_append = threading.Event()
    snapshot_frozen = threading.Event()
    append_complete = threading.Event()
    buffer_name = '_buffer_session_event' if batch else '_prepare_streaming_session_event'
    real_buffer = getattr(hook, buffer_name)
    real_flush = hook._flush_session

    def pause_before_append(session_key, event, data, ide, **kwargs):
        if event == 'Notification':
            # main() has already incremented its observation revision. Delay
            # the actual journal append until a root snapshot includes that
            # revision but still lacks this callback.
            before_append.set()
            assert snapshot_frozen.wait(timeout=5)
            result = real_buffer(session_key, event, data, ide, **kwargs)
            append_complete.set()
            return result
        return real_buffer(session_key, event, data, ide, **kwargs)

    def pause_after_snapshot(*args, **kwargs):
        snapshot_frozen.set()
        assert append_complete.wait(timeout=5)
        return real_flush(*args, **kwargs)

    monkeypatch.setattr(hook, buffer_name, pause_before_append)
    monkeypatch.setattr(hook, '_flush_session', pause_after_snapshot)
    with ThreadPoolExecutor(max_workers=2) as pool:
        late = pool.submit(observe, 'Notification', 50, message='API_KEY=deferred-value notification')
        assert before_append.wait(timeout=5)
        root_retry = pool.submit(observe, 'SessionEnd', 60)
        assert root_retry.result(timeout=10) == 0
        assert late.result(timeout=10) == 0

    # The accepted snapshot did not contain the late callback. Its journal and
    # immutable retry identity must survive until another attempt can emit it.
    assert hook._load_session_context('s') is not None
    pending = next(entry for entry in hook._load_batch_events('s_session') if entry['event'] == 'Notification')
    assert pending['data']['_hook_event_id'] == 'Notification:50'
    assert not [span for span in sdk_contracts.by_role(exporter, 'callback')
                if span.name.endswith('.Notification')]
    monkeypatch.setattr(hook, '_flush_session', real_flush)
    monkeypatch.setattr(hook, buffer_name, real_buffer)
    assert observe('SessionEnd', 70) == 0

    callbacks = [span for span in sdk_contracts.by_role(exporter, 'callback')
                 if span.name.endswith('.Notification')]
    assert len(callbacks) == 1
    callback = callbacks[0]
    assert callback.context.span_id == int(pending['span_id'], 16)
    assert callback.context.trace_id == original.context.trace_id
    assert callback.parent.span_id == original.context.span_id
    assert (callback.start_time, callback.end_time) == (50, 50)
    assert callback.attributes['o11y.client.hook.event_id'] == 'Notification:50'
    roots = sdk_contracts.by_role(exporter, 'session')
    assert all(span.context == original.context for span in roots)
    assert {(span.start_time, span.end_time) for span in roots} == {(10, 40)}
    records = [item.log_record for item in event_logs.get_finished_logs()
               if item.log_record.attributes.get('o11y.client.hook.event_id') == 'Notification:50']
    assert len(records) == 1
    assert records[0].trace_id == callback.context.trace_id
    assert records[0].span_id == callback.context.span_id
    assert records[0].timestamp == 50
    assert records[0].observed_timestamp == pending['data']['_hook_observed_time_ns']
    assert 'deferred-value' not in repr(records[0].body)
    assert hook._load_session_context('s') is None
    assert not list(Path(hook._BATCH_DIR).glob('*.json*'))
    assert all('deferred-value' not in path.read_text() for path in directory.rglob('*.json*'))


@pytest.mark.parametrize('batch', [True, False])
@pytest.mark.parametrize('event', ['Notification', 'Stop', 'SessionStart'])
@pytest.mark.parametrize('successor', [False, True])
@pytest.mark.parametrize('pause_phase', ['append', 'resume'])
def test_delayed_callback_after_root_ack_keeps_its_original_owner(
    runtime, event_logs, monkeypatch, batch, event, successor, pause_phase,
):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    _, exporter, _, directory = runtime
    monkeypatch.setattr(hook, '_detect_ide', lambda data: 'gemini')
    monkeypatch.setattr(hook, '_batch_enabled', lambda: batch)
    inputs = threading.local()
    monkeypatch.setattr(hook, '_load_input', lambda: inputs.payload)

    def observe(name, timestamp, **fields):
        inputs.payload = {'session_id': 's', 'hook_event_name': name, 'timestamp_ns': timestamp,
                          'event_id': f'{name}:{timestamp}', **fields}
        return hook.main()

    if event != 'SessionStart':
        assert observe('SessionStart', 10) == 0
    assert observe('BeforeAgent', 20) == 0
    assert observe('AfterAgent', 30) == 0
    owner = hook._load_session_context('s')
    before_append, release_append = threading.Event(), threading.Event()
    if pause_phase == 'resume':
        method = '_resume_session_context'
    elif event == 'SessionStart':
        method = '_observe_session_start'
    elif batch:
        method = '_buffer_generation_end' if event == 'Stop' else '_buffer_session_event'
    else:
        method = '_prepare_streaming_session_event'
    original = getattr(hook, method)
    timestamp = 10 if event == 'SessionStart' else 35

    def pause_before_append(*args, **kwargs):
        data = args[1] if method in {'_observe_session_start', '_resume_session_context'} else args[2]
        if data['_hook_event_time_ns'] == timestamp:
            before_append.set()
            assert release_append.wait(timeout=5)
        return original(*args, **kwargs)

    monkeypatch.setattr(hook, method, pause_before_append)
    with ThreadPoolExecutor(max_workers=1) as pool:
        late = pool.submit(observe, event, timestamp, message='API_KEY=late-fake-value', model='old-model')
        try:
            assert before_append.wait(timeout=5)
            assert observe('SessionEnd', 40) == 0
            assert hook._load_session_context('s') is None
            if successor:
                assert observe('SessionStart', 60) == 0
                assert observe('BeforeAgent', 70, model='successor-model') == 0
                fresh = hook._load_session_context('s')
        finally:
            release_append.set()
        assert late.result(timeout=10) == 0

    callbacks = [span for span in sdk_contracts.by_role(exporter, 'callback')
                 if span.attributes['o11y.client.hook.event_id'] == f'{event}:{timestamp}']
    assert len(callbacks) == 1
    callback = callbacks[0]
    assert callback.context.trace_id == int(owner['trace_id'], 16)
    assert callback.parent.span_id == int(owner['session_span_id'], 16)
    assert (callback.start_time, callback.end_time) == (timestamp, timestamp)
    roots = sdk_contracts.by_role(exporter, 'session')
    assert len(roots) == 1
    assert roots[0].context.span_id == int(owner['session_span_id'], 16)
    assert roots[0].end_time == 40
    records = [item.log_record for item in event_logs.get_finished_logs()
               if item.log_record.attributes.get('o11y.client.hook.event_id') == f'{event}:{timestamp}']
    assert len(records) == 1
    assert (records[0].trace_id, records[0].span_id) == (callback.context.trace_id, callback.context.span_id)
    assert records[0].timestamp == timestamp
    assert 'late-fake-value' not in repr(records[0].body)
    if successor:
        assert hook._load_session_context('s') == fresh
        assert fresh['session_span_id'] != owner['session_span_id']
    else:
        assert hook._load_session_context('s') is None
    assert not list((directory / 'closed-events').glob('*.json'))
    assert all('late-fake-value' not in path.read_text() for path in directory.rglob('*.json*'))


@pytest.mark.parametrize('batch', [True, False])
def test_first_session_start_journal_fences_ack_before_main_revision(runtime, monkeypatch, batch):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    _, exporter, send, _ = runtime
    monkeypatch.setattr(hook, '_detect_ide', lambda data: 'gemini')
    monkeypatch.setattr(hook, '_batch_enabled', lambda: batch)
    send('BeforeAgent', 20)
    send('AfterAgent', 30)
    inputs = threading.local()
    monkeypatch.setattr(hook, '_load_input', lambda: inputs.payload)
    before_append, snapshot_frozen = threading.Event(), threading.Event()
    start_journaled, root_acknowledged = threading.Event(), threading.Event()
    observe_start, flush = hook._observe_session_start, hook._flush_session

    def pause_start(*args, **kwargs):
        before_append.set()
        assert snapshot_frozen.wait(timeout=5)
        result = observe_start(*args, **kwargs)
        start_journaled.set()
        # Keep main()'s later revision increment from masking a missing atomic
        # journal fence while the earlier root export is being acknowledged.
        assert root_acknowledged.wait(timeout=5)
        return result

    def pause_snapshot(*args, **kwargs):
        snapshot_frozen.set()
        assert start_journaled.wait(timeout=5)
        return flush(*args, **kwargs)

    monkeypatch.setattr(hook, '_observe_session_start', pause_start)
    monkeypatch.setattr(hook, '_flush_session', pause_snapshot)

    def observe(event, timestamp):
        inputs.payload = {'session_id': 's', 'hook_event_name': event, 'timestamp_ns': timestamp,
                          'event_id': f'{event}:{timestamp}'}
        return hook.main()

    with ThreadPoolExecutor(max_workers=2) as pool:
        start = pool.submit(observe, 'SessionStart', 10)
        try:
            assert before_append.wait(timeout=5)
            end = pool.submit(observe, 'SessionEnd', 40)
            assert end.result(timeout=10) == 0
            assert hook._load_session_context('s') is not None
        finally:
            root_acknowledged.set()
        assert start.result(timeout=10) == 0

    monkeypatch.setattr(hook, '_flush_session', flush)
    assert observe('SessionEnd', 50) == 0
    starts = [span for span in sdk_contracts.by_role(exporter, 'callback')
              if span.name.endswith('.SessionStart')]
    roots = sdk_contracts.by_role(exporter, 'session')
    assert len(starts) == 1
    assert (starts[0].start_time, starts[0].end_time) == (10, 10)
    assert len({(span.context.trace_id, span.context.span_id) for span in roots}) == 1
    assert {(span.start_time, span.end_time) for span in roots} == {(20, 40)}
    assert starts[0].context.trace_id == roots[0].context.trace_id
    assert starts[0].parent.span_id == roots[0].context.span_id
    assert hook._load_session_context('s') is None
