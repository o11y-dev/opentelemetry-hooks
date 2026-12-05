"""Provider contract, privacy, lifecycle, and diagnostics regressions."""
from tests.runtime_support import use_log_handler

import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from unittest import mock

import pytest

from tests.runtime_support import app as otel_hook
from otel_hooks import enrichment
from otel_hooks import workspace
from otel_hooks import cli as hook_cli
from otel_hooks.parsers import get_parser
from otel_hooks.registration.catalog import PROVIDERS

from otel_hooks.capture import CapturePolicy
from otel_hooks.identity import _get_event_name
from otel_hooks.parsers.claude import ClaudeEventAdapter
from otel_hooks.parsers.codex import CodexEventAdapter
from otel_hooks.parsers.common import _normalize_input_data
from otel_hooks.parsers.cursor import CursorEventAdapter
from otel_hooks.parsers.windsurf import WindsurfEventAdapter
from otel_hooks.payloads import stringify


FIXTURE_DIR = Path(__file__).parent / "fixtures" / "contracts"


class RecordingSpan:
    def __init__(self):
        self.attributes = {}
        self.status = None

    def set_attribute(self, key, value):
        self.attributes[key] = value

    def set_status(self, status):
        self.status = status


@pytest.fixture
def isolated_state(monkeypatch, tmp_path):
    state = tmp_path / "state"
    sessions = state / "sessions"
    batches = state / "batches"
    locks = state / "locks"
    local_spans = state / "local_spans"
    for path in (sessions, batches, locks, local_spans):
        path.mkdir(parents=True)
    monkeypatch.setattr(otel_hook, "_STATE_DIR", str(state))
    monkeypatch.setattr(otel_hook, "_SESSION_DIR", str(sessions))
    monkeypatch.setattr(otel_hook, "_BATCH_DIR", str(batches))
    monkeypatch.setattr(otel_hook, "_LOCK_DIR", str(locks))
    monkeypatch.setattr(otel_hook, "_LOCAL_SPANS_DIR", str(local_spans))
    monkeypatch.setattr(otel_hook, "_DELIVERY_HEALTH_PATH", str(state / "delivery_health.json"))
    return state


@pytest.mark.parametrize(
    "fixture_path",
    sorted(path for path in FIXTURE_DIR.glob("*.json") if path.name != "capabilities.json"),
    ids=lambda path: path.stem,
)
def test_sanitized_provider_contract_fixture(fixture_path, monkeypatch):
    monkeypatch.delenv("IDE_OTEL_CAPTURE_TEXT", raising=False)
    monkeypatch.delenv("IDE_OTEL_CAPTURE_CONVERSATION_CONTENT", raising=False)
    fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
    adapter = otel_hook._event_adapter_for(fixture["provider"])
    for case in fixture["cases"]:
        data = _normalize_input_data(case["raw"])
        original = _get_event_name(data)
        canonical = adapter.normalize(original, None, data)
        expected = case["expected"]
        assert canonical.provider == fixture["provider"]
        assert canonical.event_name == expected["event_name"]
        assert canonical.session_id == expected["session_id"]
        if "generation_id" in expected:
            assert canonical.generation_id == expected["generation_id"]
        if "turn_id" in expected:
            assert canonical.turn_id == expected["turn_id"]
        if "conversation" in expected:
            actual = [
                {"kind": item.kind, "role": item.role, "length": item.length}
                for item in canonical.conversation
            ]
            assert actual == expected["conversation"]
            assert all(item.text is None for item in canonical.conversation)
            assert all(len(item.sha256) == 64 for item in canonical.conversation)
        if "relationship" in expected:
            task = expected["relationship"]["task"]
            assert canonical.relationship.task is None
            assert canonical.relationship.task_length == len(task)
            assert canonical.relationship.task_sha256 == hashlib.sha256(task.encode()).hexdigest()


