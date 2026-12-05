"""Real SDK regressions from the final 0.16.0 release review."""
from tests.runtime_support import use_tracer
from tests.runtime_support import use_log_handler
from tests.runtime_support import set_trace_delivery, use_trace_provider
import hashlib
import json
import os
from unittest.mock import patch

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from tests.runtime_support import app as hook
from otel_hooks.capture import CapturePolicy, bound_runtime_payload
from otel_hooks.semconv import completed_data
from otel_hooks.timing import PersistedIdGenerator


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    with patch.dict(os.environ, {}, clear=True):
        hook._load_otel_modules()
        for name in ('_SESSION_DIR', '_BATCH_DIR', '_LOCK_DIR', '_LOCAL_SPANS_DIR', '_STATE_DIR'):
            monkeypatch.setattr(hook, name, str(tmp_path / name))
        monkeypatch.setattr(hook, '_CAPTURE_POLICY', CapturePolicy())
        monkeypatch.setattr(hook, '_LOGS_INITIALIZED', False)
        monkeypatch.setattr(hook, '_load_config', lambda: {})
        monkeypatch.setattr(hook, '_apply_config_env', lambda config: None)
        monkeypatch.setattr(hook, '_configure_logging', lambda: None)
        monkeypatch.setattr(hook, '_batch_enabled', lambda: True)
        monkeypatch.setattr(hook, '_detect_ide', lambda data: 'claude')
        monkeypatch.setattr(hook, '_resolve_repository_context', lambda data, **kwargs: {})
        monkeypatch.setattr(hook, '_init_tracing', lambda *args, **kwargs: True)
        monkeypatch.setattr(hook, '_flush_stale_sessions', lambda tracer: None)
        set_trace_delivery(monkeypatch, hook, lambda **kwargs: True)
        exporter = InMemorySpanExporter()
        provider = TracerProvider(id_generator=PersistedIdGenerator())
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        use_trace_provider(hook, provider)
        tracer = provider.get_tracer('release-review')
        use_tracer(hook, tracer)

        def send(event, timestamp, **fields):
            payload = {'session_id': 's', 'hook_event_name': event, 'timestamp_ns': timestamp,
                       'event_id': f'{event}:{timestamp}', **fields}
            monkeypatch.setattr(hook, '_load_input', lambda: payload)
            assert hook.main() == 0

        yield tracer, exporter, send, tmp_path
        provider.shutdown()


def by_role(exporter, role):
    return [span for span in exporter.get_finished_spans() if span.attributes.get('o11y.span.role') == role]


@pytest.mark.parametrize("provider,prompt,terminal", [("claude", "UserPromptSubmit", "Stop"), ("gemini", "BeforeAgent", "AfterAgent")])
@pytest.mark.parametrize("with_prompt", [False, True])
def test_streaming_generation_identity_uses_provider_evidence(runtime, monkeypatch, provider, prompt, terminal, with_prompt):
    _, exporter, send, _ = runtime
    monkeypatch.setattr(hook, '_batch_enabled', lambda: False)
    monkeypatch.setattr(hook, '_detect_ide', lambda data: provider)
    send('SessionStart', 10)
    if with_prompt:
        send(prompt, 20, prompt='synthetic prompt')
    send(terminal, 30)
    generations = by_role(exporter, 'generation')
    assert len(generations) == 1
    generation = generations[0]
    assert generation.attributes['o11y.client.name'] == provider
    assert generation.attributes['o11y.client.generation_id'] == 's_gen_1'
    assert 'o11y.client.agent_engine' not in generation.attributes
    assert 'o11y.client.wrapper' not in generation.attributes


@pytest.mark.parametrize("provider,fields", [
    ("windsurf", {"agent_action_name": "pre_user_prompt", "trajectory_id": "trajectory", "execution_id": "native-generation"}),
    ("claude", {"client": "Claude Code", "generation_id": "native-generation"}),
    ("claude", {"agent_engine": "claude", "generation_id": "native-generation"}),
])
def test_streaming_generation_retains_native_identity_precedence(runtime, monkeypatch, provider, fields):
    _, exporter, send, _ = runtime
    monkeypatch.setattr(hook, '_CAPTURE_POLICY', CapturePolicy(mode='full'))
    monkeypatch.setattr(hook, '_batch_enabled', lambda: False)
    monkeypatch.setattr(hook, '_detect_ide', lambda data: provider)
    send('UserPromptSubmit', 10, **fields)
    send('Stop', 20, **fields)
    generations = by_role(exporter, 'generation')
    assert len(generations) == 1
    assert generations[0].attributes['o11y.client.name'] == provider
    assert 'o11y.client.wrapper' not in generations[0].attributes


