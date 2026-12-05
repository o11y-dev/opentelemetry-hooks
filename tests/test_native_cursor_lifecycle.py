"""Native Cursor identities must remain independent across state domains."""
from tests.runtime_support import use_log_handler
from tests.runtime_support import set_trace_delivery

import json
import logging

import pytest

from tests.runtime_support import app as hook
from otel_hooks.capture import CapturePolicy
from otel_hooks.lifecycle import ToolInvocationCorrelator
from otel_hooks.serialization import CallbackLogTimeMixin, get_logging_handler
from tests import test_release_review as sdk_contracts


runtime = sdk_contracts.runtime


@pytest.mark.parametrize('batch_on_stop', [True, False])
@pytest.mark.parametrize('with_prompt', [True, False])
def test_equal_native_session_and_generation_ids_preserve_delivery(
    runtime, monkeypatch, batch_on_stop, with_prompt,
):
    _, exporter, send, root = runtime
    monkeypatch.setattr(hook, '_detect_ide', lambda data: 'cursor')
    monkeypatch.setattr(hook, '_batch_enabled', lambda: batch_on_stop)
    monkeypatch.setenv('IDE_OTEL_STATE_LOCK_TIMEOUT_SECONDS', '0.02')
    native = {'session_id': 's', 'conversation_id': 's', 'generation_id': 's'}

    def observe(event, timestamp, **fields):
        send(event, timestamp, **native, **fields)

    observe('sessionStart', 10)
    if with_prompt:
        observe('beforeSubmitPrompt', 20, prompt='inspect the fixture')
    observe('preToolUse', 30, tool_name='Shell', tool_use_id='native-call',
            tool_input={'command': 'printf fixture'})
    observe('beforeShellExecution', 40, tool_use_id='native-call', command='printf fixture')
    observe('afterShellExecution', 50, tool_use_id='native-call', command='printf fixture',
            output='fixture', duration=0.01)
    failed_start = len(exporter.get_finished_spans())
    if not batch_on_stop:
        set_trace_delivery(monkeypatch, hook, lambda **kwargs: False)
    observe('postToolUse', 60, tool_name='Shell', tool_use_id='native-call',
            tool_input={'command': 'printf fixture'}, tool_output='fixture', duration=0.01)
    set_trace_delivery(monkeypatch, hook, lambda **kwargs: False)
    observe('stop', 70)

    generations = sdk_contracts.by_role(exporter, 'generation')
    tools = sdk_contracts.by_role(exporter, 'tool')
    assert generations and tools
    assert {span.attributes['o11y.client.generation_id'] for span in generations} == {'s'}
    assert {span.attributes['gen_ai.tool.call.id'] for span in tools} == {'native-call'}
    assert len({span.context.span_id for span in generations}) == 1
    assert len({span.context.span_id for span in tools}) == 1
    assert {(span.start_time, span.end_time) for span in tools} == {(30, 60)}
    frozen = {
        span.context.span_id: (span.context.trace_id, span.parent, span.start_time, span.end_time, span.name)
        for span in exporter.get_finished_spans()[failed_start:]
    }
    retry_start = len(exporter.get_finished_spans())

    set_trace_delivery(monkeypatch, hook, lambda **kwargs: True)
    observe('sessionEnd', 80, reason='completed', final_status='success')
    retried = {
        span.context.span_id: (span.context.trace_id, span.parent, span.start_time, span.end_time, span.name)
        for span in exporter.get_finished_spans()[retry_start:]
    }
    assert all(retried[span_id] == identity for span_id, identity in frozen.items())
    spans = {span.context.span_id: span for span in exporter.get_finished_spans()}
    assert all(span.parent is None or span.parent.span_id in spans for span in spans.values())
    assert len(sdk_contracts.by_role(exporter, 'session')) == 1
    events = {span.attributes.get('o11y.client.hook.event') for span in spans.values()}
    assert {'SessionStart', 'PreToolUse', 'BeforeShellExecution', 'AfterShellExecution',
            'PostToolUse', 'Stop', 'SessionEnd'} <= events
    assert all(span.attributes['o11y.client.name'] == 'cursor' for span in spans.values())
    assert hook._load_session_context('s') is None
    assert not list(root.rglob('*.jsonl'))
    assert not list(root.rglob('*.identity.json'))
    assert not list(root.rglob('*.lock'))
    assert not hook._CAPTURE_POLICY.logs_enabled