def test_capability_manifest_matches_provider_adapters():
    manifest = json.loads((FIXTURE_DIR / "capabilities.json").read_text(encoding="utf-8"))
    assert manifest["schema_version"] == 1
    assert set(manifest["providers"]) == set(PROVIDERS)
    assert all(get_parser(provider).provider == provider for provider in manifest["providers"])
    assert all("conversation" in capabilities for capabilities in manifest["providers"].values())


def test_conversation_content_is_hash_only_by_default(monkeypatch):
    monkeypatch.delenv("IDE_OTEL_CAPTURE_TEXT", raising=False)
    monkeypatch.delenv("IDE_OTEL_CAPTURE_CONVERSATION_CONTENT", raising=False)
    event = CodexEventAdapter().normalize(
        "UserPromptSubmit",
        "UserPromptSubmit",
        {"session_id": "session-1", "prompt": "synthetic prompt"},
    )
    lifecycle_data = event.to_lifecycle_data()
    span = RecordingSpan()
    enrichment._apply_conversation_attributes(span, event.event_name, lifecycle_data, capture_policy=otel_hook._CAPTURE_POLICY)
    assert span.attributes["o11y.client.prompt.length"] == 16
    assert span.attributes["o11y.client.prompt.sha256"] == hashlib.sha256(b"synthetic prompt").hexdigest()
    assert "o11y.client.prompt.text" not in span.attributes
    assert event.conversation[0].text is None
    assert "prompt" not in lifecycle_data
    assert "text" not in lifecycle_data["_conversation_records"][0]


@pytest.mark.parametrize("mode", ["selected_content", "full"])
def test_conversation_content_uses_explicit_policy(monkeypatch, mode):
    policy = CapturePolicy(mode=mode)
    monkeypatch.setattr(otel_hook, "_CAPTURE_POLICY", policy)
    event = ClaudeEventAdapter(capture_policy=policy).normalize(
        "Stop", "Stop", {"session_id": "session-1", "last_assistant_message": "fixture response"},
    )
    span = RecordingSpan()
    enrichment._apply_conversation_attributes(span, event.event_name, event.to_lifecycle_data(), capture_policy=otel_hook._CAPTURE_POLICY)
    assert span.attributes["o11y.client.response.text"] == "fixture response"


def test_hook_logs_require_enabled_logging_and_a_captured_body(monkeypatch):
    logger = mock.MagicMock()
    use_log_handler(otel_hook, None)
    monkeypatch.setattr(otel_hook, "_LOGS_INITIALIZED", False)
    body = {"session_id": "session-1", "error": "synthetic failure"}
    data = {"_hook_log_body": body}
    otel_hook.telemetry.emit_log("ErrorOccurred", data)
    logger.handle.assert_not_called()
    use_log_handler(otel_hook, logger)
    otel_hook.telemetry.emit_log("ErrorOccurred", {})
    logger.handle.assert_not_called()
    otel_hook.telemetry.emit_log("ErrorOccurred", data)
    logger.handle.assert_called_once()
    assert logger.handle.call_args.args[0].msg == body
    assert logger.handle.call_args.args[0].levelno == 40


