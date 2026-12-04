"""Exact native delegation results connect child sessions without fabricated hooks."""
import json

import pytest

import otel_hook as hook
from otel_hooks.capture import CapturePolicy
from otel_hooks.parsers.cursor import CursorEventAdapter
from tests import test_release_review as sdk_contracts


runtime = sdk_contracts.runtime


def cursor(runtime, monkeypatch, *, batch=True):
    tracer, exporter, send, root = runtime
    monkeypatch.setattr(hook, '_detect_ide', lambda data: 'cursor')
    monkeypatch.setattr(hook, '_batch_enabled', lambda: batch)

    def observe(session, event, timestamp, **fields):
        send(event, timestamp, session_id=session, conversation_id=session,
             generation_id=fields.pop('generation_id', session), **fields)

    return tracer, exporter, observe, root


def result(child, *, background=False, status='success'):
    return json.dumps({'status': status, 'agentId': child, 'durationMs': 12, 'isBackground': background})


def launch(send, parent, child, start, end, *, background=False):
    send(parent, 'preToolUse', start, tool_name='Subagent', tool_use_id=f'launch-{child}')
    send(parent, 'postToolUse', end, tool_name='Subagent', tool_use_id=f'launch-{child}',
         tool_output=result(child, background=background))


def unique(exporter):
    return {span.context.span_id: span for span in exporter.get_finished_spans()}


@pytest.mark.parametrize('policy', [CapturePolicy(), CapturePolicy(mode='full'),
                                 CapturePolicy(mode='full', mask=True),
                                 CapturePolicy(mode='full', exclude=('tool_output',))])
def test_exact_completed_results_deliver_nested_child_sessions(runtime, monkeypatch, policy):
    _, exporter, send, root = cursor(runtime, monkeypatch)
    monkeypatch.setattr(hook, '_CAPTURE_POLICY', policy)
    send('root', 'sessionStart', 10)
    send('root', 'preToolUse', 20, tool_name='Subagent', tool_use_id='root-launch')
    send('worker', 'preToolUse', 30, tool_name='Subagent', tool_use_id='worker-launch')
    send('leaf', 'preToolUse', 40, tool_name='Shell', tool_use_id='leaf-shell')
    send('leaf', 'postToolUse', 50, tool_name='Shell', tool_use_id='leaf-shell', tool_output='synthetic result')
    send('worker', 'postToolUse', 60, tool_name='Subagent', tool_use_id='worker-launch', tool_output=result('leaf'))
    send('root', 'postToolUse', 70, tool_name='Subagent', tool_use_id='root-launch', tool_output=result('worker'))
    send('root', 'sessionEnd', 80)
    spans = unique(exporter)
    assert len({span.context.trace_id for span in spans.values()}) == 1
    assert all(span.parent is None or span.parent.span_id in spans for span in spans.values())
    assert len(sdk_contracts.by_role(exporter, 'session')) == 1
    children = sdk_contracts.by_role(exporter, 'subagent')
    assert {span.attributes['o11y.client.session_id'] for span in children} == {'worker', 'leaf'}
    tools = {span.attributes['gen_ai.tool.call.id']: span for span in sdk_contracts.by_role(exporter, 'tool')}
    by_session = {span.attributes['o11y.client.session_id']: span for span in children}
    assert by_session['worker'].parent.span_id == tools['root-launch'].context.span_id
    assert by_session['leaf'].parent.span_id == tools['worker-launch'].context.span_id
    assert by_session['worker'].end_time == 70 and by_session['leaf'].end_time == 60
    assert all(span.attributes['o11y.timing.basis'] == 'native_tool_result'
               and span.attributes['o11y.timing.missing_end'] is True for span in children)
    events = [span.attributes.get('o11y.client.hook.event') for span in spans.values()]
    assert events.count('SessionStart') == 1 and events.count('SessionEnd') == 1
    assert 'SubagentStart' not in events and 'SubagentStop' not in events
    assert all(hook._load_session_context(session) is None for session in ('root', 'worker', 'leaf'))
    assert not list(root.rglob('*.jsonl')) and not list(root.rglob('*.identity.json'))


