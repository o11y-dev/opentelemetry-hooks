"""Explicit subagent bindings remain bounded and reject conflicting owners."""
import json

import pytest

from otel_hooks.cursor_subagents import CursorSubagentBindings


def relation(child='child', parent='parent', **fields):
    return {
        'child_session_id': child, 'parent_session_id': parent,
        'parent_session_span_id': '1' * 16, 'parent_execution_epoch': 0,
        'parent_trace_id': '2' * 32, 'parent_span_id': '3' * 16,
        'observed_at_ns': 10, 'completed_at_ns': None,
        'background': True, 'status': 'running', **fields,
    }


@pytest.fixture
def registry(tmp_path):
    return CursorSubagentBindings(tmp_path / 'bindings', ttl_seconds=60)


def test_exact_native_identifiers_are_hashed_only_for_paths(registry):
    child = 'native/child ?/\u00e9'
    assert registry.register(relation(child=child), 10)
    files = list(registry.directory.iterdir())
    assert len(files) == 1 and files[0].suffix == '.json'
    assert len(files[0].stem) == 64 and child not in files[0].name
    record = registry.read(child, 10)
    assert record['child_session_id'] == child
    assert record['provider'] == 'cursor'
    record['parent_span_id'] = '9' * 16
    assert registry.read(child, 10)['parent_span_id'] == '3' * 16


@pytest.mark.parametrize('field,value', [
    ('child_session_id', ''), ('child_session_id', ['child']),
    ('parent_session_id', None), ('parent_trace_id', 'A' * 32),
    ('parent_trace_id', '0' * 32), ('parent_span_id', 'a' * 15),
    ('parent_session_span_id', '0' * 16), ('parent_execution_epoch', True),
    ('parent_execution_epoch', -1), ('observed_at_ns', 0),
    ('observed_at_ns', True), ('completed_at_ns', False),
    ('background', 1), ('status', {}), ('status', ''),
    ('provider', 'another-provider'), ('tool_output', {'body': 'synthetic-content'}),
])
def test_malformed_or_content_bearing_records_fail_closed(registry, field, value):
    assert not registry.register(relation(**{field: value}), 10)
    assert not registry.directory.exists()


@pytest.mark.parametrize('field,value', [
    ('parent_session_id', 'other-parent'), ('parent_session_span_id', '4' * 16),
    ('parent_execution_epoch', 1), ('parent_trace_id', '5' * 32),
    ('parent_span_id', '6' * 16),
])
def test_conflicting_parent_execution_or_launch_cannot_replace_first_owner(registry, field, value):
    assert registry.register(relation(), 10)
    assert not registry.register(relation(**{field: value}), 11)
    assert registry.read('child', 11)[field] == relation()[field]


def test_completion_is_recorded_once_and_initial_result_replay_cannot_reopen(registry):
    assert registry.register(relation(), 10)
    assert registry.claim_child('child', '7' * 16, 2, 10)
    completed = relation(observed_at_ns=20, completed_at_ns=20, background=False, status='success')
    assert registry.register(completed, 20)
    record = registry.read('child', 20)
    assert record['observed_at_ns'] == 10
    assert record['completed_at_ns'] == 20
    assert record['child_session_span_id'] == '7' * 16
    assert record['child_execution_epoch'] == 2
    assert registry.register(relation(), 21)
    assert registry.read('child', 21) == record
    assert not registry.register(relation(completed_at_ns=21, background=False, status='success'), 21)
    assert not registry.register({**completed, 'child_session_span_id': '8' * 16,
                                 'child_execution_epoch': 2}, 21)
    assert registry.read('child', 21) == record


def test_parent_sampling_flags_and_state_are_preserved_exactly(registry):
    fields = {'parent_trace_flags': '00', 'parent_tracestate': 'tenant=synthetic,other=value'}
    assert registry.register(relation(**fields), 10)
    record = registry.read('child', 10)
    assert all(record[key] == value for key, value in fields.items())
    persisted = json.loads(next(registry.directory.glob('*.json')).read_text())
    assert all(persisted[key] == value for key, value in fields.items())
    assert registry.register(relation(**fields, completed_at_ns=20, background=False, status='success'), 20)


@pytest.mark.parametrize('flags', [None, 0, True, '', '0', '000', '0A', 'gg'])
def test_malformed_parent_trace_flags_fail_closed(registry, flags):
    assert not registry.register(relation(parent_trace_flags=flags), 10)
    assert not registry.directory.exists()


@pytest.mark.parametrize('state', [None, [], {}, '\u00e9', 'a' * 8193,
                                 'tenant=value\rnext=value', 'tenant=value\nnext=value',
                                 'tenant=\x00value', 'tenant=\x1fvalue', 'tenant=\x7fvalue'])
def test_invalid_or_oversized_parent_state_fails_closed(registry, state):
    assert not registry.register(relation(parent_tracestate=state), 10)
    assert not registry.directory.exists()


def test_parent_state_header_limit_is_inclusive(registry):
    state = 'tenant=' + 'a' * 8185
    assert len(state) == 8192
    assert registry.register(relation(parent_tracestate=state), 10)
    assert registry.read('child', 10)['parent_tracestate'] == state


@pytest.mark.parametrize('fields', [{'parent_trace_flags': '00'}, {'parent_tracestate': 'tenant=changed'}])
def test_parent_trace_context_cannot_change_on_an_existing_binding(registry, fields):
    assert registry.register(relation(), 10)
    original = registry.read('child', 10)
    assert not registry.register(relation(**fields), 20)
    assert registry.read('child', 20) == original