def test_streaming_generation_identity_and_key_survive_export_retry(runtime, monkeypatch):
    tracer, exporter, send, _ = runtime
    monkeypatch.setattr(hook, '_batch_enabled', lambda: False)
    send('UserPromptSubmit', 10)
    set_trace_delivery(monkeypatch, hook, lambda **kwargs: False)
    send('Stop', 20)
    before = by_role(exporter, 'generation')[-1]
    queued = hook._load_session_context('s')['stream_outbox']
    generation = next(record for record in queued if record['role'] == 'generation')
    assert generation['generation_key'] == 's_gen_1'
    assert 'generation_id' not in generation['data']
    set_trace_delivery(monkeypatch, hook, lambda **kwargs: True)
    assert hook._emit_streaming_event(tracer, 's', 'Stop', {'_replay_only': True}, 'claude', None)
    after = by_role(exporter, 'generation')[-1]
    assert after.context == before.context
    assert (after.start_time, after.end_time) == (before.start_time, before.end_time)
    assert after.attributes['o11y.client.name'] == 'claude'
    assert after.attributes['o11y.client.generation_id'] == 's_gen_1'
    assert not hook._load_session_context('s')['stream_outbox']


def test_streaming_generation_preserves_native_cursor_wrapper_identity(runtime, monkeypatch):
    _, exporter, send, _ = runtime
    monkeypatch.setattr(hook, '_batch_enabled', lambda: False)
    send('UserPromptSubmit', 10, generation_id='native-cursor-generation')
    send('Stop', 20, generation_id='native-cursor-generation')
    generations = by_role(exporter, 'generation')
    assert len(generations) == 1
    attrs = generations[0].attributes
    assert attrs['o11y.client.name'] == 'cursor'
    assert attrs['o11y.client.wrapper'] == 'claude'
    assert attrs['o11y.client.agent_engine'] == 'cursor'
    assert attrs['o11y.client.generation_id'] == 'native-cursor-generation'


@pytest.mark.parametrize("policy", [
    CapturePolicy(),
    CapturePolicy(mode='selected_content', include=('delta',)),
    CapturePolicy(mode='full', exclude=('transcript_path',)),
    CapturePolicy(mode='full', mask=True),
])
@pytest.mark.parametrize("identity_fields,expected", [
    ({}, 'claude'),
    ({'conversation_id': 'native-cursor-conversation'}, 'cursor'),
    ({'agent_engine': 'gemini'}, 'gemini'),
])
def test_native_claude_message_identity_survives_capture(runtime, monkeypatch, policy, identity_fields, expected):
    _, exporter, send, tmp_path = runtime
    monkeypatch.setattr(hook, '_CAPTURE_POLICY', policy)
    # Native Claude Code 2.1.336 MessageDisplay includes turn_id and a
    # transcript path, but no permission_mode. Removing the path for privacy
    # must not turn the retained turn_id into evidence of a Codex wrapper.
    send('MessageDisplay', 10, transcript_path='/private/claude/session.jsonl',
         cwd='/private/claude/project', prompt_id='prompt', turn_id='turn',
         message_id='message', index=0, final=True, delta='DONE',
         _hook_observed_agent_engine='windsurf', **identity_fields)
    send('Stop', 20)
    send('SessionEnd', 30)
    callbacks = [span for span in by_role(exporter, 'callback')
                 if span.attributes.get('o11y.client.hook_event_name') == 'MessageDisplay'
                 or span.name.endswith('.MessageDisplay')]
    assert len(callbacks) == 1
    attrs = callbacks[0].attributes
    assert attrs['o11y.client.name'] == expected
    if expected == 'claude':
        assert 'o11y.client.wrapper' not in attrs
        assert 'o11y.client.agent_engine' not in attrs
    else:
        assert attrs['o11y.client.wrapper'] == 'claude'
        assert attrs['o11y.client.agent_engine'] == expected
    if policy.mode != 'full' or policy.exclude:
        assert '/private/claude/session.jsonl' not in json.dumps([
            dict(span.attributes) for span in exporter.get_finished_spans()])
        assert all('/private/claude/session.jsonl' not in path.read_text()
                   for path in tmp_path.rglob('*.json'))


def test_native_claude_message_identity_survives_batch_retry(runtime, monkeypatch):
    tracer, exporter, send, _ = runtime
    send('UserPromptSubmit', 5)
    send('MessageDisplay', 10, transcript_path='/private/claude/session.jsonl',
         turn_id='turn', message_id='message', final=True, delta='DONE')
    set_trace_delivery(monkeypatch, hook, lambda **kwargs: False)
    send('Stop', 20)
    before = next(span for span in by_role(exporter, 'callback') if span.name.endswith('.MessageDisplay'))
    queued = next(entry['data'] for entry in hook._load_batch_events('s_gen_1')
                  if entry['event'] == 'MessageDisplay')
    assert queued['_hook_observed_agent_engine'] == 'claude'
    assert 'transcript_path' not in queued
    set_trace_delivery(monkeypatch, hook, lambda **kwargs: True)
    assert hook._flush_generation(tracer, 's_gen_1', hook._load_session_context('s'), 'claude')
    after = [span for span in by_role(exporter, 'callback') if span.name.endswith('.MessageDisplay')][-1]
    assert after.attributes['o11y.client.name'] == 'claude'
    assert after.context == before.context
    assert (after.start_time, after.end_time) == (before.start_time, before.end_time)
    assert not hook._load_batch_events('s_gen_1')


