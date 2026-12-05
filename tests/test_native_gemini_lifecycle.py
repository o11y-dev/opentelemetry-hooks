"""SDK regressions for Gemini invocation correlation and session closure."""
from tests.runtime_support import use_log_handler
from tests.runtime_support import set_trace_delivery
import pytest

from tests.runtime_support import app as hook
from tests.test_release_review import by_role, runtime as sdk_runtime

runtime = sdk_runtime


@pytest.mark.parametrize('batch_on_stop', [True, False])
def test_idless_gemini_agent_tool_ends_at_its_observed_terminal(runtime, monkeypatch, batch_on_stop):
    _, exporter, send, _ = runtime
    monkeypatch.setattr(hook, '_detect_ide', lambda data: 'gemini')
    monkeypatch.setattr(hook, '_batch_enabled', lambda: batch_on_stop)
    send('SessionStart', 1)
    send('BeforeAgent', 2, prompt='Run the bounded agent task')
    send('BeforeTool', 3, tool_name='invoke_agent', tool_input={'agent_name': 'canary', 'prompt': 'Run printf'})
    send('BeforeModel', 4)
    send('AfterModel', 5)
    send('BeforeTool', 6, tool_name='run_shell_command', tool_input={'command': 'printf native-canary'})
    send('AfterTool', 7, tool_name='run_shell_command', tool_input={'command': 'printf native-canary'},
         tool_response={'llmContent': 'native-canary'})
    send('BeforeTool', 8, tool_name='complete_task', tool_input={'result': 'DONE'})
    send('AfterTool', 9, tool_name='complete_task', tool_input={'result': 'DONE'},
         tool_response={'llmContent': 'Result submitted and task completed.'})
    send('AfterTool', 10, tool_name='invoke_agent', tool_input={'agent_name': 'canary', 'prompt': 'Run printf'},
         tool_response={'llmContent': "Subagent 'canary' finished. Termination Reason: GOAL. Result: DONE"})
    send('AfterAgent', 11, prompt_response='DONE')
    send('SessionEnd', 12)

    tools = {span.attributes['gen_ai.tool.name']: span for span in by_role(exporter, 'tool')}
    assert {'invoke_agent', 'run_shell_command', 'complete_task'} <= tools.keys()
    assert (tools['invoke_agent'].start_time, tools['invoke_agent'].end_time) == (3, 10)
    assert (tools['run_shell_command'].start_time, tools['run_shell_command'].end_time) == (6, 7)
    assert (tools['complete_task'].start_time, tools['complete_task'].end_time) == (8, 9)
    assert all(span.attributes['o11y.client.name'] == 'gemini' for span in tools.values())


@pytest.mark.parametrize('mode', ['metadata_only', 'full'])
def test_idless_gemini_matching_uses_original_inputs_under_masking(runtime, monkeypatch, mode):
    from otel_hooks.capture import CapturePolicy

    _, exporter, send, _ = runtime
    monkeypatch.setattr(hook, '_detect_ide', lambda data: 'gemini')
    monkeypatch.setattr(hook, '_CAPTURE_POLICY', CapturePolicy(mode=mode, mask=True))
    first = {'command': 'API_KEY=first-fake printf ok'}
    second = {'command': 'API_KEY=second-fake printf ok'}
    send('BeforeAgent', 1)
    send('BeforeTool', 3, tool_name='run_shell_command', tool_input=first)
    send('BeforeTool', 5, tool_name='run_shell_command', tool_input=second)
    send('AfterTool', 7, tool_name='run_shell_command', tool_input=second, tool_response={'llmContent': 'ok'})
    send('AfterTool', 9, tool_name='run_shell_command', tool_input=first, tool_response={'llmContent': 'ok'})
    send('AfterAgent', 11)
    send('SessionEnd', 12)

    tools = sorted(by_role(exporter, 'tool'), key=lambda span: span.start_time)
    assert [(span.start_time, span.end_time) for span in tools] == [(3, 9), (5, 7)]
    assert len({span.attributes['gen_ai.tool.call.id'] for span in tools}) == 2
    exported = repr([dict(span.attributes) for span in exporter.get_finished_spans()])
    assert 'first-fake' not in exported and 'second-fake' not in exported


