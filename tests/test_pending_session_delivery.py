"""Ended owners retry before later callbacks establish a fresh execution."""
from tests.runtime_support import set_trace_delivery
import json
import os
import time
from pathlib import Path

import pytest

from tests.runtime_support import app as hook
from otel_hooks.runtime.application import RuntimeApplication
from otel_hooks.capture import CapturePolicy
from tests import test_release_review as sdk_contracts


runtime = sdk_contracts.runtime
def _MAINTAIN_SESSIONS(tracer):
    return RuntimeApplication._flush_stale_sessions(hook, tracer)


def _FINALIZE_SESSION(*args, **kwargs):
    return RuntimeApplication._finalize_session(hook, *args, **kwargs)


def identity(span):
    return (span.context, span.parent, span.start_time, span.end_time,
            tuple(span.attributes.get(key) for key in (
                'gen_ai.request.model', 'gen_ai.provider.name', 'o11y.model.basis',
                'o11y.client.session_id', 'o11y.client.generation_id', 'gen_ai.tool.call.id',
            )))


def span_key(span):
    return span.context.trace_id, span.context.span_id


@pytest.mark.parametrize('batch', [False, True])
@pytest.mark.parametrize('session', ['s', 'synthetic:/native-session?'])
@pytest.mark.parametrize('known_model', [False, True])
def test_recovery_without_a_second_start_retains_both_tool_operations(
    runtime, monkeypatch, batch, session, known_model,
):
    _, exporter, _, _ = runtime
    monkeypatch.setattr(hook, '_detect_ide', lambda data: 'cursor')
    monkeypatch.setattr(hook, '_batch_enabled', lambda: batch)
    monkeypatch.setattr(hook, '_flush_stale_sessions', _MAINTAIN_SESSIONS)
    monkeypatch.setattr(hook, '_CAPTURE_POLICY', CapturePolicy(max_export_attempts=32))

    def observe(event, timestamp, *, scoped=True, **fields):
        data = {'hook_event_name': event, 'timestamp_ns': timestamp, **fields}
        if scoped:
            data.update(session_id=session, conversation_id=session, generation_id=session)
        monkeypatch.setattr(hook, '_load_input', lambda: data)
        assert hook.main() == 0

    set_trace_delivery(monkeypatch, hook, lambda **kwargs: False)
    observe('workspaceOpen', 5, scoped=False)
    observe('sessionStart', 10)
    model_a = {'model_id': 'synthetic-model-a'} if known_model else {}
    observe('preToolUse', 20, tool_name='Read', tool_use_id='first-tool', **model_a)
    observe('postToolUse', 30, tool_name='Read', tool_use_id='first-tool')
    observe('sessionEnd', 40)
    pending = hook._load_session_context(session)
    assert pending['finalizing'] is True and pending['end_reason'] == 'session_end'
    assert not pending.get('root_export_file')
    old_root_id = pending['session_span_id']
    attempted = {span_key(span): identity(span) for span in exporter.get_finished_spans()}
    assert attempted
    exporter.clear()
    set_trace_delivery(monkeypatch, hook, lambda **kwargs: True)

    # The next invocation exposes workspace/tool callbacks without a new
    # session-start or prompt boundary. Maintenance must first retire the end
    # already observed, rather than journal these tools as late callbacks.
    observe('workspaceOpen', 50, scoped=False)
    assert hook._load_session_context(session) is None
    model_b = {'model_id': 'synthetic-model-b'} if known_model else {}
    observe('preToolUse', 60, tool_name='Read', tool_use_id='second-tool', **model_b)
    observe('postToolUse', 70, tool_name='Read', tool_use_id='second-tool')
    observe('sessionEnd', 80)

    accepted = {span_key(span): span for span in exporter.get_finished_spans()}
    assert attempted.keys() <= accepted.keys()
    for key, value in attempted.items():
        assert identity(accepted[key]) == value
    tools = {span.attributes['gen_ai.tool.call.id']: span
             for span in accepted.values() if span.attributes.get('o11y.span.role') == 'tool'}
    assert set(tools) == {'first-tool', 'second-tool'}
    roots = [span for span in accepted.values() if span.attributes.get('o11y.span.role') == 'session']
    assert len(roots) == 2 and roots[0].context != roots[1].context
    old_root = next(span for span in roots if span.context.span_id == int(old_root_id, 16))
    assert (old_root.start_time, old_root.end_time) == (10, 40)
    assert old_root.attributes['o11y.timing.basis'] == 'matching_callback'
    assert tools['first-tool'].context.trace_id != tools['second-tool'].context.trace_id
    assert all(span.attributes['o11y.client.session_id'] == session for span in tools.values())
    assert tools['first-tool'].attributes.get('gen_ai.request.model') == ('synthetic-model-a' if known_model else None)
    assert tools['second-tool'].attributes.get('gen_ai.request.model') == ('synthetic-model-b' if known_model else None)
    starts = [span for span in accepted.values()
              if span.attributes.get('o11y.client.hook.event') == 'SessionStart']
    assert len(starts) == 1
    assert hook._load_session_context(session) is None
    assert not list(Path(hook._BATCH_DIR).glob('*.json*'))


