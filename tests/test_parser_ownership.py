"""Reusable parsers own their configuration and returned payload snapshots."""

from dataclasses import replace
import hashlib
import subprocess
import sys
from pathlib import Path

import pytest

from otel_hooks.capture import CapturePolicy, bound_runtime_payload
from otel_hooks.parsers import get_parser


PROVIDERS = ('cursor', 'windsurf', 'claude', 'codex', 'gemini', 'antigravity', 'copilot', 'opencode', 'unknown')


@pytest.mark.parametrize('provider', PROVIDERS)
def test_default_lookup_does_not_share_mutable_policy(provider, monkeypatch):
    first = get_parser(provider)
    monkeypatch.setattr(first, 'capture_policy', CapturePolicy(mode='full'))
    second = get_parser(provider)
    assert second is not first
    assert second.capture_policy == CapturePolicy()


@pytest.mark.parametrize('mask', [False, True])
def test_explicit_parser_policy_ignores_conflicting_environment(monkeypatch, mask):
    monkeypatch.setenv('IDE_OTEL_MASK_PROMPTS', 'false' if mask else 'true')
    monkeypatch.setenv('IDE_OTEL_TEXT_MAX_CHARS', '2')
    policy = CapturePolicy(mode='full', mask=mask, max_string_length=32)
    original = 'fixture@example.test ' + 'x' * 60
    parsed = get_parser('claude', capture_policy=policy).parse('PostToolBatch', {
        'tool_calls': [{'tool_response': original}],
    }).to_lifecycle_data()['tool_calls'][0]
    assert len(parsed['tool_response']) == 32
    assert ('fixture@example.test' not in parsed['tool_response']) is mask
    assert parsed['tool_response_length'] == len(original)
    assert parsed['tool_response_sha256'] == hashlib.sha256(original.encode()).hexdigest()


def test_runtime_preview_option_is_separate_from_attribute_budget(monkeypatch):
    from otel_hooks.parsers import _get_parser

    monkeypatch.setenv('IDE_OTEL_TEXT_MAX_CHARS', '1')
    policy = CapturePolicy(mode='full', max_string_length=50)
    parser = _get_parser('claude', capture_policy=policy, preview_limit=7)
    original = 'abcdefghijk'
    payload = parser.parse('PostToolBatch', {'tool_calls': [{'tool_input': original}]}).to_lifecycle_data()
    assert payload['tool_calls'][0]['tool_input'] == 'abcdefg'
    assert parser.capture_policy.max_string_length == 50
    assert policy.fingerprint == parser.capture_policy.fingerprint


def test_explicit_runtime_bound_does_not_reread_masking_environment(monkeypatch):
    monkeypatch.setenv('IDE_OTEL_MASK_PROMPTS', 'true')
    value = 'fixture@example.test'
    result = bound_runtime_payload({'tool_input': value}, CapturePolicy(mode='full', mask=False))
    assert result['tool_input'] == value


def test_canonical_event_owns_constructor_input_and_each_returned_record():
    original = {'extension': {'items': [{'value': 'before'}]}}
    event = replace(get_parser('unknown').parse('CustomEvent', {}), lifecycle_data=original)
    original['extension']['items'][0]['value'] = 'source changed'
    assert event.lifecycle_data['extension']['items'][0]['value'] == 'before'

    first = event.to_lifecycle_data()
    first['extension']['items'][0]['value'] = 'record changed'
    assert event.lifecycle_data['extension']['items'][0]['value'] == 'before'
    assert event.to_lifecycle_data()['extension']['items'][0]['value'] == 'before'

    # The existing public dictionary contract remains writable and JSON-shaped.
    event.lifecycle_data['extension']['items'][0]['value'] = 'event changed'
    assert isinstance(event.lifecycle_data, dict)
    assert isinstance(event.lifecycle_data['extension']['items'], list)
    assert event.to_lifecycle_data()['extension']['items'][0]['value'] == 'event changed'


def test_capture_policy_owns_mapping_input_without_changing_fingerprint():
    mappings = {'session_id': 'custom.session'}
    policy = CapturePolicy(mappings=mappings)
    expected = policy.fingerprint
    mappings['session_id'] = 'custom.changed'
    assert policy.mappings == {'session_id': 'custom.session'}
    assert policy.fingerprint == expected
    assert policy.fingerprint == CapturePolicy(mappings={'session_id': 'custom.session'}).fingerprint


@pytest.mark.parametrize('policy,expected', [
    (CapturePolicy(), '47b2f6e06d14779b'),
    (CapturePolicy(mode='full', mask=True, logs_enabled=True), '2814f5c5b26a3c02'),
    (CapturePolicy(mode='selected_content', include=('tool_input',), exclude=('tool_input.password',),
                   mappings={'session_id': 'custom.session'}, max_string_length=32), '58fcb1d7ab531444'),
])
def test_existing_policy_fingerprints_are_stable(policy, expected):
    assert policy.fingerprint == expected


@pytest.mark.parametrize('preview,expected', [(0, ''), (2, 'ab'), (20, 'abcdefghijk')])
def test_runtime_preview_limits_preserve_batch_facts(preview, expected):
    from otel_hooks.parsers import _get_parser

    parser = _get_parser('claude', capture_policy=CapturePolicy(mode='full'), preview_limit=preview)
    payload = parser.parse('PostToolBatch', {'tool_calls': [{'tool_input': 'abcdefghijk'}]}).to_lifecycle_data()
    call = payload['tool_calls'][0]
    assert call['tool_input'] == expected
    assert call['tool_input_length'] == 11


def test_factory_preserves_subclass_normalize_dispatch(monkeypatch):
    import otel_hooks.parsers as parsers

    class CustomParser(parsers.BaseParser):
        def normalize(self, original_event_name, event_name, data, session_ctx=None):
            event = super().normalize(original_event_name, event_name, data, session_ctx=session_ctx)
            event.lifecycle_data['extension'] = ['custom']
            return event

    monkeypatch.setitem(parsers._PARSER_TYPES, 'custom', CustomParser)
    parser = parsers._get_parser('custom', capture_policy=CapturePolicy(), preview_limit=7)
    assert parser.parse('CustomEvent', {}).to_lifecycle_data()['extension'] == ['custom']


def test_capture_and_identity_helpers_do_not_import_parsers(tmp_path):
    root = str(Path(__file__).parent.parent)
    code = '''
import sys
sys.path.insert(0, sys.argv[1])
from otel_hooks.capture import CapturePolicy, payload_facts
from otel_hooks.identity import ClientIdentityResolver
from otel_hooks.model_identity import ModelIdentityResolver
assert payload_facts({'tool_input': 'value'})['tool_input']['length'] == 5
assert ClientIdentityResolver({}).detect_client_version({}, 'claude') is None
assert ModelIdentityResolver(CapturePolicy()).resolve({}) == (None, None, None)
assert not any(name.startswith(('otel_hooks.parsers', 'opentelemetry', 'click')) for name in sys.modules)
'''
    result = subprocess.run([sys.executable, '-S', '-c', code, root], cwd=tmp_path,
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize('event,native,pending', [('Stop', True, True), ('AfterModel', False, False)])
def test_antigravity_finalization_uses_observed_name(event, native, pending):
    parsed = get_parser('antigravity').parse(event, {
        'fullyIdle': False, '_hook_native_antigravity': True, '_hook_generation_pending': True,
    }).to_lifecycle_data()
    assert parsed.get('_hook_native_antigravity', False) is native
    assert parsed.get('_hook_generation_pending', False) is pending
