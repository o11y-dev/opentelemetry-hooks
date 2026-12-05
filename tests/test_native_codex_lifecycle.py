"""SDK contracts for Codex agent launches and branch-local callbacks."""
from tests.runtime_support import set_trace_delivery
import hashlib
import json

import pytest

from tests.runtime_support import app as hook
from otel_hooks.capture import CapturePolicy
from otel_hooks.parsers import get_parser
from tests import test_release_review as sdk_contracts

runtime = sdk_contracts.runtime
by_role = sdk_contracts.by_role


def _codex_runtime(monkeypatch, *, batch=True, mode='metadata_only'):
    monkeypatch.setattr(hook, '_detect_ide', lambda data: 'codex')
    monkeypatch.setattr(hook, '_batch_enabled', lambda: batch)
    monkeypatch.setattr(hook, '_CAPTURE_POLICY', CapturePolicy(mode=mode, mask=True))


def _send(send, event, timestamp, *, agent=None, turn='root-turn', **fields):
    if event not in {'SessionStart', 'SessionEnd'}:
        fields['turn_id'] = turn
    if agent:
        fields.update(agent_id=agent, agent_type='default')
    send(event, timestamp, **fields)


def _launch(send, timestamp, child, *, parent=None, turn='root-turn', child_turn=None,
            call=None, tool='spawn_agent', explicit_parent=None, result_before_start=False):
    child_turn = child_turn or child + '-turn'
    call = call or 'launch-' + child
    arguments = {'message': 'PRIVATE_TASK_TEXT'}
    _send(send, 'PreToolUse', timestamp, agent=parent, turn=turn,
          tool_name=tool, tool_use_id=call, tool_input=arguments)
    fields = {'parent_agent_id': explicit_parent} if explicit_parent else {}
    if not result_before_start:
        _send(send, 'SubagentStart', timestamp + 1, agent=child, turn=child_turn, **fields)
    _send(send, 'PostToolUse', timestamp + (1 if result_before_start else 2), agent=parent, turn=turn,
          tool_name=tool, tool_use_id=call, tool_input=arguments,
          tool_response=json.dumps({'agent_id': child, 'nickname': 'worker'}))
    if result_before_start:
        _send(send, 'SubagentStart', timestamp + 2, agent=child, turn=child_turn, **fields)


def _agent_spans(exporter):
    return {span.attributes['o11y.client.agent_id']: span for span in by_role(exporter, 'subagent')}


def _has_ancestor(span, ancestor, spans):
    parents = {item.context.span_id: item.parent.span_id if item.parent else None for item in spans}
    parent = span.parent.span_id if span.parent else None
    seen = set()
    while parent is not None and parent not in seen:
        if parent == ancestor.context.span_id:
            return True
        seen.add(parent)
        parent = parents.get(parent)
    return False


