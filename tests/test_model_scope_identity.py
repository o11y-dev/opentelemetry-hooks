"""Observed model identity belongs to its operation and survives delivery retries."""

import json

import pytest

from tests.runtime_support import app as hook
from otel_hooks.capture import CapturePolicy
from tests import test_release_review as sdk_contracts


runtime = sdk_contracts.runtime
MODEL_A = 'synthetic-model-a'
MODEL_B = 'synthetic-model-b'


def cursor(runtime, monkeypatch, batch):
    tracer, exporter, send, root = runtime
    monkeypatch.setattr(hook, '_detect_ide', lambda data: 'cursor')
    monkeypatch.setattr(hook, '_batch_enabled', lambda: batch)

    def observe(event, timestamp, **fields):
        send(event, timestamp, conversation_id='s', generation_id=fields.pop('generation_id', 's'), **fields)

    return tracer, exporter, observe, root


def tool_models(exporter):
    return {span.attributes['gen_ai.tool.call.id']: span.attributes.get('gen_ai.request.model')
            for span in sdk_contracts.by_role(exporter, 'tool')}


@pytest.mark.parametrize('batch', [False, True])
def test_cursor_tools_keep_the_model_observed_at_their_start(runtime, monkeypatch, batch):
    _, exporter, send, _ = cursor(runtime, monkeypatch, batch)
    send('sessionStart', 10, model='default')
    send('afterAgentThought', 20, generation_id='thought-a', model_id=MODEL_A)
    send('preToolUse', 30, tool_name='Read', tool_use_id='tool-a', model='default')
    send('postToolUse', 40, tool_name='Read', tool_use_id='tool-a', model='default')
    send('afterAgentThought', 50, generation_id='thought-b', model_id=MODEL_B)
    send('preToolUse', 60, tool_name='Read', tool_use_id='tool-b', model='default')
    send('postToolUse', 70, tool_name='Read', tool_use_id='tool-b', model='default')
    send('sessionEnd', 80, model='default')
    assert tool_models(exporter) == {'tool-a': MODEL_A, 'tool-b': MODEL_B}


@pytest.mark.parametrize('batch', [False, True])
def test_completed_tool_does_not_acquire_a_future_model(runtime, monkeypatch, batch):
    _, exporter, send, _ = cursor(runtime, monkeypatch, batch)
    send('preToolUse', 10, tool_name='Read', tool_use_id='unknown', model='default')
    send('postToolUse', 20, tool_name='Read', tool_use_id='unknown', model='default')
    send('afterAgentThought', 30, generation_id='thought-a', model_id=MODEL_A)
    send('sessionEnd', 40, model='default')
    assert tool_models(exporter) == {'unknown': None}


@pytest.mark.parametrize('batch', [False, True])
def test_child_observation_cannot_rewrite_parent_or_later_parent_tools(runtime, monkeypatch, batch):
    _, exporter, send, _ = cursor(runtime, monkeypatch, batch)
    send('afterAgentThought', 10, generation_id='thought-parent', model_id=MODEL_A)
    send('preToolUse', 20, tool_name='Task', tool_use_id='launch', model='default',
         tool_input={'subagent_type': 'generalPurpose', 'prompt': 'synthetic task'})
    send('subagentStart', 30, agent_id='child', subagent_type='generalPurpose', model='default')
    send('afterAgentThought', 40, generation_id='thought-child', agent_id='child', model_id=MODEL_B)
    send('preToolUse', 50, agent_id='child', tool_name='Read', tool_use_id='child-read', model='default')
    send('postToolUse', 60, agent_id='child', tool_name='Read', tool_use_id='child-read', model='default')
    send('subagentStop', 70, agent_id='child', subagent_type='generalPurpose', model='default')
    send('postToolUse', 80, tool_name='Task', tool_use_id='launch', model='default')
    send('preToolUse', 90, tool_name='Read', tool_use_id='parent-read', model='default')
    send('postToolUse', 100, tool_name='Read', tool_use_id='parent-read', model='default')
    send('sessionEnd', 110, model='default')
    assert tool_models(exporter) == {'launch': MODEL_A, 'child-read': MODEL_B, 'parent-read': MODEL_A}
    subagent = sdk_contracts.by_role(exporter, 'subagent')[0]
    assert 'gen_ai.request.model' not in subagent.attributes