@pytest.mark.parametrize('with_prompt', [False, True])
def test_native_claude_message_identity_survives_streaming_retry(runtime, monkeypatch, with_prompt):
    tracer, exporter, send, _ = runtime
    monkeypatch.setattr(hook, '_batch_enabled', lambda: False)
    if with_prompt:
        send('UserPromptSubmit', 5)
    # A session can attach after prompt submission; MessageDisplay is then
    # the first observed generation callback and contributes a shared turn_id.
    send('MessageDisplay', 10, transcript_path='/private/claude/session.jsonl',
         turn_id='turn', message_id='message', final=True, delta='DONE')
    set_trace_delivery(monkeypatch, hook, lambda **kwargs: False)
    send('Stop', 20)
    before = by_role(exporter, 'generation')[-1]
    assert before.attributes['o11y.client.name'] == 'claude'
    queued = next(record for record in hook._load_session_context('s')['stream_outbox']
                  if record['role'] == 'generation')
    assert queued['data']['_hook_observed_agent_engine'] == 'claude'
    assert 'transcript_path' not in queued['data']
    generation_key = queued['generation_key']
    set_trace_delivery(monkeypatch, hook, lambda **kwargs: True)
    assert hook._emit_streaming_event(tracer, 's', 'Stop', {'_replay_only': True}, 'claude', None)
    after = by_role(exporter, 'generation')[-1]
    assert after.attributes['o11y.client.name'] == 'claude'
    assert after.attributes['o11y.client.generation_id'] == generation_key
    assert after.context == before.context
    assert (after.start_time, after.end_time) == (before.start_time, before.end_time)
    assert not hook._load_session_context('s')['stream_outbox']
    send('SessionEnd', 30)
    assert all(span.attributes['o11y.client.name'] == 'claude' for span in exporter.get_finished_spans())


@pytest.mark.parametrize('masked', [False, True])
def test_native_blocked_command_is_masked_in_nested_sdk_surfaces(runtime, monkeypatch, masked):
    import logging
    from opentelemetry.sdk._logs import LoggerProvider
    from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter, SimpleLogRecordProcessor
    from otel_hooks.serialization import CallbackLogTimeMixin, get_logging_handler

    class Handler(CallbackLogTimeMixin, get_logging_handler()):
        pass

    _, exporter, send, root = runtime
    monkeypatch.setattr(hook, '_CAPTURE_POLICY', CapturePolicy(mode='full', mask=masked, logs_enabled=True))
    monkeypatch.setenv('IDE_OTEL_ENABLE_LOGS', 'true')
    log_exporter = InMemoryLogRecordExporter()
    log_provider = LoggerProvider()
    log_provider.add_log_record_processor(SimpleLogRecordProcessor(log_exporter))
    logger = logging.Logger('native-blocked-command', level=logging.INFO)
    handler = Handler(logger_provider=log_provider)
    logger.addHandler(handler)
    monkeypatch.setattr(hook, '_LOGS_INITIALIZED', True)
    use_log_handler(hook, logger, log_provider)
    secret = 'canary-fake-value'
    command = f'API_KEY={secret} printf "native-canary-ok\\n"'
    response = '<tool_use_error>Blocked: sleep 35 followed by: ' + command + '</tool_use_error>'
    try:
        send('UserPromptSubmit', 5)
        send('PostToolUseFailure', 10, tool_name='Bash', tool_use_id='call', tool_response=response)
        send('PostToolBatch', 15, tool_calls=[{'tool_name': 'Bash', 'tool_use_id': 'call',
                                            'tool_input': {'command': command}, 'tool_response': response}])
        # Buffered state must be safe before any SDK export or later masking.
        persisted = '\n'.join(path.read_text() for path in root.rglob('*.json*'))
        assert (secret not in persisted) is masked
        queued = next(entry['data'] for entry in hook._load_batch_events('s_gen_1')
                      if entry['event'] == 'PostToolUseFailure')
        assert queued['tool_response_length'] == len(response)
        assert queued['tool_response_sha256'] == hashlib.sha256(response.encode()).hexdigest()
        send('Stop', 20)
        send('SessionEnd', 30)
        spans = json.dumps([dict(span.attributes) for span in exporter.get_finished_spans()])
        logs = log_exporter.get_finished_logs()
        assert logs
        bodies = json.dumps([item.log_record.body for item in logs])
        assert (secret not in spans) is masked
        assert (secret not in bodies) is masked
        batch = next(item.log_record for item in logs if item.log_record.body.get('hook_event_name') == 'PostToolBatch')
        assert batch.span_id in {span.context.span_id for span in exporter.get_finished_spans()}
        assert ('[REDACTED]' in batch.body['tool_calls'][0]['tool_response']) is masked
    finally:
        handler.close()
        log_provider.shutdown()