@pytest.mark.parametrize('mismatch', ['id', 'provider', 'generation', 'branch', 'tool', 'ambiguous', 'missing_id'])
@pytest.mark.parametrize('event', ['BeforeShellExecution', 'AfterShellExecution'])
def test_shell_alias_requires_a_unique_exact_native_invocation(mismatch, event):
    invocation = {'tool_use_id': 'native-call', 'provider': 'cursor', 'generation_key': 'generation',
                  'agent_id': None, 'tool_name': 'Shell', 'state': 'open'}
    fields = {'id': 'tool_use_id', 'provider': 'provider', 'generation': 'generation_key',
              'branch': 'agent_id', 'tool': 'tool_name'}
    if mismatch in fields:
        invocation[fields[mismatch]] = 'different'
    state = {'tool_invocations': [invocation] * (2 if mismatch == 'ambiguous' else 1)}
    data = {'tool_use_id': 'native-call', 'command': 'printf fixture'}
    if mismatch == 'missing_id':
        del data['tool_use_id']
    decision = ToolInvocationCorrelator(
        state, 'cursor', 'generation', 1, ttl_seconds=300, capture_content=False,
    ).prepare(event, data)
    assert '_hook_tool_alias' not in decision.data
    assert decision.data.get('tool_use_id') == data.get('tool_use_id')


@pytest.mark.parametrize('provider', ['claude', 'codex', 'copilot', 'gemini', 'windsurf', 'antigravity', 'opencode'])
def test_shell_alias_does_not_change_other_providers(provider):
    state = {'tool_invocations': [{'tool_use_id': 'native-call', 'provider': provider,
                                   'generation_key': 'generation', 'agent_id': None,
                                   'tool_name': 'Shell', 'state': 'open'}]}
    decision = ToolInvocationCorrelator(
        state, provider, 'generation', 1, ttl_seconds=300, capture_content=False,
    ).prepare('BeforeShellExecution', {'tool_use_id': 'native-call'})
    assert '_hook_tool_alias' not in decision.data


@pytest.mark.parametrize('batch', [True, False])
def test_dedicated_shell_terminal_cannot_invent_a_missing_generic_terminal(runtime, monkeypatch, batch):
    _, exporter, send, _ = runtime
    monkeypatch.setattr(hook, '_detect_ide', lambda data: 'cursor')
    monkeypatch.setattr(hook, '_batch_enabled', lambda: batch)
    native = {'conversation_id': 's', 'generation_id': 's', 'tool_use_id': 'native-call'}
    send('preToolUse', 30, **native, tool_name='Shell', tool_input={'command': 'printf fixture'})
    send('beforeShellExecution', 40, **native, command='printf fixture')
    send('afterShellExecution', 50, **native, command='printf fixture', output='fixture')
    send('stop', 70, conversation_id='s', generation_id='s')
    send('sessionEnd', 80, conversation_id='s')
    tool, = sdk_contracts.by_role(exporter, 'tool')
    assert tool.attributes['o11y.timing.missing_end']
    assert tool.attributes['o11y.timing.basis'] != 'matching_callback'
    assert all(span.attributes.get('o11y.client.hook.event') != 'PostToolUse'
               for span in exporter.get_finished_spans())


@pytest.fixture
def event_logs(runtime, monkeypatch):
    from opentelemetry.sdk._logs import LoggerProvider
    from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter, SimpleLogRecordProcessor

    class Handler(CallbackLogTimeMixin, get_logging_handler()):
        pass

    exporter = InMemoryLogRecordExporter()
    provider = LoggerProvider()
    provider.add_log_record_processor(SimpleLogRecordProcessor(exporter))
    logger = logging.Logger('native-cursor-lifecycle', level=logging.INFO)
    logger.addHandler(Handler(logger_provider=provider))
    monkeypatch.setenv('IDE_OTEL_ENABLE_LOGS', 'true')
    monkeypatch.setattr(hook, '_LOGS_INITIALIZED', True)
    use_log_handler(hook, logger, provider)
    yield exporter
    provider.shutdown()