@pytest.mark.parametrize('batch', [False, True])
def test_tool_retry_preserves_identity_provider_basis_and_times(runtime, monkeypatch, batch):
    tracer, exporter, send, _ = cursor(runtime, monkeypatch, batch)
    send('afterAgentThought', 10, generation_id='thought-a', model_id=MODEL_A, provider_name='synthetic-vendor-a')
    send('preToolUse', 20, tool_name='Read', tool_use_id='retry', model='default')
    monkeypatch.setattr(hook, '_force_flush_provider', lambda **kwargs: False)
    send('postToolUse', 30, tool_name='Read', tool_use_id='retry', model='default')
    if batch:
        assert not hook._flush_generation(tracer, 's', hook._load_session_context('s'), 'cursor')
    original = sdk_contracts.by_role(exporter, 'tool')[-1]
    assert original.attributes['gen_ai.request.model'] == MODEL_A
    assert original.attributes['gen_ai.provider.name'] == 'synthetic-vendor-a'
    assert original.attributes['o11y.model.basis'] == 'session'
    monkeypatch.setattr(hook, '_force_flush_provider', lambda **kwargs: True)
    send('afterAgentThought', 40, generation_id='thought-b', model_id=MODEL_B, provider_name='synthetic-vendor-b')
    send('sessionEnd', 50, model='default')
    copies = [span for span in sdk_contracts.by_role(exporter, 'tool') if span.context == original.context]
    assert len(copies) >= 2
    assert all((span.parent, span.start_time, span.end_time, dict(span.attributes)) ==
               (original.parent, original.start_time, original.end_time, dict(original.attributes)) for span in copies)


@pytest.mark.parametrize('provider', ['claude', 'cursor', 'codex', 'copilot', 'gemini', 'opencode', 'windsurf', 'antigravity'])
@pytest.mark.parametrize('batch', [False, True])
def test_operation_snapshot_is_shared_across_adapters(runtime, monkeypatch, provider, batch):
    _, exporter, send, _ = runtime
    monkeypatch.setattr(hook, '_detect_ide', lambda data: provider)
    monkeypatch.setattr(hook, '_batch_enabled', lambda: batch)
    send('BeforeModel', 10, model=MODEL_A)
    send('PreToolUse', 20, tool_name='Read', tool_use_id='read')
    send('PostToolUse', 30, tool_name='Read', tool_use_id='read')
    send('BeforeModel', 40, model=MODEL_B)
    send('SessionEnd', 50)
    assert tool_models(exporter) == {'read': MODEL_A}


@pytest.mark.parametrize('batch', [False, True])
@pytest.mark.parametrize('initial', [None, MODEL_A])
def test_matching_native_terminal_model_resolves_only_a_fallback_start(runtime, monkeypatch, batch, initial):
    _, exporter, send, _ = cursor(runtime, monkeypatch, batch)
    send('preToolUse', 10, tool_name='Read', tool_use_id='read', **({'model_id': initial} if initial else {}))
    send('postToolUse', 20, tool_name='Read', tool_use_id='read', model_id=MODEL_B)
    send('sessionEnd', 30, model='default')
    tool = sdk_contracts.by_role(exporter, 'tool')[0]
    assert tool.attributes['gen_ai.request.model'] == (initial or MODEL_B)
    assert tool.attributes['o11y.model.basis'] == 'provider'


@pytest.mark.parametrize('batch', [False, True])
def test_shell_aliases_keep_generic_operation_identity(runtime, monkeypatch, batch):
    _, exporter, send, _ = cursor(runtime, monkeypatch, batch)
    send('afterAgentThought', 10, generation_id='thought-a', model_id=MODEL_A)
    send('preToolUse', 20, tool_name='Shell', tool_use_id='shell', model='default')
    send('afterAgentThought', 30, generation_id='thought-b', model_id=MODEL_B)
    send('beforeShellExecution', 40, tool_use_id='shell', command='printf synthetic', model='default')
    send('afterShellExecution', 50, tool_use_id='shell', command='printf synthetic', output='synthetic', model='default')
    send('postToolUse', 60, tool_name='Shell', tool_use_id='shell', model='default')
    send('sessionEnd', 70, model='default')
    assert tool_models(exporter) == {'shell': MODEL_A}
    observations = [span for span in exporter.get_finished_spans()
                    if span.attributes.get('o11y.client.hook.event') in
                    {'PreToolUse', 'PostToolUse', 'BeforeShellExecution', 'AfterShellExecution'}]
    assert len(observations) == (4 if batch else 5)
    assert all(span.attributes['gen_ai.request.model'] == MODEL_A for span in observations)
    assert all(span.attributes['o11y.model.basis'] == 'session' for span in observations)


