"""Batch timing retains the original matching contract without suffix rescans."""
import random

import pytest

from otel_hooks import timing


PAIRS = {
    'PreToolUse': {'PostToolUse', 'PostToolUseFailure'},
    'BeforeShellExecution': {'AfterShellExecution'},
    'BeforeMCPExecution': {'AfterMCPExecution'},
    'SubagentStart': {'SubagentStop'}, 'BeforeModel': {'AfterModel'},
    'BeforeReadFile': {'AfterReadFile'}, 'BeforeFileEdit': {'AfterFileEdit'},
}


def entry(event, timestamp, **data):
    return {'event': event, 'timestamp_ns': timestamp, 'data': {'session_id': 's', **data}}


def reference(batch):
    """Frozen pre-optimization behavior, deliberately using the original scan."""
    def branch(data):
        return (data.get('session_id') or data.get('conversation_id'),
                data.get('agent_id') or data.get('subagent_id') or '')

    intervals, terminals = [], []
    for index, item in enumerate(batch):
        data = item.get('data') or {}
        invocation = data.get('tool_use_id') or data.get('tool_call_id') or data.get('call_id')
        ends = PAIRS.get(item.get('event'), set())
        later = [other for other in batch[index + 1:]
                 if branch(other.get('data') or {}) == branch(data)]
        terminal = next((other for other in later if other.get('event') in ends and (
            invocation and invocation == ((other.get('data') or {}).get('tool_use_id')
                                         or (other.get('data') or {}).get('tool_call_id')
                                         or (other.get('data') or {}).get('call_id'))
            or item.get('event') == 'SubagentStart' and data.get('agent_id'))), None)
        terminals.append(terminal)
        if terminal:
            intervals.append((terminal['timestamp_ns'], 'matching_callback', False))
        elif later:
            intervals.append((later[0]['timestamp_ns'], 'next_callback', bool(ends)))
        else:
            intervals.append((item['timestamp_ns'], 'observation', bool(ends)))
    return intervals, terminals


@pytest.mark.parametrize('batch,want', [
    ([], []),
    ([entry('PreToolUse', 10, tool_use_id='x'),
      entry('PreToolUse', 20, tool_use_id='x'),
      entry('PostToolUseFailure', 30, tool_use_id='x'),
      entry('PostToolUse', 40, tool_use_id='x')],
     [(30, 'matching_callback', False), (30, 'matching_callback', False),
      (40, 'next_callback', False), (40, 'observation', False)]),
    ([entry('PreToolUse', 100, tool_use_id='x'), entry('PostToolUse', 10, tool_use_id='x')],
     [(10, 'matching_callback', False), (10, 'observation', False)]),
    ([entry('BeforeShellExecution', 10), entry('AfterShellExecution', 20)],
     [(20, 'next_callback', True), (20, 'observation', False)]),
    ([entry('SubagentStart', 10, agent_id='child'), entry('Stop', 20),
      entry('SubagentStop', 40, agent_id='child')],
     [(40, 'matching_callback', False), (20, 'observation', False), (40, 'observation', False)]),
    ([entry('PreToolUse', 10, agent_id='a', tool_call_id='x'),
      entry('PostToolUse', 20, agent_id='b', tool_call_id='x'),
      entry('PostToolUse', 30, agent_id='a', call_id='x')],
     [(30, 'matching_callback', False), (20, 'observation', False), (30, 'observation', False)]),
])
def test_boundaries_preserve_first_matching_terminal_and_branch_order(batch, want):
    assert timing.batch_timing(batch)[0] == want
    assert [timing.matching_terminal(batch, i) for i in range(len(batch))] == reference(batch)[1]


def test_retry_rebuilds_after_appends_and_changed_records():
    batch = [entry('PreToolUse', 10, tool_use_id='x')]
    assert timing.batch_timing(batch)[0] == [(10, 'observation', True)]
    batch.append(entry('PostToolUse', 40, tool_use_id='x'))
    assert timing.batch_timing(batch)[0] == [(40, 'matching_callback', False), (40, 'observation', False)]
    batch[1]['data']['session_id'] = 'another-session'
    assert timing.batch_timing(batch)[0] == [(10, 'observation', True), (40, 'observation', False)]


def test_index_is_scoped_to_the_loaded_snapshot():
    batch = [entry('PreToolUse', 10, tool_use_id='x')]
    intervals, terminals = timing.batch_timing(batch)
    batch.append(entry('PostToolUse', 30, tool_use_id='x'))
    assert intervals == [(10, 'observation', True)]
    assert terminals == [None]
    fresh_intervals, fresh_terminals = timing.batch_timing(batch)
    assert fresh_intervals == [(30, 'matching_callback', False), (30, 'observation', False)]
    assert fresh_terminals[0] is batch[1]


@pytest.mark.parametrize('identity', [['x'], {'id': 'x'}, float('nan')])
def test_nonstandard_identity_values_keep_scan_behavior(identity):
    batch = [entry('PreToolUse', 10, tool_use_id=identity), entry('PostToolUse', 20, tool_use_id=identity)]
    assert timing.batch_timing(batch)[0] == reference(batch)[0]


def test_seeded_batches_match_original_intervals():
    rng = random.Random(97)
    events = list(PAIRS) + [name for names in PAIRS.values() for name in sorted(names)] + ['Stop']
    for _ in range(100):
        batch = []
        for _ in range(rng.randrange(80)):
            data = {rng.choice(['session_id', 'conversation_id']): rng.choice(['s', 't']),
                    rng.choice(['agent_id', 'subagent_id']): rng.choice(['', 'a', 'b'])}
            if rng.randrange(3):
                data[rng.choice(['tool_use_id', 'tool_call_id', 'call_id'])] = rng.choice(['x', 'y', 'z'])
            batch.append({'event': rng.choice(events), 'timestamp_ns': rng.randrange(1000), 'data': data})
        want_intervals, want_terminals = reference(batch)
        actual_intervals, actual_terminals = timing.batch_timing(batch)
        assert actual_intervals == want_intervals
        assert [id(item) if item is not None else None for item in actual_terminals] == [
            id(item) if item is not None else None for item in want_terminals]


def test_branch_lookups_grow_linearly_for_a_large_batch(monkeypatch):
    # Count real branch evaluations instead of imposing a noisy wall-clock limit.
    batch = [entry('PreToolUse' if i % 2 == 0 else 'PostToolUse', i, tool_use_id=str(i // 2))
             for i in range(512)]
    original = timing.branch
    calls = 0

    def counted_branch(data):
        nonlocal calls
        calls += 1
        return original(data)

    monkeypatch.setattr(timing, 'branch', counted_branch)
    actual = timing.batch_timing(batch)[0]
    assert actual[0] == (1, 'matching_callback', False)
    assert actual[-1] == (511, 'observation', False)
    assert calls <= len(batch) * 3