def test_duplicate_prompt_and_concurrent_subagents_are_handled_independently(isolated_state):
    session_id = "lifecycle-session"
    otel_hook._create_session_context(session_id, {"session_id": session_id}, "claude")
    prompt_payload = {"session_id": session_id, "prompt": "same prompt"}
    adapter = ClaudeEventAdapter()
    prompt = adapter.normalize("UserPromptSubmit", "UserPromptSubmit", prompt_payload)
    prompt_data = prompt.to_lifecycle_data()
    first_prompt = otel_hook._buffer_session_event(session_id, prompt.event_name, prompt_data, "claude")
    duplicate_prompt = otel_hook._buffer_session_event(session_id, prompt.event_name, prompt_data, "claude")
    assert not first_prompt.duplicate
    assert duplicate_prompt.duplicate
    assert duplicate_prompt.generation_key == first_prompt.generation_key

    otel_hook._complete_generation_state(session_id, first_prompt.generation_key)
    repeated_prompt = otel_hook._buffer_session_event(session_id, prompt.event_name, prompt_data, "claude")
    assert not repeated_prompt.duplicate
    assert repeated_prompt.generation_key != first_prompt.generation_key

    start = adapter.normalize(
        "SubagentStart",
        "SubagentStart",
        {"session_id": session_id, "subagent_type": "planner", "subagent_task": "inspect fixture"},
    )
    start_data = start.to_lifecycle_data()
    first_start = otel_hook._buffer_session_event(session_id, start.event_name, start_data, "claude")
    second_start = otel_hook._buffer_session_event(session_id, start.event_name, start_data, "claude")
    assert not first_start.duplicate
    assert not second_start.duplicate
    assert first_start.data["agent_id"].startswith("hook:")
    assert second_start.data["agent_id"].startswith("hook:")
    assert second_start.data["agent_id"] != first_start.data["agent_id"]

    stop = adapter.normalize(
        "SubagentStop",
        "SubagentStop",
        {"session_id": session_id, "subagent_type": "planner", "status": "success"},
    )
    stop_data = stop.to_lifecycle_data()
    first_stop = otel_hook._buffer_session_event(session_id, stop.event_name, stop_data, "claude")
    second_stop = otel_hook._buffer_session_event(session_id, stop.event_name, stop_data, "claude")
    duplicate_stop = otel_hook._buffer_session_event(session_id, stop.event_name, stop_data, "claude")
    assert first_stop.data["agent_id"] == first_start.data["agent_id"]
    assert second_stop.data["agent_id"] == second_start.data["agent_id"]
    assert first_stop.data["parent_agent_id"]
    assert duplicate_stop.duplicate


def test_provider_subagent_callback_id_is_idempotent(isolated_state):
    session_id = "provider-subagent-session"
    otel_hook._create_session_context(session_id, {"session_id": session_id}, "claude")
    event = ClaudeEventAdapter().normalize(
        "SubagentStart",
        "SubagentStart",
        {
            "session_id": session_id,
            "event_id": "provider-callback-1",
            "subagent_type": "planner",
        },
    )
    data = event.to_lifecycle_data()
    first = otel_hook._buffer_session_event(session_id, event.event_name, data, "claude")
    duplicate = otel_hook._buffer_session_event(session_id, event.event_name, data, "claude")
    assert not first.duplicate
    assert duplicate.duplicate


def test_error_and_compaction_callbacks_use_bounded_deduplication(isolated_state):
    session_id = "dedupe-session"
    otel_hook._create_session_context(session_id, {"session_id": session_id}, "claude")
    adapter = ClaudeEventAdapter()
    prompt = adapter.normalize(
        "UserPromptSubmit",
        "UserPromptSubmit",
        {"session_id": session_id, "prompt": "start generation"},
    )
    otel_hook._buffer_session_event(
        session_id,
        prompt.event_name,
        prompt.to_lifecycle_data(),
        "claude",
    )

    for event_name, payload in (
        ("ErrorOccurred", {"error": "synthetic failure"}),
        ("PreCompact", {"trigger": "manual"}),
        ("PostCompact", {"trigger": "manual"}),
    ):
        event = adapter.normalize(
            event_name,
            event_name,
            {"session_id": session_id, **payload},
        )
        event_data = event.to_lifecycle_data()
        first = otel_hook._buffer_session_event(session_id, event.event_name, event_data, "claude")
        duplicate = otel_hook._buffer_session_event(session_id, event.event_name, event_data, "claude")
        assert not first.duplicate
        assert duplicate.duplicate


def test_workspace_remote_normalization_removes_credentials():
    ssh = workspace._normalize_repository_remote("git@github.com:o11y-dev/opentelemetry-hooks.git")
    https = workspace._normalize_repository_remote(
        "https://token:secret@github.com/o11y-dev/opentelemetry-hooks.git?ignored=true"
    )
    assert ssh == "github.com/o11y-dev/opentelemetry-hooks"
    assert https == ssh
    assert "secret" not in https