@pytest.mark.parametrize('mode', ['metadata_only', 'full'])
@pytest.mark.parametrize('retry_child', [False, True])
@pytest.mark.parametrize('batch', [False, True])
def test_native_claude_nested_launch_retains_parent_and_generation(runtime, monkeypatch, mode, retry_child, batch):
    tracer, exporter, send, root = runtime
    monkeypatch.setattr(hook, '_batch_enabled', lambda: batch)
    monkeypatch.setattr(hook, '_CAPTURE_POLICY', CapturePolicy(mode=mode, mask=True))
    outer_input = {'subagent_type': 'canary', 'prompt': 'NATIVE_TASK_CONTENT'}
    child_input = {'subagent_type': 'fork', 'prompt': 'NATIVE_TASK_CONTENT'}
    send('UserPromptSubmit', 10)
    send('PreToolUse', 15, tool_name='Agent', tool_use_id='launch-outer', tool_input=outer_input)
    send('SubagentStart', 20, agent_id='outer', agent_type='canary')
    send('PostToolUse', 25, tool_name='Agent', tool_use_id='launch-outer',
         tool_input=outer_input, tool_response={'isAsync': True, 'agentId': 'outer'})
    send('Stop', 30)
    send('PreToolUse', 40, agent_id='outer', agent_type='canary', tool_name='Agent',
         tool_use_id='launch-child', tool_input=child_input)
    # Native Claude omits parent and launch-tool IDs on this callback.
    send('SubagentStart', 50, agent_id='child', agent_type='fork')
    state = hook._load_session_context('s')
    child = next(item for item in state['agent_invocations'] if item['agent_id'] == 'child')
    assert child['parent_agent_id'] == 'outer'
    assert child['generation_key'] == 's_gen_1'
    assert child['launch_tool_use_id'] == 'launch-child'
    assert child['parent_agent_id_source'] == 'unique_open_agent_launch'
    assert state['generation_count'] == 1
    launch = next(item for item in state['tool_invocations'] if item['tool_use_id'] == 'launch-child')
    assert launch['invoked_agent_id'] == 'child'
    assert 'NATIVE_TASK_CONTENT' not in json.dumps([state['tool_invocations'], state['agent_invocations']])
    if mode == 'metadata_only':
        assert 'NATIVE_TASK_CONTENT' not in '\n'.join(path.read_text() for path in root.rglob('*.json*'))
    send('PreToolUse', 60, agent_id='child', tool_name='Bash', tool_use_id='bash')
    send('PostToolUse', 70, agent_id='child', tool_name='Bash', tool_use_id='bash')
    if retry_child:
        set_trace_delivery(monkeypatch, hook, lambda **kwargs: False)
    send('SubagentStop', 80, agent_id='child', agent_type='fork')
    if retry_child:
        before = next(span for span in by_role(exporter, 'subagent')
                      if span.attributes['o11y.client.agent_id'] == 'child')
        set_trace_delivery(monkeypatch, hook, lambda **kwargs: True)
        assert hook._emit_streaming_event(tracer, 's', 'SubagentStop', {'_replay_only': True}, 'claude', None)
        after = [span for span in by_role(exporter, 'subagent')
                 if span.attributes['o11y.client.agent_id'] == 'child'][-1]
        assert after.context == before.context
        assert (after.start_time, after.end_time) == (before.start_time, before.end_time)
        assert not hook._load_session_context('s')['stream_outbox']
    send('PostToolUse', 90, agent_id='outer', tool_name='Agent', tool_use_id='launch-child',
         tool_input=child_input, tool_response={'status': 'completed', 'agentId': 'child'})
    send('SubagentStop', 100, agent_id='outer', agent_type='canary')
    send('SessionEnd', 110)
    scopes = {span.attributes['o11y.client.agent_id']: span for span in by_role(exporter, 'subagent')}
    assert scopes['child'].parent.span_id == scopes['outer'].context.span_id
    assert (scopes['child'].start_time, scopes['child'].end_time) == (50, 80)
    assert (scopes['outer'].start_time, scopes['outer'].end_time) == (20, 100)
    bash = next(span for span in by_role(exporter, 'tool') if span.attributes['gen_ai.tool.call.id'] == 'bash')
    assert bash.parent.span_id == scopes['child'].context.span_id
    assert all('o11y.timing.missing_end' not in span.attributes for span in scopes.values())
    generations = {span.context.span_id for span in by_role(exporter, 'generation')}
    assert len(generations) == 1
    identities = {span.context.span_id for span in exporter.get_finished_spans()}
    assert all(span.parent is None or span.parent.span_id in identities for span in exporter.get_finished_spans())


