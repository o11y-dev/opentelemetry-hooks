"""File transactions preserve observed ownership and exact retry snapshots."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from otel_hooks.runtime.store import (
    ExecutionOwner, FileSessionStore, StoreSettings, execution_signature,
)


@pytest.fixture
def store(tmp_path):
    policy = tmp_path / 'state' / 'capture' / 'policy-id'
    paths = SimpleNamespace(
        state_dir=tmp_path / 'state', session_dir=policy / 'sessions', batch_dir=policy / 'batches',
        lock_dir=policy / 'locks', local_spans_dir=tmp_path / 'state' / 'local_spans',
        cleanup_marker=tmp_path / 'state' / 'last_cleanup',
    )
    return FileSessionStore(paths)


def context(**updates):
    return {'session_id': 's', 'session_span_id': '1' * 16, 'trace_id': '2' * 32,
            'ide': 'copilot', 'start_time_ns': 10, 'end_time_ns': 30,
            'execution_epoch': 0, 'observation_revision': 1,
            'future_extension': {'items': [1, 2]}, **updates}


def callback(timestamp=20):
    return {'session_id': 's', '_hook_event_time_ns': timestamp, '_hook_observed_time_ns': timestamp}


def test_transaction_retains_unknown_fields_and_rejects_stale_execution(store):
    store.write_session('s', context())
    result = store.transact_session('s', lambda latest: latest.update(generation_count=1),
                                    expected_owner=ExecutionOwner('1' * 16, 0))
    assert result.matched
    assert result.context['future_extension'] == {'items': [1, 2]}
    before = store.session_path('s').read_bytes()
    result = store.transact_session('s', lambda latest: latest.clear(),
                                    expected_owner=ExecutionOwner('3' * 16, 1))
    assert not result.matched
    assert store.session_path('s').read_bytes() == before


def test_equal_native_session_and_generation_ids_use_distinct_lock_domains(store):
    assert len({store.session_lock_path('s'), store.batch_lock_path('s'),
                store.generation_lock_path('s'), store.finalization_lock_path('s')}) == 4
    with store.session_lock('s'):
        store.append_batch('s', 'Stop', callback())
    assert len(store.load_batch('s')) == 1
    with store.batch_lock('s'):
        with pytest.raises(RuntimeError, match='session lock'):
            with store.session_lock('s'):
                pytest.fail('reverse lock order entered')


def test_ack_does_not_drop_callbacks_appended_during_export(store):
    store.append_batch('g', 'PreToolUse', callback(10))
    snapshot = store.snapshot_batch('g')
    with ThreadPoolExecutor(max_workers=1) as workers:
        appended = workers.submit(store.append_batch, 'g', 'PostToolUse', callback(20)).result(timeout=3)
    assert not store.ack_batch(snapshot)
    assert len(store.load_batch('g')) == 2  # Keep accepted records for at-least-once replay.
    result = store.ack_batch(snapshot, retire=True)
    assert not result and result.remaining == 1
    assert store.load_batch('g') == [appended]
    assert store.ack_batch(store.snapshot_batch('g'))
    assert not store.batch_path('g').exists()


def test_batch_snapshot_publishes_handoff_without_dropping_unknown_state(store):
    original = context()
    store.write_session('s', original)
    store.append_batch('g', 'Stop', callback())
    snapshot = store.snapshot_batch('g', original)
    assert original['batch_handoffs']['g'] == {'installed': False, 'pending': []}
    assert store.load_session('s')['future_extension'] == {'items': [1, 2]}
    assert snapshot.consumed == {snapshot.records[0]['span_id']}


def test_root_ack_refuses_new_observations_and_extends_frozen_snapshot(store):
    current = context()
    store.write_session('s', current)
    first = store.append_batch('s_session', 'SessionStart', callback(10))
    snapshot = store.snapshot_root('s', current, execution_signature(current))
    assert snapshot.events == (first,)
    store.transact_session('s', lambda latest: latest.update(observation_revision=2))
    second = store.append_batch('s_session', 'SessionEnd', callback(30))
    assert not store.ack_root(snapshot)
    assert store.load_session('s') is not None
    newest = store.load_session('s')
    latest_snapshot = store.snapshot_root('s', {**newest, 'end_time_ns': 999}, execution_signature(newest))
    assert latest_snapshot.filename == snapshot.filename
    assert latest_snapshot.context['end_time_ns'] == 30
    assert latest_snapshot.events == (first, second)
    assert store.ack_root(latest_snapshot)
    assert store.load_session('s') is None
    assert store.load_closed_session('s', 'copilot')['session_span_id'] == '1' * 16


def test_ack_prior_root_preserves_successor_context_and_callback_journal(store):
    prior = context()
    store.write_session('s', prior)
    store.append_batch('s_session', 'SessionEnd', callback())
    snapshot = store.snapshot_root('s', prior, execution_signature(prior))
    successor = context(session_span_id='3' * 16, execution_epoch=1, pending_session_exports=[snapshot.filename])
    store.write_session('s', successor)
    store.clear_batch('s_session')
    next_event = store.append_batch('s_session', 'SessionStart', callback(40))
    assert store.ack_root(snapshot)
    latest = store.load_session('s')
    assert latest['session_span_id'] == '3' * 16
    assert latest['future_extension'] == successor['future_extension']
    assert latest['pending_session_exports'] == []
    assert store.load_batch('s_session') == [next_event]


def test_atomic_replace_failure_does_not_overwrite_committed_session(store, monkeypatch):
    store.write_session('s', context())
    before = store.session_path('s').read_bytes()
    def fail(*_args):
        raise OSError('fixture replacement failed')
    monkeypatch.setattr(os, 'replace', fail)
    with pytest.raises(OSError):
        store.transact_session('s', lambda latest: latest.update(observation_revision=2))
    assert store.session_path('s').read_bytes() == before
    assert not store.session_lock_path('s').exists()


def test_append_precedes_session_commit_and_survives_failed_commit(store, monkeypatch):
    store.write_session('s', context())
    before = store.session_path('s').read_bytes()
    def fail(*_args):
        raise OSError('fixture replacement failed')
    monkeypatch.setattr(os, 'replace', fail)
    def transition(latest):
        store.append_batch('g', 'Stop', callback())
        latest['observation_revision'] += 1
    with pytest.raises(OSError):
        store.transact_session('s', transition)
    assert store.session_path('s').read_bytes() == before
    assert store.load_batch('g')[0]['event'] == 'Stop'


def test_lock_timeout_never_enters_an_unlocked_transaction(store):
    store.settings = replace(store.settings, lock_timeout_seconds=-1)
    path = store.session_lock_path('s')
    path.parent.mkdir(parents=True)
    path.write_text('already held')
    with pytest.raises(TimeoutError):
        with store.session_lock('s'):
            pytest.fail('timeout yielded the critical section')
    assert path.read_text() == 'already held'


def test_session_observation_keeps_terminal_with_its_original_execution(store):
    prior = context()
    successor = context(session_span_id='3' * 16, execution_epoch=1, start_time_ns=40)
    store.write_session('s', successor)
    owner = store.observe('s', 'copilot', 'SessionEnd', callback(30), prior,
                          lambda: pytest.fail('must not allocate a third execution'))
    assert owner.closed and owner.context == prior
    assert store.load_session('s') == successor
    queued = store.observation_snapshots('copilot').observations
    assert len(queued) == 1
    assert queued[0].record['context']['session_span_id'] == prior['session_span_id']


def test_late_callback_failure_is_bounded_and_quarantined_without_reidentifying(store):
    snapshot = store.queue_closed_observation('s', 'copilot', context(), 'SessionEnd', callback())
    original = json.loads(snapshot.path.read_text())
    assert not store.fail_observation(snapshot, max_attempts=2, policy_id='policy-id')
    retry = store.observation_snapshots('copilot').observations[0]
    assert retry.record['span_id'] == original['span_id']
    assert retry.record['timestamp_ns'] == original['timestamp_ns']
    assert store.fail_observation(retry, max_attempts=2, policy_id='policy-id')
    assert not retry.path.exists()
    quarantine = Path(store.paths.batch_dir) / (original['span_id'] + '.quarantine.json')
    record = json.loads(quarantine.read_text())
    assert record['record']['attempts'] == 2
    assert record['policy_id'] == 'policy-id'
    assert record['record']['context'] == original['context']


def test_invalid_callback_does_not_hide_valid_callbacks_or_other_providers(store):
    directory = Path(store.paths.session_dir).parent / 'closed-events'
    directory.mkdir(parents=True)
    (directory / '0000.json').write_text('{broken')
    other = store.queue_closed_observation('s', 'claude', context(ide='claude'), 'SessionEnd', callback())
    valid = store.queue_closed_observation('s', 'copilot', context(), 'SessionEnd', callback())
    scan = store.observation_snapshots('copilot')
    assert scan.observations == (valid,)
    assert scan.invalid_paths == (directory / '0000.json.invalid',)
    assert other.path.exists()
    store.ack_observation(valid)
    assert not valid.path.exists() and other.path.exists()


def test_cleanup_retains_ownership_pending_work_and_quarantine(store):
    store.settings = replace(store.settings, ttl_seconds=1, cleanup_interval_seconds=0)
    store.write_session('s', context())
    store.append_batch('owned', 'Stop', callback())
    store.append_batch('orphan', 'Stop', {'session_id': 'missing'})
    keep = [Path(store.paths.session_dir).parent / 'owners' / 'copilot' / 'alias.json',
            Path(store.paths.batch_dir) / 'pending.session-export.json',
            Path(store.paths.batch_dir) / 'failed.quarantine.json']
    for path in keep:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{}')
    identity = {'span_id': '4' * 16, 'trace_id': '2' * 32, 'unknown': [1]}
    store.save_export_identity('owned', identity)
    for path in [store.session_path('s'), store.batch_path('owned'), store.batch_path('orphan'),
                 store.identity_path('owned'), *keep]:
        os.utime(path, (1, 1))
    store.cleanup()
    assert store.load_session('s') == context()
    assert store.batch_path('owned').exists()
    assert store.load_export_identity('owned') == identity
    assert not store.batch_path('orphan').exists()
    assert all(path.exists() for path in keep)


def test_stale_selection_is_bounded_and_does_not_expire_recent_pending_sessions(store):
    store.settings = StoreSettings(ttl_seconds=10, stale_flush_session_limit=1)
    store.write_session('old', context(session_id='old'))
    store.write_session('new', context(session_id='new'))
    os.utime(store.session_path('old'), (1, 1))
    selected = store.stale_sessions()
    assert [item[0] for item in selected] == [store.session_path('old')]
    assert store.load_session('new') is not None