def test_native_context_attributes_require_valid_ids():
    assert enrichment._native_telemetry_attributes({
        "trace_id": "1" * 32,
        "span_id": "2" * 16,
        "_hook_provider_adapter": "gemini",
    }) == {}
    attrs = enrichment._native_telemetry_attributes({
        "native_trace_id": "1" * 32,
        "native_span_id": "2" * 16,
        "native_parent_span_id": "3" * 16,
        "native_source": "gemini-native",
        "_hook_provider_adapter": "gemini",
    })
    assert attrs["o11y.client.native_source"] == "gemini-native"
    assert attrs["o11y.client.native_trace_id"] == "1" * 32
    assert enrichment._native_telemetry_attributes({"native_trace_id": "not-hex"}) == {}


def test_adapter_separates_upstream_and_native_trace_contracts():
    adapter = CursorEventAdapter()
    upstream = adapter.normalize(
        "sessionStart",
        None,
        {
            "session_id": "session-1",
            "trace_id": "1" * 32,
            "span_id": "2" * 16,
        },
    )
    assert upstream.native.trace_id is None
    assert upstream.to_lifecycle_data()["trace_id"] == "1" * 32

    native = adapter.normalize(
        "sessionStart",
        None,
        {
            "session_id": "session-1",
            "nativeTraceId": "3" * 32,
            "nativeSpanId": "4" * 16,
            "nativeSource": "cursor-native",
        },
    )
    assert native.native.trace_id == "3" * 32
    assert native.native.span_id == "4" * 16
    assert native.native.source == "cursor-native"


def test_cursor_duration_unit_normalization_does_not_leak_to_windsurf():
    payload = {
        "session_id": "session-1",
        "mcp_server_name": "reflect",
        "tool_name": "reflect_context",
        "duration": 1979,
    }
    cursor = CursorEventAdapter().normalize(
        "afterMCPExecution",
        None,
        payload,
    )
    windsurf = WindsurfEventAdapter().normalize(
        "afterMCPExecution",
        None,
        payload,
    )
    assert cursor.to_lifecycle_data()["duration_ms"] == 1979.0
    assert "duration_ms" not in windsurf.to_lifecycle_data()


def test_native_links_require_explicit_native_identifiers():
    assert otel_hook._load_otel_modules()
    assert otel_hook._native_span_links({
        "trace_id": "1" * 32,
        "span_id": "2" * 16,
    }) == []
    links = otel_hook._native_span_links({
        "native_trace_id": "1" * 32,
        "native_span_id": "2" * 16,
        "native_source": "gemini-native",
    })
    assert len(links) == 1
    assert links[0].attributes["o11y.client.native_source"] == "gemini-native"


def test_real_failure_sets_otel_error_but_interrupt_stays_unset():
    assert otel_hook._load_otel_modules()
    failed = RecordingSpan()
    enrichment._apply_conversation_attributes(
        failed,
        "PostToolUseFailure",
        {"error_type": "FixtureError"},
        capture_policy=otel_hook._CAPTURE_POLICY,
    )
    otel_hook._apply_operation_status(
        failed,
        "PostToolUseFailure",
        {"error_type": "FixtureError"},
    )
    assert failed.attributes["o11y.client.status"] == "error"
    assert failed.status.status_code == otel_hook.StatusCode.ERROR
    assert not failed.status.description

    interrupted = RecordingSpan()
    data = {"is_interrupt": True, "error_type": "Interrupted"}
    enrichment._apply_conversation_attributes(interrupted, "PostToolUseFailure", data, capture_policy=otel_hook._CAPTURE_POLICY)
    otel_hook._apply_operation_status(interrupted, "PostToolUseFailure", data)
    assert interrupted.attributes["o11y.client.status"] == "interrupted"
    assert interrupted.status is None