def test_nested_late_batch_child_owns_its_terminal(runtime):
    _, exporter, send, _ = runtime
    send('UserPromptSubmit', 10)
    send('SubagentStart', 20, agent_id='outer')
    send('Stop', 30)
    send('SubagentStart', 40, agent_id='inner', parent_agent_id='outer')
    send('SubagentStop', 50, agent_id='inner')
    send('SubagentStop', 60, agent_id='outer')
    send('SessionEnd', 80)
    scopes = {span.attributes['o11y.client.agent_id']: span for span in by_role(exporter, 'subagent')}
    assert (scopes['inner'].start_time, scopes['inner'].end_time) == (40, 50)
    assert (scopes['outer'].start_time, scopes['outer'].end_time) == (20, 60)
    assert scopes['inner'].parent.span_id == scopes['outer'].context.span_id
    assert all('o11y.timing.missing_end' not in span.attributes for span in scopes.values())
    assert len(by_role(exporter, 'generation')) == 1


def test_correlated_agentless_terminal_routes_to_original_batch_scope(runtime):
    _, exporter, send, _ = runtime
    send('UserPromptSubmit', 10)
    send('SubagentStart', 20, agent_id='child', subagent_type='planner')
    send('Stop', 30)
    send('SubagentStop', 70, subagent_type='planner')
    scopes = by_role(exporter, 'subagent')
    assert len(scopes) == 1
    assert (scopes[0].start_time, scopes[0].end_time) == (20, 70)
    assert len(by_role(exporter, 'generation')) == 1


def test_same_provider_terminal_replays_outbox_after_initialization_failure(runtime, monkeypatch):
    _, exporter, send, _ = runtime
    send('UserPromptSubmit', 10)
    send('SubagentStart', 20, agent_id='child')
    send('Stop', 30)
    monkeypatch.setattr(hook, '_init_tracing', lambda *args, **kwargs: False)
    send('SubagentStop', 70, agent_id='child')
    queued = hook._load_session_context('s')['stream_outbox']
    saved = next(record['span_id'] for record in queued if record.get('role') == 'subagent')
    monkeypatch.setattr(hook, '_init_tracing', lambda *args, **kwargs: True)
    send('SubagentStop', 70, agent_id='child')
    scopes = by_role(exporter, 'subagent')
    assert len(scopes) == 1
    assert scopes[0].context.span_id == int(saved, 16)
    assert (scopes[0].start_time, scopes[0].end_time) == (20, 70)
    assert not hook._load_session_context('s')['stream_outbox']


@pytest.mark.parametrize('terminal', ['Stop', 'SessionEnd'])
def test_batch_terminal_is_journaled_before_initialization(runtime, monkeypatch, terminal):
    _, exporter, send, root = runtime
    send('UserPromptSubmit', 10)
    send('PreToolUse', 20, tool_use_id='call', tool_name='read')
    monkeypatch.setattr(hook, '_init_tracing', lambda *args, **kwargs: False)
    send(terminal, 70)
    entries = [json.loads(line) for file in root.rglob('*.jsonl') for line in file.read_text().splitlines()]
    observed = next(entry for entry in entries if entry.get('event') == terminal)
    assert observed['data']['_hook_event_time_ns'] == 70
    monkeypatch.setattr(hook, '_init_tracing', lambda *args, **kwargs: True)
    send(terminal, 70)
    spans = by_role(exporter, 'generation' if terminal == 'Stop' else 'session')
    assert len(spans) == 1
    assert spans[0].end_time == 70


def test_terminal_interleaving_snapshot_cannot_disappear(runtime, monkeypatch):
    from otel_hooks.runtime import batching

    tracer, exporter, send, _ = runtime
    send('UserPromptSubmit', 10)
    send('SubagentStart', 20, agent_id='child')
    decision = hook._buffer_generation_end('s', 'Stop', {
        'session_id': 's', '_hook_event_time_ns': 30, '_hook_observed_time_ns': 30}, 'claude')
    original = batching.batch_timing
    inserted = False

    def interleave(batch):
        nonlocal inserted
        if not inserted:
            inserted = True
            hook._buffer_session_event('s', 'SubagentStop', {
                'session_id': 's', 'agent_id': 'child', '_hook_event_time_ns': 40,
                '_hook_observed_time_ns': 40}, 'claude')
        return original(batch)

    monkeypatch.setattr(batching, 'batch_timing', interleave)
    assert hook._flush_generation(tracer, decision.generation_key, hook._load_session_context('s'), 'claude')
    state = hook._load_session_context('s')
    assert not [scope for scope in state.get('stream_scopes', []) if scope['data'].get('agent_id') == 'child']
    assert hook._emit_streaming_event(tracer, 's', 'SubagentStop', {'_replay_only': True}, 'claude', None)
    children = by_role(exporter, 'subagent')
    assert len(children) == 1
    assert (children[0].start_time, children[0].end_time) == (20, 40)