def test_legacy_records_have_effective_parent_context_defaults(registry):
    assert registry.register(relation(), 10)
    path = next(registry.directory.glob('*.json'))
    stored = json.loads(path.read_text())
    stored.pop('parent_trace_flags')
    stored.pop('parent_tracestate')
    path.write_text(json.dumps(stored))
    record = registry.read('child', 10)
    assert record['parent_trace_flags'] == '01'
    assert record['parent_tracestate'] == ''
    assert registry.register(relation(), 20)
    assert not registry.register(relation(parent_trace_flags='00'), 20)
    assert not registry.register(relation(parent_tracestate='tenant=changed'), 20)
    assert registry.claim_child('child', '7' * 16, 2, 20)
    stored = json.loads(path.read_text())
    assert stored['parent_trace_flags'] == '01' and stored['parent_tracestate'] == ''


def test_child_execution_claim_is_immutable_and_native_id_reuse_fails_closed(registry):
    assert registry.register(relation(), 10)
    assert registry.claim_child('child', '7' * 16, 2, 10)
    assert registry.claim_child('child', '7' * 16, 2, 10)
    assert not registry.claim_child('child', '8' * 16, 2, 10)
    assert not registry.claim_child('child', '7' * 16, 3, 10)
    assert not registry.claim_child('missing', '7' * 16, 2, 10)
    assert not registry.claim_child('child', '0' * 16, 2, 10)
    assert not registry.claim_child('child', '7' * 16, True, 10)
    assert registry.read('child', 10)['child_execution_epoch'] == 2


def test_cycles_are_rejected_without_replacing_existing_edges(registry):
    assert not registry.register(relation(child='same', parent='same'), 10)
    assert registry.register(relation(child='a', parent='b'), 10)
    assert registry.register(relation(child='b', parent='c'), 10)
    assert not registry.register(relation(child='c', parent='a'), 10)
    assert registry.read('c', 10) is None
    assert registry.read('a', 10)['parent_session_id'] == 'b'


def test_active_records_are_not_evicted_at_the_limit(tmp_path):
    registry = CursorSubagentBindings(tmp_path / 'bindings', ttl_seconds=1, limit=2)
    assert registry.register(relation(child='a'), 10)
    assert registry.register(relation(child='b'), 10)
    assert not registry.register(relation(child='c'), 10)
    assert registry.register(relation(child='a', completed_at_ns=20, background=False, status='success'), 20)
    assert len(list(registry.directory.glob('*.json'))) == 2
    assert registry.read('a', 1_000_000_011) is None
    assert registry.register(relation(child='c', observed_at_ns=1_000_000_011), 1_000_000_011)
    assert len(list(registry.directory.glob('*.json'))) == 1


def test_disabled_ttl_retains_records_but_keeps_the_limit(tmp_path):
    registry = CursorSubagentBindings(tmp_path / 'bindings', ttl_seconds=0, limit=1)
    assert registry.register(relation(), 10)
    assert registry.read('child', 10**20)
    assert not registry.register(relation(child='other', observed_at_ns=10**20), 10**20)


def test_future_timestamps_are_not_accepted(registry):
    assert not registry.register(relation(observed_at_ns=11), 10)
    assert not registry.register(relation(completed_at_ns=11), 10)
    assert registry.read('child', True) is None


def test_oversized_encoded_unicode_identity_fails_before_persisting(registry):
    record = relation(child='\U0001f600' * 4096, parent='\U0001f601' * 4096)
    assert not registry.register(record, 10)
    assert not list(registry.directory.iterdir())
    assert registry.read(record['child_session_id'], 10) is None


def test_corrupt_record_is_preserved_without_becoming_an_owner(registry):
    assert registry.register(relation(), 10)
    path = next(registry.directory.glob('*.json'))
    path.write_text('{broken')
    assert registry.read('child', 10) is None
    assert not registry.register(relation(), 10)
    assert path.read_text() == '{broken'


def test_record_field_identity_and_provider_are_checked_on_read(registry):
    assert registry.register(relation(), 10)
    path = next(registry.directory.glob('*.json'))
    record = json.loads(path.read_text())
    record['child_session_id'] = 'different-child'
    path.write_text(json.dumps(record))
    assert registry.read('child', 10) is None
    record['child_session_id'] = 'child'
    record['provider'] = 'different-provider'
    path.write_text(json.dumps(record))
    assert registry.read('child', 10) is None


def test_scan_budget_fails_closed_in_a_damaged_directory(registry):
    registry.directory.mkdir()
    for number in range(257):
        (registry.directory / f'{number}.json').write_text('{}')
    assert not registry.register(relation(), 10)
    assert registry.read('child', 10) is None


def test_failed_atomic_write_never_claims_success_or_replaces_owner(registry, monkeypatch):
    assert registry.register(relation(), 10)
    original = registry.read('child', 10)

    def unavailable(record):
        raise PermissionError('synthetic unavailable directory')

    monkeypatch.setattr(registry, '_write', unavailable)
    assert not registry.register(relation(child='other'), 10)
    assert not registry.claim_child('child', '7' * 16, 2, 10)
    assert registry.read('child', 10) == original


@pytest.mark.parametrize('limit', [0, 129, True])
def test_record_limit_cannot_disable_bounding(tmp_path, limit):
    with pytest.raises(ValueError):
        CursorSubagentBindings(tmp_path, ttl_seconds=60, limit=limit)