@pytest.mark.parametrize('requested_end', [False, True])
def test_recent_unended_session_is_not_closed_by_retry_maintenance(runtime, monkeypatch, requested_end):
    tracer, exporter, send, _ = runtime
    send('SessionStart', 10)
    if requested_end:
        hook._update_session_context('s', lambda context: context.update(root_end_requested=True))
    original = hook._load_session_context('s')
    _MAINTAIN_SESSIONS(tracer)
    assert hook._load_session_context('s') == original
    assert not exporter.get_finished_spans()


@pytest.mark.parametrize('limit', [0, 1, 2])
def test_recent_inspection_and_finalize_attempts_obey_separate_bounds(runtime, monkeypatch, limit):
    tracer, _, _, _ = runtime
    now = time.time()
    for index in range(24):
        key = f'synthetic-session-{index:02}'
        context = hook._create_session_context(key, {'session_id': key}, 'cursor')
        if index < 4:
            hook._update_session_context(key, lambda latest: latest.update(finalizing=True))
        path = hook._session_path(key)
        os.utime(path, (now - index, now - index))
        assert context['session_id'] == key
    stale_key = 'synthetic-stale-session'
    hook._create_session_context(stale_key, {'session_id': stale_key}, 'cursor')
    os.utime(hook._session_path(stale_key), (now - 1000, now - 1000))
    monkeypatch.setenv('IDE_OTEL_STATE_TTL_SECONDS', '100')
    monkeypatch.setenv('IDE_OTEL_STALE_FLUSH_MAX_SESSIONS', str(limit))
    loads, attempts = [], []
    real_load = json.load

    def record_load(stream, *args, **kwargs):
        loads.append(stream.name)
        return real_load(stream, *args, **kwargs)

    monkeypatch.setattr(hook.json, 'load', record_load)
    monkeypatch.setattr(hook, '_finalize_session', lambda tracer, key, context, ide:
                        attempts.append((key, context.get('finalizing'))) or False)
    _MAINTAIN_SESSIONS(tracer)
    assert len(loads) == (16 if limit else 0)
    assert len(attempts) == limit
    assert all(finalizing is True and key != stale_key for key, finalizing in attempts)


def test_maintenance_candidate_cannot_finalize_a_concurrent_successor(runtime, monkeypatch):
    tracer, exporter, send, _ = runtime
    send('SessionStart', 10)
    old, _ = hook._update_session_context('s', lambda context: context.update(finalizing=True))
    finalized = []
    real_update = hook._update_session_context
    replaced = False

    def replace_owner_before_update(key, mutate):
        nonlocal replaced
        if key == 's' and not replaced:
            replaced = True
            fresh = hook._new_session_context({'session_id': key, '_hook_event_time_ns': 100}, 'claude')
            fresh.update(session_id=key, execution_epoch=old.get('execution_epoch', 0) + 1)
            hook._atomic_write_json(hook._session_path(key), fresh)
        return real_update(key, mutate)

    def record_finalize(tracer, key, context, ide):
        finalized.append(_FINALIZE_SESSION(tracer, key, context, ide))
        return finalized[-1]

    monkeypatch.setattr(hook, '_update_session_context', replace_owner_before_update)
    monkeypatch.setattr(hook, '_finalize_session', record_finalize)
    _MAINTAIN_SESSIONS(tracer)
    latest = hook._load_session_context('s')
    assert finalized == [False]
    assert latest['session_span_id'] != old['session_span_id']
    assert not latest.get('finalizing')
    assert not exporter.get_finished_spans()