@pytest.mark.parametrize('batch', [False, True])
def test_generation_waits_for_native_model_and_freezes_on_first_export(runtime, monkeypatch, batch):
    tracer, exporter, send, _ = runtime
    monkeypatch.setattr(hook, '_detect_ide', lambda data: 'gemini')
    monkeypatch.setattr(hook, '_batch_enabled', lambda: batch)
    send('BeforeAgent', 10, prompt='synthetic prompt')
    send('BeforeModel', 20, model=MODEL_A)
    monkeypatch.setattr(hook, '_force_flush_provider', lambda **kwargs: False)
    send('AfterAgent', 30)
    original = sdk_contracts.by_role(exporter, 'generation')[-1]
    assert original.attributes['gen_ai.request.model'] == MODEL_A
    hook._update_session_context('s', lambda state: hook.enrichment.remember_model_observation(state, {'model': MODEL_B}))
    monkeypatch.setattr(hook, '_force_flush_provider', lambda **kwargs: True)
    if batch:
        assert hook._flush_generation(tracer, 's_gen_1', hook._load_session_context('s'), 'gemini')
    else:
        assert hook._emit_streaming_event(tracer, 's', 'AfterAgent', {'_replay_only': True}, 'gemini', None)
    copies = [span for span in sdk_contracts.by_role(exporter, 'generation') if span.context == original.context]
    assert len(copies) >= 2
    assert all(span.attributes['gen_ai.request.model'] == MODEL_A for span in copies)


@pytest.mark.parametrize('batch', [False, True])
def test_private_model_snapshot_is_recomputed_and_redacted_before_persistence(runtime, monkeypatch, batch):
    _, exporter, send, root = cursor(runtime, monkeypatch, batch)
    monkeypatch.setattr(hook, '_CAPTURE_POLICY', CapturePolicy(mask=True))
    secret = 'ghp_' + 'a' * 36
    monkeypatch.setenv('CLAUDE_MODEL', secret)
    send('preToolUse', 10, tool_name='Read', tool_use_id='read',
         _hook_model_identity={'model': 'forged-model', 'provider': 'forged-vendor', 'basis': 'provider'},
         _hook_model_exported=True)
    persisted = '\n'.join(path.read_text() for path in root.rglob('*.json*'))
    assert secret not in persisted
    assert 'forged-model' not in persisted
    state = hook._load_session_context('s')
    descriptor = state['tool_invocations'][0]['_hook_model_identity']
    assert set(descriptor) == {'model', 'provider', 'basis'}
    assert all(value is None or isinstance(value, str) for value in descriptor.values())
    send('postToolUse', 20, tool_name='Read', tool_use_id='read')
    send('sessionEnd', 30)
    assert secret not in json.dumps([dict(span.attributes) for span in exporter.get_finished_spans()])


@pytest.mark.parametrize('batch', [False, True])
def test_model_snapshot_precedes_a_later_callback_between_observation_and_buffering(runtime, monkeypatch, batch):
    _, exporter, send, _ = cursor(runtime, monkeypatch, batch)
    send('afterAgentThought', 10, generation_id='thought-a', model_id=MODEL_A)
    name = '_buffer_session_event' if batch else '_prepare_streaming_session_event'
    prepare = getattr(hook, name)
    injected = False

    def interleave(session, event, data, ide, **kwargs):
        nonlocal injected
        if event == 'PreToolUse' and not injected:
            injected = True
            send('afterAgentThought', 30, generation_id='thought-b', model_id=MODEL_B)
        return prepare(session, event, data, ide, **kwargs)

    monkeypatch.setattr(hook, name, interleave)
    send('preToolUse', 20, tool_name='Read', tool_use_id='read', model='default')
    send('postToolUse', 40, tool_name='Read', tool_use_id='read', model='default')
    send('sessionEnd', 50, model='default')
    assert injected
    assert tool_models(exporter) == {'read': MODEL_A}


