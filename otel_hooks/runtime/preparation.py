"""Capture-permitted canonical observations without persistence or SDK work."""
from copy import deepcopy
from dataclasses import dataclass, replace
import json
from typing import Callable, Protocol

from ..capture import CapturePolicy, bound_runtime_payload
from ..parsers.base import BaseParser


class IdentityResolver(Protocol):
    def resolved_agent_engine(self, data: dict, session_ctx: dict | None = None,
                              ide: str | None = None) -> str | None: ...


@dataclass(frozen=True, slots=True)
class PreparedCallback:
    """One caller-owned runtime record with its canonical callback name."""
    event_name: str
    data: dict


@dataclass(frozen=True, slots=True)
class CallbackPreparer:
    """Combine selected content with transient original-observation facts.

    The caller supplies filtered, normalized selected data and the capture-
    permitted original-key payload. Identity and failure detection may inspect
    original evidence transiently; that evidence is never retained wholesale.
    """
    policy: CapturePolicy
    adapter_factory: Callable[[str], BaseParser]
    identity_resolver: IdentityResolver
    id_source: Callable[[], object]
    failure_detector: Callable[[str, dict], bool]
    logs_enabled: bool

    def prepare(self, *, provider: str, raw_event: str, input_data: dict,
                original_data: dict, selected_data: dict, captured_payload: dict,
                input_unchanged: bool, observed_time_ns: int,
                session_context: dict | None = None) -> PreparedCallback:
        """Prepare an owned record while leaving observation inputs unchanged."""
        adapter = self.adapter_factory(provider)
        canonical = adapter.parse(raw_event, selected_data, session_ctx=session_context)
        event_name = canonical.event_name
        data = canonical.to_lifecycle_data()
        original = {key: value for key, value in original_data.items() if not key.startswith('_')}
        engine = self.identity_resolver.resolved_agent_engine(
            {**original, '_hook_original_event': raw_event}, session_context, ide=provider,
        )
        data['_hook_observed_agent_engine'] = engine or provider

        observed = canonical if input_unchanged else adapter.parse(
            raw_event, original, session_ctx=session_context,
        )
        observed_payload = data if observed is canonical else observed.to_lifecycle_data()
        for key in ('_hook_generation_pending', '_hook_spawned_agent_id', '_hook_cursor_child_result'):
            if observed_payload.get(key):
                data[key] = observed_payload[key]
        if canonical.event_id_source != 'provider':
            data['_hook_event_id'] = 'hook:' + str(self.id_source())
        if self.failure_detector(event_name, original):
            data['_hook_failure_observed'] = True
        data['_hook_observed_time_ns'] = observed_time_ns
        event_ns = input_data.get('timestamp_ns')
        data['_hook_event_time_ns'] = event_ns if type(event_ns) is int and event_ns > 0 else observed_time_ns

        selected_facts = data.get('_payload_facts', {})
        data['_payload_facts'] = {**selected_facts, **observed_payload.get('_payload_facts', {})}
        if self.policy.content_enabled and (self.policy.exclude or self.policy.mode == 'selected_content'):
            selected = selected_facts
            if self.policy.mask and not input_unchanged:
                unmasked = replace(self.policy, mask=False).filter(input_data)
                selected_event = adapter.parse(
                    raw_event, {key: value for key, value in unmasked.items() if not key.startswith('_')},
                    session_ctx=session_context,
                )
                selected = selected_event.to_lifecycle_data().get('_payload_facts', {})
            omitted = [label for label, facts in data['_payload_facts'].items()
                       if facts.get('fingerprint.sha256') != selected.get(label, {}).get('fingerprint.sha256')]
            if omitted:
                data['_canonical_dropped_fields'] = 1
                data['_canonical_incomplete_payloads'] = omitted
        for label, facts in data['_payload_facts'].items():
            data[f'{label}_length'] = facts['length']
            data[f'{label}_sha256'] = facts['sha256']

        records = data.setdefault('_conversation_records', [])
        retained = {record['kind']: record for record in records}
        for record in observed.conversation:
            facts = {'kind': record.kind, 'role': record.role, 'length': record.length,
                     'bytes': record.bytes, 'sha256': record.sha256}
            if record.kind in retained:
                retained[record.kind].update(facts)
            else:
                records.append(facts)
        data['_hook_attributes'] = self.policy.attributes(captured_payload)
        if self.logs_enabled:
            log_size = len(json.dumps(captured_payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8'))
            limit = self.policy.max_log_body_bytes
            if limit is not None and log_size > limit:
                data['_hook_log_body'] = {'o11y.body.omitted_reason': 'max_body_bytes', 'o11y.body.bytes': log_size}
            else:
                # The prepared record can outlive its caller's selected payload.
                # Copy only requested log content, never the unfiltered input.
                data['_hook_log_body'] = deepcopy(captured_payload)
        return PreparedCallback(event_name, bound_runtime_payload(data, self.policy))
