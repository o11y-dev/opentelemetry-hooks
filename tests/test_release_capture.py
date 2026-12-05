"""Release regressions for identity, original facts and credential masking."""
from tests.runtime_support import set_paths
import hashlib
import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest
from opentelemetry.sdk.trace import TracerProvider

from tests.runtime_support import app as hook
from otel_hooks.capture import CapturePolicy, bound_runtime_payload
from otel_hooks.redaction import mask_text as _mask_text

from otel_hooks import enrichment
from otel_hooks.parsers.copilot import CopilotEventAdapter


@pytest.fixture
def runtime(monkeypatch, tmp_path):
    with patch.dict(os.environ, {}, clear=True):
        for field, folder in (
            ('session_dir', '_SESSION_DIR'), ('batch_dir', '_BATCH_DIR'), ('lock_dir', '_LOCK_DIR'),
            ('local_spans_dir', '_LOCAL_SPANS_DIR'), ('state_dir', '_STATE_DIR'),
        ):
            set_paths(monkeypatch, hook, **{field: str(tmp_path / folder)})
        monkeypatch.setattr(hook, '_CAPTURE_POLICY', CapturePolicy())
        monkeypatch.setattr(hook, '_detect_ide', lambda data: 'claude')
        monkeypatch.setattr(hook, '_configure_logging', lambda: None)
        yield tmp_path


@pytest.mark.parametrize('provider,event,payload,expected', [
    ('windsurf', 'pre_mcp_tool_use', {
        'tool_info': {'mcp_server_name': 'catalog', 'mcp_tool_name': 'search',
                      'mcp_tool_arguments': {'q': 'PRIVATE'}}},
     {'mcp_server': 'catalog', 'mcp_tool': 'search'}),
    ('gemini', 'BeforeModel', {'llm_request': {'model': 'gemini-2.5-pro', 'contents': ['PRIVATE']}},
     {'request_model': 'gemini-2.5-pro'}),
])
def test_default_capture_keeps_native_identity_without_native_content(provider, event, payload, expected):
    policy = CapturePolicy()
    selected = policy.filter(payload)
    assert 'PRIVATE' not in json.dumps(selected)
    data = hook._event_adapter_for(provider).parse(event, selected).to_lifecycle_data()
    assert expected.items() <= data.items()


def test_runtime_budget_never_changes_semantic_identity_into_a_prefix():
    policy = CapturePolicy(mode='full', max_string_length=3)
    values = {'model': 'claude-sonnet-4', 'provider_name': 'anthropic', 'tool_name': 'search',
              'mcp_tool': 'lookup', 'mcp_server': 'catalog', 'agent_name': 'planner'}
    data = bound_runtime_payload(values, policy)
    for key, value in values.items():
        assert key not in data or data[key] == value
    provider = TracerProvider()
    with provider.get_tracer('test').start_as_current_span('callback') as span:
        enrichment.populate_span(span, 'PreToolUse', data, 'claude', capture_policy=policy)
    for key, value in {'gen_ai.request.model': 'claude-sonnet-4', 'gen_ai.provider.name': 'anthropic',
                       'gen_ai.tool.name': 'lookup', 'gen_ai.agent.name': 'planner'}.items():
        assert key not in span.attributes or span.attributes[key] == value
    provider.shutdown()


def test_partial_exclusion_keeps_original_conversation_facts(runtime, monkeypatch):
    original = {'type': 'ToolError', 'message': 'PRIVATE'}
    monkeypatch.setattr(hook, '_load_config', lambda: {
        'capture': {'mode': 'full', 'exclude': ['error.message']}, 'batch': {'on_stop': True}})
    monkeypatch.setattr(hook, '_load_input', lambda: {
        'hook_event_name': 'PostToolUseFailure', 'session_id': 's', 'error': original})
    assert hook.main() == 0
    events = [json.loads(line) for file in runtime.rglob('*.jsonl') for line in file.read_text().splitlines()]
    data = next(event['data'] for event in events if event.get('event') == 'PostToolUseFailure')
    record = next(item for item in data['_conversation_records'] if item['kind'] == 'error')
    text = json.dumps(original)
    assert record['length'] == len(text)
    assert record['bytes'] == len(text.encode())
    assert record['sha256'] == hashlib.sha256(text.encode()).hexdigest()
    assert 'PRIVATE' not in json.dumps(data)
    assert 'ToolError' in record['text']


