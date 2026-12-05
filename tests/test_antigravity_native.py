"""Current Antigravity hook-contract and SDK regressions.

Contract: https://antigravity.google/docs/hooks
"""
from tests.runtime_support import use_tracer
from tests.runtime_support import use_log_handler
from tests.runtime_support import set_trace_delivery, use_trace_provider
import hashlib
import json
import logging
import os
from unittest.mock import patch

import pytest
from click.testing import CliRunner
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from tests.runtime_support import app as hook
from otel_hooks import cli as hook_cli
from otel_hooks.registration.catalog import PROVIDERS
from otel_hooks.registration.formats import inspect_document
from otel_hooks.capture import CapturePolicy
from otel_hooks.identity import _detect_payload_client_name, _get_event_name, _resolved_agent_engine
from otel_hooks.parsers.antigravity import AntigravityEventAdapter
from otel_hooks.parsers.common import _normalize_input_data
from otel_hooks.timing import PersistedIdGenerator


NATIVE_EVENTS = ('SessionStart', 'PreToolUse', 'PostToolUse', 'PreInvocation', 'PostInvocation', 'Stop')


def native_payload(event, **fields):
    return {'hookEventName': event, 'conversationId': 'native-conversation',
            'workspacePaths': ['/project'], 'modelName': 'gemini-native',
            'transcriptPath': '/private/transcript.jsonl', 'artifactDirectoryPath': '/private/artifacts',
            'cwd': '/project', **fields}


def test_native_event_tool_and_metadata_are_normalized_without_content():
    raw = native_payload('PreToolUse', toolCall={'id': 'native-call', 'name': 'run_command',
                                                'args': {'CommandLine': 'API_KEY=private-value printf ok'}}, stepIdx=3)
    event = _get_event_name(_normalize_input_data(raw))
    assert event == 'PreToolUse'
    filtered = CapturePolicy().filter(raw)
    item = AntigravityEventAdapter().parse(event, filtered)
    data = item.to_lifecycle_data()
    assert item.event_name == 'PreToolUse'
    assert item.session_id == 'native-conversation'
    assert item.original_tool_name == 'run_command'
    assert data['tool_use_id'] == 'native-call'
    assert data['model_name'] == 'gemini-native'
    assert data['step_idx'] == 3
    assert 'private-value' not in json.dumps(data)
    assert '/private/' not in json.dumps(data)
    assert 'tool_input' not in data
    assert data['_hook_native_antigravity'] is True


@pytest.mark.parametrize('extra,expected', [
    ({}, 'antigravity'),
    ({'client': 'cursor'}, 'cursor'),
    ({'generation_id': 'native-cursor-generation'}, 'cursor'),
    ({'agent_engine': 'claude'}, 'claude'),
])
def test_native_signature_does_not_override_explicit_or_native_cursor_identity(extra, expected):
    raw = _normalize_input_data(native_payload('PreToolUse', toolCall={'id': 'call', 'name': 'run_command'}, **extra))
    assert _resolved_agent_engine(raw, ide='antigravity') == expected
    if not extra:
        assert _detect_payload_client_name(raw) == 'antigravity'


def test_legacy_compatible_runner_mapping_and_identity_remain_available():
    parser = AntigravityEventAdapter()
    assert parser.parse('BeforeModel', {'session_id': 'legacy'}).event_name == 'UserPromptSubmit'
    assert parser.parse('AfterModel', {'session_id': 'legacy', 'output': 'ok'}).event_name == 'Stop'
    assert parser.parse('BeforeAgent', {'session_id': 'legacy'}).event_name == 'SubagentStart'
    assert parser.parse('AfterAgent', {'session_id': 'legacy'}).event_name == 'SubagentStop'
    assert _detect_payload_client_name({'conversation_id': 'cursor-conversation'}) == 'cursor'


def test_native_tool_result_retains_original_facts_without_metadata_content():
    raw = native_payload('PostToolUse', toolCall={'id': 'call', 'name': 'run_command'},
                         result='Command output: API_KEY=canary-value')
    parser = AntigravityEventAdapter()
    observed = parser.parse('PostToolUse', raw).to_lifecycle_data()
    assert observed['_payload_facts']['tool_response']['sha256'] == hashlib.sha256(raw['result'].encode()).hexdigest()
    selected = parser.parse('PostToolUse', CapturePolicy().filter(raw)).to_lifecycle_data()
    assert 'result' not in selected
    assert 'tool_response' not in selected
    full = AntigravityEventAdapter(CapturePolicy(mode='full')).parse('PostToolUse', raw).to_lifecycle_data()
    assert full['tool_response'] == raw['result']