def test_trace_authoritative_flush_does_not_fail_for_log_only_failure(monkeypatch):
    # Each real callback is a fresh process. Do not inherit exporter failures or
    # short-hook deadlines from earlier CLI tests in this pytest process.
    monkeypatch.setattr(otel_hook.telemetry, "failures", set())
    monkeypatch.setattr(otel_hook, "_EXPORT_DEADLINE", None)
    trace_provider = mock.MagicMock()
    trace_provider.force_flush.return_value = True
    log_provider = mock.MagicMock()
    log_provider.force_flush.return_value = False
    monkeypatch.setattr(otel_hook, "_LOGS_INITIALIZED", True)
    monkeypatch.setattr(
        otel_hook,
        "trace",
        mock.MagicMock(get_tracer_provider=lambda: trace_provider),
    )
    monkeypatch.setattr(otel_hook.telemetry, "tracer_provider", trace_provider)
    monkeypatch.setattr(otel_hook.telemetry, "logger_provider", log_provider)

    assert not otel_hook.telemetry.flush()
    assert otel_hook.telemetry.flush(authoritative_signal="traces")
    otel_hook.telemetry.failures.add("traces")
    assert not otel_hook.telemetry.flush(authoritative_signal="traces")


def test_workspace_identity_is_not_invented_from_hook_process_cwd(monkeypatch):
    monkeypatch.setattr(workspace, "_resolve_repository_context", lambda *_args, **_kwargs: {})
    assert workspace._workspace_observability_attributes({}, None) == {}


def test_doctor_reports_enabled_log_exporter_failure(monkeypatch, isolated_state):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "https://collector.example.test:4318")
    monkeypatch.setenv("IDE_OTEL_ENABLE_LOGS", "true")
    monkeypatch.setattr(
        hook_cli,
        "registration_path",
        lambda _agent, _context: "/fixture",
    )
    from types import SimpleNamespace
    from otel_hooks.registration.formats import RegistrationInspection
    monkeypatch.setattr(hook_cli, "registration_backend", lambda *_args, **_kwargs: SimpleNamespace(
        inspect=lambda: RegistrationInspection(("Stop",), 1)))
    monkeypatch.setattr(otel_hook, "_detect_ide", lambda _data: "codex")
    otel_hook._record_delivery_health("traces", True)
    otel_hook._record_delivery_health("logs", False)

    report, exit_code = hook_cli._doctor_report(otel_hook.diagnostics(), ("codex",), True, ".")
    assert exit_code == 1
    assert report["exporter"]["status"] == "failing_recent"
    assert {failure["signal"] for failure in report["recent_delivery_failures"]} == {"logs"}


def test_subagent_stop_links_to_recorded_start_context():
    assert otel_hook._load_otel_modules()
    data = {
        "_canonical_event_name": "SubagentStop",
        "agent_id": "agent-1",
    }
    session_ctx = {
        "agent_invocations": [{
            "agent_id": "agent-1",
            "start_trace_id": "1" * 32,
            "start_span_id": "2" * 16,
        }],
    }
    links = otel_hook._agent_relationship_links(data, session_ctx)
    assert len(links) == 1
    assert f"{links[0].context.trace_id:032x}" == "1" * 32
    assert f"{links[0].context.span_id:016x}" == "2" * 16


