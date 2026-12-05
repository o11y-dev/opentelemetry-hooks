"""Resolved Cursor model identities survive selection labels and delivery retries."""
from tests.runtime_support import set_trace_delivery

import json

import pytest

from tests.runtime_support import app as hook
from otel_hooks.capture import CapturePolicy
from otel_hooks.parsers.base import BaseParser
from otel_hooks.parsers.cursor import CursorEventAdapter
from tests import test_release_review as sdk_contracts


runtime = sdk_contracts.runtime
MODEL = 'provider-model-1'
VARIANT = 'cursor-provider-model-1-high'


@pytest.mark.parametrize('selection', ['Auto', 'auto', ' default ', 'DEFAULT'])
def test_cursor_selection_is_not_a_canonical_model(selection):
    payload = {'model': selection, 'requestModel': selection, 'modelName': selection}
    parsed = CursorEventAdapter().parse('afterAgentThought', payload).to_lifecycle_data()
    assert not any(field in parsed for field in ('request_model', 'model', 'model_name'))
    assert payload == {'model': selection, 'requestModel': selection, 'modelName': selection}
    assert BaseParser().parse('AfterAgentThought', {'model': selection}).lifecycle_data['model'] == selection


@pytest.mark.parametrize('selection', ['Auto', 'requested-model', None])
def test_cursor_resolved_model_precedes_selection_and_preserves_native_facts(selection):
    payload = {'model_id': MODEL, 'model': VARIANT, 'request_model': selection}
    parsed = CursorEventAdapter().parse('afterAgentThought', payload).to_lifecycle_data()
    assert parsed['request_model'] == MODEL
    assert parsed['model_id'] == MODEL
    assert parsed['model'] == VARIANT
    assert payload['request_model'] == selection


POLICIES = [
    pytest.param(CapturePolicy(), MODEL, id='metadata'),
    pytest.param(CapturePolicy(mode='full', mask=True), MODEL, id='masked-content'),
    pytest.param(CapturePolicy(mask=True, exclude=('model',)), MODEL, id='exclude-variant'),
    pytest.param(CapturePolicy(mask=True, max_string_length=8), MODEL, id='bounded-preview'),
    pytest.param(CapturePolicy(exclude=('model_id',)), VARIANT, id='exclude-resolved-id'),
    pytest.param(CapturePolicy(exclude=('model_id', 'model', 'request_model', 'model_name')), None,
                 id='exclude-model-evidence'),
]


@pytest.mark.parametrize('batch', [False, True])
@pytest.mark.parametrize('policy,expected', POLICIES)
def test_cursor_auto_exports_observed_model_under_capture_policy(runtime, monkeypatch, batch, policy, expected):
    _, exporter, send, root = runtime
    monkeypatch.setattr(hook, '_detect_ide', lambda data: 'cursor')
    monkeypatch.setattr(hook, '_batch_enabled', lambda: batch)
    monkeypatch.setattr(hook, '_CAPTURE_POLICY', policy)
    send('sessionStart', 10, model='default')
    send('beforeSubmitPrompt', 20, model='Auto', prompt='synthetic prompt')
    send('afterAgentThought', 30, model_id=MODEL, model=VARIANT, text='synthetic thought')
    assert hook._load_session_context('s').get('last_known_model') == expected
    persisted = '\n'.join(path.read_text() for path in root.rglob('*.json*'))
    if 'model_id' in policy.exclude:
        assert json.dumps(MODEL) not in persisted
    if 'model' in policy.exclude:
        assert json.dumps(VARIANT) not in persisted
    send('preToolUse', 40, model='default', tool_name='Read', tool_use_id='read-call')
    send('postToolUse', 50, model='default', tool_name='Read', tool_use_id='read-call')
    assert hook._load_session_context('s').get('last_known_model') == expected
    send('stop', 60, model='default')
    send('sessionEnd', 70, model='default')

    spans = exporter.get_finished_spans()
    thought = next(span for span in spans if span.attributes.get('o11y.client.hook.event') == 'AfterAgentThought')
    assert thought.attributes.get('gen_ai.request.model') == expected
    if expected:
        assert thought.attributes['o11y.model.basis'] == 'provider'
        for span in spans:
            if span.attributes.get('o11y.client.hook.event') in {'PostToolUse', 'Stop'}:
                assert span.attributes['gen_ai.request.model'] == expected
                assert span.attributes['o11y.model.basis'] == 'session'
        assert sdk_contracts.by_role(exporter, 'generation')[-1].attributes['gen_ai.request.model'] == expected
    assert all(span.attributes.get('gen_ai.request.model') not in {'Auto', 'auto', 'default'} for span in spans)
    preview = policy.max_string_length
    if 'model_id' not in policy.exclude:
        assert thought.attributes['hook.model_id'] == MODEL[:preview]
    else:
        assert 'hook.model_id' not in thought.attributes
    if 'model' not in policy.exclude:
        assert thought.attributes['hook.model'] == VARIANT[:preview]
        prompt = next(span for span in spans if span.attributes.get('o11y.client.hook.event') == 'UserPromptSubmit')
        assert prompt.attributes['hook.model'] == 'Auto'[:preview]
    else:
        assert 'hook.model' not in thought.attributes
    assert not policy.logs_enabled
    assert not list(root.rglob('*.jsonl'))