@pytest.mark.parametrize('value,pending', [(False, True), (True, False), (0, False), ('false', False), (None, False)])
def test_native_stop_requires_an_explicit_non_idle_boolean(value, pending):
    data = AntigravityEventAdapter().parse('Stop', native_payload('Stop', fullyIdle=value)).to_lifecycle_data()
    assert bool(data.get('_hook_generation_pending')) is pending


@pytest.mark.parametrize('mode', ['metadata_only', 'full'])
def test_native_pending_state_cannot_be_injected_by_provider_private_fields(native_runtime, monkeypatch, mode):
    _, exporter, send, _ = native_runtime
    monkeypatch.setattr(hook, '_CAPTURE_POLICY', CapturePolicy(mode=mode))
    raw = native_payload('Stop', fullyIdle=True, _hook_generation_pending=True)
    assert not AntigravityEventAdapter().parse('Stop', raw).to_lifecycle_data().get('_hook_generation_pending')
    send('SessionStart', 10)
    send('PreInvocation', 20, invocationNum=0)
    send('Stop', 30, fullyIdle=True, _hook_generation_pending=True, _hook_native_antigravity=False)
    generations = [s for s in exporter.get_finished_spans() if s.attributes.get('o11y.span.role') == 'generation']
    assert len(generations) == 1
    assert generations[0].end_time == 30


@pytest.mark.parametrize('batch', [True, False])
def test_native_non_idle_stop_keeps_generation_and_root_tool_open(native_runtime, monkeypatch, batch):
    _, exporter, send, _ = native_runtime
    monkeypatch.setattr(hook, '_batch_enabled', lambda: batch)
    send('SessionStart', 10)
    send('PreInvocation', 20, invocationNum=0)
    call = {'id': 'background-call', 'name': 'run_command', 'args': {'CommandLine': 'sleep 35'}}
    send('PreToolUse', 30, toolCall=call)
    send('PostInvocation', 35, invocationNum=0)
    send('Stop', 40, fullyIdle=False, continuationActive=False, terminationReason='NO_TOOL_CALL')
    def roles(role):
        return [s for s in exporter.get_finished_spans() if s.attributes.get('o11y.span.role') == role]
    assert not roles('generation')
    assert not roles('tool')
    send('PostToolUse', 70, toolCall=call, result='background done')
    send('PreInvocation', 80, invocationNum=1)
    send('PostInvocation', 90, invocationNum=1)
    send('Stop', 100, fullyIdle=True, continuationActive=False, terminationReason='NO_TOOL_CALL')
    assert len(roles('generation')) == 1
    assert len(roles('tool')) == 1
    assert roles('generation')[0].end_time == 100
    tool = roles('tool')[0]
    assert (tool.start_time, tool.end_time) == (30, 70)
    assert tool.attributes['o11y.timing.basis'] == 'matching_callback'
    assert tool.attributes['gen_ai.tool.call.id'] == 'background-call'
    assert tool.attributes['o11y.client.tool_response.sha256'] == hashlib.sha256(b'background done').hexdigest()
    assert not roles('session')


@pytest.fixture
def native_runtime(tmp_path, monkeypatch):
    with patch.dict(os.environ, {}, clear=True):
        hook._load_otel_modules()
        for name in ('_SESSION_DIR', '_BATCH_DIR', '_LOCK_DIR', '_LOCAL_SPANS_DIR', '_STATE_DIR'):
            monkeypatch.setattr(hook, name, str(tmp_path / name))
        monkeypatch.setattr(hook, '_CAPTURE_POLICY', CapturePolicy())
        monkeypatch.setattr(hook, '_CLI_HOOK_SOURCE', 'antigravity')
        monkeypatch.setattr(hook, '_CLI_HOOK_EVENT', None)
        monkeypatch.setattr(hook, '_load_config', lambda: {})
        monkeypatch.setattr(hook, '_apply_config_env', lambda config: None)
        monkeypatch.setattr(hook, '_configure_logging', lambda: None)
        monkeypatch.setattr(hook, '_batch_enabled', lambda: True)
        monkeypatch.setattr(hook, '_resolve_repository_context', lambda data, **kwargs: {})
        monkeypatch.setattr(hook, '_init_tracing', lambda *args, **kwargs: True)
        monkeypatch.setattr(hook, '_flush_stale_sessions', lambda: None)
        set_trace_delivery(hook, lambda **kwargs: True)
        exporter = InMemorySpanExporter()
        provider = TracerProvider(id_generator=PersistedIdGenerator())
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        use_trace_provider(hook, provider)
        tracer = provider.get_tracer('native-antigravity-contract')
        use_tracer(hook, tracer)

        def send(event, timestamp, **fields):
            raw = native_payload(event, timestamp_ns=timestamp, **fields)
            monkeypatch.setattr(hook, '_load_input', lambda: raw)
            assert hook.main() == 0
            return raw

        yield tracer, exporter, send, tmp_path
        provider.shutdown()