@pytest.mark.parametrize("endpoint,expected", [
    ("https://user:password@collector.example.test:4318/v1/traces?token=secret",
     "https://collector.example.test:4318"),
    ("https://user:password@[::1]:4318/v1/traces?token=secret", "https://[::1]:4318"),
    ("[::1]:4317", "grpc://[::1]:4317"),
    ("https://user:password@[invalid/v1/traces?token=secret", None),
    ("https://user:password@collector.example.test:invalid/v1/traces?token=secret", None),
])
def test_delivery_health_sanitizes_endpoint_and_error(monkeypatch, isolated_state, endpoint, expected):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", endpoint)
    otel_hook._record_delivery_health("traces", False, RuntimeError("private failure detail"))
    health = json.loads((isolated_state / "delivery_health.json").read_text(encoding="utf-8"))
    record = health["signals"]["traces"]
    assert record["endpoint"] == expected
    assert record["last_error"]["type"] == "RuntimeError"
    assert "private failure detail" not in json.dumps(record)
    snapshot = otel_hook.diagnostics().to_dict()
    assert snapshot["exporter"]["endpoint"] == expected
    assert snapshot["recent_delivery_failures"][0]["endpoint"] == expected
    for secret in ("password", "token=secret", "private failure detail"):
        assert secret not in json.dumps(health)
        assert secret not in json.dumps(snapshot)


@pytest.mark.parametrize("name,fields", [
    ("PostToolBatch", {"tool_calls": [{
        "tool_name": "Read", "tool_use_id": "fixture-call",
        "tool_input": {"path": "PRIVATE_FIXTURE"},
        "tool_response": "PRIVATE_FIXTURE" * 1000,
    }]}),
    ("PreCompact", {"custom_instructions": "PRIVATE_FIXTURE"}),
    ("PostCompact", {"compact_summary": "PRIVATE_FIXTURE"}),
])
def test_claude_batch_and_compaction_content_not_persisted(monkeypatch, isolated_state, name, fields):
    for flag in ("CAPTURE_TEXT", "CAPTURE_CONVERSATION_CONTENT", "CAPTURE_TOOL_INPUT_CONTENT"):
        monkeypatch.setenv(f"IDE_OTEL_{flag}", "false")
    event = ClaudeEventAdapter().normalize(name, None, {"session_id": "fixture", **fields})
    data = event.to_lifecycle_data()
    decision = otel_hook._buffer_session_event("fixture", name, data, "claude")
    persisted = otel_hook._load_batch_events(decision.generation_key)[0]["data"]
    assert "PRIVATE_FIXTURE" not in json.dumps(persisted)
    if name == "PostToolBatch":
        call = persisted["tool_calls"][0]
        assert call["tool_use_id"] == "fixture-call"
        for key in ("tool_input", "tool_response"):
            text = stringify(fields["tool_calls"][0][key])
            assert call[f"{key}_length"] == len(text)
            assert call[f"{key}_sha256"] == hashlib.sha256(text.encode()).hexdigest()
    else:
        span = RecordingSpan()
        enrichment._apply_conversation_attributes(span, name, persisted, capture_policy=otel_hook._CAPTURE_POLICY)
        label = "instructions" if name == "PreCompact" else "summary"
        assert span.attributes[f"o11y.client.compaction.{label}.length"] == len("PRIVATE_FIXTURE")


def test_claude_batch_capture_is_explicit_masked_and_bounded():
    policy = CapturePolicy(mode="full", mask=True, max_string_length=32)
    original = "fixture@example.test " + "x" * 100
    event = ClaudeEventAdapter(capture_policy=policy).normalize("PostToolBatch", None, {
        "tool_calls": [{"tool_response": original}],
    })
    call = event.to_lifecycle_data()["tool_calls"][0]
    assert "fixture@example.test" not in call["tool_response"]
    assert len(call["tool_response"]) <= 32
    assert call["tool_response_length"] == len(original)
    assert call["tool_response_sha256"] == hashlib.sha256(original.encode()).hexdigest()


@pytest.mark.parametrize("name,field", [("PreCompact", "custom_instructions"), ("PostCompact", "compact_summary")])
def test_compaction_content_can_be_enabled(monkeypatch, name, field):
    policy = CapturePolicy(mode="full")
    event = ClaudeEventAdapter(capture_policy=policy).normalize(name, None, {field: "fixture content"})
    assert event.conversation[0].text == "fixture content"