@pytest.mark.parametrize('batch', [False, True])
def test_model_fallback_does_not_cross_adapter_identity_with_the_same_session_id(runtime, monkeypatch, batch):
    _, exporter, send, _ = runtime
    monkeypatch.setattr(hook, '_batch_enabled', lambda: batch)
    send('BeforeModel', 10, model=MODEL_A)
    monkeypatch.setattr(hook, '_detect_ide', lambda data: 'cursor')
    send('beforeSubmitPrompt', 20, model='Auto')
    send('preToolUse', 30, tool_name='Read', tool_use_id='read', model='default')
    send('postToolUse', 40, tool_name='Read', tool_use_id='read', model='default')
    send('sessionEnd', 50, model='default')
    assert tool_models(exporter) == {'read': None}


@pytest.mark.parametrize('batch', [False, True])
def test_stale_branch_model_expires_with_the_session_correlation_ttl(runtime, monkeypatch, batch):
    _, exporter, send, _ = cursor(runtime, monkeypatch, batch)
    send('afterAgentThought', 10, generation_id='thought-a', model_id=MODEL_A)

    def expire(state):
        for observation in state['model_observations'].values():
            observation['observed_at_ns'] = 1

    hook._update_session_context('s', expire)
    monkeypatch.setenv('IDE_OTEL_STATE_TTL_SECONDS', '1')
    send('preToolUse', 20, tool_name='Read', tool_use_id='read', model='default')
    send('postToolUse', 30, tool_name='Read', tool_use_id='read', model='default')
    send('sessionEnd', 40, model='default')
    assert tool_models(exporter) == {'read': None}


@pytest.mark.parametrize('agent', [['child'], {'id': 'child'}])
def test_unusual_branch_ids_do_not_break_model_observation(agent):
    state = {'ide': 'cursor'}
    hook.enrichment.remember_model_observation(state, {'model': MODEL_A, 'agent_id': agent})
    assert hook.enrichment.effective_model_provider({'agent_id': agent}, state) == (MODEL_A, None, 'session')
    assert hook.enrichment.effective_model_provider({}, state) == (None, None, None)


def test_branch_observation_cache_is_bounded():
    state = {'ide': 'cursor'}
    for number in range(130):
        hook.enrichment.remember_model_observation(state, {'model': MODEL_A, 'agent_id': f'child-{number}'})
    assert len(state['model_observations']) == 128
    assert hook.enrichment.effective_model_provider({'agent_id': 'child-0'}, state) == (None, None, None)
    assert hook.enrichment.effective_model_provider({'agent_id': 'child-129'}, state) == (MODEL_A, None, 'session')


def test_model_cache_keeps_unsanitized_session_and_conversation_identity_separate():
    state = {'ide': 'cursor', 'session_id': 'native/session'}
    original = {'session_id': 'native/session', 'conversation_id': 'conversation-a'}
    hook.enrichment.remember_model_observation(state, {**original, 'model': MODEL_A})
    assert hook.enrichment.effective_model_provider(original, state) == (MODEL_A, None, 'session')
    assert hook.enrichment.effective_model_provider({**original, 'session_id': 'native?session'}, state) == (None, None, None)
    assert hook.enrichment.effective_model_provider({**original, 'conversation_id': 'conversation-b'}, state) == (None, None, None)