def test_child_model_state_does_not_inherit_its_parent_model(runtime, monkeypatch):
    _, exporter, send, _ = cursor(runtime, monkeypatch)
    send('root', 'afterAgentThought', 10, generation_id='thought', model_id='synthetic-parent-model')
    send('root', 'preToolUse', 20, tool_name='Subagent', tool_use_id='launch')
    send('child', 'preToolUse', 30, tool_name='Shell', tool_use_id='shell')
    send('child', 'postToolUse', 40, tool_name='Shell', tool_use_id='shell')
    send('root', 'postToolUse', 50, tool_name='Subagent', tool_use_id='launch', tool_output=result('child'))
    send('root', 'sessionEnd', 60)
    child = sdk_contracts.by_role(exporter, 'subagent')[0]
    shell = next(span for span in sdk_contracts.by_role(exporter, 'tool')
                 if span.attributes['gen_ai.tool.call.id'] == 'shell')
    assert 'gen_ai.request.model' not in child.attributes
    assert 'gen_ai.request.model' not in shell.attributes


def test_native_child_agent_identity_and_its_model_branch_remain_authoritative(runtime, monkeypatch):
    _, exporter, send, _ = cursor(runtime, monkeypatch)
    send('root', 'preToolUse', 10, tool_name='Subagent', tool_use_id='launch')
    send('child', 'afterAgentThought', 20, agent_id='native-agent-resource', model_id='synthetic-child-model')
    send('child', 'preToolUse', 30, agent_id='native-agent-resource', tool_name='Shell', tool_use_id='shell')
    send('child', 'postToolUse', 40, agent_id='native-agent-resource', tool_name='Shell', tool_use_id='shell')
    send('root', 'postToolUse', 50, tool_name='Subagent', tool_use_id='launch', tool_output=result('child'))
    send('root', 'sessionEnd', 60)
    child = sdk_contracts.by_role(exporter, 'subagent')[0]
    assert child.attributes['o11y.client.agent_id'] == 'native-agent-resource'
    assert child.attributes['gen_ai.request.model'] == 'synthetic-child-model'


def test_explicit_child_upstream_is_preserved_with_a_delegation_link(runtime, monkeypatch):
    _, exporter, send, _ = cursor(runtime, monkeypatch)
    send('root', 'preToolUse', 10, tool_name='Subagent', tool_use_id='launch')
    upstream_trace, upstream_parent = 'a' * 32, 'b' * 16
    send('child', 'preToolUse', 20, tool_name='Shell', tool_use_id='shell',
         traceparent=f'00-{upstream_trace}-{upstream_parent}-01')
    send('child', 'postToolUse', 30, tool_name='Shell', tool_use_id='shell')
    send('root', 'postToolUse', 40, tool_name='Subagent', tool_use_id='launch', tool_output=result('child'))
    send('root', 'sessionEnd', 50)
    child = sdk_contracts.by_role(exporter, 'subagent')[0]
    launcher = next(span for span in sdk_contracts.by_role(exporter, 'tool')
                    if span.attributes['gen_ai.tool.call.id'] == 'launch')
    assert child.context.trace_id == int(upstream_trace, 16)
    assert child.parent.span_id == int(upstream_parent, 16)
    assert any(link.context.span_id == launcher.context.span_id for link in child.links)


def test_native_child_id_does_not_match_another_sessions_sanitized_filename(runtime, monkeypatch):
    _, exporter, send, _ = cursor(runtime, monkeypatch)
    send('root', 'preToolUse', 10, tool_name='Subagent', tool_use_id='launch')
    send('child/a', 'preToolUse', 20, tool_name='Shell', tool_use_id='shell')
    send('child/a', 'postToolUse', 30, tool_name='Shell', tool_use_id='shell')
    original = hook._load_session_context('child/a')
    send('root', 'postToolUse', 40, tool_name='Subagent', tool_use_id='launch', tool_output=result('child?a'))
    send('root', 'sessionEnd', 50)
    retained = hook._load_session_context('child/a')
    assert retained['session_id'] == 'child/a' and retained['trace_id'] == original['trace_id']
    assert not retained.get('cursor_subagent') and not retained.get('finalizing')
    assert not sdk_contracts.by_role(exporter, 'subagent')