@pytest.mark.parametrize('batch_on_stop', [True, False])
def test_idless_gemini_ambiguous_terminals_do_not_claim_an_invocation(runtime, monkeypatch, batch_on_stop):
    _, exporter, send, _ = runtime
    monkeypatch.setattr(hook, '_detect_ide', lambda data: 'gemini')
    monkeypatch.setattr(hook, '_batch_enabled', lambda: batch_on_stop)
    arguments = {'command': 'printf identical'}
    send('BeforeAgent', 1)
    send('BeforeTool', 3, tool_name='run_shell_command', tool_input=arguments)
    send('BeforeTool', 4, tool_name='run_shell_command', tool_input=arguments)
    send('AfterTool', 6, tool_name='run_shell_command', tool_input=arguments)
    send('AfterAgent', 8)
    send('SessionEnd', 9)

    terminals = [span for span in by_role(exporter, 'callback') if span.name.endswith('.PostToolUse')]
    assert len(terminals) == 1
    assert 'gen_ai.tool.call.id' not in terminals[0].attributes


def test_idless_gemini_terminal_does_not_consume_a_different_provider_callback(runtime, monkeypatch):
    _, exporter, send, _ = runtime
    provider = {'name': 'gemini'}
    monkeypatch.setattr(hook, '_detect_ide', lambda data: provider['name'])
    arguments = {'command': 'printf provider'}
    send('BeforeAgent', 1)
    send('BeforeTool', 3, tool_name='run_shell_command', tool_input=arguments)
    provider['name'] = 'claude'
    send('PostToolUse', 5, tool_name='run_shell_command', tool_input=arguments)
    provider['name'] = 'gemini'
    send('AfterTool', 7, tool_name='run_shell_command', tool_input=arguments)
    send('AfterAgent', 9)
    send('SessionEnd', 10)

    tools = by_role(exporter, 'tool')
    assert len(tools) == 1
    assert (tools[0].start_time, tools[0].end_time) == (3, 7)
    foreign = next(span for span in by_role(exporter, 'callback')
                   if span.name.endswith('.PostToolUse') and span.start_time == 5)
    assert 'gen_ai.tool.call.id' not in foreign.attributes


@pytest.mark.parametrize('batch_on_stop', [True, False])
def test_idless_gemini_matching_preserves_explicit_native_id_precedence(runtime, monkeypatch, batch_on_stop):
    _, exporter, send, _ = runtime
    monkeypatch.setattr(hook, '_detect_ide', lambda data: 'gemini')
    monkeypatch.setattr(hook, '_batch_enabled', lambda: batch_on_stop)
    arguments = {'command': 'printf shared'}
    send('BeforeAgent', 1)
    send('BeforeTool', 3, tool_name='run_shell_command', tool_input=arguments)
    send('BeforeTool', 5, tool_name='run_shell_command', tool_input=arguments, tool_use_id='native-tool')
    send('AfterTool', 7, tool_name='run_shell_command', tool_input={'command': 'native updated'},
         tool_use_id='native-tool')
    send('AfterTool', 9, tool_name='run_shell_command', tool_input=arguments)
    send('AfterAgent', 11)
    send('SessionEnd', 12)

    tools = sorted(by_role(exporter, 'tool'), key=lambda span: span.start_time)
    assert [(span.start_time, span.end_time) for span in tools] == [(3, 9), (5, 7)]
    assert tools[1].attributes['gen_ai.tool.call.id'] == 'native-tool'
    assert tools[0].attributes['gen_ai.tool.call.id'] != 'native-tool'


