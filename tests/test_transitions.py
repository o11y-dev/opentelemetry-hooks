"""One transition owns generation selection and bounded correlation changes."""
from copy import deepcopy

import pytest

from otel_hooks.transitions import AllocatedIds, RoutingPolicy, prepare_event


def transition(state, event, data, mode=RoutingPolicy.BATCH):
    return prepare_event(
        state, event, data, session_key='s', provider='claude', routing_policy=mode,
        now_ns=100, ttl_seconds=86400, capture_content=False,
        allocated_ids=AllocatedIds(invocation='fixed-id'),
    )


@pytest.mark.parametrize('mode', list(RoutingPolicy))
def test_preparation_does_not_mutate_input_and_patch_preserves_unknown_fields(mode):
    state = {'root_agent_id': 'root', 'unknown': {'nested': ['retained']}}
    data = {'session_id': 's', '_hook_event_id': 'prompt'}
    before = deepcopy((state, data))
    result = transition(state, 'UserPromptSubmit', data, mode)
    assert (state, data) == before
    result.patch.apply(state)
    assert state['unknown'] == {'nested': ['retained']}
    assert result.decision.generation_key == 's_gen_1'
    assert state['last_seen_at_ns'] == 100


@pytest.mark.parametrize('mode', [RoutingPolicy.BATCH, RoutingPolicy.STREAM])
def test_prompt_replay_keeps_generation_and_emits_no_delivery(mode):
    state = {'current_generation': 'g', 'active_prompt_event_id': 'same',
             'pending_generations': ['g'], 'generation_count': 1}
    result = transition(state, 'UserPromptSubmit', {'_hook_event_id': 'same'}, mode)
    assert result.decision.duplicate
    assert result.decision.generation_key == 'g'
    assert result.intents == ()
    assert 'last_seen_at_ns' not in result.patch.changes


def test_batch_terminal_and_streaming_keep_distinct_pending_fallback():
    state = {'pending_generations': ['prior'], 'generation_count': 1}
    batch = transition(state, 'Stop', {}, RoutingPolicy.BATCH_TERMINAL)
    stream = transition(state, 'Stop', {}, RoutingPolicy.STREAM)
    assert batch.decision.generation_key == 'prior'
    assert stream.decision.generation_key == 's_gen_2'


def test_finalizing_observation_is_journaled_without_mutating_generation():
    state = {'finalizing': True, 'current_generation': 'g', 'observation_revision': 3}
    result = transition(state, 'PreToolUse', {'tool_use_id': 'late'})
    assert result.decision.data['_hook_deferred_callback']
    assert result.decision.generation_key is None
    assert [(i.kind, i.generation_key) for i in result.intents] == [('journal', 's_session')]
    result.patch.apply(state)
    assert state['observation_revision'] == 4
    assert state['current_generation'] == 'g'


def test_allocated_invocation_identity_is_deterministic_and_state_is_owned():
    state = {'current_generation': 'g', 'root_agent_id': 'parent', 'agent_invocations': []}
    first = transition(state, 'SubagentStart', {'subagent_type': 'worker'})
    second = transition(state, 'SubagentStart', {'subagent_type': 'worker'})
    assert first.decision.data['agent_id'] == second.decision.data['agent_id'] == 'hook:fixed-id'
    assert state['agent_invocations'] == []
    assert first.patch.changes['agent_invocations'][0]['parent_agent_id'] == 'parent'


def test_batch_handoff_routes_terminal_to_scope_and_keeps_original_journal():
    state = {'current_generation': 'later', 'batch_handoffs': {'g': {'installed': True}},
             'agent_invocations': [{'agent_id': 'child', 'generation_key': 'g', 'state': 'open'}]}
    result = transition(state, 'SubagentStop', {'agent_id': 'child'})
    assert result.decision.generation_key == 'g'
    assert result.decision.data['_batch_async_scope']
    assert [i.kind for i in result.intents] == ['stream']
    assert state['agent_invocations'][0]['state'] == 'open'


def test_mcp_result_facts_do_not_mutate_a_discarded_snapshot():
    state = {'current_generation': 'g', 'tool_invocations': [{
        'tool_use_id': 'call', 'provider': 'cursor', 'generation_key': 'g', 'state': 'open',
        'is_mcp': True, 'mcp_server': 'server', 'mcp_tool': 'read', 'tool_key': 'read',
        '_payload_facts': {'tool_input': {'length': 3}},
    }]}
    before = deepcopy(state)
    result = prepare_event(
        state, 'AfterMCPExecution', {'mcp_server': 'server', 'mcp_tool': 'read',
                                   'result_json': {'ok': True},
                                   '_payload_facts': {'result_json': {'length': 12, 'sha256': 'observed'}}},
        session_key='s', provider='cursor', routing_policy=RoutingPolicy.STREAM,
        now_ns=100, ttl_seconds=86400, capture_content=False,
        allocated_ids=AllocatedIds(invocation='fixed-id'),
    )
    assert result.decision.correlated
    assert state == before
    assert result.patch.changes['tool_invocations'][0]['_payload_facts']['result_json']['sha256'] == 'observed'


@pytest.mark.parametrize('finalizing', [True, False])
def test_malformed_old_seen_records_do_not_prevent_journaling_or_pruning(finalizing):
    state = {'finalizing': finalizing, 'seen_events': [None], 'current_generation': 'g'}
    before = deepcopy(state)
    result = transition(state, 'ErrorOccurred', {'_hook_event_id': 'error', '_hook_event_id_source': 'provider'})
    assert state == before
    assert [intent.kind for intent in result.intents] == ['journal']
    result.patch.apply(state)
    if not finalizing:
        assert all(isinstance(item, dict) for item in state['seen_events'])
