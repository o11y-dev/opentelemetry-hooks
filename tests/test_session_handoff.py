"""Session finalization must not acknowledge observations from a newer execution."""
from tests.runtime_support import set_invocation, set_paths
from tests.runtime_support import use_tracer
from tests.runtime_support import set_trace_delivery, use_trace_provider
import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from tests.runtime_support import app as hook
from otel_hooks.capture import CapturePolicy
from otel_hooks.timing import PersistedIdGenerator

import time


@pytest.mark.parametrize('provider_name', ['claude', 'cursor', 'windsurf', 'copilot',
                                           'gemini', 'codex', 'opencode', 'antigravity'])
@pytest.mark.parametrize('batch', [True, False])
def test_accepted_old_root_preserves_new_execution(tmp_path, monkeypatch, provider_name, batch):
    with patch.dict(os.environ, {}, clear=True):
        hook._load_otel_modules()
        for field, folder in (
            ('session_dir', '_SESSION_DIR'), ('batch_dir', '_BATCH_DIR'), ('lock_dir', '_LOCK_DIR'),
            ('local_spans_dir', '_LOCAL_SPANS_DIR'), ('state_dir', '_STATE_DIR'),
        ):
            set_paths(monkeypatch, hook, **{field: str(tmp_path / folder)})
        monkeypatch.setattr(hook, '_CAPTURE_POLICY', CapturePolicy())
        set_invocation(monkeypatch, hook, source=provider_name)
        set_invocation(monkeypatch, hook, event=None)
        monkeypatch.setattr(hook, '_load_config', lambda: {})
        monkeypatch.setattr(hook, '_apply_config_env', lambda config: None)
        monkeypatch.setattr(hook, '_configure_logging', lambda: None)
        monkeypatch.setattr(hook, '_batch_enabled', lambda: batch)
        monkeypatch.setattr(hook, '_resolve_repository_context', lambda data, **kwargs: {})
        monkeypatch.setattr(hook, '_init_tracing', lambda *args, **kwargs: True)
        monkeypatch.setattr(hook, '_flush_stale_sessions', lambda: None)
        set_trace_delivery(hook, lambda **kwargs: True)
        exporter = InMemorySpanExporter()
        sdk = TracerProvider(id_generator=PersistedIdGenerator())
        sdk.add_span_processor(SimpleSpanProcessor(exporter))
        use_trace_provider(hook, sdk)
        tracer = sdk.get_tracer('session-handoff')
        use_tracer(hook, tracer)

        def send(event, timestamp, **fields):
            payload = {'session_id': 'native-session', 'hook_event_name': event,
                       'timestamp_ns': timestamp, 'event_id': f'{event}:{timestamp}', **fields}
            monkeypatch.setattr(hook, '_load_input', lambda: payload)
            assert hook.main() == 0

        send('SessionStart', 10)
        send('UserPromptSubmit', 20)
        send('Stop', 30)
        old = hook._load_session_context('native-session')
        real_flush = hook._flush_session
        observed = {}

        def paused_flush(session_key, context, ide, **kwargs):
            # The root snapshot has been frozen; deliver a complete new native
            # execution before the paused old export can be acknowledged.
            if not observed:
                observed['old_id'] = context['session_span_id']
                send('SessionStart', 50)
                send('UserPromptSubmit', 60)
                send('PreToolUse', 70, tool_use_id='new-tool', tool_name='printf')
                observed['new'] = hook._load_session_context(session_key)
            return real_flush(session_key, context, ide, **kwargs)

        monkeypatch.setattr(hook, '_flush_session', paused_flush)
        send('SessionEnd', 40)
        current = hook._load_session_context('native-session')
        assert current is not None
        assert current['session_span_id'] == observed['new']['session_span_id']
        assert current['session_span_id'] != old['session_span_id']
        assert current['execution_epoch'] == old.get('execution_epoch', 0) + 1
        assert current['observation_revision'] == observed['new']['observation_revision']
        assert not current.get('finalizing')
        assert not current.get('pending_session_exports')
        journal = hook._load_batch_events('native-session_session')
        assert [entry['event'] for entry in journal] == ['SessionStart']
        assert journal[0]['timestamp_ns'] == 50
        monkeypatch.setattr(hook, '_flush_session', real_flush)
        send('PostToolUse', 80, tool_use_id='new-tool', tool_name='printf')
        send('Stop', 90)
        send('SessionEnd', 100)
        assert hook._load_session_context('native-session') is None
        roots = [span for span in exporter.get_finished_spans()
                 if span.attributes.get('o11y.span.role') == 'session']
        assert len(roots) == 2
        assert {(span.start_time, span.end_time) for span in roots} == {(10, 40), (50, 100)}
        spans = exporter.get_finished_spans()
        ids = {span.context.span_id for span in spans}
        assert all(span.parent is None or span.parent.span_id in ids for span in spans)
        sdk.shutdown()


