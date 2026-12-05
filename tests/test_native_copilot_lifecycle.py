"""Copilot callback ownership and durable lifecycle contracts through the SDK."""
from tests.runtime_support import use_log_handler
from tests.runtime_support import set_trace_delivery
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest
from opentelemetry.sdk._logs import LoggerProvider
from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter, SimpleLogRecordProcessor

from tests.runtime_support import app as hook
from otel_hooks.capture import CapturePolicy
from otel_hooks.session_ownership import NativeSessionOwners
from otel_hooks.serialization import CallbackLogTimeMixin, get_logging_handler
from tests import test_release_review as sdk_contracts

import time


runtime = sdk_contracts.runtime
by_role = sdk_contracts.by_role


ROOT = '11111111-1111-4111-8111-111111111111'
MIDDLE = '22222222-2222-4222-8222-222222222222'
LEAF = '33333333-3333-4333-8333-333333333333'
TRANSPORT = '44444444-4444-4444-8444-444444444444'


@pytest.fixture
def copilot(runtime, monkeypatch, capsys):
    class Handler(CallbackLogTimeMixin, get_logging_handler()):
        pass

    tracer, exporter, _, directory = runtime
    monkeypatch.setattr(hook, '_detect_ide', lambda data: 'copilot')
    monkeypatch.setattr(hook, '_CAPTURE_POLICY', CapturePolicy(mode='full', logs_enabled=True))
    monkeypatch.setenv('IDE_OTEL_ENABLE_LOGS', 'true')
    logs = InMemoryLogRecordExporter()
    provider = LoggerProvider()
    provider.add_log_record_processor(SimpleLogRecordProcessor(logs))
    logger = logging.Logger('copilot-lifecycle', level=logging.DEBUG)
    logger.addHandler(Handler(logger_provider=provider))
    monkeypatch.setattr(hook, '_LOGS_INITIALIZED', True)
    use_log_handler(hook, logger, provider)
    observed = []

    def send(event, timestamp, session=ROOT, **fields):
        now = 1_000_000_000 + timestamp * 1_000_000
        payload = {'sessionId': session, 'timestamp': now // 1_000_000, **fields}
        monkeypatch.setattr(time, 'time_ns', lambda: now)
        monkeypatch.setattr(hook, '_CLI_HOOK_EVENT', event)
        monkeypatch.setattr(hook, '_load_input', lambda: payload)
        assert hook.main() == 0
        response = capsys.readouterr()
        assert json.loads(response.out)['continue'] is True
        assert response.err == ''
        observed.append((event, payload))

    yield SimpleNamespace(send=send, spans=exporter, logs=logs, directory=directory,
                          observed=observed, tracer=tracer)
    provider.shutdown()


def relationship(agent, parent=ROOT):
    return {'agentId': agent, 'agentType': 'worker', 'parentAgentId': parent}


def tool_fields(call='leaf-call', command='printf "leaf complete\\n"'):
    return {'toolName': 'bash', 'toolCallId': call, 'toolArgs': {'command': command}}


def unique_spans(copilot):
    return {(span.context.trace_id, span.context.span_id): span
            for span in copilot.spans.get_finished_spans()}


def assert_complete_graph(copilot):
    spans = unique_spans(copilot)
    contexts = set(spans)
    assert all(span.parent is None or (span.parent.trace_id, span.parent.span_id) in contexts
               for span in spans.values())
    assert all(span.end_time >= span.start_time for span in spans.values())
    return spans.values()


def assert_drained():
    assert not list(Path(hook._SESSION_DIR).glob('*.json'))
    assert not list(Path(hook._BATCH_DIR).glob('*.json*'))


def ancestor_ids(span, graph):
    result = set()
    parent = span.parent
    while parent:
        assert parent.span_id not in result
        result.add(parent.span_id)
        parent = graph[parent.span_id].parent
    return result


@pytest.mark.parametrize('batch', [True, False])
@pytest.mark.parametrize('depth', [1, 2])
def test_child_session_ids_keep_nested_owner_and_native_identity(copilot, monkeypatch, batch, depth):
    monkeypatch.setattr(hook, '_batch_enabled', lambda: batch)
    send = copilot.send
    send('sessionStart', 10, source='new')
    send('userPromptSubmitted', 20, prompt='Delegate the requested task.')
    send('preToolUse', 30, toolName='task', toolCallId='outer-call',
         toolArgs={'agent_type': 'worker'})
    send('subagentStart', 40, **relationship(MIDDLE))
    send('userPromptSubmitted', 50, session=MIDDLE, prompt='Perform the delegated task.',
         **relationship(MIDDLE))
    if depth == 2:
        send('preToolUse', 60, session=MIDDLE, toolName='task', toolCallId='inner-call',
             toolArgs={'agent_type': 'worker'}, **relationship(MIDDLE))
        send('subagentStart', 70, session=TRANSPORT, **relationship(LEAF, MIDDLE))
        send('userPromptSubmitted', 80, session=LEAF, prompt='Complete the leaf task.',
             **relationship(LEAF, MIDDLE))
    agent, parent = (LEAF, MIDDLE) if depth == 2 else (MIDDLE, ROOT)
    send('preToolUse', 90, session=agent, **tool_fields(), **relationship(agent, parent))
    send('postToolUse', 100, session=agent, **tool_fields(), **relationship(agent, parent),
         toolResult={'resultType': 'success', 'textResultForLlm': 'leaf complete'})
    send('agentStop', 110, session=agent, stopReason='end_turn', **relationship(agent, parent))
    send('subagentStop', 120, session=TRANSPORT if depth == 2 else ROOT,
         stopReason='end_turn', **relationship(agent, parent))
    if depth == 2:
        send('postToolUse', 130, session=MIDDLE, toolName='task', toolCallId='inner-call',
             toolResult={'resultType': 'success', 'textResultForLlm': 'leaf complete'},
             **relationship(MIDDLE))
        send('agentStop', 140, session=MIDDLE, stopReason='end_turn', **relationship(MIDDLE))
        send('subagentStop', 150, **relationship(MIDDLE))
    send('postToolUse', 160, toolName='task', toolCallId='outer-call',
         toolResult={'resultType': 'success', 'textResultForLlm': 'complete'})
    send('agentStop', 170, stopReason='end_turn')
    send('sessionEnd', 180, reason='complete')

    spans = list(assert_complete_graph(copilot))
    assert len({span.context.trace_id for span in spans}) == 1
    assert len(by_role(copilot.spans, 'session')) == 1
    assert len(by_role(copilot.spans, 'generation')) == 1
    agents = {span.attributes.get('o11y.client.agent_id'): span
              for span in by_role(copilot.spans, 'subagent')}
    assert set(agents) == ({MIDDLE, LEAF} if depth == 2 else {MIDDLE})
    graph = {span.context.span_id: span for span in spans}
    if depth == 2:
        assert agents[MIDDLE].context.span_id in ancestor_ids(agents[LEAF], graph)
    logs = [record.log_record for record in copilot.logs.get_finished_logs()]
    for identity, scope in agents.items():
        prompt, = [record for record in logs
                   if record.attributes['o11y.client.hook.event'] == 'UserPromptSubmit'
                   and record.body.get('agentId') == identity]
        assert scope.context.span_id in ancestor_ids(graph[prompt.span_id], graph)
    bodies = [record.body for record in logs]
    assert any(body.get('sessionId') == agent and body.get('agentId') == agent for body in bodies)
    assert len(bodies) == len(copilot.observed)
    assert_drained()


def test_owner_index_requires_observed_start_and_preserves_native_identifiers(tmp_path):
    owners = NativeSessionOwners(tmp_path / 'policy-a')
    owners.resolve('copilot', 'SessionStart', {'session_id': ROOT})
    child = {'session_id': MIDDLE, 'agent_id': MIDDLE, 'parent_agent_id': ROOT,
             'prompt': 'Delegated content'}
    unresolved = owners.resolve('copilot', 'UserPromptSubmit', child)
    assert unresolved['session_id'] == MIDDLE
    assert unresolved['_hook_unresolved_session_owner'] is True
    owners.resolve('copilot', 'SubagentStart', {
        'session_id': ROOT, 'agent_id': MIDDLE, 'parent_agent_id': ROOT})
    resolved = owners.resolve('copilot', 'UserPromptSubmit', child)
    assert resolved['session_id'] == ROOT
    assert resolved['_hook_native_session_id'] == MIDDLE
    assert child['session_id'] == MIDDLE
    nested = owners.resolve('copilot', 'SubagentStart', {
        'session_id': TRANSPORT, 'agent_id': LEAF, 'parent_agent_id': MIDDLE})
    assert nested['session_id'] == ROOT
    assert nested['_hook_native_session_id'] == TRANSPORT
    terminal = owners.resolve('copilot', 'SubagentStop', {
        'session_id': TRANSPORT, 'agent_id': LEAF, 'parent_agent_id': MIDDLE})
    assert terminal['session_id'] == ROOT
    assert owners.resolve('codex', 'UserPromptSubmit', child) == child
    other_policy = NativeSessionOwners(tmp_path / 'policy-b')
    assert other_policy.resolve('copilot', 'UserPromptSubmit', child)['_hook_unresolved_session_owner']
    saved = [json.loads(path.read_text()) for path in (tmp_path / 'policy-a').rglob('*.json')]
    assert saved
    assert all(set(record) == {'identity', 'owner'} for record in saved)


def test_owner_index_rejects_conflicting_owners_without_replacing_aliases(tmp_path):
    owners = NativeSessionOwners(tmp_path)
    for identity in (ROOT, TRANSPORT):
        owners.resolve('copilot', 'SessionStart', {'session_id': identity})
    owners.resolve('copilot', 'SubagentStart', {
        'session_id': ROOT, 'agent_id': MIDDLE, 'parent_agent_id': ROOT})
    conflict = owners.resolve('copilot', 'SubagentStart', {
        'session_id': TRANSPORT, 'agent_id': LEAF, 'parent_agent_id': MIDDLE})
    assert conflict['session_id'] == TRANSPORT
    assert conflict['_hook_unresolved_session_owner'] is True
    assert owners.resolve('copilot', 'UserPromptSubmit', {
        'session_id': MIDDLE, 'agent_id': MIDDLE})['session_id'] == ROOT
    unregistered = owners.resolve('copilot', 'UserPromptSubmit', {
        'session_id': LEAF, 'agent_id': LEAF, 'parent_agent_id': MIDDLE})
    assert unregistered['_hook_unresolved_session_owner'] is True
    assert owners.resolve('copilot', 'UserPromptSubmit', {
        'session_id': TRANSPORT})['session_id'] == TRANSPORT


@pytest.mark.parametrize('batch', [True, False])
@pytest.mark.parametrize('conflicting', [True, False])
def test_unproven_child_ownership_emits_callback_without_phantom_root(
        copilot, monkeypatch, batch, conflicting):
    monkeypatch.setattr(hook, '_batch_enabled', lambda: batch)
    send = copilot.send
    send('sessionStart', 10, source='new')
    send('userPromptSubmitted', 20, prompt='Root task.')
    if conflicting:
        send('sessionStart', 30, session=TRANSPORT, source='new')
        send('userPromptSubmitted', 40, session=TRANSPORT, prompt='Independent task.')
        send('subagentStart', 50, **relationship(MIDDLE))
    session, agent = (TRANSPORT, MIDDLE) if conflicting else (LEAF, LEAF)
    send('preToolUse', 60, session=session, **tool_fields('unproven-call'),
         **relationship(agent))
    raw_payload = copilot.observed[-1][1]
    assert hook._load_session_context(LEAF) is None
    callback, = [span for span in by_role(copilot.spans, 'callback')
                 if span.attributes.get('gen_ai.tool.call.id') == 'unproven-call']
    assert callback.parent is None
    record, = [item.log_record for item in copilot.logs.get_finished_logs()
               if item.log_record.body.get('toolCallId') == 'unproven-call']
    assert record.body == raw_payload
    assert not any(key.startswith('_hook_') for key in record.body)
    if conflicting:
        send('subagentStop', 70, **relationship(MIDDLE))
    send('agentStop', 80, stopReason='end_turn')
    send('sessionEnd', 90, reason='complete')
    if conflicting:
        send('agentStop', 100, session=TRANSPORT, stopReason='end_turn')
        send('sessionEnd', 110, session=TRANSPORT, reason='complete')
    assert len(by_role(copilot.spans, 'session')) == (2 if conflicting else 1)
    assert len(by_role(copilot.spans, 'generation')) == (2 if conflicting else 1)
    assert_complete_graph(copilot)
    assert_drained()


@pytest.mark.parametrize('batch', [True, False])
def test_first_session_start_is_retained_when_prompt_arrives_first(copilot, monkeypatch, batch):
    monkeypatch.setattr(hook, '_batch_enabled', lambda: batch)
    copilot.send('userPromptSubmitted', 20, prompt='Complete a task.')
    copilot.send('sessionStart', 10, source='new')
    copilot.send('agentStop', 30, stopReason='end_turn')
    copilot.send('sessionEnd', 40, reason='complete')
    logs = copilot.logs.get_finished_logs()
    assert sum(record.log_record.attributes['o11y.client.hook.event'] == 'SessionStart'
               for record in logs) == 1
    assert len(logs) == 4
    assert len(by_role(copilot.spans, 'generation')) == 1
    assert_complete_graph(copilot)
    assert_drained()


@pytest.mark.parametrize('batch', [True, False])
@pytest.mark.parametrize('failure_stage', ['generation', 'session'])
def test_resume_after_failed_finalization_keeps_new_events_and_retry_identity(
        copilot, monkeypatch, batch, failure_stage):
    monkeypatch.setattr(hook, '_batch_enabled', lambda: batch)
    send = copilot.send
    send('sessionStart', 10, source='new')
    send('userPromptSubmitted', 20, prompt='original generation')
    send('preToolUse', 30, **tool_fields('original-call'))
    send('postToolUse', 40, **tool_fields('original-call'),
         toolResult={'resultType': 'success', 'textResultForLlm': 'original result'})
    if failure_stage == 'generation':
        set_trace_delivery(monkeypatch, hook, lambda **kwargs: False)
    send('agentStop', 50, stopReason='end_turn')
    if failure_stage == 'session':
        set_trace_delivery(monkeypatch, hook, lambda **kwargs: not by_role(copilot.spans, 'session'))
    send('sessionEnd', 60, reason='complete')
    original = by_role(copilot.spans, 'generation')[0]
    original_root = by_role(copilot.spans, 'session')[0] if failure_stage == 'session' else None
    assert hook._load_session_context(ROOT)
    set_trace_delivery(monkeypatch, hook, lambda **kwargs: True)
    send('sessionStart', 70, source='resume')
    send('userPromptSubmitted', 80, prompt='resumed generation')
    send('preToolUse', 90, **tool_fields('resumed-call', 'printf "resumed generation\\n"'))
    send('postToolUse', 100, **tool_fields('resumed-call'),
         toolResult={'resultType': 'success', 'textResultForLlm': 'resumed generation'})
    send('agentStop', 110, stopReason='end_turn')
    send('sessionEnd', 120, reason='complete')

    bodies = [record.log_record.body for record in copilot.logs.get_finished_logs()]
    assert any(body.get('prompt') == 'resumed generation' for body in bodies)
    assert any(body.get('toolCallId') == 'resumed-call' for body in bodies)
    generations = by_role(copilot.spans, 'generation')
    attempts = by_role(copilot.spans, 'session') if original_root else generations
    original_attempt = original_root or original
    retried = [span for span in attempts if span.context == original_attempt.context]
    assert len(retried) > 1
    assert all((span.start_time, span.end_time) == (original_attempt.start_time, original_attempt.end_time)
               for span in retried)
    assert len({(span.context.trace_id, span.context.span_id) for span in generations}) == 2
    assert_complete_graph(copilot)
    assert_drained()


@pytest.mark.parametrize('batch', [True, False])
def test_background_child_finishes_after_root_session_end(copilot, monkeypatch, batch):
    monkeypatch.setattr(hook, '_batch_enabled', lambda: batch)
    send = copilot.send
    send('sessionStart', 10, source='new')
    send('userPromptSubmitted', 20, prompt='Start a background task.')
    send('preToolUse', 30, toolName='task', toolCallId='background-call',
         toolArgs={'agent_type': 'worker', 'mode': 'background'})
    send('subagentStart', 40, **relationship(LEAF))
    send('postToolUse', 45, toolName='task', toolCallId='background-call',
         toolArgs={'agent_type': 'worker', 'mode': 'background'},
         toolResult={'resultType': 'success', 'textResultForLlm': 'Task started'})
    send('userPromptSubmitted', 50, session=LEAF, prompt='Finish the background work.',
         **relationship(LEAF))
    send('agentStop', 60, stopReason='end_turn')
    send('sessionEnd', 70, reason='complete')
    assert not by_role(copilot.spans, 'subagent')
    send('preToolUse', 80, session=LEAF, **tool_fields(), **relationship(LEAF))
    send('permissionRequest', 85, toolName='bash', toolInput={'command': 'printf "leaf complete\\n"'},
         **relationship(LEAF))
    send('postToolUse', 90, session=LEAF, **tool_fields(), **relationship(LEAF),
         toolResult={'resultType': 'success', 'textResultForLlm': 'leaf complete'})
    send('agentStop', 100, session=LEAF, stopReason='end_turn', **relationship(LEAF))
    send('subagentStop', 110, **relationship(LEAF))
    send('userPromptSubmitted', 120, prompt='<system_notification>Task completed</system_notification>')
    send('notification', 130, message='Task completed')
    send('agentStop', 140, stopReason='end_turn')
    send('sessionEnd', 150, reason='complete')

    child, = by_role(copilot.spans, 'subagent')
    assert (child.start_time, child.end_time) == (1_040_000_000, 1_110_000_000)
    assert child.attributes['o11y.timing.basis'] == 'matching_callback'
    assert not child.attributes.get('o11y.timing.missing_end')
    spans = list(assert_complete_graph(copilot))
    assert len({span.context.trace_id for span in spans}) == 1
    assert len(copilot.logs.get_finished_logs()) == len(copilot.observed)
    assert_drained()


@pytest.mark.parametrize('mask,exclude,retained', [
    (True, (), False),
    (False, (), True),
    (False, ('prompt', 'tool_args', 'tool_result'), False),
])
def test_child_owner_resolution_preserves_capture_policy(copilot, monkeypatch, mask, exclude, retained):
    monkeypatch.setattr(hook, '_CAPTURE_POLICY', CapturePolicy(
        mode='full', mask=mask, exclude=exclude, logs_enabled=True))
    secret = 'sk-ExampleFakeCredential1234567890123456'
    send = copilot.send
    send('sessionStart', 10, source='new')
    send('userPromptSubmitted', 20, prompt='Delegate a task.')
    send('subagentStart', 30, **relationship(LEAF))
    send('userPromptSubmitted', 40, session=LEAF, prompt=secret, **relationship(LEAF))
    send('preToolUse', 50, session=LEAF, **tool_fields(command=f'printf "{secret}\\n"'),
         **relationship(LEAF))
    persisted = '\n'.join(path.read_text() for path in copilot.directory.rglob('*.json*'))
    assert (secret in persisted) is retained
    send('postToolUse', 60, session=LEAF, **tool_fields(command=f'printf "{secret}\\n"'),
         **relationship(LEAF), toolResult={'resultType': 'success', 'textResultForLlm': secret})
    send('agentStop', 70, session=LEAF, stopReason='end_turn', **relationship(LEAF))
    send('subagentStop', 80, **relationship(LEAF))
    send('agentStop', 90, stopReason='end_turn')
    send('sessionEnd', 100, reason='complete')
    spans = list(assert_complete_graph(copilot))
    encoded = json.dumps([dict(span.attributes) for span in spans])
    bodies = [record.log_record.body for record in copilot.logs.get_finished_logs()]
    assert (secret in encoded or secret in json.dumps(bodies)) is retained
    assert any(body.get('agentId') == LEAF and body.get('sessionId') == LEAF for body in bodies)
    assert_drained()