@pytest.mark.parametrize('batch', [True, False])
@pytest.mark.parametrize('mode', ['metadata_only', 'full'])
def test_native_sdk_generation_tools_privacy_and_retry(native_runtime, monkeypatch, capsys, batch, mode):
    tracer, exporter, send, root = native_runtime
    monkeypatch.setattr(hook, '_batch_enabled', lambda: batch)
    monkeypatch.setattr(hook, '_CAPTURE_POLICY', CapturePolicy(mode=mode, mask=True))
    send('SessionStart', 10)
    send('PreInvocation', 20, invocationNum=0, initialNumSteps=0, lastUserInput='API_KEY=private-value prompt')
    args = {'CommandLine': 'API_KEY=private-value printf ok'}
    send('PreToolUse', 30, toolCall={'id': 'native-call', 'name': 'run_command', 'args': args}, stepIdx=1)
    send('PostToolUse', 40, toolCall={'id': 'native-call', 'name': 'run_command', 'args': args}, error='')
    send('PostInvocation', 50, invocationNum=0, initialNumSteps=0)
    send('PreInvocation', 60, invocationNum=1, initialNumSteps=2)
    send('PostInvocation', 70, invocationNum=1, initialNumSteps=2)
    set_trace_delivery(hook, lambda **kwargs: False)
    send('Stop', 80, executionNum=0, terminationReason='NO_TOOL_CALL', fullyIdle=True, continuationActive=False)
    generations = [s for s in exporter.get_finished_spans() if s.attributes.get('o11y.span.role') == 'generation']
    assert len(generations) == 1
    before = generations[0]
    set_trace_delivery(hook, lambda **kwargs: True)
    state = hook._load_session_context('native-conversation')
    if batch:
        assert hook._flush_generation('native-conversation_gen_1', state, 'antigravity')
    else:
        assert hook._emit_streaming_event('native-conversation', 'Stop', {'_replay_only': True}, 'antigravity', None)
    after = [s for s in exporter.get_finished_spans() if s.attributes.get('o11y.span.role') == 'generation'][-1]
    assert before.context == after.context
    assert (before.start_time, before.end_time) == (after.start_time, after.end_time)
    spans = exporter.get_finished_spans()
    assert all(s.attributes['o11y.client.name'] == 'antigravity' for s in spans)
    assert all(s.attributes['o11y.client.hook_schema_version'] == '3' for s in spans)
    tool = next(s for s in spans if s.attributes.get('o11y.span.role') == 'tool')
    assert tool.attributes['gen_ai.tool.name'] == 'run_command'
    assert tool.attributes['gen_ai.tool.call.id'] == 'native-call'
    assert (tool.start_time, tool.end_time) == (30, 40)
    assert 'private-value' not in json.dumps([dict(s.attributes) for s in spans])
    assert 'private-value' not in '\n'.join(p.read_text() for p in root.rglob('*.json*'))
    if mode == 'full':
        observed_hash = hashlib.sha256(json.dumps(args).encode()).hexdigest()
        assert tool.attributes['o11y.client.tool.input.sha256'] == observed_hash
    assert hook._load_session_context('native-conversation') is not None
    # Stop completes an execution loop; it is not a native SessionEnd callback.
    assert not [s for s in spans if s.attributes.get('o11y.span.role') == 'session']
    stdout = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert stdout == [{}, {}, {'decision': 'allow'}, {}, {}, {}, {}, {'decision': 'stop'}]