@pytest.mark.parametrize('batch_on_stop', [True, False])
def test_idless_gemini_invocation_identity_survives_export_retry(runtime, monkeypatch, batch_on_stop):
    _, exporter, send, _ = runtime
    monkeypatch.setattr(hook, '_detect_ide', lambda data: 'gemini')
    monkeypatch.setattr(hook, '_batch_enabled', lambda: batch_on_stop)
    arguments = {'command': 'printf retry'}
    send('BeforeAgent', 1)
    send('BeforeTool', 3, tool_name='run_shell_command', tool_input=arguments)
    send('BeforeModel', 5)
    set_trace_delivery(monkeypatch, hook, lambda **kwargs: False)
    send('AfterTool', 9, tool_name='run_shell_command', tool_input=arguments)
    send('AfterAgent', 11)
    before_exports = by_role(exporter, 'tool')
    before = before_exports[-1]
    set_trace_delivery(monkeypatch, hook, lambda **kwargs: True)
    send('SessionEnd', 12)
    after_exports = by_role(exporter, 'tool')
    assert len(after_exports) > len(before_exports)
    after = after_exports[-1]

    assert before.context == after.context
    assert (before.start_time, before.end_time) == (after.start_time, after.end_time) == (3, 9)
    assert before.attributes['gen_ai.tool.call.id'] == after.attributes['gen_ai.tool.call.id']


@pytest.fixture
def native_gemini_logs(runtime, monkeypatch):
    import logging
    from opentelemetry.sdk._logs import LoggerProvider
    from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter, SimpleLogRecordProcessor
    from otel_hooks.capture import CapturePolicy
    from otel_hooks.serialization import CallbackLogTimeMixin, get_logging_handler

    class Handler(CallbackLogTimeMixin, get_logging_handler()):
        pass

    exporter = InMemoryLogRecordExporter()
    provider = LoggerProvider()
    provider.add_log_record_processor(SimpleLogRecordProcessor(exporter))
    logger = logging.Logger('native-gemini-lifecycle', level=logging.INFO)
    logger.addHandler(Handler(logger_provider=provider))
    monkeypatch.setattr(hook, '_CAPTURE_POLICY', CapturePolicy(mode='full', mask=True, logs_enabled=True))
    monkeypatch.setenv('IDE_OTEL_ENABLE_LOGS', 'true')
    monkeypatch.setattr(hook, '_LOGS_INITIALIZED', True)
    use_log_handler(hook, logger, provider)
    yield exporter
    provider.shutdown()


def _gemini_end_callbacks(exporter):
    return [span for span in by_role(exporter, 'callback') if span.name.endswith('.SessionEnd')]


def _gemini_end_logs(exporter):
    return [item.log_record for item in exporter.get_finished_logs()
            if item.log_record.attributes.get('o11y.client.hook.event') == 'SessionEnd']


def _assert_no_pending_session(root):
    assert not hook._load_session_context('s')
    batches = root / '_BATCH_DIR'
    assert not list(batches.glob('*.jsonl'))
    assert not list(batches.glob('*.identity.json'))
    assert not list(batches.glob('*.session-export.json'))
    assert not list((root / 'closed-events').glob('*.json'))


@pytest.mark.parametrize('batch_on_stop', [True, False])
@pytest.mark.parametrize('ends', [(40, 50, 60), (40, 60, 50)])
def test_repeated_native_gemini_ends_retain_observations_in_one_closed_trace(
    runtime, native_gemini_logs, monkeypatch, batch_on_stop, ends,
):
    _, exporter, send, root = runtime
    monkeypatch.setattr(hook, '_detect_ide', lambda data: 'gemini')
    monkeypatch.setattr(hook, '_batch_enabled', lambda: batch_on_stop)
    send('SessionStart', 10, event_id=None)
    send('BeforeAgent', 20, event_id=None, prompt='bounded lifecycle fixture')
    send('AfterAgent', 30, event_id=None, prompt_response='DONE')
    for timestamp in ends:
        send('SessionEnd', timestamp, event_id=None, reason='exit')

    sessions = by_role(exporter, 'session')
    assert len(sessions) == 1
    assert (sessions[0].start_time, sessions[0].end_time) == (10, 40)
    callbacks = _gemini_end_callbacks(exporter)
    assert sorted(span.start_time for span in callbacks) == [40, 50, 60]
    assert len({span.context.span_id for span in callbacks}) == 3
    event_ids = {span.attributes['o11y.client.hook.event_id'] for span in callbacks}
    assert len(event_ids) == 3
    assert {span.context.trace_id for span in callbacks} == {sessions[0].context.trace_id}
    logs = _gemini_end_logs(native_gemini_logs)
    assert len(logs) == 3
    assert {record.body['timestamp_ns'] for record in logs} == {40, 50, 60}
    assert {record.attributes['o11y.client.hook.event_id'] for record in logs} == event_ids
    assert {(record.trace_id, record.span_id) for record in logs} == {
        (span.context.trace_id, span.context.span_id) for span in callbacks
    }
    _assert_no_pending_session(root)