def test_snapshot_ack_retains_a_callback_appended_during_export(runtime, monkeypatch):
    tracer, _, send, _ = runtime
    send('UserPromptSubmit', 10)
    decision = hook._buffer_generation_end('s', 'Stop', {
        'session_id': 's', '_hook_event_time_ns': 30, '_hook_observed_time_ns': 30}, 'claude')
    def flush(**kwargs):
        hook._append_batch_event(decision.generation_key, 'Notification', {
            'session_id': 's', '_hook_event_time_ns': 40, '_hook_observed_time_ns': 40})
        return True
    set_trace_delivery(monkeypatch, hook, flush)
    assert not hook._flush_generation(tracer, decision.generation_key, hook._load_session_context('s'), 'claude')
    assert any(entry['event'] == 'Notification' for entry in hook._load_batch_events(decision.generation_key))


def test_quarantine_retires_source_markers_but_keeps_deferred_scope(runtime, monkeypatch):
    tracer, _, send, _ = runtime
    send('UserPromptSubmit', 10)
    send('SubagentStart', 20, agent_id='child')
    decision = hook._buffer_generation_end('s', 'Stop', {
        'session_id': 's', '_hook_event_time_ns': 30, '_hook_observed_time_ns': 30}, 'claude')
    monkeypatch.setattr(hook, '_CAPTURE_POLICY', CapturePolicy(max_export_attempts=1))
    set_trace_delivery(monkeypatch, hook, lambda **kwargs: False)
    assert not hook._flush_generation(tracer, decision.generation_key, hook._load_session_context('s'), 'claude')
    state = hook._load_session_context('s')
    assert decision.generation_key not in state.get('batch_scope_sources', {})
    assert len(state['stream_scopes']) == 1


def test_finalization_keeps_discovered_generation_count_and_memory(runtime):
    tracer, exporter, _, _ = runtime
    context = hook._create_session_context('s', {'session_id': 's'}, 'claude')
    for event, timestamp, fields in [('UserPromptSubmit', 10, {}),
                                     ('PreToolUse', 20, {'tool_name': 'Read', 'tool_use_id': 'call'}),
                                     ('PostToolUse', 30, {'tool_name': 'Read', 'tool_use_id': 'call'}),
                                     ('Stop', 40, {})]:
        hook._append_batch_event('discovered', event, {'session_id': 's', '_hook_event_time_ns': timestamp,
                                                      '_hook_observed_time_ns': timestamp, **fields})
    assert hook._finalize_session(tracer, 's', context, 'claude')
    root = by_role(exporter, 'session')[0]
    assert root.attributes['o11y.client.generation_count'] == 1
    assert root.attributes['o11y.client.memory.tools_used_count'] == 1


def test_byte_bounded_structured_result_carries_incompleteness(runtime, monkeypatch):
    tracer, _, _, _ = runtime
    policy = CapturePolicy(mode='full', max_attribute_bytes=4000)
    monkeypatch.setattr(hook, '_CAPTURE_POLICY', policy)
    terminal = bound_runtime_payload({'filler': 'x' * 3000, 'tool_output': {'a': 'y' * 1500}}, policy)
    data = completed_data({'tool_name': 'read', 'tool_use_id': 'call'}, terminal, 'PostToolUse')
    with tracer.start_as_current_span('tool') as span:
        hook._populate_span(span, 'PreToolUse', data, 'claude', span_role='tool')
    assert 'gen_ai.tool.call.result' not in span.attributes
    assert terminal['_payload_facts']['tool_output']['length'] == 1509


def test_incomplete_result_does_not_remove_complete_start_arguments(runtime, monkeypatch):
    tracer, _, _, _ = runtime
    policy = CapturePolicy(mode='full', max_attribute_bytes=4000)
    monkeypatch.setattr(hook, '_CAPTURE_POLICY', policy)
    start = bound_runtime_payload({'tool_name': 'read', 'tool_use_id': 'call', 'tool_input': {'path': '/fixture'}}, policy)
    end = bound_runtime_payload({'filler': 'x' * 3000, 'tool_output': {'a': 'y' * 1500}}, policy)
    with tracer.start_as_current_span('tool') as span:
        hook._populate_span(span, 'PreToolUse', completed_data(start, end, 'PostToolUse'), 'claude', span_role='tool')
    assert json.loads(span.attributes['gen_ai.tool.call.arguments']) == {'path': '/fixture'}
    assert 'gen_ai.tool.call.result' not in span.attributes


def test_excluded_result_fields_never_claim_a_complete_result(runtime, monkeypatch):
    _, exporter, send, _ = runtime
    monkeypatch.setattr(hook, '_CAPTURE_POLICY', CapturePolicy(mode='full', exclude=('tool_response.secret',)))
    send('UserPromptSubmit', 10)
    send('PreToolUse', 20, tool_name='read', tool_use_id='call')
    send('PostToolUse', 30, tool_name='read', tool_use_id='call', tool_response={'ok': True, 'secret': 'content'})
    send('Stop', 40)
    tool = by_role(exporter, 'tool')[0]
    assert 'gen_ai.tool.call.result' not in tool.attributes
    assert any(span.attributes.get('hook.tool_response.ok') is True for span in exporter.get_finished_spans())