@pytest.mark.parametrize('event,expected', [
    ('PreToolUse', {'decision': 'allow'}), ('Stop', {'decision': 'stop'}),
    ('SessionStart', {}), ('PostToolUse', {}), ('PreInvocation', {}), ('PostInvocation', {}),
])
def test_native_stdout_contract_and_bad_policy_are_passive(native_runtime, monkeypatch, capsys, event, expected):
    _, _, send, _ = native_runtime
    monkeypatch.setattr(hook, '_apply_config_env', lambda config: (_ for _ in ()).throw(ValueError('invalid policy')))
    send(event, 10)
    assert json.loads(capsys.readouterr().out) == expected
    legacy = json.loads(hook._stdout_response('Stop', 'antigravity', {'_hook_original_event': 'AfterModel'}))
    assert legacy['continue'] is True


@pytest.mark.parametrize('mode', ['metadata_only', 'full'])
def test_native_tool_error_retains_failure_without_leaking_content(native_runtime, monkeypatch, mode):
    _, exporter, send, _ = native_runtime
    monkeypatch.setattr(hook, '_CAPTURE_POLICY', CapturePolicy(mode=mode, mask=True))
    send('PreInvocation', 10, invocationNum=0)
    call = {'id': 'failed-call', 'name': 'run_command', 'args': {'CommandLine': 'printf ok'}}
    send('PreToolUse', 20, toolCall=call)
    send('PostToolUse', 30, toolCall=call, error='API_KEY=private-value command failed')
    send('Stop', 40, terminationReason='ERROR', error='API_KEY=private-value command failed', fullyIdle=True)
    spans = exporter.get_finished_spans()
    tool = next(s for s in spans if s.attributes.get('o11y.span.role') == 'tool')
    assert tool.status.is_ok is False
    assert tool.status.status_code.name == 'ERROR'
    assert 'private-value' not in json.dumps([dict(s.attributes) for s in spans])


@pytest.mark.parametrize('bad_event', [[], {}, None])
def test_malformed_native_event_cannot_break_passive_policy_failure(native_runtime, monkeypatch, capsys, bad_event):
    monkeypatch.setattr(hook, '_apply_config_env', lambda config: (_ for _ in ()).throw(ValueError('invalid policy')))
    monkeypatch.setattr(hook, '_load_input', lambda: {
        'hookEventName': bad_event, 'hook_event_type': 'BeforeModel',
        '_hook_original_event': ['Stop'], '_hook_native_antigravity': True,
    })
    assert hook.main() == 0
    assert json.loads(capsys.readouterr().out)['continue'] is True


@pytest.mark.parametrize('mode,mask,exclude,expected', [
    ('metadata_only', False, (), False),
    ('full', True, (), False),
    ('full', False, (), True),
    ('full', False, ('tool_call.args', 'error'), False),
])
def test_native_sdk_log_masking_and_exclusions_precede_persistence(native_runtime, monkeypatch, mode, mask, exclude, expected):
    from opentelemetry.sdk._logs import LoggerProvider
    from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter, SimpleLogRecordProcessor
    from otel_hooks.serialization import CallbackLogTimeMixin, get_logging_handler

    class Handler(CallbackLogTimeMixin, get_logging_handler()):
        pass

    _, exporter, send, root = native_runtime
    monkeypatch.setattr(hook, '_CAPTURE_POLICY', CapturePolicy(mode=mode, mask=mask, exclude=exclude, logs_enabled=True))
    log_exporter = InMemoryLogRecordExporter()
    log_provider = LoggerProvider()
    log_provider.add_log_record_processor(SimpleLogRecordProcessor(log_exporter))
    logger = logging.Logger('native-antigravity', level=logging.INFO)
    handler = Handler(logger_provider=log_provider)
    logger.addHandler(handler)
    monkeypatch.setenv('IDE_OTEL_ENABLE_LOGS', 'true')
    monkeypatch.setattr(hook, '_LOGS_INITIALIZED', True)
    use_log_handler(hook, logger, log_provider)
    command = 'API_KEY=private-value printf ok'
    args = {'CommandLine': command}
    try:
        send('SessionStart', 10)
        send('PreInvocation', 20, invocationNum=0)
        send('PreToolUse', 30, toolCall={'id': 'call', 'name': 'run_command', 'args': args})
        send('PostToolUse', 40, toolCall={'id': 'call', 'name': 'run_command', 'args': args}, error='')
        persisted = '\n'.join(p.read_text() for p in root.rglob('*.json*'))
        assert ('private-value' in persisted) is expected
        send('Stop', 50, executionNum=0, fullyIdle=True)
        spans = exporter.get_finished_spans()
        assert ('private-value' in json.dumps([dict(s.attributes) for s in spans])) is expected
        records = [item.log_record for item in log_exporter.get_finished_logs()]
        assert len(records) == 4  # SessionStart remains buffered until an actual session end.
        body = next(item.body for item in records if item.body.get('hookEventName') == 'PreToolUse')
        assert ('private-value' in json.dumps(body)) is expected
        assert all(item.span_id in {s.context.span_id for s in spans} for item in records)
        if mask:
            assert body['toolCall']['args']['CommandLine'] == 'API_KEY=[REDACTED] printf ok'
        if exclude or mode == 'metadata_only':
            assert 'args' not in body['toolCall']
    finally:
        handler.close()
        log_provider.shutdown()