@pytest.mark.parametrize('batch_on_stop', [True, False])
def test_gemini_failed_root_replay_does_not_replace_later_end_observations(
    runtime, native_gemini_logs, monkeypatch, batch_on_stop,
):
    _, exporter, send, root = runtime
    monkeypatch.setattr(hook, '_detect_ide', lambda data: 'gemini')
    monkeypatch.setattr(hook, '_batch_enabled', lambda: batch_on_stop)
    send('SessionStart', 10, event_id=None)
    send('BeforeAgent', 20, event_id=None)
    send('AfterAgent', 30, event_id=None)
    set_trace_delivery(monkeypatch, hook, lambda **kwargs: False)
    send('SessionEnd', 40, event_id=None, reason='exit')
    first = by_role(exporter, 'session')[-1]
    first_export_count = len(by_role(exporter, 'session'))
    set_trace_delivery(monkeypatch, hook, lambda **kwargs: True)
    send('SessionEnd', 50, event_id=None, reason='exit')
    send('SessionEnd', 60, event_id=None, reason='exit')

    sessions = by_role(exporter, 'session')
    assert len(sessions) > first_export_count
    assert all(span.context == first.context for span in sessions)
    assert {(span.start_time, span.end_time) for span in sessions} == {(10, 40)}
    callbacks = _gemini_end_callbacks(exporter)
    assert {span.start_time for span in callbacks} == {40, 50, 60}
    assert len({span.attributes['o11y.client.hook.event_id'] for span in callbacks}) == 3
    logs = _gemini_end_logs(native_gemini_logs)
    assert {record.body['timestamp_ns'] for record in logs} == {40, 50, 60}
    assert {record.trace_id for record in logs} == {first.context.trace_id}
    _assert_no_pending_session(root)


@pytest.mark.parametrize('opener', ['SessionStart', 'BeforeAgent'])
@pytest.mark.parametrize('batch_on_stop', [True, False])
def test_gemini_observed_start_or_prompt_reopens_a_completed_session(
    runtime, native_gemini_logs, monkeypatch, opener, batch_on_stop,
):
    _, exporter, send, root = runtime
    monkeypatch.setattr(hook, '_detect_ide', lambda data: 'gemini')
    monkeypatch.setattr(hook, '_batch_enabled', lambda: batch_on_stop)
    send('SessionStart', 10, event_id=None)
    send('BeforeAgent', 20, event_id=None)
    send('AfterAgent', 30, event_id=None)
    send('SessionEnd', 40, event_id=None)
    send(opener, 100, event_id=None, prompt='new execution')
    if opener == 'SessionStart':
        send('BeforeAgent', 110, event_id=None)
    send('AfterAgent', 120, event_id=None)
    send('SessionEnd', 130, event_id=None)

    sessions = by_role(exporter, 'session')
    assert len(sessions) == 2
    assert sessions[0].context.trace_id != sessions[1].context.trace_id
    assert [(span.start_time, span.end_time) for span in sessions] == [(10, 40), (100, 130)]
    assert len(_gemini_end_logs(native_gemini_logs)) == 2
    _assert_no_pending_session(root)


def _assert_stable_logical_span(spans):
    assert spans
    first = spans[0]
    for span in spans:
        assert span.context == first.context
        assert span.parent == first.parent
        assert (span.start_time, span.end_time) == (first.start_time, first.end_time)
        assert dict(span.attributes) == dict(first.attributes)
    return first


