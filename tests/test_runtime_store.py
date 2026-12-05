"""File transactions preserve observed ownership and exact retry snapshots."""
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import replace
import json
import multiprocessing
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


def test_short_lived_store_does_not_leave_context_bindings(store):
    isolated = copy_context()
    before = {key for key, _value in isolated.items()}
    def acquire():
        with store.session_lock('s'):
            pass
    isolated.run(acquire)
    assert {key for key, _value in isolated.items()} == before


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


@pytest.mark.parametrize('outer,key', [('generation', 'flush_x'), ('finalization', 'finalize_x')])
def test_known_legacy_lock_alias_reentry_holds_outer_file(store, outer, key):
    outer_lock = getattr(store, outer + '_lock')
    path = getattr(store, outer + '_lock_path')('x')
    store.settings = replace(store.settings, lock_timeout_seconds=0.01)
    with outer_lock('x'):
        assert path.exists()
        with store.session_lock(key):
            assert path.exists()
            with pytest.raises(RuntimeError, match='same state lock domain'):
                with store.session_lock(key):
                    pytest.fail('recursive session lock entered')
        assert path.exists()
        with store.session_lock(key):
            assert path.exists()
    assert not path.exists()


def test_same_domain_lock_reentry_still_rejects_nested_transaction(store):
    store.settings = replace(store.settings, lock_timeout_seconds=0.01)
    with store.session_lock('s'):
        with pytest.raises((RuntimeError, TimeoutError)):
            with store.session_lock('s'):
                pytest.fail('same-domain recursive lock entered')
        assert store.session_lock_path('s').exists()


def test_copied_context_cannot_claim_legacy_alias_reentry(store):
    store.settings = replace(store.settings, lock_timeout_seconds=0.01)
    with store.generation_lock('x'):
        def copied_lock():
            with pytest.raises(TimeoutError):
                with store.session_lock('flush_x'):
                    pytest.fail('copied context bypassed the physical lock')
        copy_context().run(copied_lock)
        assert store.generation_lock_path('x').exists()


def test_copied_context_does_not_keep_a_released_batch_ordering_guard(store):
    with store.batch_lock('g'):
        inherited = copy_context()
    assert not store.batch_lock_path('g').exists()
    def acquire_after_release():
        with store.session_lock('s'):
            assert store.session_lock_path('s').exists()
            with pytest.raises(RuntimeError, match='same state lock domain'):
                with store.session_lock('s'):
                    pytest.fail('recursive session lock entered')
        assert not store.session_lock_path('s').exists()
        with store.batch_lock('g'):
            with pytest.raises(RuntimeError, match='session lock'):
                with store.session_lock('s'):
                    pytest.fail('reverse lock ordering entered')
    inherited.run(acquire_after_release)
    assert not store.session_lock_path('s').exists()


def test_other_thread_cannot_claim_legacy_alias_reentry(store):
    store.settings = replace(store.settings, lock_timeout_seconds=0.01)
    with store.generation_lock('x'):
        def foreign_lock():
            with pytest.raises(TimeoutError):
                with store.session_lock('flush_x'):
                    pytest.fail('other thread bypassed the physical lock')
        inherited = copy_context()
        with ThreadPoolExecutor(max_workers=1) as workers:
            workers.submit(inherited.run, foreign_lock).result(timeout=3)
        assert store.generation_lock_path('x').exists()


@pytest.mark.skipif('fork' not in multiprocessing.get_all_start_methods(), reason='requires inherited fork context')
def test_forked_process_cannot_claim_inherited_legacy_alias_ownership(store):
    store.settings = replace(store.settings, lock_timeout_seconds=0.01)
    fork = multiprocessing.get_context('fork')
    receive, send = fork.Pipe(duplex=False)
    def child():
        try:
            with store.session_lock('flush_x'):
                send.send('acquired')
        except TimeoutError:
            send.send('blocked')
        finally:
            send.close()
    with store.generation_lock('x'):
        process = fork.Process(target=child)
        process.start()
        send.close()
        try:
            assert receive.poll(3), 'child lock probe did not finish'
            assert receive.recv() == 'blocked'
        finally:
            process.join(timeout=3)
            if process.is_alive():
                process.terminate()
                process.join(timeout=3)
            receive.close()
        assert process.exitcode == 0
        assert store.generation_lock_path('x').exists()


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


def test_batch_snapshot_does_not_publish_a_prior_execution_handoff_into_successor(store):
    prior = context()
    successor = context(session_span_id='3' * 16, execution_epoch=1, future_successor_field=True)
    store.write_session('s', successor)
    event = store.append_batch('g', 'Stop', callback())
    snapshot = store.snapshot_batch('g', prior)
    assert snapshot.records == (event,)
    assert prior == context()
    assert store.load_session('s') == successor
    assert 'batch_handoffs' not in store.load_session('s')


def test_batch_snapshot_checks_epoch_even_when_span_id_matches(store):
    prior = context()
    successor = context(execution_epoch=1)
    store.write_session('s', successor)
    store.append_batch('g', 'Stop', callback())
    store.snapshot_batch('g', prior)
    assert prior == context()
    assert store.load_session('s') == successor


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


