"""Deterministic callback transitions, independent of persistence and emission."""
from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType
from typing import Mapping

from .lifecycle import BufferedEventDecision, ToolInvocationCorrelator, correlate_native_subagent_launch
from .parsers.common import _generation_key_from_data
from .parsers.events import _GENERATION_START_EVENTS, _GENERATION_END_EVENTS
from .streaming import active_agent_scope, batch_delivery_scope


class RoutingPolicy(Enum):
    BATCH = 'batch'
    BATCH_TERMINAL = 'batch_terminal'
    STREAM = 'stream'


@dataclass(frozen=True, slots=True)
class AllocatedIds:
    invocation: str


@dataclass(frozen=True, slots=True)
class SessionPatch:
    changes: Mapping

    def apply(self, state):
        state.update(self.changes)


@dataclass(frozen=True, slots=True)
class DeliveryIntent:
    kind: str
    generation_key: str
    event: str
    data: dict


@dataclass(frozen=True, slots=True)
class LifecycleTransition:
    decision: BufferedEventDecision
    patch: SessionPatch
    intents: tuple[DeliveryIntent, ...]


_FIELDS = frozenset({
    'seen_events', 'tool_invocations', 'agent_invocations', 'pending_generations',
    'generation_count', 'current_generation', 'active_prompt_event_id',
    'last_seen_at_ns', 'observation_revision',
})


def remember_generation(state, key, *, make_current=True):
    pending = state.setdefault('pending_generations', [])
    if key not in pending:
        pending.append(key)
        state['generation_count'] = state.get('generation_count', 0) + 1
    if make_current:
        state['current_generation'] = key
    return key


def new_generation(session_key, state):
    count = state.get('generation_count', 0) + 1
    key = f'{session_key}_gen_{count}'
    state['generation_count'] = count
    pending = state.setdefault('pending_generations', [])
    if key not in pending:
        pending.append(key)
    state['current_generation'] = key
    return key


def active_generation(state, event, data):
    agent = data.get('parent_agent_id') if event == 'SubagentStart' else data.get('agent_id') or data.get('subagent_id')
    return next((item.get('generation_key') for item in state.get('agent_invocations', [])
                 if agent and item.get('agent_id') == agent and item.get('state') == 'open'), None)


def batch_generation(state, event, data):
    scope = batch_delivery_scope(state, event, data)
    if scope:
        return scope.get('generation_key')
    agent = data.get('parent_agent_id') if event == 'SubagentStart' else data.get('agent_id') or data.get('subagent_id')
    handoffs = state.get('batch_handoffs', {})
    return next((item.get('generation_key') for item in reversed(state.get('agent_invocations', []))
                 if agent and item.get('agent_id') == agent and item.get('generation_key') in handoffs), None)


def _owned_state(snapshot):
    # Correlators only change the top-level fields of these bounded records.
    # Payload trees and streaming scopes remain shared read-only observations.
    state = dict(snapshot)
    for name in ('seen_events', 'tool_invocations', 'agent_invocations'):
        if isinstance(state.get(name), list):
            state[name] = [dict(item) if isinstance(item, dict) else item for item in state[name]]
    if isinstance(state.get('pending_generations'), list):
        state['pending_generations'] = list(state['pending_generations'])
    return state


def prepare_event(snapshot, event, callback, *, session_key, provider, routing_policy,
                  now_ns, ttl_seconds, capture_content, allocated_ids):
    """Plan one callback; the caller applies its patch and intents under a lock."""
    state, data = _owned_state(snapshot), dict(callback)

    def finish(decision, intents=()):
        changes = {key: state[key] for key in _FIELDS
                   if key in state and (key not in snapshot or state[key] != snapshot[key])}
        return LifecycleTransition(decision, SessionPatch(MappingProxyType(changes)), tuple(intents))

    if state.get('finalizing'):
        state['observation_revision'] = state.get('observation_revision', 0) + 1
        decision = BufferedEventDecision(None, {**data, '_hook_deferred_callback': True})
        return finish(decision, [DeliveryIntent('journal', f'{session_key}_session', event, data)])

    terminal = routing_policy is RoutingPolicy.BATCH_TERMINAL
    if not terminal:
        data = correlate_native_subagent_launch(state, provider, event, data, now_ns, ttl_seconds=ttl_seconds)
    explicit = _generation_key_from_data(data)
    async_generation = None
    if terminal:
        generation = explicit or state.get('current_generation')
        if not generation:
            pending = state.get('pending_generations') or []
            generation = pending[-1] if pending else None
        generation = generation or new_generation(session_key, state)
    else:
        launch, branch = data.get('_hook_launch_generation_key'), active_generation(state, event, data)
        if branch and event != 'SubagentStart':
            data['_hook_agent_branch'] = True
        if routing_policy is RoutingPolicy.BATCH:
            async_generation = batch_generation(state, event, data)
        else:
            scope = active_agent_scope(state, event, data)
            async_generation = scope.get('generation_key') if scope else None
        if async_generation or launch or branch:
            generation = async_generation or launch or branch
        elif event in _GENERATION_START_EVENTS:
            event_id = data.get('_hook_event_id')
            if state.get('current_generation') and event_id and state.get('active_prompt_event_id') == event_id:
                return finish(BufferedEventDecision(state['current_generation'], data, duplicate=True))
            generation = remember_generation(state, explicit) if explicit else new_generation(session_key, state)
            state['active_prompt_event_id'] = event_id
        elif routing_policy is RoutingPolicy.STREAM and event in _GENERATION_END_EVENTS:
            generation = explicit or state.get('current_generation') or new_generation(session_key, state)
        elif explicit:
            generation = remember_generation(state, explicit)
        else:
            generation = state.get('current_generation')
            if not generation and (routing_policy is RoutingPolicy.STREAM or event != 'SubagentStop'):
                generation = new_generation(session_key, state)

    decision = ToolInvocationCorrelator(
        state, provider, generation, now_ns, ttl_seconds=ttl_seconds,
        capture_content=capture_content, id_factory=lambda: allocated_ids.invocation,
    ).prepare(event, data)
    intents = []
    if routing_policy is RoutingPolicy.BATCH:
        async_generation = batch_generation(state, event, decision.data) or async_generation
        generation = async_generation or generation or new_generation(session_key, state)
        decision.generation_key = generation
        handoff = state.get('batch_handoffs', {}).get(generation)
        if not decision.duplicate:
            if decision.correlated:
                decision.data['_mcp_correlated_evidence'] = True
            if not async_generation and handoff is None:
                intents.append(DeliveryIntent('journal', generation, event, decision.data))
            else:
                kind = 'handoff' if handoff is not None and not handoff.get('installed') else 'stream'
                intents.append(DeliveryIntent(kind, generation, event, decision.data))
        if async_generation or handoff is not None:
            decision.data['_batch_async_scope'] = True
            decision.data['_replay_only'] = True
    elif terminal and not decision.duplicate:
        intents.append(DeliveryIntent('journal', generation, event, decision.data))
    state['last_seen_at_ns'] = now_ns
    return finish(decision, intents)