def test_concurrent_native_gemini_ends_preserve_both_observations_without_new_roots(
    runtime, native_gemini_logs, monkeypatch,
):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    _, exporter, send, root = runtime
    monkeypatch.setattr(hook, '_detect_ide', lambda data: 'gemini')
    send('SessionStart', 10, event_id=None)
    send('BeforeAgent', 20, event_id=None)
    send('AfterAgent', 30, event_id=None)
    inputs = threading.local()
    barrier = threading.Barrier(2)
    monkeypatch.setattr(hook, '_load_input', lambda: inputs.payload)

    def observe_end(timestamp):
        inputs.payload = {'session_id': 's', 'hook_event_name': 'SessionEnd',
                          'timestamp_ns': timestamp, 'reason': 'exit'}
        barrier.wait(timeout=5)
        return hook.main()

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = [pool.submit(observe_end, timestamp) for timestamp in (40, 50)]
        assert [outcome.result(timeout=10) for outcome in outcomes] == [0, 0]
    sessions = by_role(exporter, 'session')
    # A journal append during export can require another delivery attempt of the
    # same committed root and callbacks. Their identities and facts stay frozen.
    session = _assert_stable_logical_span(sessions)
    callbacks = _gemini_end_callbacks(exporter)
    grouped = {}
    for span in callbacks:
        grouped.setdefault((span.context.trace_id, span.context.span_id), []).append(span)
    assert len(grouped) == 2
    for attempts in grouped.values():
        _assert_stable_logical_span(attempts)
    assert {span.start_time for span in callbacks} == {40, 50}
    assert {span.context.trace_id for span in callbacks} == {session.context.trace_id}
    event_ids = {span.attributes['o11y.client.hook.event_id'] for span in callbacks}
    assert len(event_ids) == 2
    assert len({(span.attributes['o11y.client.hook.event_id'], span.start_time) for span in callbacks}) == 2
    logs = _gemini_end_logs(native_gemini_logs)
    assert {record.attributes['o11y.client.hook.event_id'] for record in logs} == event_ids
    assert {(record.trace_id, record.span_id) for record in logs} == set(grouped)
    for identity, attempts in grouped.items():
        matching = [record for record in logs if (record.trace_id, record.span_id) == identity]
        first = matching[0]
        assert first.attributes['o11y.client.hook.event_id'] == attempts[0].attributes['o11y.client.hook.event_id']
        assert first.body['timestamp_ns'] == attempts[0].start_time
        for record in matching:
            assert (record.timestamp, record.observed_timestamp) == (first.timestamp, first.observed_timestamp)
            assert record.body == first.body
            assert dict(record.attributes) == dict(first.attributes)
    _assert_no_pending_session(root)


@pytest.mark.parametrize('batch_on_stop', [True, False])
def test_gemini_end_appended_after_root_snapshot_survives_earlier_acknowledgement(
    runtime, native_gemini_logs, monkeypatch, batch_on_stop,
):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    _, exporter, send, root = runtime
    monkeypatch.setattr(hook, '_detect_ide', lambda data: 'gemini')
    monkeypatch.setattr(hook, '_batch_enabled', lambda: batch_on_stop)
    send('SessionStart', 10, event_id=None)
    send('BeforeAgent', 20, event_id=None)
    send('AfterAgent', 30, event_id=None)
    inputs = threading.local()
    second_before_journal = threading.Event()
    release_second = threading.Event()
    first_snapshot_frozen = threading.Event()
    second_journaled = threading.Event()
    journal = hook._journal_session_end
    flush_session = hook._flush_session
    monkeypatch.setattr(hook, '_load_input', lambda: inputs.payload)

    def pause_second_journal(session_key, event_name, data, **kwargs):
        if data['_hook_event_time_ns'] == 50:
            second_before_journal.set()
            assert release_second.wait(timeout=5)
            result = journal(session_key, event_name, data, **kwargs)
            second_journaled.set()
            return result
        return journal(session_key, event_name, data, **kwargs)

    def pause_first_export(tracer, session_key, session_ctx, ide, flush=True, *, session_events=None):
        if inputs.payload['timestamp_ns'] == 40:
            assert {entry['timestamp_ns'] for entry in session_events
                    if entry['event'] == 'SessionEnd'} == {40}
            first_snapshot_frozen.set()
            assert second_journaled.wait(timeout=5)
        return flush_session(tracer, session_key, session_ctx, ide, flush=flush,
                             session_events=session_events)

    monkeypatch.setattr(hook, '_journal_session_end', pause_second_journal)
    monkeypatch.setattr(hook, '_flush_session', pause_first_export)

    def observe_end(timestamp):
        inputs.payload = {'session_id': 's', 'hook_event_name': 'SessionEnd',
                          'timestamp_ns': timestamp, 'reason': 'exit'}
        return hook.main()

    with ThreadPoolExecutor(max_workers=2) as pool:
        second = pool.submit(observe_end, 50)
        try:
            assert second_before_journal.wait(timeout=5)
            first = pool.submit(observe_end, 40)
            assert first_snapshot_frozen.wait(timeout=5)
        finally:
            release_second.set()
        assert first.result(timeout=10) == second.result(timeout=10) == 0

    sessions = by_role(exporter, 'session')
    _assert_stable_logical_span(sessions)
    assert {(span.start_time, span.end_time) for span in sessions} == {(10, 40)}
    callbacks = _gemini_end_callbacks(exporter)
    assert {span.start_time for span in callbacks} == {40, 50}
    event_ids = {span.attributes['o11y.client.hook.event_id'] for span in callbacks}
    assert len(event_ids) == 2
    assert {span.context.trace_id for span in callbacks} == {sessions[0].context.trace_id}
    logs = _gemini_end_logs(native_gemini_logs)
    assert {record.body['timestamp_ns'] for record in logs} == {40, 50}
    assert {record.attributes['o11y.client.hook.event_id'] for record in logs} == event_ids
    assert {(record.trace_id, record.span_id) for record in logs} == {
        (span.context.trace_id, span.context.span_id) for span in callbacks
    }
    _assert_no_pending_session(root)


