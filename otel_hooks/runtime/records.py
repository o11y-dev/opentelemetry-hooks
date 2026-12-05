"""SDK-independent preparation of committed span attributes and log metadata."""
from collections import OrderedDict
from dataclasses import dataclass
from types import SimpleNamespace


@dataclass(frozen=True, slots=True)
class _TraceState:
    value: str = ''

    def to_header(self):
        return self.value


@dataclass(frozen=True, slots=True)
class CommittedIdentity:
    trace_id: int
    span_id: int
    trace_flags: int = 1
    trace_state: _TraceState = _TraceState()

    @property
    def is_valid(self):
        return bool(self.trace_id and self.span_id)


class SpanAttributeCollector:
    """Collect facts against the SDK attribute count without creating a span."""
    def __init__(self, trace_id, span_id, *, trace_flags=1, tracestate=None, attribute_limit=128):
        self.context = CommittedIdentity(int(trace_id, 16), int(span_id, 16), trace_flags,
                                         _TraceState(tracestate or ''))
        self._attributes = SimpleNamespace(maxlen=attribute_limit)
        self.attributes = OrderedDict()
        self.error = False

    def set_attribute(self, name, value):
        self.attributes.pop(name, None)
        self.attributes[name] = value
        while len(self.attributes) > self._attributes.maxlen:
            self.attributes.popitem(last=False)

    def set_attributes(self, attributes):
        for name, value in attributes.items():
            self.set_attribute(name, value)

    def get_span_context(self):
        return self.context

    def set_status(self, status):
        self.error = getattr(getattr(status, 'status_code', status), 'name', '') == 'ERROR'

    def is_recording(self):
        return True


def hook_log_attributes(event_name, data):
    """Keep original event facts when the body is detached into an export plan."""
    attributes = {'o11y.client.hook.event': event_name}
    for source, target in (('_hook_event_id', 'hook.event_id'), ('session_id', 'session_id'),
                           ('conversation_id', 'conversation_id'), ('turn_id', 'turn_id'),
                           ('generation_id', 'generation_id'), ('tool_use_id', 'tool_use_id'),
                           ('tool_call_id', 'tool_call_id'), ('agent_id', 'agent_id')):
        if data.get(source) is not None:
            attributes['o11y.client.' + target] = data[source]
    if data.get('_hook_provider_adapter'):
        attributes['o11y.client.hook.provider_adapter'] = data['_hook_provider_adapter']
    invocation = data.get('tool_use_id') or data.get('tool_call_id') or data.get('call_id')
    if invocation is not None:
        attributes['gen_ai.tool.call.id'] = invocation
    for source, target in (('_hook_event_time_ns', 'event'), ('_hook_observed_time_ns', 'observed')):
        if type(data.get(source)) is int:
            attributes['o11y.time.' + target + '_ns'] = data[source]
    return attributes