@pytest.mark.parametrize('global_', [False, True])
def test_native_setup_diagnose_uninstall_preserve_named_groups(tmp_path, monkeypatch, global_):
    monkeypatch.setenv('HOME', str(tmp_path / 'home'))
    monkeypatch.setattr(hook_cli, '_resolve_hook_cmd', lambda: 'otel-hook')
    (tmp_path / 'project/.git').mkdir(parents=True)
    project = str(tmp_path / 'project')
    path = (tmp_path / 'home/.gemini/config/hooks.json' if global_
            else tmp_path / 'project/.agents/hooks.json')
    path.parent.mkdir(parents=True)
    unrelated = {'user-lint': {'PostToolUse': [{'matcher': 'write_file', 'hooks': [
        {'type': 'command', 'command': 'user-lint'}]}]}, 'disabled-user': {'enabled': False}}
    path.write_text(json.dumps(unrelated))
    scope = '--global' if global_ else '--no-global'
    args = ['--agent', 'antigravity', scope, '--cwd', project]
    runner = CliRunner()
    result = runner.invoke(hook_cli.cli, ['setup', *args], obj=hook)
    assert result.exit_code == 0, result.output
    first = json.loads(path.read_text())
    assert all(first[k] == v for k, v in unrelated.items())
    installed = first['opentelemetry-hooks']
    assert set(installed) == set(NATIVE_EVENTS)
    for event in NATIVE_EVENTS:
        entry = installed[event][0]
        handlers = entry['hooks'] if event in {'PreToolUse', 'PostToolUse'} else [entry]
        assert handlers == [{'type': 'command', 'command': 'otel-hook --antigravity'}]
    assert runner.invoke(hook_cli.cli, ['setup', *args], obj=hook).exit_code == 0
    assert json.loads(path.read_text()) == first
    assert inspect_document(json.loads(path.read_text()), PROVIDERS['antigravity']).enabled_events == tuple(sorted(NATIVE_EVENTS))
    diagnosed = runner.invoke(hook_cli.cli, ['diagnose', *args], obj=hook)
    assert diagnosed.exit_code == 0
    assert '[antigravity] 6 events registered' in diagnosed.output
    assert runner.invoke(hook_cli.cli, ['uninstall', *args], obj=hook).exit_code == 0
    assert json.loads(path.read_text()) == unrelated


def test_native_cli_flag_selects_the_antigravity_source(monkeypatch):
    observed = []
    for name in ('_CLI_HOOK_SOURCE', '_CLI_HOOK_EVENT', '_CLI_REGISTRATION_SCOPE'):
        monkeypatch.setattr(hook, name, getattr(hook, name))
    monkeypatch.setattr(hook, 'main', lambda: observed.append(hook._CLI_HOOK_SOURCE) or 0)
    result = CliRunner().invoke(hook_cli.cli, ['--antigravity'], input='{}', obj=hook)
    assert result.exit_code == 0
    assert observed == ['antigravity']


def test_setup_preserves_a_disabled_native_hook_group(tmp_path, monkeypatch):
    (tmp_path / '.git').mkdir()
    path = tmp_path / '.agents/hooks.json'
    path.parent.mkdir()
    path.write_text(json.dumps({'opentelemetry-hooks': {'enabled': False}}))
    monkeypatch.setattr(hook_cli, '_resolve_hook_cmd', lambda: 'otel-hook')
    hook_cli.setup_antigravity(global_=False, cwd=str(tmp_path))
    assert json.loads(path.read_text())['opentelemetry-hooks']['enabled'] is False
    assert inspect_document(json.loads(path.read_text()), PROVIDERS['antigravity']).enabled_events == ()
