"""Generation export planning over owned journal snapshots, without SDK or I/O."""
from dataclasses import dataclass
from typing import Callable

from enrichment_connectors import aggregate_generation_memory
from ..capture import CapturePolicy
from ..enrichment import _apply_enrichment_attributes, _apply_memory_summary_attrs
from ..identity import _set_client_identity_attributes
from ..parsers.common import _first_present, _session_key
from ..parsers.events import _GENERATION_START_EVENTS
from ..semconv import completed_data, scope_role, span_name
from ..timing import batch_timing, branch
from .emission import SpanRecord
from .records import SpanAttributeCollector


@dataclass(frozen=True, slots=True)
class BatchPlanningServices:
    models: object
    prepare_record: Callable
    initial_attributes: Callable
    apply_status: Callable
    capture_policy: CapturePolicy
    attribute_limit: int = 128
    identity_resolver: object | None = None


@dataclass(frozen=True, slots=True)
class PlannedRelationship:
    event_name: str
    data: dict
    view: SpanAttributeCollector
    role: str


@dataclass(frozen=True, slots=True)
class GenerationBatchPlan:
    records: tuple[SpanRecord, ...]
    relationships: tuple[PlannedRelationship, ...]
    generation_view: SpanAttributeCollector
    deferred: tuple[dict, ...]
    memory: dict
    repo_root: str | None
    owner: str | None
    last_timestamp_ns: int


def allocate_identity(batch, identity, session_context, *, span_id_factory, trace_id_factory):
    """Allocate IDs before planning so the caller can commit them first."""
    if identity is None:
        identity = {'span_id': span_id_factory(),
                    'trace_id': (session_context or {}).get('trace_id') or trace_id_factory(), 'callbacks': {}}
    for entry in batch:
        key = entry.get('span_id') or (entry.get('data') or {}).get('_hook_event_id')
        if key is None:
            key = str(batch.index(entry))
        entry['span_id'] = identity['callbacks'].setdefault(key, entry.get('span_id') or span_id_factory())
    return identity


def accepted_trace_ids(receipt):
    """Recognize exported records and explicit sampling/SDK-disable decisions."""
    accepted = set()
    for name in ('exported_span_ids', 'sampled_out_span_ids', 'suppressed_span_ids'):
        accepted.update(getattr(receipt, name, ()))
    # Older injected emitters may expose only the original receipt contract.
    if not accepted and receipt.traces_accepted:
        accepted.update(receipt.attempted_span_ids)
    return accepted


def _flags(value):
    return int(value, 16) if isinstance(value, str) else int(value)