@pytest.mark.parametrize('mode', ['metadata_only', 'full'])
@pytest.mark.parametrize('batch', [False, True])
@pytest.mark.parametrize('retry_child', [False, True])
@pytest.mark.parametrize('result_before_start', [False, True])
def test_codex_child_prompts_keep_nested_launch_parent_and_root_generation(
    runtime, monkeypatch, mode, batch, retry_child, result_before_start,
):
    tracer, exporter, send, root = runtime
    _codex_runtime(monkeypatch, batch=batch, mode=mode)
    _send(send, 'SessionStart', 10)
    _send(send, 'UserPromptSubmit', 20, prompt='root task')
    _launch(send, 30, 'outer', result_before_start=result_before_start)
    _send(send, 'Stop', 40)
    # Child turns have their own turn ID, while session_id still identifies the root.
    _send(send, 'UserPromptSubmit', 50, agent='outer', turn='outer-turn', prompt='PRIVATE_TASK_TEXT')
    _launch(send, 60, 'leaf', parent='outer', turn='outer-turn', result_before_start=result_before_start)
    _send(send, 'UserPromptSubmit', 70, agent='leaf', turn='leaf-turn', prompt='PRIVATE_TASK_TEXT')
    _send(send, 'PreToolUse', 80, agent='leaf', turn='leaf-turn', tool_name='Bash',
          tool_use_id='work', tool_input={'command': 'API_KEY=fixture-secret printf ok'})
    _send(send, 'PostToolUse', 90, agent='leaf', turn='leaf-turn', tool_name='Bash',
          tool_use_id='work', tool_input={'command': 'API_KEY=fixture-secret printf ok'}, tool_response='ok')
    if mode == 'metadata_only':
        assert 'PRIVATE_TASK_TEXT' not in '\n'.join(path.read_text() for path in root.rglob('*.json*'))
    if retry_child:
        set_trace_delivery(monkeypatch, hook, lambda **kwargs: False)
    _send(send, 'SubagentStop', 100, agent='leaf', turn='leaf-turn')
    if retry_child:
        before_exports = [span for span in by_role(exporter, 'subagent')
                          if span.attributes['o11y.client.agent_id'] == 'leaf']
        before = before_exports[-1]
        set_trace_delivery(monkeypatch, hook, lambda **kwargs: True)
        assert hook._emit_streaming_event(tracer, 's', 'SubagentStop', {'_replay_only': True}, 'codex', None)
        after_exports = [span for span in by_role(exporter, 'subagent')
                         if span.attributes['o11y.client.agent_id'] == 'leaf']
        assert len(after_exports) > len(before_exports)
        after = after_exports[-1]
        assert after.context == before.context
        assert after.parent == before.parent
        assert after.attributes['o11y.client.parent_agent_id'] == before.attributes['o11y.client.parent_agent_id']
        assert (after.start_time, after.end_time) == (before.start_time, before.end_time)
    _send(send, 'SubagentStop', 110, agent='outer', turn='outer-turn')
    _send(send, 'SessionEnd', 120)
    agents = _agent_spans(exporter)
    spans = exporter.get_finished_spans()
    assert agents['leaf'].attributes['o11y.client.parent_agent_id'] == 'outer'
    assert _has_ancestor(agents['leaf'], agents['outer'], spans)
    work = next(span for span in by_role(exporter, 'tool') if span.attributes['gen_ai.tool.call.id'] == 'work')
    assert _has_ancestor(work, agents['leaf'], spans)
    assert len({span.context.span_id for span in by_role(exporter, 'generation')}) == 1
    assert all(span.attributes['o11y.client.name'] == 'codex' for span in spans)
    assert 'fixture-secret' not in json.dumps([dict(span.attributes) for span in spans])
    identities = {span.context.span_id for span in spans}
    assert all(span.parent is None or span.parent.span_id in identities for span in spans)
    start_offset = 2 if result_before_start else 1
    assert (agents['leaf'].start_time, agents['leaf'].end_time) == (60 + start_offset, 100)
    assert (agents['outer'].start_time, agents['outer'].end_time) == (30 + start_offset, 110)


@pytest.mark.parametrize('result_before_start', [False, True])
def test_codex_explicit_parent_is_not_replaced_by_a_different_launch(runtime, monkeypatch, result_before_start):
    _, exporter, send, _ = runtime
    _codex_runtime(monkeypatch)
    _send(send, 'UserPromptSubmit', 10)
    _launch(send, 20, 'first')
    _launch(send, 30, 'second')
    _launch(send, 40, 'child', parent='first', turn='first-turn', explicit_parent='second',
            result_before_start=result_before_start)
    _send(send, 'SubagentStop', 50, agent='child', turn='child-turn')
    _send(send, 'SubagentStop', 60, agent='first', turn='first-turn')
    _send(send, 'SubagentStop', 70, agent='second', turn='second-turn')
    _send(send, 'Stop', 80)
    _send(send, 'SessionEnd', 90)
    agents = _agent_spans(exporter)
    assert agents['child'].attributes['o11y.client.parent_agent_id'] == 'second'
    assert _has_ancestor(agents['child'], agents['second'], exporter.get_finished_spans())