@pytest.mark.parametrize('batch', [False, True])
def test_cursor_placeholder_only_does_not_claim_resolved_model(runtime, monkeypatch, batch):
    _, exporter, send, _ = runtime
    monkeypatch.setattr(hook, '_detect_ide', lambda data: 'cursor')
    monkeypatch.setattr(hook, '_batch_enabled', lambda: batch)
    send('sessionStart', 10, model='default')
    send('beforeSubmitPrompt', 20, model='Auto')
    send('afterAgentThought', 30, model_id='auto', model='default')
    send('stop', 40, model='default')
    send('sessionEnd', 50, model='default')
    assert all('gen_ai.request.model' not in span.attributes for span in exporter.get_finished_spans())
    assert all('o11y.model.basis' not in span.attributes for span in exporter.get_finished_spans())


@pytest.mark.parametrize('batch', [False, True])
@pytest.mark.parametrize('provider,expected', [(None, 'anthropic'), ('synthetic-vendor', 'synthetic-vendor')])
def test_cursor_resolved_model_supplies_provider_without_overriding_native_vendor(
    runtime, monkeypatch, batch, provider, expected,
):
    _, exporter, send, _ = runtime
    monkeypatch.setattr(hook, '_detect_ide', lambda data: 'cursor')
    monkeypatch.setattr(hook, '_batch_enabled', lambda: batch)
    send('beforeSubmitPrompt', 10, model='Auto')
    fields = {'provider_name': provider} if provider else {}
    send('afterAgentThought', 20, model_id='claude-synthetic-resolved', model='cursor-synthetic-variant', **fields)
    send('stop', 30, model='default')
    send('sessionEnd', 40, model='default')
    thought = next(span for span in exporter.get_finished_spans()
                   if span.attributes.get('o11y.client.hook.event') == 'AfterAgentThought')
    assert thought.attributes['gen_ai.request.model'] == 'claude-synthetic-resolved'
    assert thought.attributes['gen_ai.provider.name'] == expected
    assert thought.attributes['o11y.model.basis'] == 'provider'


@pytest.mark.parametrize('batch', [False, True])
@pytest.mark.parametrize('policy', [CapturePolicy(), CapturePolicy(mode='full', mask=True),
                                   CapturePolicy(mask=True, exclude=('model',))])
def test_cursor_new_model_and_retry_retain_native_evidence(runtime, monkeypatch, batch, policy):
    _, exporter, send, _ = runtime
    monkeypatch.setattr(hook, '_detect_ide', lambda data: 'cursor')
    monkeypatch.setattr(hook, '_batch_enabled', lambda: batch)
    monkeypatch.setattr(hook, '_CAPTURE_POLICY', policy)
    send('beforeSubmitPrompt', 10, model='Auto')
    send('afterAgentThought', 20, model_id=MODEL, model=VARIANT)
    next_model = 'provider-model-2'
    send('afterAgentThought', 30, model_id=next_model, model='cursor-provider-model-2-low')
    send('preToolUse', 40, model='default', tool_name='Read', tool_use_id='read-call')
    send('postToolUse', 50, model='default', tool_name='Read', tool_use_id='read-call')
    assert hook._load_session_context('s')['last_known_model'] == next_model
    set_trace_delivery(monkeypatch, hook, lambda **kwargs: False)
    failed_start = len(exporter.get_finished_spans())
    send('stop', 60, model='default')
    failed = exporter.get_finished_spans()[failed_start:]
    assert failed
    frozen = {span.context.span_id: (span.context.trace_id, span.parent, span.start_time, span.end_time,
                                    dict(span.attributes)) for span in failed}
    assert sdk_contracts.by_role(exporter, 'generation')[-1].attributes['gen_ai.request.model'] == next_model
    retry_start = len(exporter.get_finished_spans())
    set_trace_delivery(monkeypatch, hook, lambda **kwargs: True)
    send('sessionEnd', 70, model='default')
    retried = {span.context.span_id: (span.context.trace_id, span.parent, span.start_time, span.end_time,
                                     dict(span.attributes))
               for span in exporter.get_finished_spans()[retry_start:]}
    assert all(retried[span_id] == identity for span_id, identity in frozen.items())
    thoughts = [span for span in exporter.get_finished_spans()
                if span.attributes.get('o11y.client.hook.event') == 'AfterAgentThought']
    assert {span.attributes['gen_ai.request.model'] for span in thoughts} == {MODEL, next_model}
    assert all(span.attributes['o11y.model.basis'] == 'provider' for span in thoughts)


@pytest.mark.parametrize('batch', [False, True])
def test_cursor_model_credential_is_omitted_before_persistence(runtime, monkeypatch, batch):
    _, exporter, send, root = runtime
    monkeypatch.setattr(hook, '_detect_ide', lambda data: 'cursor')
    monkeypatch.setattr(hook, '_batch_enabled', lambda: batch)
    monkeypatch.setattr(hook, '_CAPTURE_POLICY', CapturePolicy(mode='full', mask=True))
    credential = 'sk-' + 'syntheticcredential' * 3
    send('beforeSubmitPrompt', 10, model='Auto')
    send('afterAgentThought', 20, model_id=credential, model='default')
    assert credential not in '\n'.join(path.read_text() for path in root.rglob('*.json*'))
    send('stop', 30, model='default')
    send('sessionEnd', 40, model='default')
    assert credential not in json.dumps([dict(span.attributes) for span in exporter.get_finished_spans()])
    assert all('gen_ai.request.model' not in span.attributes for span in exporter.get_finished_spans())