def test_later_child_work_is_not_truncated_by_an_earlier_completion_result(runtime, monkeypatch):
    _, exporter, send, _ = cursor(runtime, monkeypatch)
    send('root', 'preToolUse', 10, tool_name='Subagent', tool_use_id='launch')
    send('child', 'preToolUse', 20, tool_name='Shell', tool_use_id='first')
    send('child', 'postToolUse', 30, tool_name='Shell', tool_use_id='first')
    send('root', 'postToolUse', 40, tool_name='Subagent', tool_use_id='launch', tool_output=result('child'))
    send('child', 'preToolUse', 50, tool_name='Shell', tool_use_id='later')
    send('child', 'postToolUse', 60, tool_name='Shell', tool_use_id='later')
    send('root', 'sessionEnd', 70)
    retained = hook._load_session_context('child')
    assert retained and retained['last_event_time_ns'] == 60 and not retained.get('finalizing')
    assert not sdk_contracts.by_role(exporter, 'subagent')


def test_background_binding_survives_parent_ack_and_does_not_close_child(runtime, monkeypatch):
    tracer, exporter, send, _ = cursor(runtime, monkeypatch)
    send('root', 'sessionStart', 10)
    launch(send, 'root', 'child', 20, 30, background=True)
    send('root', 'sessionEnd', 40)
    root = sdk_contracts.by_role(exporter, 'session')[0]
    launcher = sdk_contracts.by_role(exporter, 'tool')[0]
    assert hook._load_session_context('root') is None
    send('child', 'preToolUse', 50, tool_name='Shell', tool_use_id='shell')
    send('child', 'postToolUse', 60, tool_name='Shell', tool_use_id='shell')
    state = hook._load_session_context('child')
    assert state['trace_id'] == f'{root.context.trace_id:032x}'
    assert state['upstream_parent_span_id'] == f'{launcher.context.span_id:016x}'
    assert not state.get('finalizing') and 'end_time_ns' not in state
    assert not sdk_contracts.by_role(exporter, 'subagent')
    # A later supported end closes the child; the launch success did not do so.
    send('child', 'sessionEnd', 70)
    child = sdk_contracts.by_role(exporter, 'subagent')[0]
    assert child.context.trace_id == root.context.trace_id and child.end_time == 70
    assert child.parent.span_id == launcher.context.span_id
    assert child.end_time > root.end_time
    assert hook._load_session_context('child') is None


def test_late_result_links_streamed_child_without_rewriting_exported_identity(runtime, monkeypatch):
    _, exporter, send, _ = cursor(runtime, monkeypatch, batch=False)
    send('root', 'preToolUse', 10, tool_name='Subagent', tool_use_id='launch')
    send('child', 'preToolUse', 20, tool_name='Shell', tool_use_id='shell')
    send('child', 'postToolUse', 30, tool_name='Shell', tool_use_id='shell')
    before = {span.context.span_id: (span.context.trace_id, span.parent, span.start_time, span.end_time)
              for span in exporter.get_finished_spans() if span.attributes.get('o11y.client.session_id') == 'child'}
    assert before
    send('root', 'postToolUse', 40, tool_name='Subagent', tool_use_id='launch', tool_output=result('child'))
    send('root', 'sessionEnd', 50)
    child = sdk_contracts.by_role(exporter, 'subagent')[0]
    launcher = next(span for span in sdk_contracts.by_role(exporter, 'tool')
                    if span.attributes['gen_ai.tool.call.id'] == 'launch')
    assert child.context.trace_id != launcher.context.trace_id
    assert any(link.context.trace_id == launcher.context.trace_id
               and link.context.span_id == launcher.context.span_id for link in child.links)
    for span in exporter.get_finished_spans():
        if span.context.span_id in before:
            assert before[span.context.span_id] == (span.context.trace_id, span.parent, span.start_time, span.end_time)


