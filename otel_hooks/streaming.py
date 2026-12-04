"""Persistable streaming scope planner; I/O and SDK emission belong to runtime."""
from .timing import branch, new_span_id
from .semconv import completed_data, scope_role, span_name
from .parsers.events import _GENERATION_START_EVENTS

_START_END = {'PreToolUse': {'PostToolUse', 'PostToolUseFailure'},
              'BeforeShellExecution': {'AfterShellExecution'},
              'BeforeMCPExecution': {'AfterMCPExecution'},
              'SubagentStart': {'SubagentStop'}}


def active_agent_scope(state, event, data):
    agent = data.get('parent_agent_id') if event == 'SubagentStart' else data.get('agent_id') or data.get('subagent_id')
    return next((scope for scope in reversed(state.get('stream_scopes', []))
                 if scope['event'] == 'SubagentStart' and agent and scope['data'].get('agent_id') == agent), None)


def batch_delivery_scope(state, event, data):
    """Find ownership even after a terminal moved its scope to the outbox."""
    agent = data.get('parent_agent_id') if event == 'SubagentStart' else data.get('agent_id') or data.get('subagent_id')
    event_id = data.get('_hook_event_id')
    records = [*state.get('stream_outbox', []), *state.get('stream_scopes', [])]
    return next((scope for scope in reversed(records)
                 if (scope.get('batch_delivery') or scope.get('batch_scope')) and (
                     agent and scope['data'].get('agent_id') == agent
                     or event_id and scope['data'].get('_hook_event_id') == event_id)), None)


def defer_batch_scopes(state, generation_key, scopes, now):
    """Move unresolved batch scopes once, including across failed export retries."""
    sources = state.setdefault('batch_scope_sources', {}).setdefault(generation_key, [])
    known = set(sources)
    for scope in scopes:
        if scope['span_id'] not in known:
            state.setdefault('stream_scopes', []).append(scope)
            sources.append(scope['span_id'])
            known.add(scope['span_id'])
    finished = state.setdefault('stream_finished_generations', [])
    if generation_key not in finished:
        finished.append(generation_key)
        del finished[:-128]
    bound_scopes(state, now)


def bound_scopes(state, now):
    pending, outbox = state.setdefault('stream_scopes', []), state.setdefault('stream_outbox', [])
    while len(pending) > 128:
        scope = pending.pop(0)
        outbox.append(dict(scope, end=now, basis='state_limit', missing=True,
                           scope_only=not scope.get('batch_scope')))


def _cursor_shell_invocations(state, data, generation_key):
    return [item for item in state.get('tool_invocations', [])
            if data.get('tool_use_id') and item.get('tool_use_id') == data['tool_use_id']
            and item.get('provider') == 'cursor' and item.get('tool_name') == 'Shell'
            and item.get('generation_key') == generation_key
            and item.get('agent_id') == (data.get('agent_id') or data.get('subagent_id'))]