def test_codex_ambiguous_open_launches_do_not_invent_a_parent(runtime, monkeypatch):
    _, exporter, send, _ = runtime
    _codex_runtime(monkeypatch)
    _send(send, 'UserPromptSubmit', 10)
    _launch(send, 20, 'first')
    _launch(send, 30, 'second')
    _send(send, 'PreToolUse', 40, agent='first', turn='first-turn', tool_name='spawn_agent', tool_use_id='one')
    _send(send, 'PreToolUse', 50, agent='second', turn='second-turn', tool_name='spawn_agent', tool_use_id='two')
    _send(send, 'SubagentStart', 60, agent='child', turn='child-turn')
    _send(send, 'SubagentStop', 70, agent='child', turn='child-turn')
    _send(send, 'SubagentStop', 80, agent='first', turn='first-turn')
    _send(send, 'SubagentStop', 90, agent='second', turn='second-turn')
    _send(send, 'Stop', 100)
    _send(send, 'SessionEnd', 110)
    child = _agent_spans(exporter)['child']
    assert child.attributes['o11y.client.parent_agent_id'] not in {'first', 'second'}


@pytest.mark.parametrize('result_before_start', [False, True])
def test_codex_does_not_use_another_providers_agent_tool_as_launch_evidence(runtime, monkeypatch, result_before_start):
    _, exporter, send, _ = runtime
    _codex_runtime(monkeypatch)
    _send(send, 'UserPromptSubmit', 10)
    _launch(send, 20, 'outer')
    _launch(send, 30, 'child', parent='outer', turn='outer-turn', tool='Agent',
            result_before_start=result_before_start)
    _send(send, 'SubagentStop', 40, agent='child', turn='child-turn')
    _send(send, 'SubagentStop', 50, agent='outer', turn='outer-turn')
    _send(send, 'Stop', 60)
    _send(send, 'SessionEnd', 70)
    child = _agent_spans(exporter)['child']
    assert child.attributes['o11y.client.parent_agent_id'] != 'outer'


def test_duplicate_codex_start_does_not_claim_a_new_launch(runtime, monkeypatch):
    _, exporter, send, _ = runtime
    _codex_runtime(monkeypatch)
    _send(send, 'UserPromptSubmit', 10)
    _launch(send, 20, 'outer')
    _send(send, 'PreToolUse', 30, agent='outer', turn='outer-turn', tool_name='spawn_agent', tool_use_id='child-launch')
    _send(send, 'SubagentStart', 40, agent='outer', turn='outer-turn')
    _send(send, 'SubagentStart', 50, agent='child', turn='child-turn')
    _send(send, 'PostToolUse', 60, agent='outer', turn='outer-turn', tool_name='spawn_agent', tool_use_id='child-launch',
          tool_response=json.dumps({'agent_id': 'child'}))
    _send(send, 'SubagentStop', 70, agent='child', turn='child-turn')
    _send(send, 'SubagentStop', 80, agent='outer', turn='outer-turn')
    _send(send, 'Stop', 90)
    _send(send, 'SessionEnd', 100)
    agents = _agent_spans(exporter)
    assert len(by_role(exporter, 'subagent')) == 2
    assert agents['child'].attributes['o11y.client.parent_agent_id'] == 'outer'


def test_codex_completed_launch_identity_precedes_an_unrelated_open_launch(runtime, monkeypatch):
    _, exporter, send, _ = runtime
    _codex_runtime(monkeypatch)
    _send(send, 'UserPromptSubmit', 10)
    _launch(send, 20, 'first')
    _launch(send, 30, 'second')
    _send(send, 'PreToolUse', 40, agent='first', turn='first-turn', tool_name='spawn_agent', tool_use_id='completed')
    _send(send, 'PostToolUse', 50, agent='first', turn='first-turn', tool_name='spawn_agent', tool_use_id='completed',
          tool_response=json.dumps({'agent_id': 'child'}))
    _send(send, 'PreToolUse', 60, agent='second', turn='second-turn', tool_name='spawn_agent', tool_use_id='unrelated')
    _send(send, 'SubagentStart', 70, agent='child', turn='child-turn')
    _send(send, 'SubagentStop', 80, agent='child', turn='child-turn')
    _send(send, 'SubagentStop', 90, agent='first', turn='first-turn')
    _send(send, 'SubagentStop', 100, agent='second', turn='second-turn')
    _send(send, 'Stop', 110)
    _send(send, 'SessionEnd', 120)
    assert _agent_spans(exporter)['child'].attributes['o11y.client.parent_agent_id'] == 'first'