@pytest.mark.parametrize('batch', [True, False])
@pytest.mark.parametrize('after_before_post', [True, False])
@pytest.mark.parametrize('mode,masked,exclude', [
    ('metadata_only', True, ()), ('full', True, ()), ('full', False, ()), ('full', True, ('typed',)),
])
def test_shell_alias_keeps_each_filtered_callback_and_typed_log(
    runtime, event_logs, monkeypatch, batch, after_before_post, mode, masked, exclude,
):
    _, exporter, send, directory = runtime
    policy = CapturePolicy(mode=mode, mask=masked, exclude=exclude, logs_enabled=True)
    monkeypatch.setattr(hook, '_CAPTURE_POLICY', policy)
    monkeypatch.setattr(hook, '_detect_ide', lambda data: 'cursor')
    monkeypatch.setattr(hook, '_batch_enabled', lambda: batch)
    native = {'conversation_id': 's', 'generation_id': 's', 'tool_use_id': 'native-call'}
    typed = {'boolean': True, 'integer': 7, 'fraction': 1.25, 'null': None, 'items': ['one', 2, False]}
    command = 'API_KEY=alias-fake printf fixture'
    fields = [
        ('preToolUse', 30, {'tool_name': 'Shell', 'tool_input': {'command': command}}),
        ('beforeShellExecution', 40, {'command': command, 'sandbox': True}),
        ('afterShellExecution', 50, {'command': command, 'output': 'API_KEY=alias-fake', 'duration': 0.01}),
        ('postToolUse', 60, {'tool_name': 'Shell', 'tool_input': {'command': command}, 'tool_output': 'fixture'}),
    ]
    if not after_before_post:
        fields[-2:] = reversed(fields[-2:])
    expected = {}
    send('sessionStart', 10, conversation_id='s')
    for event, timestamp, detail in fields:
        payload = {'session_id': 's', 'hook_event_name': event, 'timestamp_ns': timestamp,
                   'event_id': f'{event}:{timestamp}', **native, **detail, 'typed': typed}
        expected[event] = policy.filter(payload)
        send(event, timestamp, **native, **detail, typed=typed)
        send(event, timestamp, **native, **detail, typed=typed)
    send('stop', 70, conversation_id='s', generation_id='s')
    send('sessionEnd', 80, conversation_id='s')

    tools = sdk_contracts.by_role(exporter, 'tool')
    assert len(tools) == 1
    assert (tools[0].start_time, tools[0].end_time) == (30, 60)
    aliases = [span for span in sdk_contracts.by_role(exporter, 'callback')
               if span.attributes['o11y.client.hook.event'] in {'BeforeShellExecution', 'AfterShellExecution'}]
    assert len(aliases) == 2
    assert all(span.parent.span_id == tools[0].context.span_id for span in aliases)
    records = [item.log_record for item in event_logs.get_finished_logs()
               if isinstance(item.log_record.body, dict) and item.log_record.body.get('hook_event_name') in expected]
    assert len(records) == 4
    for record in records:
        original = record.body['hook_event_name']
        assert record.body == expected[original]
        assert record.attributes['gen_ai.tool.call.id'] == 'native-call'
        assert record.attributes['o11y.client.hook_schema_version'] == '3'
        if mode == 'full' and not exclude:
            assert dict(record.body['typed']) == typed
    exported = json.dumps([dict(span.attributes) for span in exporter.get_finished_spans()])
    bodies = json.dumps([record.body for record in records])
    persisted = '\n'.join(path.read_text() for path in directory.rglob('*.json*'))
    assert ('alias-fake' not in exported + bodies + persisted) is (masked or mode == 'metadata_only')