@pytest.mark.parametrize('command,secrets', [
    ('curl -u user:shortpass https://example.test', ['user:shortpass']),
    ('curl --user="user:shortpass" https://example.test', ['user:shortpass']),
    ("curl -H 'Authorization: Bearer shorttoken' https://example.test", ['shorttoken']),
    ('curl --header "Proxy-Authorization: Basic abc=" https://example.test', ['abc=']),
    ('API_KEY=shortvalue TOKEN="two words" python app.py', ['shortvalue', 'two words']),
    ('<tool_use_error>Blocked: sleep 35 followed by: API_KEY=canary-fake-value printf "ok"</tool_use_error>', ['canary-fake-value']),
    ('note: "API_KEY=shortvalue TOKEN=another-short"', ['shortvalue', 'another-short']),
    ('first=second=API_KEY=shortvalue', ['shortvalue']),
    ('aws configure AKIAIOSFODNN7EXAMPLE', ['AKIAIOSFODNN7EXAMPLE']),
    ('git clone https://ghp_abcdefghijklmnopqrstuvwxyz0123456789@example.test/repo',
     ['ghp_abcdefghijklmnopqrstuvwxyz0123456789']),
])
def test_recognized_command_credentials_are_redacted(command, secrets):
    masked = _mask_text(command)
    for secret in secrets:
        assert secret not in masked
    assert '[REDACTED' in masked


@pytest.mark.parametrize('mode', ['selected_content', 'full'])
@pytest.mark.parametrize('env_alias', [False, True])
def test_masking_covers_all_persisted_surfaces_and_preserves_observation_facts(
    runtime, monkeypatch, mode, env_alias,
):
    command = 'curl -u user:shortpass -H "Authorization: Bearer shorttoken" https://example.test'
    payload = {'hook_event_name': 'PreToolUse', 'session_id': '0123456789abcdef0123456789abcdef',
               'tool_use_id': 'call-123456789012345678901234567890', 'tool_name': 'Bash',
               'tool_input': {'command': command, 'nested': [{'apiKey': 'tiny', 'password': 1234}],
                              'benign': 'hello'}, 'native_trace_id': '1234567890abcdef1234567890abcdef'}
    monkeypatch.setattr(hook, '_load_config', lambda: {
        'capture': {'mode': mode, 'include': ['tool_input'], 'mask': not env_alias},
        'batch': {'on_stop': True}, 'logs': {'enabled': True}})
    if env_alias:
        monkeypatch.setenv('IDE_OTEL_MASK_PROMPTS', 'true')
    monkeypatch.setattr(hook, '_load_input', lambda: payload)
    assert hook.main() == 0
    stored = '\n'.join(file.read_text() for file in runtime.rglob('*.json*'))
    for secret in ('user:shortpass', 'shorttoken', 'tiny', '1234'):
        # IDs deliberately contain digits; only the sensitive numeric leaf must disappear.
        assert secret not in stored if secret != '1234' else '"password": 1234' not in stored
    assert payload['session_id'] in stored
    assert payload['tool_use_id'] in stored
    assert payload['native_trace_id'] in stored
    events = [json.loads(line) for file in runtime.rglob('*.jsonl') for line in file.read_text().splitlines()]
    data = next(event['data'] for event in events if event.get('event') == 'PreToolUse')
    assert data['_hook_log_body']['tool_input']['nested'][0]['apiKey'] == '[REDACTED]'
    assert data['_hook_attributes']['hook.tool_input.nested.0.password'] == '[REDACTED]'
    original = json.dumps(payload['tool_input'])
    assert data['_payload_facts']['tool_input']['length'] == len(original)
    assert data['_payload_facts']['tool_input']['sha256'] == hashlib.sha256(original.encode()).hexdigest()
    assert data['tool_input']['benign'] == 'hello'


def test_large_nested_labels_keep_sensitive_assignment_visible_to_masking():
    prefix = 'a=' * 20000
    command = prefix + 'API_KEY=shortvalue'
    assert _mask_text(command) == prefix + 'API_KEY=[REDACTED]'


def test_masking_runs_before_preview_truncation():
    policy = CapturePolicy(mode='full', mask=True, max_string_length=17)
    result = bound_runtime_payload({'command': 'curl -u user:shortpass https://example.test'}, policy)
    assert 'user' not in result['command']
    assert 'short' not in result['command']


def test_masked_tool_response_retains_original_size_and_hash(runtime, monkeypatch):
    response = {'password': 'shortpass', 'message': 'done'}
    monkeypatch.setattr(hook, '_load_config', lambda: {
        'capture': {'mode': 'full', 'mask': True}, 'batch': {'on_stop': True}})
    monkeypatch.setattr(hook, '_load_input', lambda: {
        'hook_event_name': 'PostToolUse', 'session_id': 's', 'tool_response': response})
    assert hook.main() == 0
    events = [json.loads(line) for file in runtime.rglob('*.jsonl') for line in file.read_text().splitlines()]
    data = next(event['data'] for event in events if event.get('event') == 'PostToolUse')
    expected = json.dumps(response)
    assert data['tool_response_length'] == len(expected)
    assert data['tool_response_sha256'] == hashlib.sha256(expected.encode()).hexdigest()
    assert 'shortpass' not in json.dumps(data)