@pytest.mark.parametrize('batch_on_stop', [True, False])
def test_failed_gemini_late_end_replays_exact_observation_without_reexporting_root(
    runtime, native_gemini_logs, monkeypatch, batch_on_stop,
):
    _, exporter, send, root = runtime
    monkeypatch.setattr(hook, '_detect_ide', lambda data: 'gemini')
    monkeypatch.setattr(hook, '_batch_enabled', lambda: batch_on_stop)
    send('SessionStart', 10, event_id=None)
    send('BeforeAgent', 20, event_id=None)
    send('AfterAgent', 30, event_id=None)
    send('SessionEnd', 40, event_id=None, reason='exit')
    session = by_role(exporter, 'session')[0]
    set_trace_delivery(monkeypatch, hook, lambda **kwargs: False)
    send('SessionEnd', 50, event_id=None, reason='exit', note='API_KEY=late-secret')
    first_exports = [span for span in _gemini_end_callbacks(exporter) if span.start_time == 50]
    assert len(first_exports) == 1
    first_log = next(record for record in _gemini_end_logs(native_gemini_logs)
                     if record.body['timestamp_ns'] == 50)
    assert all('late-secret' not in path.read_text() for path in root.rglob('*.json*'))
    set_trace_delivery(monkeypatch, hook, lambda **kwargs: True)
    send('SessionEnd', 60, event_id=None, reason='exit')

    replayed = [span for span in _gemini_end_callbacks(exporter) if span.start_time == 50]
    assert len(replayed) > len(first_exports)
    assert all(span.context == first_exports[0].context for span in replayed)
    assert all((span.start_time, span.end_time) == (50, 50) for span in replayed)
    logs = [record for record in _gemini_end_logs(native_gemini_logs)
            if record.body['timestamp_ns'] == 50]
    assert len(logs) > 1
    assert {(record.timestamp, record.observed_timestamp) for record in logs} == {
        (first_log.timestamp, first_log.observed_timestamp)
    }
    assert all(record.trace_id == session.context.trace_id and 'late-secret' not in repr(record.body)
               for record in logs)
    prior_replay_count = len(replayed)
    send('SessionEnd', 70, event_id=None, reason='exit')
    assert len([span for span in _gemini_end_callbacks(exporter) if span.start_time == 50]) == prior_replay_count
    assert len(by_role(exporter, 'session')) == 1
    assert {span.start_time for span in _gemini_end_callbacks(exporter)} == {40, 50, 60, 70}
    _assert_no_pending_session(root)