def plan(state, event, data, generation_key):
    now = data.get('_hook_event_time_ns') or data['_hook_observed_time_ns']
    generations = state.setdefault('stream_generations', {})
    pending = state.setdefault('stream_scopes', [])
    outbox = state.setdefault('stream_outbox', [])
    trace_id = state['trace_id']
    session_parent = state['session_span_id']
    state['identity_committed'] = True
    finished = state.setdefault('stream_finished_generations', [])
    generation = generations.get(generation_key)
    owns_pending_scope = any(scope.get('generation_key') == generation_key for scope in pending)
    # A hook-generated key is scope identity, not native Cursor identity evidence.
    if generation_key and generation is None and generation_key not in finished and not owns_pending_scope:
        generation = generations[generation_key] = {
            'name': span_name('generation', event, data), 'role': 'generation', 'span_id': new_span_id(), 'trace_id': trace_id,
            'parent_span_id': session_parent, 'start': now, 'generation_key': generation_key,
            'data': {**{k: data[k] for k in
                ('conversation_id', 'generation_id', 'agent_id', 'subagent_id', 'parent_agent_id',
                 'agent_name', 'agent_type', 'agent_version', 'agent_resource_id', 'model', 'request_model',
                 'provider_name', 'provider', 'model_provider', 'vendor', 'agent_engine', 'agentEngine', 'engine', 'engine_name',
                 'ide_name', 'ide', 'client', 'source_app', 'o11y.client.name', 'service.name', 'service_name',
                 'agent_action_name', 'trajectory_id', 'turn_id', '_hook_observed_agent_engine', '_hook_provider_adapter') if k in data},
                'session_id': data.get('session_id'), '_hook_event_time_ns': now,
                '_hook_observed_time_ns': data.get('_hook_observed_time_ns', now)},
        }
        if event not in _GENERATION_START_EVENTS and '_hook_model_identity' in data:
            generation['data']['_hook_model_identity'] = data['_hook_model_identity']
    handoff = state.get('batch_handoffs', {}).get(generation_key, {})
    parent = generation['span_id'] if generation else handoff.get('span_id') or session_parent
    agent = data.get('agent_id') or data.get('subagent_id')
    agent_scope = active_agent_scope(state, event, data)
    if agent_scope:
        parent = agent_scope['span_id']
    invocation = data.get('tool_use_id') or data.get('tool_call_id') or data.get('call_id')
    matching = next((p for p in reversed(pending) if event in _START_END[p['event']]
                     and branch(p['data']) == branch(data) and (
                         (invocation and invocation == p.get('invocation'))
                         or (event == 'SubagentStop' and agent))), None)
    existing_tool = next((p for p in reversed(pending) if p['event'] != 'SubagentStart'
                          and invocation and p.get('invocation') == invocation
                          and branch(p['data']) == branch(data)), None)
    identity_owner = matching or existing_tool
    if identity_owner and '_hook_model_identity' in identity_owner['data']:
        data = {**data, '_hook_model_identity': identity_owner['data']['_hook_model_identity']}
    if existing_tool and (event in {'BeforeMCPExecution', 'AfterMCPExecution'} or data.get('_hook_tool_alias')):
        parent = existing_tool['span_id']
    owner = matching or agent_scope or existing_tool or {}
    batch_delivery = bool(handoff or owner.get('batch_delivery') or owner.get('batch_scope'))
    if data.get('_hook_tool_alias'):
        aliases = _cursor_shell_invocations(state, data, generation_key)
        if len(aliases) == 1 and aliases[0].get('stream_scope_span_id'):
            parent = aliases[0]['stream_scope_span_id']
    elif event in _START_END and event != 'SubagentStart' and not invocation:
        pass  # No reliable invocation identity: retain callback evidence only.
    elif event in _START_END and existing_tool and event == 'BeforeMCPExecution':
        pass  # A correlated alias is another callback, not another invocation.
    elif event in _START_END:
        role = scope_role(event)
        scope = {'name': span_name(role, event, data), 'role': role,
                 'event': event, 'span_id': new_span_id(), 'trace_id': trace_id,
                 'parent_span_id': parent, 'start': now, 'data': data,
                 'invocation': invocation, 'generation_key': generation_key,
                 'batch_delivery': batch_delivery}
        pending.append(scope)
        parent = scope['span_id']
        if event == 'PreToolUse' and data.get('_hook_provider_adapter') == 'cursor':
            aliases = _cursor_shell_invocations(state, data, generation_key)
            if len(aliases) == 1:
                aliases[0]['stream_scope_span_id'] = scope['span_id']
    elif matching:
        parent = matching['span_id']
        closed = dict(matching, end=now, basis='matching_callback', missing=False)
        # Keep original input and end failure facts without replacing start identity.
        closed['data'] = completed_data(matching['data'], data, event)
        closed['scope_only'] = not matching.get('batch_scope')
        outbox.append(closed)
        pending.remove(matching)
    if not data.get('_scope_closure_only'):
        outbox.append({'name': span_name('callback', event, data), 'role': 'callback', 'event': event, 'span_id': new_span_id(),
                       'trace_id': trace_id, 'parent_span_id': parent, 'start': now,
                       'end': now, 'basis': 'observation', 'data': data,
                       'generation_key': generation_key, 'batch_delivery': batch_delivery})
    if event in {'Stop', 'StopFailure', 'Interrupt', 'AfterAgent', 'SessionEnd'} and not data.get('_hook_generation_pending'):
        # Async subagents can outlive a generation. Close only the observed branch.
        for scope in list(pending):
            if scope['event'] == 'SubagentStart' and event != 'SessionEnd':
                continue  # Dedicated SubagentStop can arrive after the child's turn Stop.
            if event == 'SessionEnd' or branch(scope['data']) == branch(data):
                outbox.append(dict(scope, end=now, basis='timeout' if data.get('_hook_timeout') else 'session_end' if event == 'SessionEnd' else 'generation_end',
                                   missing=True, scope_only=not scope.get('batch_scope')))
                pending.remove(scope)
        keys = list(generations) if event == 'SessionEnd' else [] if data.get('_hook_agent_branch') else [generation_key]
        for key in keys:
            if key in generations:
                finished.append(key)
                del finished[:-128]
                finished_generation = generations.pop(key)
                outbox.append(dict(finished_generation, event=event, end=now,
                                   data=completed_data(finished_generation['data'], data, event),
                                   basis='timeout' if data.get('_hook_timeout') else 'matching_callback' if event != 'SessionEnd' else 'session_end', scope_only=True))
    # Bound unresolved scopes without silently forgetting an emitted parent ID.
    bound_scopes(state, now)
    while len(generations) > 128:
        key = next(iter(generations))
        outbox.append(dict(generations.pop(key), event=event, end=now,
                           basis='state_limit', missing=True, scope_only=True))
    return list(outbox)