def test_response_provider_evidence_wins_over_historical_model_for_accounting(runtime):
    tracer, _, _, _ = runtime
    data = {'response_model': 'gpt-4o', 'usage': {'input_tokens': 300, 'cache_read_input_tokens': 200, 'output_tokens': 100}}
    with tracer.start_as_current_span('callback') as span:
        hook._populate_span(span, 'Stop', data, 'cursor', session_ctx={'last_known_model': 'claude-sonnet'})
    assert span.attributes['gen_ai.provider.name'] == 'openai'
    assert span.attributes['gen_ai.usage.input_tokens'] == 300
    assert span.attributes['o11y.usage.total_tokens'] == 400


def test_masking_omits_unsafe_configured_model_before_sampling(runtime, monkeypatch):
    tracer, _, _, _ = runtime
    policy = CapturePolicy(mask=True)
    monkeypatch.setattr(hook, '_CAPTURE_POLICY', policy)
    secret = 'ghp_' + 'a' * 36
    monkeypatch.setenv('CLAUDE_MODEL', secret)
    initial = hook._initial_span_attributes('callback', 'Stop', {})
    assert secret not in initial.values()
    with tracer.start_as_current_span('callback', attributes=initial) as span:
        hook._populate_span(span, 'Stop', {}, 'claude')
    assert secret not in span.attributes.values()


@pytest.mark.parametrize('batch', [False, True])
def test_sessionless_sampling_receives_known_identity(runtime, monkeypatch, batch):
    tracer, _, _, _ = runtime
    monkeypatch.setattr(hook, '_batch_enabled', lambda: batch)
    created = []
    sampler = tracer.sampler
    class Sampler:
        def should_sample(self, parent_context, trace_id, name, kind=None, attributes=None, links=None, trace_state=None):
            created.append(dict(attributes or {}))
            return sampler.should_sample(parent_context, trace_id, name, kind, attributes, links, trace_state)
    observed = Sampler()
    monkeypatch.setattr(tracer, 'sampler', observed)
    monkeypatch.setattr(hook.telemetry.tracer_provider, 'sampler', observed)
    monkeypatch.setattr(hook, '_load_input', lambda: {'hook_event_name': 'PreToolUse', 'model': 'gpt-4o'})
    assert hook.main() == 0
    assert created[0]['gen_ai.request.model'] == 'gpt-4o'
    assert created[0]['gen_ai.provider.name'] == 'openai'


def test_final_budget_does_not_shorten_mcp_or_agent_identity(runtime, monkeypatch):
    tracer, _, _, _ = runtime
    policy = CapturePolicy(mode='full', max_string_length=3)
    monkeypatch.setattr(hook, '_CAPTURE_POLICY', policy)
    data = bound_runtime_payload({'mcp_server': 'catalog', 'mcp_tool': 'lookup', 'agent_version': '1.23.45'}, policy)
    with tracer.start_as_current_span('callback') as span:
        hook._populate_span(span, 'AfterMCPExecution', data, 'cursor')
    for key, expected in {'o11y.client.mcp_server': 'catalog', 'o11y.client.mcp_tool': 'lookup',
                          'gen_ai.agent.version': '1.23.45'}.items():
        assert key not in span.attributes or span.attributes[key] == expected


@pytest.mark.parametrize('source', ['mcp_output', 'result_json', 'tool_output'])
def test_mcp_facts_describe_original_output_across_masking(runtime, monkeypatch, source):
    tracer, _, _, _ = runtime
    policy = CapturePolicy(mode='full', mask=True)
    monkeypatch.setattr(hook, '_CAPTURE_POLICY', policy)
    data = bound_runtime_payload({'mcp_server': 'catalog', 'mcp_tool': 'lookup', source: {'password': 'xyz'}}, policy)
    with tracer.start_as_current_span('callback') as span:
        hook._populate_span(span, 'AfterMCPExecution', data, 'cursor')
    original = '{"password": "xyz"}'
    assert span.attributes['o11y.client.mcp.output.length'] == len(original)
    assert span.attributes['o11y.client.mcp.output.sha256'] == hashlib.sha256(original.encode()).hexdigest()


def test_correlated_mcp_result_keeps_original_facts_and_completeness(runtime, monkeypatch):
    _, exporter, send, _ = runtime
    monkeypatch.setattr(hook, '_detect_ide', lambda data: 'cursor')
    monkeypatch.setattr(hook, '_CAPTURE_POLICY', CapturePolicy(mode='full', mask=True, max_array_length=2))
    send('UserPromptSubmit', 10)
    send('PreToolUse', 20, tool_name='mcp__catalog__lookup', tool_use_id='call')
    original = {'password': 'xyz', 'items': [1, 2, 3]}
    send('AfterMCPExecution', 30, mcp_server_name='catalog', tool_name='lookup', result_json=original)
    send('PostToolUse', 40, tool_name='mcp__catalog__lookup', tool_use_id='call')
    send('Stop', 50)
    scope = by_role(exporter, 'tool')[0]
    text = json.dumps(original)
    assert scope.attributes['o11y.client.mcp.output.length'] == len(text)
    assert scope.attributes['o11y.client.mcp.output.sha256'] == hashlib.sha256(text.encode()).hexdigest()
    assert 'gen_ai.tool.call.result' not in scope.attributes


