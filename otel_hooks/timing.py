"""Branch-local callback boundaries and stable export identities."""
import contextlib
import contextvars
import math
import secrets

_IDENTITIES = contextvars.ContextVar('hook_span_identity', default=None)


class PersistedIdGenerator:
    """SDK IdGenerator protocol without importing or initializing the SDK."""
    def generate_span_id(self):
        identity = _IDENTITIES.get()
        return int(identity['span_id'], 16) if identity else secrets.randbits(64) or 1

    def generate_trace_id(self):
        identity = _IDENTITIES.get()
        return int(identity['trace_id'], 16) if identity else secrets.randbits(128) or 1

    def is_trace_id_random(self):
        return False


def new_span_id():
    return f'{secrets.randbits(64) or 1:016x}'


@contextlib.contextmanager
def export_identity(trace_id, span_id):
    token = _IDENTITIES.set({'trace_id': trace_id, 'span_id': span_id})
    try:
        yield
    finally:
        _IDENTITIES.reset(token)


def branch(data):
    return (data.get('session_id') or data.get('conversation_id'),
            data.get('agent_id') or data.get('subagent_id') or '')


_PAIRS = {'PreToolUse': {'PostToolUse', 'PostToolUseFailure'},
          'BeforeShellExecution': {'AfterShellExecution'},
          'BeforeMCPExecution': {'AfterMCPExecution'},
          'SubagentStart': {'SubagentStop'}, 'BeforeModel': {'AfterModel'},
          'BeforeReadFile': {'AfterReadFile'}, 'BeforeFileEdit': {'AfterFileEdit'}}


def boundaries(batch):
    """Keep observed timestamps; infer intervals only inside the same branch."""
    return batch_timing(batch)[0]


def batch_timing(batch):
    """Index one batch snapshot; never cache identities across flushes or retries.

    Both starts with a repeated invocation ID retain the first future terminal,
    matching the scan contract. Unusual JSON identity values use the original
    equality-based scan rather than becoming errors or different identities.
    """
    identities = []
    for entry in batch:
        data = entry.get('data') or {}
        owner = branch(data)
        invocation = data.get('tool_use_id') or data.get('tool_call_id') or data.get('call_id')
        try:
            hash((owner, invocation))
        except TypeError:
            return _scan_timing(batch)
        if any(isinstance(value, float) and not math.isfinite(value) for value in (*owner, invocation)):
            return _scan_timing(batch)
        identities.append((owner, invocation))

    intervals, terminals = [None] * len(batch), [None] * len(batch)
    next_branch, next_event, next_invocation = {}, {}, {}
    for index in range(len(batch) - 1, -1, -1):
        entry = batch[index]
        data = entry.get('data') or {}
        owner, invocation = identities[index]
        event = entry.get('event')
        ends = _PAIRS.get(event, ())
        if event == 'SubagentStart' and data.get('agent_id'):
            matches = [next_event[(owner, end)] for end in ends if (owner, end) in next_event]
        elif invocation:
            matches = [next_invocation[(owner, end, invocation)] for end in ends
                       if (owner, end, invocation) in next_invocation]
        else:
            matches = []
        if matches:
            terminal = batch[min(matches)]
            intervals[index] = (terminal['timestamp_ns'], 'matching_callback', False)
            terminals[index] = terminal
        elif owner in next_branch:
            intervals[index] = (batch[next_branch[owner]]['timestamp_ns'], 'next_callback', bool(ends))
        else:
            intervals[index] = (entry['timestamp_ns'], 'observation', bool(ends))
        next_branch[owner] = index
        next_event[(owner, event)] = index
        if invocation:
            next_invocation[(owner, event, invocation)] = index
    return intervals, terminals


def _scan_timing(batch):
    """Preserve comparison semantics for nonstandard, unindexable identities."""
    result, terminals = [], []
    for index, entry in enumerate(batch):
        data = entry.get('data') or {}
        start = entry['timestamp_ns']
        later = [e for e in batch[index + 1:] if branch(e.get('data') or {}) == branch(data)]
        ends = _PAIRS.get(entry.get('event'), set())
        matched = matching_terminal(batch, index)
        terminals.append(matched)
        if matched:
            result.append((matched['timestamp_ns'], 'matching_callback', False))
        elif later:
            result.append((later[0]['timestamp_ns'], 'next_callback', bool(ends)))
        else:
            # The terminal callback is an observation, not a fabricated 1ms interval.
            result.append((start, 'observation', bool(ends)))
    return result, terminals


def matching_terminal(batch, index):
    entry = batch[index]
    data = entry.get('data') or {}
    invocation = data.get('tool_use_id') or data.get('tool_call_id') or data.get('call_id')
    return next((other for other in batch[index + 1:]
                 if branch(other.get('data') or {}) == branch(data)
                 and other.get('event') in _PAIRS.get(entry.get('event'), set())
                 and ((invocation and invocation == ((other.get('data') or {}).get('tool_use_id')
                       or (other.get('data') or {}).get('tool_call_id') or (other.get('data') or {}).get('call_id')))
                      or (entry.get('event') == 'SubagentStart' and data.get('agent_id')))), None)