@pytest.mark.parametrize("terminal", ["Interrupt", "SessionEnd"])
@pytest.mark.parametrize("mode", ["slow_traces", "slow_logs", "failed_traces", "healthy"])
def test_codex_short_hook_bounds_sdk_export_and_preserves_failed_batches(tmp_path, terminal, mode):
    # Real SDK + separate process: catches both force_flush and atexit waits.
    # Replace transport only, so no collector or network access is needed.
    runner = '''
import os, time
import otel_hook
from otel_hooks import cli as hook_cli
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
from opentelemetry.sdk.trace.export import SpanExportResult
try:
    from opentelemetry.sdk.logs.export import LogRecordExportResult as LogExportResult
except ImportError:
    from opentelemetry.sdk._logs.export import LogExportResult
def export(signal, success, failure):
    def send(self, items):
        mode = os.environ['FIXTURE_EXPORT_MODE']
        if mode == 'slow_' + signal:
            time.sleep(30)
        return failure if mode == 'failed_' + signal else success
    return send
OTLPSpanExporter.export = export('traces', SpanExportResult.SUCCESS, SpanExportResult.FAILURE)
OTLPLogExporter.export = export('logs', LogExportResult.SUCCESS, LogExportResult.FAILURE)
hook_cli.cli()
'''
    config = tmp_path / "config.json"
    config.write_text("{}")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("OTEL_", "IDE_OTEL_", "CODEX_"))}
    env.update(
        IDE_OTEL_HOOK_HOME=str(tmp_path), IDE_OTEL_CONFIG=str(config),
        IDE_OTEL_BATCH_ON_STOP="true", IDE_OTEL_LOCAL_SPANS="true",
        IDE_OTEL_ENABLE_LOGS="true", IDE_OTEL_DISABLE_BATCH="true",
        OTEL_EXPORTER_OTLP_ENDPOINT="http://collector.example.test:4318",
        OTEL_EXPORTER_OTLP_PROTOCOL="http/protobuf", CODEX_VERSION="fixture",
        FIXTURE_EXPORT_MODE=mode,
    )
    for name, fields in [
        ("SessionStart", {}), ("UserPromptSubmit", {"prompt": "fixture"}),
        ("PreToolUse", {"tool_name": "Bash", "tool_input": {"command": "pwd"}}),
        (terminal, {}),
    ]:
        started = time.monotonic()
        result = subprocess.run(
            [sys.executable, "-c", runner, "--codex"],
            input=json.dumps({"session_id": "fixture", "hook_event_name": name, **fields}),
            env=env, text=True, capture_output=True, timeout=3,
            cwd=Path(otel_hook.source_file).parent,
        )
        assert result.returncode == 0, result.stderr
        assert time.monotonic() - started < 3
        assert not result.stdout.strip()
    batches = list((tmp_path / ".state" / "capture").glob("*/batches/fixture_gen*.jsonl"))
    if mode in {"slow_traces", "failed_traces"}:
        assert batches, "Failed trace batches must survive for retry"
        assert list((tmp_path / ".state" / "capture").glob("*/sessions/fixture.json"))
        retry = subprocess.run(
            [sys.executable, "-c", runner, "--codex"],
            input=json.dumps({"session_id": "fixture", "hook_event_name": terminal}),
            env={**env, "FIXTURE_EXPORT_MODE": "healthy"}, text=True,
            capture_output=True, timeout=3, cwd=Path(otel_hook.source_file).parent,
        )
        assert retry.returncode == 0, retry.stderr
        assert not list((tmp_path / ".state" / "capture").glob("*/batches/fixture_gen*.jsonl"))
    else:
        assert not batches, "Log failure must not replay successfully delivered traces"
    session_batches = list((tmp_path / ".state" / "capture").glob("*/batches/fixture_session.jsonl"))
    assert bool(session_batches) == (terminal == "Interrupt")
    spans = list((tmp_path / ".state" / "local_spans").glob("*.jsonl"))
    assert spans, "Local capture must complete even when remote export stalls"