def test_root_ack_retains_journal_append_when_revision_commit_failed(store, monkeypatch):
    current = context()
    store.write_session('s', current)
    store.append_batch('s_session', 'SessionStart', callback(10))
    snapshot = store.snapshot_root('s', current, execution_signature(current))
    with monkeypatch.context() as failed_write:
        def fail(*_args):
            raise OSError('fixture replacement failed')
        failed_write.setattr(os, 'replace', fail)
        def append_before_commit(latest):
            store.append_batch('s_session', 'SessionEnd', callback(30))
            latest['observation_revision'] += 1
        with pytest.raises(OSError):
            store.transact_session('s', append_before_commit)
    assert execution_signature(store.load_session('s')) == snapshot.expected_signature
    assert not store.ack_root(snapshot)
    assert store.load_session('s') is not None
    assert len(store.load_batch('s_session')) == 2
    assert (Path(store.paths.batch_dir) / snapshot.filename).exists()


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


def test_ack_prior_root_recognizes_successor_epoch_with_reused_span_id(store):
    prior = context()
    store.write_session('s', prior)
    store.append_batch('s_session', 'SessionEnd', callback())
    snapshot = store.snapshot_root('s', prior, execution_signature(prior))
    successor = context(execution_epoch=1, pending_session_exports=[snapshot.filename])
    store.write_session('s', successor)
    store.clear_batch('s_session')
    next_event = store.append_batch('s_session', 'SessionStart', callback(40))
    assert store.ack_root(snapshot)
    assert store.load_session('s') == {**successor, 'pending_session_exports': []}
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


@pytest.mark.parametrize('invalid', ['[1]', '1', '"not-an-object"', 'true', '[' * 2000 + ']' * 2000])
def test_malformed_stale_record_does_not_hide_a_valid_candidate(store, invalid):
    store.settings = StoreSettings(ttl_seconds=10, stale_flush_session_limit=1)
    store.write_session('valid', context(session_id='valid'))
    bad = store.session_path('bad')
    bad.write_text(invalid)
    os.utime(bad, (1, 1))
    os.utime(store.session_path('valid'), (2, 2))
    assert store.stale_sessions() == [(store.session_path('valid'), store.load_session('valid'))]
    assert bad.read_text() == invalid


@pytest.mark.parametrize('recent', [False, True])
def test_stale_record_recursion_failure_does_not_abort_other_candidates(store, monkeypatch, recent):
    store.settings = StoreSettings(ttl_seconds=10, stale_flush_session_limit=1)
    store.write_session('valid', context(session_id='valid', finalizing=recent))
    store.write_session('bad', context(session_id='bad', finalizing=recent))
    bad = store.session_path('bad')
    if not recent:
        os.utime(bad, (1, 1))
        os.utime(store.session_path('valid'), (2, 2))
    original_load = json.load
    def recursive_read(stream, *args, **kwargs):
        if Path(stream.name) == bad:
            raise RecursionError('fixture nested data')
        return original_load(stream, *args, **kwargs)
    monkeypatch.setattr(json, 'load', recursive_read)
    assert store.stale_sessions() == [(store.session_path('valid'), store.load_session('valid'))]
    assert bad.exists()


def test_stale_decode_budget_bounds_a_malformed_backlog(store, monkeypatch):
    store.settings = StoreSettings(ttl_seconds=10, stale_flush_session_limit=1)
    store.write_session('valid', context(session_id='valid'))
    for index in range(50):
        path = store.session_path(f'bad-{index}')
        path.write_text('[1]')
        os.utime(path, (index + 1, index + 1))
    os.utime(store.session_path('valid'), (100, 100))
    original_load = json.load
    reads = []
    def count_reads(stream, *args, **kwargs):
        reads.append(Path(stream.name))
        return original_load(stream, *args, **kwargs)
    monkeypatch.setattr(json, 'load', count_reads)
    store.stale_sessions()
    assert len(reads) <= 16
    assert len(list(Path(store.paths.session_dir).glob('bad-*.json'))) == 50


@pytest.mark.parametrize('empty', ['null', 'false', '0', '[]', '""', '{}'])
def test_empty_stale_documents_keep_baseline_cleanup_behavior(store, empty):
    store.settings = StoreSettings(ttl_seconds=10, stale_flush_session_limit=1)
    store.write_session('valid', context(session_id='valid'))
    path = store.session_path('empty')
    path.write_text(empty)
    os.utime(path, (1, 1))
    os.utime(store.session_path('valid'), (2, 2))
    assert store.stale_sessions()[0][0] == store.session_path('valid')
    assert not path.exists()


def test_recent_probe_window_does_not_starve_an_old_valid_session(store, monkeypatch):
    store.settings = StoreSettings(ttl_seconds=10, stale_flush_session_limit=1)
    for index in range(16):
        store.write_session(f'recent-{index}', context(session_id=f'recent-{index}'))
    store.write_session('old', context(session_id='old'))
    os.utime(store.session_path('old'), (1, 1))
    original_load = json.load
    reads = []
    def count_reads(stream, *args, **kwargs):
        reads.append(Path(stream.name))
        return original_load(stream, *args, **kwargs)
    monkeypatch.setattr(json, 'load', count_reads)
    assert store.stale_sessions()[0][0] == store.session_path('old')
    assert len(reads) == 17