def build_generation_plan(batch, session_context, generation_key, identity, services, *, now_ns, ide):
    """Freeze retry facts and produce records in their original completion order."""
    session = session_context or {}
    intervals, terminals = batch_timing(batch)
    first_timestamp = batch[0].get('timestamp_ns') or now_ns()
    last_timestamp = batch[-1].get('timestamp_ns') or now_ns()
    generation_timing = identity.setdefault('generation_timing', {'start': first_timestamp, 'end': last_timestamp})
    batch_model = next((_first_present(entry['data'], ('request_model', 'model', 'model_name'))
                        for entry in batch if _first_present(entry['data'], ('request_model', 'model', 'model_name'))), None)
    first_data = batch[0].get('data') or {}
    generation_data = {key: value for key, value in first_data.items()
                       if key != '_hook_model_identity' or batch[0].get('event') not in _GENERATION_START_EVENTS}
    generation_identity = identity.setdefault('model_identity', services.models.freeze(
        generation_data, session_context, batch_model)['_hook_model_identity'])
    generation_data.update(_hook_model_identity=generation_identity, _hook_model_exported=True)
    model_identities = identity.setdefault('model_identities', {})
    timings = identity.setdefault('scope_timings', {})
    deferred_ids = set((session.get('batch_scope_sources') or {}).get(generation_key, []))
    for index, terminal in enumerate(terminals):
        observed = (batch[index].get('data') or {}).get('_hook_model_identity')
        if terminal and observed is not None and scope_role(batch[index].get('event')) in {'tool', 'subagent'}:
            terminal['data'] = {**terminal['data'], '_hook_model_identity': observed}
    for index, entry in enumerate(batch):
        event, data = entry.get('event') or 'unknown', entry.get('data') or {}
        role = 'callback' if data.get('_mcp_correlated_evidence') or data.get('_hook_tool_alias') else scope_role(event)
        terminal = terminals[index] if role in {'tool', 'subagent'} else None
        completed = completed_data(data, terminal['data'], terminal['event']) if terminal else data
        if (entry['span_id'] in deferred_ids or session_context and not terminal
                and (data.get('agent_id') or data.get('subagent_id')) and role in {'tool', 'subagent'}):
            continue
        model = model_identities.setdefault(entry['span_id'], services.models.freeze(
            completed, session_context, batch_model)['_hook_model_identity'])
        entry['export_data'] = {**completed, '_hook_model_identity': model, '_hook_model_exported': True}
        end, basis, missing = intervals[index]
        if session.get('finalizing') and role in {'tool', 'subagent'} and not terminal:
            end, basis, missing = session.get('end_time_ns') or last_timestamp, session.get('end_reason', 'timeout'), True
        timings.setdefault(entry['span_id'], {'start': entry.get('timestamp_ns') or now_ns(),
                                              'end': end, 'basis': basis, 'missing': missing})

    flags, tracestate = _flags(session.get('trace_flags', '01')), session.get('tracestate')
    generation = SpanAttributeCollector(identity['trace_id'], identity['span_id'], trace_flags=flags,
                                        tracestate=tracestate, attribute_limit=services.attribute_limit)
    generation.set_attributes(services.initial_attributes('generation', 'UserPromptSubmit', generation_data,
                                                         batch_model, session_ctx=session_context))
    generation.set_attributes({'o11y.span.role': 'generation', 'o11y.client.generation_id': generation_key})
    session_id = _session_key(first_data) or session.get('session_id')
    if session_id is not None:
        generation.set_attribute('o11y.client.session_id', session_id)
    generation.set_attribute('o11y.client.event.count', len(batch))
    if session.get('root_agent_id') is not None:
        generation.set_attribute('o11y.client.agent_id', session['root_agent_id'])
    conversation = first_data.get('conversation_id') or session.get('conversation_id') or session_id
    if conversation is not None:
        generation.set_attribute('gen_ai.conversation.id', conversation)
    repo_root = session.get('repo_root')
    memory = aggregate_generation_memory(batch, repo_root=repo_root)
    _apply_memory_summary_attrs(generation, 'o11y.client.memory', memory)
    identity_options = ({'identity_resolver': services.identity_resolver}
                        if services.identity_resolver is not None else {})
    _set_client_identity_attributes(generation, ide, data=first_data, session_ctx=session_context, **identity_options)
    _apply_enrichment_attributes(generation, first_data, session_ctx=session_context,
                                 capture_policy=services.capture_policy)

    agents = {item['agent_id']: item['start_span_id'] for item in session.get('agent_invocations', [])
              if item.get('agent_id') and item.get('start_span_id')}
    tools = {(item.get('agent_id'), item['tool_use_id']): item['start_span_id']
             for item in session.get('tool_invocations', []) if item.get('tool_use_id') and item.get('start_span_id')}
    contexts = {item['start_span_id']: (item.get('start_trace_flags', flags), item.get('start_tracestate', tracestate))
                for item in [*session.get('tool_invocations', []), *session.get('agent_invocations', [])]
                if item.get('start_span_id')}
    contexts.update({key: (value.get('trace_flags', flags), value.get('tracestate', tracestate))
                     for key, value in identity.get('span_contexts', {}).items()})
    # Project bounded relationship metadata locally so later records can link
    # to earlier planned starts without writing state or creating SDK spans.
    planning_session = ({**session, 'agent_invocations': [dict(item) for item in session.get('agent_invocations', [])],
                         'tool_invocations': [dict(item) for item in session.get('tool_invocations', [])]}
                        if session_context is not None else None)
    records, relationships, deferred = [], [], []
    for index, entry in enumerate(batch):
        event, data = entry.get('event') or 'unknown', entry.get('data') or {}
        timestamp = entry.get('timestamp_ns') or now_ns()
        agent = data.get('agent_id') or data.get('subagent_id')
        tool = data.get('tool_use_id') or data.get('tool_call_id') or data.get('call_id')
        parent = agents.get(agent) if event != 'SubagentStart' else agents.get(data.get('parent_agent_id'))
        if tool and (event in {'PostToolUse', 'PostToolUseFailure', 'AfterMCPExecution', 'AfterShellExecution'}
                     or data.get('_hook_tool_alias')):
            parent = tools.get((agent, tool)) or parent
        if event == 'SubagentStart' and agent:
            agents[agent] = entry['span_id']
        if event in {'PreToolUse', 'BeforeMCPExecution', 'BeforeShellExecution'} and tool and not data.get('_hook_tool_alias'):
            tools[(agent, tool)] = entry['span_id']
        role = 'callback' if data.get('_mcp_correlated_evidence') or data.get('_hook_tool_alias') else scope_role(event)
        if entry['span_id'] in deferred_ids:
            continue
        if session_context and not terminals[index] and agent and role in {'subagent', 'tool'}:
            deferred.append({'name': span_name(role, event, data), 'role': role, 'event': event,
                'span_id': entry['span_id'], 'trace_id': identity['trace_id'],
                'parent_span_id': parent or identity['span_id'], 'start': timestamp, 'data': data,
                'invocation': tool, 'generation_key': generation_key, 'batch_scope': True, 'batch_delivery': True})
            continue
        timing = timings[entry['span_id']]
        parent = parent or identity['span_id']
        parent_flags, parent_state = contexts.get(parent, (flags, tracestate))
        before = {'o11y.timing.basis': timing['basis'], 'o11y.timing.inferred': timing['basis'] != 'matching_callback'}
        if timing['missing']:
            before['o11y.timing.missing_end'] = True
        record, view = services.prepare_record(name=span_name(role, event, data), trace_id=identity['trace_id'],
            span_id=entry['span_id'], start_time_ns=timing['start'], end_time_ns=timing['end'],
            parent_span_id=parent, trace_flags=parent_flags, tracestate=parent_state, event_name=event,
            data=entry['export_data'], ide=ide, role=role, session_ctx=planning_session,
            batch_model=batch_model, before_attributes=before)
        records.append(record)
        relationships.append(PlannedRelationship(event, entry['export_data'], view, role))
        contexts[entry['span_id']] = (parent_flags, parent_state)
        if planning_session is not None:
            collection = ('agent_invocations', 'agent_id') if event == 'SubagentStart' else (
                ('tool_invocations', 'tool_use_id') if event == 'PreToolUse' else (None, None))
            if collection[0] is not None and data.get(collection[1]):
                for invocation in reversed(planning_session[collection[0]]):
                    if invocation.get(collection[1]) == data[collection[1]]:
                        prior = identity.get('span_contexts', {}).get(entry['span_id'], {})
                        invocation.update(start_trace_id=identity['trace_id'], start_span_id=entry['span_id'],
                            start_trace_flags=f"{_flags(prior.get('trace_flags', parent_flags)):02x}",
                            start_tracestate=prior.get('tracestate', parent_state) or '')
                        break

    terminal = next((entry for entry in reversed(batch) if entry.get('event') in {'Stop', 'StopFailure', 'Interrupt'}
                     and not (entry.get('data') or {}).get('_hook_generation_pending')
                     and branch(entry.get('data') or {}) == branch(first_data)), None)
    if terminal:
        services.apply_status(generation, terminal['event'], terminal['data'])
    records.append(SpanRecord(span_name('generation', 'UserPromptSubmit', first_data), identity['trace_id'],
        identity['span_id'], generation_timing['start'], generation_timing['end'],
        parent_span_id=session.get('session_span_id'), attributes=generation.attributes,
        trace_flags=flags, tracestate=tracestate, error=generation.error))
    return GenerationBatchPlan(tuple(records), tuple(relationships), generation, tuple(deferred),
                                memory, repo_root, session_id, last_timestamp)