def test_explicit_unmasked_capture_preserves_content_and_masked_identity_is_omitted():
    payload = {'tool_input': {'password': 'shortpass'}, 'model': 'claude-sonnet-4',
               'session_id': 'abcdef0123456789abcdef0123456789', 'tool_name': 'ghp_' + 'a' * 36}
    assert CapturePolicy(mode='full').filter(payload) == payload
    selected = CapturePolicy(mode='full', mask=True).filter(payload)
    assert selected['model'] == payload['model']
    assert selected['session_id'] == payload['session_id']
    assert 'tool_name' not in selected


@pytest.mark.parametrize('command', ['curl --url https://example.test', 'echo "hello world"', 'git status'])
def test_benign_commands_are_unchanged_by_masking(command):
    assert _mask_text(command) == command


def test_masking_keeps_serialized_copilot_arguments_parseable():
    policy = CapturePolicy(mode='full', mask=True)
    payload = {'toolArgs': json.dumps({'apiKey': 'tiny', 'command': 'git status'}), 'toolName': 'shell'}
    selected = policy.filter(payload)
    data = CopilotEventAdapter(capture_policy=policy).parse('preToolUse', selected).to_lifecycle_data()
    assert data['tool_input'] == {'apiKey': '[REDACTED]', 'command': 'git status'}


@pytest.mark.parametrize('command,secret', [
    ('API_KEY=short', 'short'),
    ('curl -u "user:short" https://example.test', 'user:short'),
])
def test_serialized_copilot_commands_mask_source_and_canonical_surfaces(runtime, monkeypatch, command, secret):
    monkeypatch.setattr(hook, '_detect_ide', lambda data: 'copilot')
    payload = {'hook_event_name': 'preToolUse', 'sessionId': 's', 'toolName': 'shell',
               'toolArgs': json.dumps({'command': command})}
    monkeypatch.setattr(hook, '_load_config', lambda: {
        'capture': {'mode': 'full', 'mask': True}, 'logs': {'enabled': True}, 'batch': {'on_stop': True}})
    monkeypatch.setattr(hook, '_load_input', lambda: payload)
    assert hook.main() == 0
    entries = [json.loads(line) for file in runtime.rglob('*.jsonl') for line in file.read_text().splitlines()]
    data = next(entry['data'] for entry in entries if entry.get('event') == 'PreToolUse')
    assert secret not in json.dumps(data)
    assert isinstance(json.loads(data['_hook_log_body']['toolArgs']), dict)
    assert isinstance(data['tool_input'], dict)
    assert data['_payload_facts']['tool_input']['sha256'] == hashlib.sha256(json.dumps({'command': command}).encode()).hexdigest()
    assert CapturePolicy(mode='full').filter(payload) == payload


def test_redaction_revision_prevents_reusing_queues_from_old_masking_policy():
    policy = CapturePolicy(mode='full', mask=True)
    old = hashlib.sha256(json.dumps({'schema_version': 3, **policy.__dict__}, sort_keys=True).encode()).hexdigest()[:16]
    assert policy.fingerprint != old


@pytest.mark.parametrize('previous_revision', [1, 2])
def test_serialized_redaction_fix_isolates_earlier_candidate_queues(runtime, monkeypatch, previous_revision):
    config = {'capture': {'mode': 'full', 'mask': True}, 'batch': {'on_stop': True}}
    policy = CapturePolicy.from_config(config)
    previous_policy = hashlib.sha256(json.dumps({
        'schema_version': 3, 'redaction_revision': previous_revision, **policy.__dict__,
    }, sort_keys=True).encode()).hexdigest()[:16]
    hook._apply_config_env(config)
    previous = Path(hook.context.paths.batch_dir).parent.parent / previous_policy / 'batches'
    previous.mkdir(parents=True, exist_ok=True)
    old_batch = previous / 's_gen_1.jsonl'
    original = json.dumps({'event': 'PreToolUse', 'data': {'session_id': 's', 'tool_args': 'API_KEY=old-secret'}}) + '\n'
    old_batch.write_text(original)
    monkeypatch.setattr(hook, '_load_config', lambda: config)
    monkeypatch.setattr(hook, '_load_input', lambda: {'hook_event_name': 'PreToolUse', 'session_id': 's', 'tool_name': 'read'})
    assert hook.main() == 0
    assert Path(hook.context.paths.batch_dir) != previous
    assert old_batch.read_text() == original
    assert 'old-secret' not in '\n'.join(file.read_text() for file in Path(hook.context.paths.batch_dir).glob('*.jsonl'))