def test_codex_conflicting_completed_launches_do_not_invent_a_parent(runtime, monkeypatch):
    _, exporter, send, _ = runtime
    _codex_runtime(monkeypatch)
    _send(send, 'UserPromptSubmit', 10)
    _launch(send, 20, 'first')
    _launch(send, 30, 'second')
    for parent, timestamp in [('first', 40), ('second', 50)]:
        _send(send, 'PreToolUse', timestamp, agent=parent, turn=parent + '-turn',
              tool_name='spawn_agent', tool_use_id='launch-' + parent + '-child')
        _send(send, 'PostToolUse', timestamp + 1, agent=parent, turn=parent + '-turn',
              tool_name='spawn_agent', tool_use_id='launch-' + parent + '-child',
              tool_response=json.dumps({'agent_id': 'child'}))
    _send(send, 'SubagentStart', 60, agent='child', turn='child-turn')
    _send(send, 'SubagentStop', 70, agent='child', turn='child-turn')
    _send(send, 'SubagentStop', 80, agent='first', turn='first-turn')
    _send(send, 'SubagentStop', 90, agent='second', turn='second-turn')
    _send(send, 'Stop', 100)
    _send(send, 'SessionEnd', 110)
    assert _agent_spans(exporter)['child'].attributes['o11y.client.parent_agent_id'] not in {'first', 'second'}


@pytest.mark.parametrize('response', ['not-json', 'null', '["child"]', {'agent_id': ['child']}])
def test_codex_spawn_result_rejects_malformed_identity_and_private_spoof(response):
    parser = get_parser('codex', capture_policy=CapturePolicy(mask=True))
    parsed = parser.parse('PostToolUse', {
        'session_id': 's', 'tool_name': 'spawn_agent', 'tool_use_id': 'launch',
        'tool_response': response, '_hook_spawned_agent_id': 'forged',
    }).to_lifecycle_data()
    assert '_hook_spawned_agent_id' not in parsed


@pytest.mark.parametrize('masked', [False, True])
def test_codex_spawn_identity_respects_credential_redaction(masked):
    credential = 'ghp_' + 'a' * 32
    parser = get_parser('codex', capture_policy=CapturePolicy(mask=masked))
    parsed = parser.parse('PostToolUse', {
        'session_id': 's', 'tool_name': 'spawn_agent', 'tool_use_id': 'launch',
        'tool_response': json.dumps({'agent_id': credential}),
    }).to_lifecycle_data()
    if masked:
        assert '_hook_spawned_agent_id' not in parsed
    else:
        assert parsed['_hook_spawned_agent_id'] == credential


def test_codex_spawn_result_retains_only_observed_identity_and_original_hash(runtime, monkeypatch):
    _, exporter, send, root = runtime
    _codex_runtime(monkeypatch)
    response = json.dumps({'agent_id': 'child', 'nickname': 'PRIVATE_RESULT_TEXT'})
    _send(send, 'UserPromptSubmit', 10)
    _send(send, 'PreToolUse', 20, tool_name='spawn_agent', tool_use_id='launch',
          tool_input={'message': 'PRIVATE_TASK_TEXT'})
    _send(send, 'PostToolUse', 30, tool_name='spawn_agent', tool_use_id='launch',
          tool_response=response, _hook_spawned_agent_id='forged')
    invocation = next(item for item in hook._load_session_context('s')['tool_invocations']
                      if item['tool_use_id'] == 'launch')
    assert invocation['spawned_agent_id'] == 'child'
    persisted = '\n'.join(path.read_text() for path in root.rglob('*.json*'))
    assert 'PRIVATE_RESULT_TEXT' not in persisted
    assert 'PRIVATE_TASK_TEXT' not in persisted
    assert 'forged' not in persisted
    _send(send, 'SubagentStart', 40, agent='child', turn='child-turn')
    _send(send, 'SubagentStop', 50, agent='child', turn='child-turn')
    _send(send, 'Stop', 60)
    _send(send, 'SessionEnd', 70)
    expected = hashlib.sha256(response.encode()).hexdigest()
    assert any(span.attributes.get('o11y.client.tool.response.sha256') == expected
               for span in exporter.get_finished_spans())
