"""Lifecycle decisions use the settings supplied by their owning runtime."""
import hashlib

import pytest

from otel_hooks.lifecycle import (
    SessionEventDeduplicator, ToolInvocationCorrelator, correlate_native_subagent_launch,
)


@pytest.mark.parametrize("ttl_seconds,duplicate", [(1, False), (5, True)])
def test_explicit_ttl_controls_deduplication_and_invocation_retention(ttl_seconds, duplicate):
    started_at = 1_000_000_000
    session = {
        "tool_invocations": [{"tool_use_id": "old-tool", "updated_at_ns": started_at}],
        "agent_invocations": [{"agent_id": "old-agent", "updated_at_ns": started_at}],
    }
    first = SessionEventDeduplicator(session, "generation", started_at, ttl_seconds=ttl_seconds)
    assert not first.seen("callback")

    later = SessionEventDeduplicator(session, "generation", 3_000_000_000, ttl_seconds=ttl_seconds)
    assert later.seen("callback") is duplicate
    assert bool(session["tool_invocations"]) is duplicate
    assert bool(session["agent_invocations"]) is duplicate
    assert len(session["seen_events"]) == 1


@pytest.mark.parametrize("capture_content", [False, True])
def test_explicit_capture_setting_controls_correlated_error_content(capture_content):
    session = {}
    pre = {"tool_name": "MCP:search", "tool_use_id": "call-1"}
    ToolInvocationCorrelator(
        session, "cursor", "generation", 1, ttl_seconds=86400, capture_content=capture_content,
    ).prepare("PreToolUse", pre)
    after = ToolInvocationCorrelator(
        session, "cursor", "generation", 2, ttl_seconds=86400, capture_content=capture_content,
    ).prepare("AfterMCPExecution", {
        "tool_name": "search", "mcp_server_name": "server", "duration": 0, "error": "callback failed",
    })
    assert after.correlated

    post = ToolInvocationCorrelator(
        session, "cursor", "generation", 3, ttl_seconds=86400, capture_content=capture_content,
    ).prepare("PostToolUseFailure", pre)
    assert post.data["error_length"] == len("callback failed")
    assert post.data["error_sha256"] == hashlib.sha256(b"callback failed").hexdigest()
    assert post.data["mcp_server"] == "server"
    assert post.data["duration_ms"] == 0.0
    assert post.data["status"] == "error"
    assert ("error" in post.data) is capture_content
    assert ("error" in session["tool_invocations"][0]) is capture_content


def _native_agent_launch_state(*, owner='outer', provider='claude'):
    state = {'root_agent_id': 'root', 'agent_invocations': [
        {'agent_id': 'outer', 'state': 'open', 'generation_key': 'generation', 'updated_at_ns': 1},
    ]}
    ToolInvocationCorrelator(state, provider, 'generation', 1, ttl_seconds=86400, capture_content=False).prepare(
        'PreToolUse', {'tool_use_id': 'launch', 'tool_name': 'Agent', 'agent_id': owner})
    return state


def _claim_native_launch(state, **fields):
    return correlate_native_subagent_launch(
        state, 'claude', 'SubagentStart', {'agent_id': 'child', **fields}, 2, ttl_seconds=86400,
    )


def test_unique_claude_launch_is_claimed_once_and_duplicate_restores_provenance():
    state = _native_agent_launch_state()
    prepared = _claim_native_launch(state, parent_agent_id='outer')
    assert prepared['parent_agent_id'] == 'outer'
    assert prepared['_hook_parent_agent_id_source'] == 'provider'
    assert prepared['_hook_launch_generation_key'] == 'generation'
    assert state['tool_invocations'][0]['invoked_agent_id'] == 'child'
    ToolInvocationCorrelator(state, 'claude', 'generation', 2, ttl_seconds=86400, capture_content=False).prepare(
        'SubagentStart', prepared)
    duplicate = _claim_native_launch(state)
    assert duplicate['_hook_launch_tool_use_id'] == 'launch'
    sibling = _claim_native_launch(state, agent_id='sibling')
    assert 'parent_agent_id' not in sibling
    assert '_hook_launch_tool_use_id' not in sibling


def test_duplicate_unmatched_child_does_not_claim_a_future_launch():
    state = _native_agent_launch_state()
    state['agent_invocations'].append({'agent_id': 'earlier-child', 'state': 'open', 'updated_at_ns': 1})
    duplicate = _claim_native_launch(state, agent_id='earlier-child')
    assert '_hook_launch_tool_use_id' not in duplicate
    assert 'invoked_agent_id' not in state['tool_invocations'][0]
    child = _claim_native_launch(state)
    assert child['_hook_launch_tool_use_id'] == 'launch'
    assert state['tool_invocations'][0]['invoked_agent_id'] == 'child'


@pytest.mark.parametrize('other_type', ['fork', 'different'])
def test_concurrent_claude_launches_are_not_selected_by_order_or_type(other_type):
    state = _native_agent_launch_state()
    ToolInvocationCorrelator(state, 'claude', 'generation', 2, ttl_seconds=86400, capture_content=True).prepare(
        'PreToolUse', {'tool_use_id': 'second', 'tool_name': 'Agent', 'agent_id': 'outer',
                       'tool_input': {'subagent_type': other_type, 'prompt': 'PRIVATE'}})
    prepared = _claim_native_launch(state, agent_type='fork')
    assert 'parent_agent_id' not in prepared
    assert '_hook_launch_tool_use_id' not in prepared
    assert all('invoked_agent_id' not in item for item in state['tool_invocations'])
    assert 'PRIVATE' not in str(state['tool_invocations'])


def test_explicit_parent_is_never_overridden_by_an_unrelated_launch():
    state = _native_agent_launch_state()
    prepared = _claim_native_launch(state, parent_agent_id='native-parent')
    assert prepared['parent_agent_id'] == 'native-parent'
    assert '_hook_launch_tool_use_id' not in prepared
    assert 'invoked_agent_id' not in state['tool_invocations'][0]


@pytest.mark.parametrize('owner', ['unknown', 'child'])
def test_claude_launch_requires_a_known_open_distinct_owner(owner):
    state = _native_agent_launch_state(owner=owner)
    prepared = _claim_native_launch(state)
    assert 'parent_agent_id' not in prepared
    assert '_hook_launch_tool_use_id' not in prepared


def test_expired_claude_launch_cannot_supply_parentage():
    state = _native_agent_launch_state()
    prepared = correlate_native_subagent_launch(
        state, 'claude', 'SubagentStart', {'agent_id': 'child'}, 3_000_000_000, ttl_seconds=1,
    )
    assert 'parent_agent_id' not in prepared
    assert not state['tool_invocations']


@pytest.mark.parametrize('provider', ['codex', 'gemini'])
def test_launch_parent_inference_requires_native_claude_provider(provider):
    state = _native_agent_launch_state(provider=provider)
    prepared = _claim_native_launch(state)
    assert 'parent_agent_id' not in prepared
    assert '_hook_launch_tool_use_id' not in prepared


def test_private_launch_provenance_cannot_supply_missing_evidence():
    prepared = _claim_native_launch({}, _hook_launch_tool_use_id='forged',
                                   _hook_launch_generation_key='forged', _hook_launch_source='forged',
                                   _hook_parent_agent_id_source='forged')
    assert prepared == {'agent_id': 'child'}