@pytest.mark.parametrize('batch', [False, True])
@pytest.mark.parametrize('known', [False, True])
def test_late_native_terminal_cannot_relabel_an_already_attempted_tool_or_generation(
    runtime, monkeypatch, batch, known,
):
    tracer, exporter, send, _ = cursor(runtime, monkeypatch, batch)
    if known:
        send('afterAgentThought', 10, generation_id='thought-a', model_id=MODEL_A, provider_name='synthetic-vendor-a')
    send('preToolUse', 20, tool_name='Read', tool_use_id='late', model='default')
    monkeypatch.setattr(hook, '_force_flush_provider', lambda **kwargs: False)
    if batch:
        assert not hook._flush_generation(tracer, 's', hook._load_session_context('s'), 'cursor')
    else:
        send('stop', 30, model='default')
    attempted = [span for span in exporter.get_finished_spans()
                 if span.attributes.get('o11y.span.role') in {'tool', 'generation'}]
    assert attempted
    assert any(span.attributes.get('o11y.span.role') == 'tool' for span in attempted)
    assert any(span.attributes.get('o11y.span.role') == 'generation' for span in attempted)
    expected = MODEL_A if known else None
    assert all(span.attributes.get('gen_ai.request.model') == expected for span in attempted)
    monkeypatch.setattr(hook, '_force_flush_provider', lambda **kwargs: True)
    send('postToolUse', 40, tool_name='Read', tool_use_id='late', model_id=MODEL_B,
         provider_name='synthetic-vendor-b', response_model=MODEL_B)
    send('sessionEnd', 50, model='default')
    for original in attempted:
        copies = [span for span in exporter.get_finished_spans() if span.context == original.context]
        assert len(copies) >= 2
        observed = [(span.parent, span.start_time, span.end_time,
                     span.attributes.get('gen_ai.request.model'), span.attributes.get('gen_ai.provider.name'),
                     span.attributes.get('o11y.model.basis')) for span in copies]
        expected_identity = (original.parent, original.start_time, original.end_time,
                             original.attributes.get('gen_ai.request.model'), original.attributes.get('gen_ai.provider.name'),
                             original.attributes.get('o11y.model.basis'))
        assert observed == [expected_identity] * len(copies)


@pytest.mark.parametrize('batch', [False, True])
@pytest.mark.parametrize('before,after', [('beforeShellExecution', 'afterShellExecution'),
                                        ('beforeMCPExecution', 'afterMCPExecution')])
def test_dedicated_tool_terminal_keeps_its_start_snapshot(runtime, monkeypatch, batch, before, after):
    _, exporter, send, _ = cursor(runtime, monkeypatch, batch)
    send('afterAgentThought', 10, generation_id='thought-a', model_id=MODEL_A)
    send(before, 20, tool_use_id='dedicated', command='printf synthetic', tool_name='synthetic-tool')
    send('afterAgentThought', 30, generation_id='thought-b', model_id=MODEL_B)
    send(after, 40, tool_use_id='dedicated', command='printf synthetic', tool_name='synthetic-tool')
    send('sessionEnd', 50, model='default')
    assert tool_models(exporter) == {'dedicated': MODEL_A}
    terminal = next(span for span in exporter.get_finished_spans()
                    if span.attributes.get('o11y.client.hook.event') in {'AfterShellExecution', 'AfterMCPExecution'})
    assert terminal.attributes['gen_ai.request.model'] == MODEL_A


@pytest.mark.parametrize('batch', [False, True])
def test_child_prompt_generation_uses_its_own_later_native_model(runtime, monkeypatch, batch):
    _, exporter, send, _ = cursor(runtime, monkeypatch, batch)
    send('afterAgentThought', 10, generation_id='parent-model', model_id=MODEL_A)
    send('beforeSubmitPrompt', 20, agent_id='child', generation_id='child-generation', model='Auto')
    send('afterAgentThought', 30, agent_id='child', generation_id='child-generation', model_id=MODEL_B)
    send('stop', 40, agent_id='child', generation_id='child-generation', model='default')
    send('sessionEnd', 50, model='default')
    generation = next(span for span in sdk_contracts.by_role(exporter, 'generation')
                      if span.attributes['o11y.client.generation_id'] == 'child-generation')
    assert generation.attributes['gen_ai.request.model'] == MODEL_B


@pytest.mark.parametrize('batch', [False, True])
def test_session_start_observation_does_not_acquire_a_future_model(runtime, monkeypatch, batch):
    _, exporter, send, _ = cursor(runtime, monkeypatch, batch)
    send('sessionStart', 10, model='default')
    send('afterAgentThought', 20, generation_id='thought-a', model_id=MODEL_A)
    send('sessionEnd', 30, model='default')
    starts = [span for span in exporter.get_finished_spans()
              if span.attributes.get('o11y.client.hook.event') == 'SessionStart']
    assert starts
    assert all('gen_ai.request.model' not in span.attributes for span in starts)