def test_child_failed_export_retries_with_the_same_parent_identity_and_time(runtime, monkeypatch):
    _, exporter, send, _ = cursor(runtime, monkeypatch)
    send('root', 'preToolUse', 10, tool_name='Subagent', tool_use_id='launch')
    send('child', 'preToolUse', 20, tool_name='Shell', tool_use_id='shell')
    send('child', 'postToolUse', 30, tool_name='Shell', tool_use_id='shell')
    send('root', 'postToolUse', 40, tool_name='Subagent', tool_use_id='launch', tool_output=result('child'))
    attempts = 0

    def fail_child(**kwargs):
        nonlocal attempts
        attempts += 1
        return attempts == 1

    monkeypatch.setattr(hook, '_force_flush_provider', fail_child)
    send('root', 'sessionEnd', 50)
    originals = [span for span in exporter.get_finished_spans()
                 if span.attributes.get('o11y.client.session_id') == 'child']
    assert originals and hook._load_session_context('child') is not None
    monkeypatch.setattr(hook, '_force_flush_provider', lambda **kwargs: True)
    send('root', 'sessionEnd', 60)
    for original in originals:
        copies = [span for span in exporter.get_finished_spans() if span.context == original.context]
        assert len(copies) >= 2
        assert all((span.parent, span.start_time, span.end_time, span.name,
                    span.attributes.get('gen_ai.request.model'), span.attributes.get('gen_ai.provider.name')) ==
                   (original.parent, original.start_time, original.end_time, original.name,
                    original.attributes.get('gen_ai.request.model'), original.attributes.get('gen_ai.provider.name'))
                   for span in copies)
    assert hook._load_session_context('child') is None


@pytest.mark.parametrize('fields', [
    {'tool_name': 'Other'}, {'hook_event_name': 'preToolUse'},
    {'tool_output': '{not json}'}, {'tool_output': json.dumps({'agentId': 'child', 'isBackground': 'false', 'status': 'success'})},
    {'tool_output': json.dumps({'agentId': [], 'isBackground': False, 'status': 'success'})},
    {'tool_output': json.dumps({'agentId': 'child', 'isBackground': False, 'status': 'arbitrary private prose'})},
    {'tool_output': json.dumps({'agentId': 'child', 'isBackground': False, 'status': {}})},
])
def test_parser_requires_the_typed_native_result_contract(fields):
    data = {'hook_event_name': 'postToolUse', 'tool_name': 'Subagent', 'tool_output': result('child'), **fields}
    event = data.pop('hook_event_name')
    parsed = CursorEventAdapter().parse(event, data).to_lifecycle_data()
    assert '_hook_cursor_child_result' not in parsed


def test_parser_omits_recognized_credentials_in_child_identity_and_drops_spoofed_metadata():
    secret = 'ghp_' + 'a' * 36
    adapter = CursorEventAdapter(CapturePolicy(mask=True))
    parsed = adapter.parse('postToolUse', {'tool_name': 'Subagent', 'tool_output': result(secret)}).to_lifecycle_data()
    assert '_hook_cursor_child_result' not in parsed
    parsed = adapter.parse('postToolUse', {'_hook_cursor_child_result': {'session_id': 'forged'}}).to_lifecycle_data()
    assert '_hook_cursor_child_result' not in parsed


def test_original_result_reparse_does_not_persist_arbitrary_private_metadata(runtime, monkeypatch):
    _, _, send, root = cursor(runtime, monkeypatch)
    monkeypatch.setattr(hook, '_CAPTURE_POLICY', CapturePolicy(mask=True))
    send('root', 'preToolUse', 10, tool_name='Subagent', tool_use_id='launch')
    secret = 'synthetic-private-value'
    send('root', 'postToolUse', 20, tool_name='Subagent', tool_use_id='launch',
         tool_output=result('child', status='API_KEY=' + secret),
         _hook_cursor_child_result={'session_id': 'forged', 'status': secret})
    persisted = '\n'.join(path.read_text() for path in root.rglob('*.json*'))
    assert secret not in persisted and 'forged' not in persisted
    assert all('cursor_child_result' not in item for item in hook._load_session_context('root')['tool_invocations'])