def test_prior_export_ack_preserves_a_newly_queued_root(tmp_path, monkeypatch):
    """An accepted snapshot acknowledges its own file, not a stale whole list."""
    for field, folder in (
        ('session_dir', '_SESSION_DIR'), ('batch_dir', '_BATCH_DIR'), ('lock_dir', '_LOCK_DIR'),
    ):
        set_paths(monkeypatch, hook, **{field: str(tmp_path / folder)})
    batch_dir = Path(hook.context.paths.batch_dir)
    batch_dir.mkdir()
    prior = 'prior.session-export.json'
    successor = 'successor.session-export.json'
    (batch_dir / prior).write_text(json.dumps({'context': {'session_span_id': 'old'}, 'events': []}))
    (batch_dir / successor).write_text(json.dumps({'context': {'session_span_id': 'new'}, 'events': []}))
    context = {'session_span_id': 'current', 'pending_session_exports': [prior]}
    hook.store.write_session('native-session', context)

    def paused_flush(*args, **kwargs):
        hook._update_session_context('native-session', lambda latest: latest.update(
            session_span_id='successor', pending_session_exports=[prior, successor]))
        return True

    monkeypatch.setattr(hook, '_flush_session', paused_flush)
    assert hook._drain_prior_session_exports('native-session', context, 'claude')
    current = hook._load_session_context('native-session')
    assert current['session_span_id'] == 'successor'
    assert current['pending_session_exports'] == [successor]
    assert not (batch_dir / prior).exists()
    assert (batch_dir / successor).exists()


@pytest.mark.parametrize('observed_end', [True, False])
def test_root_timing_distinguishes_observed_end_from_idle_maintenance(tmp_path, monkeypatch, observed_end):
    with patch.dict(os.environ, {}, clear=True):
        hook._load_otel_modules()
        for field, folder in (
            ('session_dir', '_SESSION_DIR'), ('batch_dir', '_BATCH_DIR'), ('lock_dir', '_LOCK_DIR'),
            ('local_spans_dir', '_LOCAL_SPANS_DIR'), ('state_dir', '_STATE_DIR'),
        ):
            set_paths(monkeypatch, hook, **{field: str(tmp_path / folder)})
        monkeypatch.setattr(hook, '_CAPTURE_POLICY', CapturePolicy())
        monkeypatch.setattr(hook, '_resolve_repository_context', lambda data, **kwargs: {})
        set_trace_delivery(hook, lambda **kwargs: True)
        monkeypatch.setattr(hook, '_local_spans_enabled', lambda: False)
        monkeypatch.setattr(hook, '_state_ttl_seconds', lambda: 1)
        monkeypatch.setattr(time, 'time_ns', lambda: 100)
        exporter = InMemorySpanExporter()
        sdk = TracerProvider(id_generator=PersistedIdGenerator())
        sdk.add_span_processor(SimpleSpanProcessor(exporter))
        use_trace_provider(hook, sdk)
        start = {'session_id': 's', '_hook_event_time_ns': 10, '_hook_observed_time_ns': 10, '_hook_event_id': 'start'}
        hook._observe_session_start('s', start, 'antigravity')
        if observed_end:
            end = {'session_id': 's', '_hook_event_time_ns': 70, '_hook_observed_time_ns': 70, '_hook_event_id': 'end'}
            hook._journal_session_end('s', 'SessionEnd', end)
            assert hook._finalize_session('s', hook._load_session_context('s'), 'antigravity', end_data=end)
        else:
            os.utime(hook.store.session_path('s'), (0, 0))
            hook._flush_stale_sessions()
        assert hook._load_session_context('s') is None
        spans = exporter.get_finished_spans()
        roots = [s for s in spans if s.attributes.get('o11y.span.role') == 'session']
        assert len(roots) == 1
        root = roots[0]
        assert (root.start_time, root.end_time) == (10, 70 if observed_end else 100)
        assert root.attributes['o11y.timing.basis'] == ('matching_callback' if observed_end else 'maintenance_timeout')
        assert root.attributes['o11y.timing.inferred'] is not observed_end
        assert root.attributes.get('o11y.timing.missing_end', False) is not observed_end
        assert sum(s.attributes.get('o11y.client.hook.event') == 'SessionEnd' for s in spans) == int(observed_end)
        sdk.shutdown()
