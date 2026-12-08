"""Canonical preparation preserves observation facts without runtime side effects."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import subprocess
import sys

import pytest

from otel_hooks.capture import CapturePolicy
from otel_hooks.identity import ClientIdentityResolver
from otel_hooks.parsers import _get_parser
from otel_hooks.parsers.common import _normalize_input_data
from otel_hooks.runtime.preparation import CallbackPreparer


def prepare(payload, policy, *, provider='claude', event=None, logs=False, session=None, adapter_type=None):
    calls, conversions = [], []
    def factory(ide):
        adapter = (adapter_type(capture_policy=policy) if adapter_type else
                   _get_parser(ide, capture_policy=policy, preview_limit=policy.max_string_length))
        original = adapter.parse
        def parse(*args, **kwargs):
            calls.append(args)
            parsed = original(*args, **kwargs)
            class Observation:
                def __getattr__(self, name):
                    return getattr(parsed, name)
                def to_lifecycle_data(self):
                    conversions.append(parsed)
                    return parsed.to_lifecycle_data()
            return Observation()
        adapter.parse = parse
        return adapter
    captured = policy.filter(payload)
    selected = {key: value for key, value in captured.items() if not key.startswith('_')}
    service = CallbackPreparer(
        policy, adapter_factory=factory, identity_resolver=ClientIdentityResolver({}),
        id_source=lambda: 'allocated', failure_detector=lambda name, data: bool(data.get('error')),
        logs_enabled=logs,
    )
    result = service.prepare(
        provider=provider, raw_event=event or payload.get('hook_event_name', 'PreToolUse'),
        input_data=payload, original_data=_normalize_input_data(payload),
        selected_data=_normalize_input_data(selected), captured_payload=captured,
        input_unchanged=selected == payload, observed_time_ns=123, session_context=session,
    )
    return result, calls, conversions


@pytest.mark.parametrize('mode', ['metadata_only', 'selected_content', 'full'])
def test_unchanged_observation_is_parsed_and_converted_once(mode):
    payload = {'hook_event_name': 'PreToolUse', 'session_id': 's', 'event_id': 'provider-id'}
    result, calls, conversions = prepare(payload, CapturePolicy(mode=mode))
    assert result.event_name == 'PreToolUse'
    assert len(calls) == len(conversions) == 1
    assert result.data['_hook_event_id'] == 'provider-id'
    assert result.data['_hook_event_time_ns'] == result.data['_hook_observed_time_ns'] == 123


@pytest.mark.parametrize('policy', [CapturePolicy(), CapturePolicy(mode='selected_content'),
                                   CapturePolicy(mode='full', exclude=('prompt',))])
def test_filtered_content_retains_original_facts_without_retaining_text(policy):
    payload = {'hook_event_name': 'UserPromptSubmit', 'session_id': 's', 'prompt': 'PRIVATE é prompt'}
    before = deepcopy(payload)
    result, calls, conversions = prepare(payload, policy)
    assert payload == before
    assert len(calls) == len(conversions) == 2
    record, = result.data['_conversation_records']
    assert record['length'] == len(payload['prompt'])
    assert record['sha256'] == hashlib.sha256(payload['prompt'].encode()).hexdigest()
    assert 'text' not in record
    assert 'PRIVATE' not in json.dumps(result.data)
    assert result.data['_hook_event_id'] == 'hook:allocated'


def test_masked_selection_uses_original_facts_and_does_not_claim_excluded_arguments():
    payload = {'hook_event_name': 'PreToolUse', 'session_id': 's',
               'tool_input': {'command': 'TOKEN=short-secret echo hello', 'omitted': 'PRIVATE'}}
    policy = CapturePolicy(mode='selected_content', include=('tool_input.command',), mask=True)
    result, calls, conversions = prepare(payload, policy, logs=True)
    assert len(calls) == len(conversions) == 3
    assert 'tool_input' in result.data['_canonical_incomplete_payloads']
    assert result.data['_payload_facts']['tool_input']['sha256'] == hashlib.sha256(
        json.dumps(payload['tool_input']).encode()).hexdigest()
    assert 'short-secret' not in json.dumps(result.data)
    assert 'PRIVATE' not in json.dumps(result.data)


def test_private_state_cannot_supply_canonical_observation_identity():
    payload = {'hook_event_name': 'PreToolUse', 'session_id': 's', 'event_id': 'observed',
               '_hook_event_id': 'injected', '_hook_generation_pending': True,
               '_hook_attributes': {'injected': True}}
    result, calls, conversions = prepare(payload, CapturePolicy(mode='full', span_include=()))
    assert len(calls) == len(conversions) == 2
    assert result.data['_hook_event_id'] == 'observed'
    assert not result.data.get('_hook_generation_pending')
    assert result.data['_hook_attributes'] == {}
    assert 'injected' not in json.dumps(result.data)


def test_native_relationship_and_failure_facts_survive_capture_exclusions():
    payload = {'hook_event_name': 'PreToolUse', 'session_id': 's', 'transcript_path': '/claude/session.jsonl',
               'turn_id': 'shared', 'error': 'PRIVATE_ERROR'}
    session = {'agent_engine': 'cursor', 'agent_engine_confirmed': True}
    before = deepcopy(session)
    result, _calls, _conversions = prepare(payload, CapturePolicy(exclude=('transcript_path', 'error')),
                                          session=session)
    assert session == before
    assert result.data['_hook_observed_agent_engine'] == 'claude'
    assert result.data['_hook_failure_observed']
    assert 'PRIVATE_ERROR' not in json.dumps(result.data)


@pytest.mark.parametrize('timestamp,expected', [(42, 42), (True, 123), (0, 123), (-2, 123), ('42', 123)])
def test_timestamp_requires_a_positive_observed_integer(timestamp, expected):
    result, _calls, _conversions = prepare({'timestamp_ns': timestamp}, CapturePolicy())
    assert result.data['_hook_event_time_ns'] == expected


def test_log_body_stays_typed_owned_and_separate_from_span_extras():
    payload = {'hook_event_name': 'Notification', 'session_id': 's',
               'detail': {'flag': False, 'count': 2, 'items': [None, 1.5]}}
    before = deepcopy(payload)
    policy = CapturePolicy(mode='full', span_include=())
    result, _calls, _conversions = prepare(payload, policy, logs=True)
    assert result.data['_hook_attributes'] == {}
    assert result.data['_hook_log_body'] == payload
    result.data['_hook_log_body']['detail']['items'].append('changed')
    assert payload == before


def test_log_body_limit_uses_original_utf8_json_size():
    payload = {'detail': 'é' * 10}
    policy = CapturePolicy(mode='full', max_log_body_bytes=4)
    result, _calls, _conversions = prepare(payload, policy, logs=True)
    assert result.data['_hook_log_body'] == {
        'o11y.body.omitted_reason': 'max_body_bytes',
        'o11y.body.bytes': len(json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode()),
    }


def test_original_native_stop_pending_fact_and_custom_adapter_dispatch():
    from otel_hooks.parsers.antigravity import AntigravityEventAdapter
    class CustomAdapter(AntigravityEventAdapter):
        def parse(self, event_name, data, session_ctx=None):
            result = super().parse(event_name, data, session_ctx)
            result.lifecycle_data['custom_fact'] = 7
            return result
    result, calls, conversions = prepare(
        {'hook_event_name': 'Stop', 'conversationId': 's', 'fullyIdle': False},
        CapturePolicy(), provider='antigravity', adapter_type=CustomAdapter,
    )
    assert result.data['_hook_generation_pending']
    assert result.data['custom_fact'] == 7
    assert len(calls) == len(conversions)


def test_explicit_preparation_options_ignore_conflicting_process_settings(monkeypatch):
    payload = {'hook_event_name': 'PostToolBatch', 'session_id': 's',
               'tool_calls': [{'tool_input': {'command': 'TOKEN=secret-value echo safe'}}]}
    policy = CapturePolicy(mode='full', mask=True, max_string_length=20)
    first, _calls, _conversions = prepare(payload, policy)
    monkeypatch.setenv('IDE_OTEL_TEXT_MAX_CHARS', '0')
    monkeypatch.setenv('IDE_OTEL_MASK_PROMPTS', 'false')
    monkeypatch.setenv('IDE_OTEL_ENABLE_LOGS', 'true')
    monkeypatch.setenv('CLAUDE_CODE_ENTRYPOINT', 'ignored')
    second, _calls, _conversions = prepare(payload, policy)
    assert second == first
    assert 'secret-value' not in json.dumps(second.data)
    assert '_hook_log_body' not in second.data


def test_preparing_a_callback_performs_no_filesystem_or_subprocess_work(monkeypatch):
    payload = {'hook_event_name': 'PreToolUse', 'session_id': 's', 'event_id': 'native-id'}
    def unexpected(*args, **kwargs):
        raise AssertionError('preparation attempted an I/O side effect')
    with monkeypatch.context() as isolated:
        isolated.setattr('builtins.open', unexpected)
        isolated.setattr(Path, 'mkdir', unexpected)
        isolated.setattr(subprocess, 'run', unexpected)
        result, calls, conversions = prepare(payload, CapturePolicy(mode='full'))
    assert result.data['_hook_event_id'] == 'native-id'
    assert len(calls) == len(conversions) == 1


def test_preparation_import_does_not_load_runtime_or_sdk_or_perform_io(tmp_path):
    script = '''
import importlib.abc, sys
class BlockRuntime(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        assert fullname != 'otel_hook'
        assert fullname != 'otel_hooks.runtime.application'
        assert not fullname.startswith('opentelemetry')
sys.meta_path.insert(0, BlockRuntime())
from otel_hooks.runtime.preparation import CallbackPreparer
assert CallbackPreparer
'''
    root = Path(__file__).resolve().parent.parent
    result = subprocess.run([sys.executable, '-c', script], cwd=root, capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert not list(tmp_path.iterdir())