def test_private_provider_failure_flag_cannot_set_operation_status(runtime):
    _, exporter, send, _ = runtime
    send('UserPromptSubmit', 10)
    send('PreToolUse', 20, tool_name='read', tool_use_id='call', _hook_failure_observed=True)
    send('PostToolUse', 30, tool_name='read', tool_use_id='call')
    send('Stop', 40)
    assert all(span.status.status_code.name != 'ERROR' for span in exporter.get_finished_spans())


@pytest.mark.parametrize('batch', [False, True])
def test_opencode_idle_keeps_session_open_until_native_deletion(runtime, monkeypatch, batch):
    _, exporter, send, _ = runtime
    monkeypatch.setattr(hook, '_detect_ide', lambda data: 'opencode')
    monkeypatch.setattr(hook, '_batch_enabled', lambda: batch)
    send('SessionStart', 10, source_app='OpenCode')
    for index, base in enumerate((20, 60)):
        send('UserPromptSubmit', base, source_app='OpenCode')
        send('PreToolUse', base + 10, source_app='OpenCode', tool_name='bash', tool_id=f'call-{index}')
        send('PostToolUse', base + 20, source_app='OpenCode', tool_name='bash', tool_id=f'call-{index}')
        # OpenCode session.idle ends a turn, not the persistent session.
        send('Stop', base + 30, source_app='OpenCode', status='idle')
        assert not by_role(exporter, 'session')
        assert hook._load_session_context('s') is not None
    send('SessionEnd', 110, source_app='OpenCode')  # native session.deleted
    roots = by_role(exporter, 'session')
    assert len(roots) == 1
    assert (roots[0].start_time, roots[0].end_time) == (10, 110)
    assert len(by_role(exporter, 'generation')) == 2
    identities = {span.context.span_id for span in exporter.get_finished_spans()}
    assert all(span.parent is None or span.parent.span_id in identities for span in exporter.get_finished_spans())
    assert all(span.attributes['o11y.client.name'] == 'opencode' for span in exporter.get_finished_spans())
    assert hook._load_session_context('s') is None


@pytest.mark.parametrize('batch', [False, True])
def test_journaled_session_callback_keeps_native_span_link(runtime, monkeypatch, batch):
    _, exporter, send, _ = runtime
    monkeypatch.setattr(hook, '_batch_enabled', lambda: batch)
    send('SessionStart', 10, native_trace_id='1234567890abcdef1234567890abcdef',
         native_span_id='1234567890abcdef', native_source='native-client')
    send('UserPromptSubmit', 20)
    send('Stop', 30)
    send('SessionEnd', 40)
    observed = next(span for span in by_role(exporter, 'callback') if span.name.endswith('.SessionStart'))
    assert len(observed.links) == 1
    assert observed.links[0].context.trace_id == int('1234567890abcdef1234567890abcdef', 16)
    assert observed.links[0].context.span_id == int('1234567890abcdef', 16)


@pytest.mark.parametrize('provider', [
    'claude', 'cursor', 'windsurf', 'copilot', 'gemini', 'codex', 'opencode', 'antigravity',
])
@pytest.mark.parametrize('batch', [True, False])
def test_closed_execution_preserves_terminal_observations_and_namespace(runtime, monkeypatch, provider, batch):
    _, exporter, send, root = runtime
    monkeypatch.setattr(hook, '_detect_ide', lambda data: provider)
    monkeypatch.setattr(hook, '_batch_enabled', lambda: batch)
    send('SessionStart', 10)
    send('UserPromptSubmit', 20)
    send('Stop', 30)
    send('SessionEnd', 40)
    send('SessionEnd', 50)
    roots = by_role(exporter, 'session')
    assert len(roots) == 1
    terminals = [span for span in by_role(exporter, 'callback') if span.name.endswith('.SessionEnd')]
    assert [(span.start_time, span.end_time) for span in terminals] == [(40, 40), (50, 50)]
    assert len({span.attributes['o11y.client.hook.event_id'] for span in terminals}) == 2
    assert all(span.parent.span_id == roots[0].context.span_id for span in terminals)
    assert hook._load_session_context('s') is None
    closed = hook._load_closed_session('s', provider)
    assert closed['session_span_id'] == f'{roots[0].context.span_id:016x}'
    other = 'claude' if provider != 'claude' else 'gemini'
    assert hook._load_closed_session('s', other) is None
    with monkeypatch.context() as isolated:
        isolated.setattr(hook, '_SESSION_DIR', str(root / 'other-policy' / 'sessions'))
        assert hook._load_closed_session('s', provider) is None
    # A first observation may still be a terminal from a partially captured
    # execution. Only a previously accepted root supplies closure evidence.
    send('SessionEnd', 60, session_id='partial')
    assert len(by_role(exporter, 'session')) == 2
    assert hook._load_session_context('partial') is None
