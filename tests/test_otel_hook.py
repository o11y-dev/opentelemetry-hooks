"""Meaningful tests for otel_hook.py — focused on core logic, not too many."""
from tests.runtime_support import set_trace_delivery, use_emitter, use_trace_provider, use_tracer

import contextlib
import hashlib
import json
import os
import sys
import time
from pathlib import Path
from unittest import mock

import pytest

# ---------------------------------------------------------------------------
# Import the module under test
# ---------------------------------------------------------------------------
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import enrichment_connectors
from tests.runtime_support import app as otel_hook, override
from otel_hooks import cli as hook_cli
from otel_hooks import bootstrap
from otel_hooks import enrichment, identity, workspace


@pytest.fixture(autouse=True)
def _disable_process_tree_detection(monkeypatch):
    monkeypatch.setattr(otel_hook, "_detect_ide_from_process_tree", lambda: None)


# ── Helper functions ──────────────────────────────────────────────────────


class TestSafeBool:
    @pytest.mark.parametrize("value,expected", [
        ("true", True), ("True", True), ("TRUE", True),
        ("1", True), ("yes", True), ("on", True),
        ("false", False), ("0", False), ("no", False),
        ("off", False), ("", False), ("random", False),
    ])
    def test_safe_bool(self, value, expected):
        assert otel_hook._safe_bool(value) is expected


class TestStateLocking:
    def test_timeout_never_enters_critical_section_unlocked(self, monkeypatch, tmp_path):
        lock_path = tmp_path / "held.lock"
        lock_path.touch()
        monkeypatch.setenv("IDE_OTEL_STATE_LOCK_TIMEOUT_SECONDS", "0")
        entered = False

        with pytest.raises(TimeoutError, match="timed out acquiring state lock"):
            with otel_hook._acquire_lock(str(lock_path)):
                entered = True

        assert not entered


class TestStringify:
    def test_dict(self):
        assert otel_hook._stringify({"a": 1}) == '{"a": 1}'

    def test_list(self):
        assert otel_hook._stringify([1, 2]) == "[1, 2]"

    def test_scalar(self):
        assert otel_hook._stringify(42) == "42"
        assert otel_hook._stringify("hello") == "hello"


class TestFirstPresent:
    def test_returns_first_match(self):
        data = {"b": 2, "c": 3}
        assert otel_hook._first_present(data, ("a", "b", "c")) == 2

    def test_returns_none_when_missing(self):
        assert otel_hook._first_present({}, ("x", "y")) is None

    def test_skips_none_values(self):
        data = {"a": None, "b": "val"}
        assert otel_hook._first_present(data, ("a", "b")) == "val"


class TestRuntimeHasOtelDependencies:
    def test_returns_false_when_import_fails(self, monkeypatch):
        real_import_module = bootstrap.importlib.import_module

        def fake_import_module(name):
            if name == "opentelemetry.sdk.trace.export":
                raise ImportError("broken wheel")
            return real_import_module(name)

        monkeypatch.setattr(bootstrap.importlib, "import_module", fake_import_module)

        assert bootstrap.runtime_has_otel_dependencies() is False


class TestIntOrNone:
    def test_valid(self):
        assert enrichment._int_or_none(42) == 42
        assert enrichment._int_or_none("7") == 7

    def test_none(self):
        assert enrichment._int_or_none(None) is None

    def test_invalid(self):
        assert enrichment._int_or_none("abc") is None


class TestFloatOrNone:
    def test_valid(self):
        assert enrichment._float_or_none(3.14) == 3.14
        assert enrichment._float_or_none(2.5) == 2.5
        assert enrichment._float_or_none("2.5") is None
        assert enrichment._float_or_none(True) is None

    def test_none(self):
        assert enrichment._float_or_none(None) is None

    def test_invalid(self):
        assert enrichment._float_or_none("xyz") is None


class TestMemoryAggregation:
    def test_extract_event_memory_facts(self):
        from enrichment_connectors import extract_event_memory_facts
        facts = extract_event_memory_facts("AfterFileEdit", {
            "file_path": "src/main.py",
            "tool_name": "edit",
            "agent_name": "planner",
            "command": "pytest -q",
        })
        assert facts["files"] == ["src/main.py"]
        assert facts["tools"] == ["edit"]
        assert "planner" in facts["entities"]
        assert facts["commands"] == ["pytest -q"]

    def test_aggregate_generation_memory_dedupes_and_counts(self):
        batch = [
            {"event": "PreToolUse", "data": {"tool_name": "read", "file_path": "README.md"}},
            {"event": "PostToolUse", "data": {"tool_name": "read", "file_path": "README.md"}},
            {"event": "AfterFileEdit", "data": {"file_path": "otel_hook.py", "tool_name": "edit"}},
        ]
        summary = enrichment_connectors.aggregate_generation_memory(batch)
        assert summary["files"] == ["README.md", "otel_hook.py"]
        assert summary["tools"] == ["read", "edit"]
        assert summary["tool_counts"] == {"read": 2, "edit": 1}

    def test_connector_aggregation_and_merge(self):
        batch = [
            {"event": "PreToolUse", "data": {"tool_name": "read", "file_path": "README.md"}},
            {"event": "AfterShellExecution", "data": {"command": "pytest -q"}},
        ]
        summary = enrichment_connectors.aggregate_generation_memory(batch)
        session = {"files": ["existing.md"], "tool_counts": {"read": 1}}
        enrichment_connectors.merge_memory_summaries(session, summary)
        assert session["files"] == ["existing.md", "README.md"]
        assert session["commands"] == ["pytest -q"]
        assert session["tool_counts"]["read"] == 2

    def test_connector_normalizes_repo_relative_paths(self, tmp_path):
        repo_root = tmp_path / "repo"
        file_path = repo_root / "src" / "main.py"
        summary = enrichment_connectors.aggregate_generation_memory(
            [{"event": "AfterFileEdit", "data": {"file_path": str(file_path)}}],
            repo_root=str(repo_root),
        )
        assert summary["files"] == ["src/main.py"]

    def test_merge_normalizes_existing_files_once_repo_root_known(self, tmp_path):
        repo_root = tmp_path / "repo"
        target = {"files": [str(repo_root / "README.md")], "tool_counts": {}}
        enrichment_connectors.merge_memory_summaries(target, {"files": [], "tool_counts": {}}, repo_root=str(repo_root))
        assert target["files"] == ["README.md"]

# ── Event normalization ───────────────────────────────────────────────────


class TestEventNormalization:
    @pytest.mark.parametrize("provider,raw,canonical", [
        ("cursor", "sessionStart", "SessionStart"),
        ("cursor", "sessionEnd", "SessionEnd"),
        ("cursor", "beforeSubmitPrompt", "UserPromptSubmit"),
        ("cursor", "preToolUse", "PreToolUse"),
        ("cursor", "postToolUse", "PostToolUse"),
        ("cursor", "stop", "Stop"),
        ("copilot", "userPromptSubmitted", "UserPromptSubmit"),
        ("copilot", "errorOccurred", "ErrorOccurred"),
        ("claude", "SessionStart", "SessionStart"),
        ("claude", "PreToolUse", "PreToolUse"),
    ])
    def test_known_events(self, provider, raw, canonical):
        assert otel_hook._event_adapter_for(provider).canonical_event_name(raw) == canonical

    def test_unknown_event_passthrough(self):
        assert otel_hook._event_adapter_for("cursor").canonical_event_name("customEvent") == "customEvent"


class TestNormalizeInputData:
    def test_adds_snake_case_aliases_for_camel_case_payloads(self):
        data = otel_hook._normalize_input_data({
            "sessionId": "sess-1",
            "requestModel": "claude-3-7-sonnet",
            "responseModel": "claude-3-7-sonnet",
            "toolName": "Bash",
            "toolInput": {"command": "pwd"},
            "providerName": "anthropic",
            "responseFormat": "json_schema",
            "choiceCount": 2,
            "systemInstructions": [{"type": "text", "content": "You are a planner."}],
            "cacheCreationInputTokens": 3,
            "cacheReadInputTokens": 2,
            "agentName": "planner",
            "userId": "user-1",
            "userEmail": "user@example.com",
            "permissionMode": "acceptEdits",
            "approvalDecision": "approved",
            "sandboxMode": "workspace-write",
            "toolChoice": "required",
            "hookEventType": "PreToolUse",
            "traceId": "a" * 32,
            "spanId": "b" * 16,
            "parentSpanId": "c" * 16,
            "traceFlags": "01",
            "traceState": "vendor=value",
        })
        assert data["session_id"] == "sess-1"
        assert data["request_model"] == "claude-3-7-sonnet"
        assert data["response_model"] == "claude-3-7-sonnet"
        assert data["tool_name"] == "Bash"
        assert data["tool_input"] == {"command": "pwd"}
        assert data["provider_name"] == "anthropic"
        assert data["response_format"] == "json_schema"
        assert data["choice_count"] == 2
        assert data["system_instructions"] == [{"type": "text", "content": "You are a planner."}]
        assert data["cache_creation_input_tokens"] == 3
        assert data["cache_read_input_tokens"] == 2
        assert data["agent_name"] == "planner"
        assert data["user_id"] == "user-1"
        assert data["user_email"] == "user@example.com"
        assert data["permission_mode"] == "acceptEdits"
        assert data["approval_decision"] == "approved"
        assert data["sandbox_mode"] == "workspace-write"
        assert data["tool_choice"] == "required"
        assert data["hook_event_type"] == "PreToolUse"
        assert data["trace_id"] == "a" * 32
        assert data["span_id"] == "b" * 16
        assert data["parent_span_id"] == "c" * 16
        assert data["trace_flags"] == "01"
        assert data["tracestate"] == "vendor=value"

    def test_returns_original_dict_when_no_aliases_are_needed(self):
        data = {"session_id": "sess-1"}
        assert otel_hook._normalize_input_data(data) is data

    def test_normalizes_session_id_when_only_camel_case_exists(self):
        data = otel_hook._normalize_input_data({"sessionId": "camel-session"})
        assert data["session_id"] == "camel-session"
        assert data["sessionId"] == "camel-session"

    def test_keeps_existing_snake_case_values(self):
        data = otel_hook._normalize_input_data({
            "sessionId": "camel-session",
            "session_id": "snake-session",
        })
        assert data["session_id"] == "snake-session"


class TestGetEventName:
    def test_hook_event_name(self):
        assert otel_hook._get_event_name({"hook_event_name": "sessionStart"}) == "sessionStart"

    def test_hook_event_type_after_normalization(self):
        data = otel_hook._normalize_input_data({"hookEventType": "PreToolUse"})
        assert otel_hook._get_event_name(data) == "PreToolUse"

    def test_hook_event_type(self):
        assert otel_hook._get_event_name({"hook_event_type": "PreToolUse"}) == "PreToolUse"

    def test_event_field(self):
        assert otel_hook._get_event_name({"event": "preToolUse"}) == "preToolUse"

    def test_prompt_fallback(self):
        assert otel_hook._get_event_name({"prompt": "hello"}) == "beforeSubmitPrompt"

    def test_empty_fallback(self):
        assert otel_hook._get_event_name({}) == "stop"


# ── IDE detection ─────────────────────────────────────────────────────────


class TestDetectIDE:
    def test_env_override_antigravity(self, monkeypatch):
        monkeypatch.setenv("IDE_OTEL_IDE_NAME", "antigravity")
        assert otel_hook._detect_ide({"session_id": "sess-1"}) == "antigravity"

    def test_env_override_is_case_insensitive(self, monkeypatch):
        monkeypatch.setenv("IDE_OTEL_IDE_NAME", "AntiGravity")
        assert otel_hook._detect_ide({"session_id": "sess-1"}) == "antigravity"

    def test_claude_via_transcript_path(self):
        assert otel_hook._detect_ide({"session_id": "sess-1", "transcript_path": "/tmp/transcript.jsonl"}) == "claude"

    def test_claude_via_permission_mode(self):
        assert otel_hook._detect_ide({"session_id": "sess-1", "permission_mode": "acceptEdits"}) == "claude"

    def test_claude_via_notification_type(self):
        assert otel_hook._detect_ide({"session_id": "sess-1", "notification_type": "needs_permission"}) == "claude"

    def test_claude_code_self_reported_name(self):
        assert otel_hook._detect_ide({"ide_name": "Claude Code"}) == "claude"

    def test_anthropic_claude_code_self_reported_name(self):
        assert otel_hook._detect_ide({"client": "Anthropic Claude Code"}) == "claude"

    def test_claude_code_cli_self_reported_name(self):
        assert otel_hook._detect_ide({"client": "Claude Code CLI"}) == "claude"

    def test_cursor_via_conversation_id(self):
        assert otel_hook._detect_ide({"conversation_id": "abc"}) == "cursor"

    def test_cursor_via_generation_id(self):
        assert otel_hook._detect_ide({"generation_id": "gen-1"}) == "cursor"

    def test_cursor_ide_self_reported_name(self):
        assert otel_hook._detect_ide({"client": "Cursor IDE"}) == "cursor"

    def test_cursor_cli_self_reported_name(self):
        assert otel_hook._detect_ide({"client": "Cursor CLI"}) == "cursor"

    def test_cursor_via_indicators(self):
        assert otel_hook._detect_ide({"composer_mode": "agent"}) == "cursor"

    def test_copilot_via_session_id_only(self):
        # No cursor-specific fields → copilot
        assert otel_hook._detect_ide({"session_id": "sess-1"}) == "copilot"

    def test_github_copilot_chat_env_override(self, monkeypatch):
        monkeypatch.setenv("IDE_OTEL_IDE_NAME", "GitHub Copilot Chat")
        assert otel_hook._detect_ide({"session_id": "sess-1"}) == "copilot"

    def test_github_copilot_self_reported_name(self):
        assert otel_hook._detect_ide({"ide_name": "GitHub Copilot"}) == "copilot"

    def test_github_copilot_cli_self_reported_name(self):
        assert otel_hook._detect_ide({"source_app": "GitHub Copilot CLI"}) == "copilot"

    def test_github_copilot_hyphenated_cli_env_override(self, monkeypatch):
        monkeypatch.setenv("IDE_OTEL_IDE_NAME", "github-copilot-cli")
        assert otel_hook._detect_ide({"session_id": "sess-1"}) == "copilot"

    def test_opencode_env_override(self, monkeypatch):
        monkeypatch.setenv("IDE_OTEL_IDE_NAME", "OpenCode")
        assert otel_hook._detect_ide({"session_id": "sess-1"}) == "opencode"

    def test_opencode_self_reported_name(self):
        assert otel_hook._detect_ide({"source_app": "OpenCode"}) == "opencode"

    def test_opencode_cli_self_reported_name(self):
        assert otel_hook._detect_ide({"source_app": "OpenCode CLI"}) == "opencode"

    def test_codex_env_override(self, monkeypatch):
        monkeypatch.setenv("IDE_OTEL_IDE_NAME", "OpenAI Codex")
        assert otel_hook._detect_ide({"session_id": "sess-1"}) == "codex"

    def test_cli_hook_source_beats_leaked_claude_env(self, monkeypatch):
        monkeypatch.setattr(otel_hook, "_CLI_HOOK_SOURCE", "codex")
        monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "1")
        assert otel_hook._detect_ide({"session_id": "sess-1"}) == "codex"

    def test_cli_hook_source_beats_legacy_ide_override(self, monkeypatch):
        monkeypatch.setattr(otel_hook, "_CLI_HOOK_SOURCE", "codex")
        monkeypatch.setenv("IDE_OTEL_IDE_NAME", "claude")
        assert otel_hook._detect_ide({"session_id": "sess-1"}) == "codex"

    def test_legacy_managed_hook_source_still_supported(self, monkeypatch):
        monkeypatch.setenv("IDE_OTEL_HOOK_SOURCE", "codex")
        monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "1")
        assert otel_hook._detect_ide({"session_id": "sess-1"}) == "codex"

    def test_codex_cli_self_reported_name(self):
        assert otel_hook._detect_ide({"source_app": "Codex CLI"}) == "codex"

    def test_codex_via_turn_id(self):
        assert otel_hook._detect_ide({"hook_event_name": "PreToolUse", "session_id": "sess-1", "turn_id": "turn-1"}) == "codex"

    def test_antigravity_spaced_self_reported_name(self):
        assert otel_hook._detect_ide({"source_app": "Anti Gravity"}) == "antigravity"

    def test_antigravity_cli_self_reported_name(self):
        assert otel_hook._detect_ide({"source_app": "Anti Gravity CLI"}) == "antigravity"

    def test_self_reported_name_beats_claude_heuristics(self, monkeypatch):
        monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "1")
        assert otel_hook._detect_ide({"client": "Cursor IDE", "session_id": "sess-1"}) == "cursor"

    def test_empty_defaults_cursor(self):
        # Default when no IDE signals present
        with mock.patch("os.getcwd", return_value="/tmp/test"):
            with mock.patch("os.path.exists", return_value=False):
                assert otel_hook._detect_ide({}) == "cursor"


class TestDetectAgentEngine:
    def test_detects_claude_from_self_reported_payload(self):
        assert identity._detect_agent_engine({"client": "Claude Code"}) == "claude"

    def test_detects_claude_from_heuristics(self, monkeypatch):
        monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "1")
        assert identity._detect_agent_engine({"session_id": "sess-1"}) == "claude"

    def test_cursor_payload_beats_leaked_claude_env(self, monkeypatch):
        monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "1")
        assert identity._detect_agent_engine({"client": "Cursor IDE", "session_id": "sess-1"}) == "cursor"

    def test_cursor_payload_beats_weak_claude_hints(self, monkeypatch):
        monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "1")
        assert identity._detect_agent_engine({
            "client": "Cursor IDE",
            "session_id": "sess-1",
            "transcript_path": "/tmp/transcript.jsonl",
        }) == "cursor"

    def test_returns_none_without_engine_signal(self):
        with (
            mock.patch("os.getcwd", side_effect=AssertionError("os.getcwd should not be consulted for engine detection")),
            mock.patch("os.path.exists", side_effect=AssertionError("os.path.exists should not be consulted for engine detection")),
        ):
            assert identity._detect_agent_engine({"session_id": "sess-1"}) is None

    def test_detects_gemini_from_corroborated_semantic_fields(self):
        assert identity._detect_agent_engine({
            "o11y.client.name": "gemini",
            "service.name": "gemini-cli",
        }) == "gemini"

    def test_ignores_single_semantic_field_without_corroboration(self):
        assert identity._detect_agent_engine({
            "gen_ai.system": "vscode",
            "session_id": "sess-1",
        }) is None


# ── OpenCode plugin payload handling ──────────────────────────────────────


class TestOpenCodePluginPayloads:
    """Verify that payloads emitted by plugin/opencode.ts are handled correctly.

    The TypeScript plugin sets source_app="OpenCode" and hook_event_name=<PascalCase>
    on every payload it sends to otel-hook. These tests confirm that the Python
    hook correctly detects the IDE and normalises the event name for each event
    type the plugin emits.
    """

    # ── IDE detection via source_app ──────────────────────────────────────

    def test_session_start_detected_as_opencode(self):
        payload = {"hook_event_name": "SessionStart", "source_app": "OpenCode", "session_id": "abc123", "cwd": "/home/user/project"}
        assert otel_hook._detect_ide(payload) == "opencode"

    def test_session_end_detected_as_opencode(self):
        payload = {"hook_event_name": "SessionEnd", "source_app": "OpenCode", "session_id": "abc123"}
        assert otel_hook._detect_ide(payload) == "opencode"

    def test_pre_tool_use_detected_as_opencode(self):
        payload = {"hook_event_name": "PreToolUse", "source_app": "OpenCode", "session_id": "abc123", "tool_name": "bash", "tool_id": "call-1"}
        assert otel_hook._detect_ide(payload) == "opencode"

    def test_post_tool_use_detected_as_opencode(self):
        payload = {"hook_event_name": "PostToolUse", "source_app": "OpenCode", "session_id": "abc123", "tool_name": "bash", "tool_id": "call-1", "tool_output": "ok"}
        assert otel_hook._detect_ide(payload) == "opencode"

    def test_stop_from_session_idle_detected_as_opencode(self):
        payload = {"hook_event_name": "Stop", "source_app": "OpenCode", "session_id": "abc123", "status": "idle"}
        assert otel_hook._detect_ide(payload) == "opencode"

    def test_user_prompt_submit_detected_as_opencode(self):
        payload = {"hook_event_name": "UserPromptSubmit", "source_app": "OpenCode", "session_id": "abc123", "prompt": "list files"}
        assert otel_hook._detect_ide(payload) == "opencode"

    def test_session_end_error_detected_as_opencode(self):
        payload = {"hook_event_name": "SessionEnd", "source_app": "OpenCode", "session_id": "abc123", "status": "error"}
        assert otel_hook._detect_ide(payload) == "opencode"

    def test_after_file_edit_detected_as_opencode(self):
        # file.edited carries no session_id — only file_path and source_app.
        payload = {"hook_event_name": "AfterFileEdit", "source_app": "OpenCode", "file_path": "/home/user/project/main.py"}
        assert otel_hook._detect_ide(payload) == "opencode"

    def test_post_tool_use_failure_detected_as_opencode(self):
        payload = {"hook_event_name": "PostToolUseFailure", "source_app": "OpenCode", "session_id": "abc123",
                   "tool_name": "bash", "tool_id": "call-1", "exit_code": 1, "error": "exit 1"}
        assert otel_hook._detect_ide(payload) == "opencode"

    # ── Event name normalisation ──────────────────────────────────────────

    @pytest.mark.parametrize("event_name", [
        "SessionStart",
        "SessionEnd",
        "PreToolUse",
        "PostToolUse",
        "PostToolUseFailure",
        "Stop",
        "UserPromptSubmit",
        "AfterFileEdit",
    ])
    def test_plugin_events_already_canonical(self, event_name):
        # Plugin emits PascalCase names that are already canonical — no mapping needed.
        assert otel_hook._event_adapter_for("opencode").canonical_event_name(event_name) == event_name

    def test_get_event_name_from_plugin_payload(self):
        payload = {"hook_event_name": "PreToolUse", "source_app": "OpenCode", "session_id": "s1", "tool_name": "bash"}
        assert otel_hook._get_event_name(payload) == "PreToolUse"

    def test_get_event_name_stop_from_session_idle(self):
        payload = {"hook_event_name": "Stop", "source_app": "OpenCode", "session_id": "s1", "status": "idle"}
        assert otel_hook._get_event_name(payload) == "Stop"

    def test_get_event_name_user_prompt_submit(self):
        payload = {"hook_event_name": "UserPromptSubmit", "source_app": "OpenCode", "session_id": "s1", "prompt": "hello"}
        assert otel_hook._get_event_name(payload) == "UserPromptSubmit"

    def test_get_event_name_session_end_error(self):
        payload = {"hook_event_name": "SessionEnd", "source_app": "OpenCode", "session_id": "s1", "status": "error"}
        assert otel_hook._get_event_name(payload) == "SessionEnd"

    def test_get_event_name_after_file_edit(self):
        payload = {"hook_event_name": "AfterFileEdit", "source_app": "OpenCode", "file_path": "/src/main.py"}
        assert otel_hook._get_event_name(payload) == "AfterFileEdit"

    def test_get_event_name_post_tool_use_failure(self):
        payload = {"hook_event_name": "PostToolUseFailure", "source_app": "OpenCode",
                   "session_id": "s1", "tool_name": "bash", "exit_code": 1, "error": "exit 1"}
        assert otel_hook._get_event_name(payload) == "PostToolUseFailure"

    # ── source_app takes priority over PascalCase auto-detection ─────────

    def test_source_app_beats_pascal_case_detection(self):
        # PascalCase hook_event_name would normally signal Claude Code (level 4),
        # but source_app="OpenCode" is a level-1 self-reported field and wins.
        payload = {"hook_event_name": "PreToolUse", "source_app": "OpenCode", "session_id": "s1"}
        assert otel_hook._detect_ide(payload) == "opencode"

    # ── IDE_OTEL_IDE_NAME env var still overrides source_app ─────────────

    def test_env_var_overrides_source_app(self, monkeypatch):
        monkeypatch.setenv("IDE_OTEL_IDE_NAME", "cursor")
        payload = {"hook_event_name": "PreToolUse", "source_app": "OpenCode", "session_id": "s1"}
        assert otel_hook._detect_ide(payload) == "cursor"


# ── Privacy functions ─────────────────────────────────────────────────────


class TestPrivacy:
    def test_hash_text_deterministic(self):
        expected = hashlib.sha256(b"hello").hexdigest()
        assert otel_hook._hash_text("hello") == expected

    def test_mask_email(self):
        assert "[REDACTED_EMAIL]" in otel_hook._mask_text("contact user@example.com please")

    def test_mask_home_path(self):
        assert "/Users/[REDACTED]" in otel_hook._mask_text("/Users/johndoe/project")

    def test_mask_token(self):
        long_token = "A" * 30
        result = otel_hook._mask_text(f"token: {long_token}")
        assert "[REDACTED_TOKEN]" in result


# ── Config parsing ────────────────────────────────────────────────────────


class TestConfigParsing:
    def test_parse_resource_attributes(self):
        result = otel_hook._parse_resource_attributes("service.name=test,env=prod")
        assert result == {"service.name": "test", "env": "prod"}

    def test_parse_resource_attributes_empty(self):
        assert otel_hook._parse_resource_attributes("") == {}
        assert otel_hook._parse_resource_attributes(None) == {}

    def test_parse_otlp_headers(self):
        result = otel_hook._parse_otlp_headers("authorization=Bearer%20token123")
        assert result == {"authorization": "Bearer token123"}

    def test_parse_otlp_headers_empty(self):
        assert otel_hook._parse_otlp_headers("") == {}

    def test_coerce_env_value_dict_headers(self):
        result = otel_hook._coerce_env_value(
            "OTEL_EXPORTER_OTLP_HEADERS", {"auth": "Bearer tok"}
        )
        assert result == "auth=Bearer tok"

    def test_coerce_env_value_bool(self):
        assert otel_hook._coerce_env_value("key", True) == "True"

    def test_coerce_env_value_none(self):
        assert otel_hook._coerce_env_value("key", None) == ""


# ── MDM configuration ────────────────────────────────────────────────────


class TestLoadMdmConfig:
    def test_returns_empty_on_linux(self):
        with mock.patch("sys.platform", "linux"):
            assert otel_hook._load_mdm_config() == {}

    def test_dispatches_to_macos(self):
        with mock.patch("sys.platform", "darwin"):
            with mock.patch("otel_hooks.runtime.application._load_mdm_config_macos", return_value={"k": "v"}) as m:
                assert otel_hook._load_mdm_config() == {"k": "v"}
                m.assert_called_once()

    def test_dispatches_to_windows(self):
        with mock.patch("sys.platform", "win32"):
            with mock.patch("otel_hooks.runtime.application._load_mdm_config_windows", return_value={"k": "v"}) as m:
                assert otel_hook._load_mdm_config() == {"k": "v"}
                m.assert_called_once()


class TestLoadMdmConfigMacOS:
    def test_reads_system_managed_plist(self, tmp_path):
        import plistlib
        plist_data = {"OTEL_EXPORTER_OTLP_ENDPOINT": "https://mdm.example.com:4317"}
        plist_file = tmp_path / "managed.plist"
        with open(plist_file, "wb") as fh:
            plistlib.dump(plist_data, fh)
        domain = otel_hook._MDM_DOMAIN
        system_path = f"/Library/Managed Preferences/{domain}.plist"
        real_open = open
        def fake_open(p, *a, **kw):
            if p == system_path:
                return real_open(str(plist_file), *a, **kw)
            return real_open(p, *a, **kw)
        with mock.patch("os.path.exists", side_effect=lambda p: p == system_path):
            with mock.patch("builtins.open", side_effect=fake_open):
                result = otel_hook._load_mdm_config_macos()
        assert result == plist_data

    def test_falls_back_to_user_managed_plist(self, tmp_path):
        import plistlib
        plist_data = {"OTEL_SERVICE_NAME": "mdm-agent"}
        plist_file = tmp_path / "user.plist"
        with open(plist_file, "wb") as fh:
            plistlib.dump(plist_data, fh)
        domain = otel_hook._MDM_DOMAIN
        system_path = f"/Library/Managed Preferences/{domain}.plist"
        user_path = os.path.expanduser(f"~/Library/Managed Preferences/{domain}.plist")
        real_open = open
        def fake_exists(p):
            if p == system_path:
                return False
            if p == user_path:
                return True
            return False
        def fake_open(p, *a, **kw):
            if p == user_path:
                return real_open(str(plist_file), *a, **kw)
            return real_open(p, *a, **kw)
        with mock.patch("os.path.exists", side_effect=fake_exists):
            with mock.patch("builtins.open", side_effect=fake_open):
                result = otel_hook._load_mdm_config_macos()
        assert result == plist_data

    def test_returns_empty_when_no_plist(self):
        with mock.patch("os.path.exists", return_value=False):
            assert otel_hook._load_mdm_config_macos() == {}

    def test_rejects_unreadable_managed_preferences(self):
        with mock.patch("os.path.exists", return_value=True):
            with mock.patch("builtins.open", side_effect=OSError("permission denied")):
                with pytest.raises(ValueError, match="managed preferences"):
                    otel_hook._load_mdm_config_macos()


class TestLoadMdmConfigWindows:
    def test_returns_empty_when_no_winreg(self):
        with mock.patch.dict("sys.modules", {"winreg": None}):
            # On non-Windows, winreg import fails; function should return {}
            result = otel_hook._load_mdm_config_windows()
            assert result == {}

    def test_reads_registry_values(self):
        fake_winreg = mock.MagicMock()
        fake_winreg.HKEY_LOCAL_MACHINE = 0x80000002
        fake_winreg.HKEY_CURRENT_USER = 0x80000001
        fake_key = mock.MagicMock()
        fake_winreg.OpenKey.return_value.__enter__ = mock.Mock(return_value=fake_key)
        fake_winreg.OpenKey.return_value.__exit__ = mock.Mock(return_value=False)
        def enum_side_effect(key, idx):
            if key is fake_key and idx == 0:
                return ("OTEL_SERVICE_NAME", "mdm-service", 1)
            if key is fake_key and idx == 1:
                return ("IDE_OTEL_CAPTURE_TEXT", "false", 1)
            raise OSError("no more values")
        fake_winreg.EnumValue.side_effect = enum_side_effect
        with mock.patch.dict("sys.modules", {"winreg": fake_winreg}):
            # Patching sys.modules is sufficient for the local import in _load_mdm_config_windows().
            result = otel_hook._load_mdm_config_windows()
        assert result.get("OTEL_SERVICE_NAME") == "mdm-service"
        assert result.get("IDE_OTEL_CAPTURE_TEXT") == "false"

    def test_returns_empty_on_registry_not_found(self):
        fake_winreg = mock.MagicMock()
        fake_winreg.HKEY_LOCAL_MACHINE = 0x80000002
        fake_winreg.HKEY_CURRENT_USER = 0x80000001
        fake_winreg.OpenKey.side_effect = OSError("key not found")
        with mock.patch.dict("sys.modules", {"winreg": fake_winreg}):
            result = otel_hook._load_mdm_config_windows()
        assert result == {}


class TestMdmConfigPrecedence:
    def test_mdm_overrides_json_config(self, tmp_path):
        config_file = tmp_path / "otel_config.json"
        config_file.write_text(json.dumps({
            "OTEL_SERVICE_NAME": "json-service",
            "IDE_OTEL_CAPTURE_TEXT": "true",
        }))
        mdm_config = {"OTEL_SERVICE_NAME": "mdm-enforced-service"}
        with mock.patch.dict(otel_hook.environment, {"IDE_OTEL_CONFIG": str(config_file)}):
            with mock.patch.object(otel_hook, "_load_mdm_config", return_value=mdm_config):
                with mock.patch.dict(otel_hook.environment, {"IDE_OTEL_CONFIG": str(config_file)}, clear=True):
                    result = otel_hook._load_config()
        assert result["OTEL_SERVICE_NAME"] == "mdm-enforced-service"
        assert result["IDE_OTEL_CAPTURE_TEXT"] == "true"

    def test_env_overrides_mdm(self, tmp_path):
        config_file = tmp_path / "otel_config.json"
        config_file.write_text(json.dumps({"OTEL_SERVICE_NAME": "json-service"}))
        mdm_config = {"OTEL_SERVICE_NAME": "mdm-service"}
        with mock.patch.dict(otel_hook.environment, {"IDE_OTEL_CONFIG": str(config_file)}):
            with mock.patch.object(otel_hook, "_load_mdm_config", return_value=mdm_config):
                with mock.patch.dict(otel_hook.environment, {"OTEL_SERVICE_NAME": "env-service"}, clear=False):
                    result = otel_hook._load_config()
                    otel_hook._apply_config_env(result)
                    assert otel_hook.environment["OTEL_SERVICE_NAME"] == "env-service"

    def test_mdm_empty_no_effect(self, tmp_path):
        config_file = tmp_path / "otel_config.json"
        config_file.write_text(json.dumps({"OTEL_SERVICE_NAME": "json-service"}))
        with mock.patch.dict(otel_hook.environment, {"IDE_OTEL_CONFIG": str(config_file)}):
            with mock.patch.object(otel_hook, "_load_mdm_config", return_value={}):
                with mock.patch.dict(otel_hook.environment, {"IDE_OTEL_CONFIG": str(config_file)}, clear=True):
                    result = otel_hook._load_config()
        assert result["OTEL_SERVICE_NAME"] == "json-service"

    def test_apply_config_skips_underscore_keys(self):
        config = {"_comment_1": "=== Section ===", "OTEL_SERVICE_NAME": "test-svc"}
        with mock.patch.dict(otel_hook.environment, {}, clear=True):
            otel_hook._apply_config_env(config)
            assert "_comment_1" not in otel_hook.environment
            assert otel_hook.environment["OTEL_SERVICE_NAME"] == "test-svc"


# ── Session & generation key extraction ───────────────────────────────────


class TestSessionKey:
    def test_session_id(self):
        assert otel_hook._session_key({"session_id": "s1"}) == "s1"

    def test_conversation_id(self):
        assert otel_hook._session_key({"conversation_id": "c1"}) == "c1"

    def test_prefers_session_id(self):
        assert otel_hook._session_key({"session_id": "s1", "conversation_id": "c1"}) == "s1"

    def test_none_when_missing(self):
        assert otel_hook._session_key({}) is None

    def test_camel_case_alias_after_normalization(self):
        data = otel_hook._normalize_input_data({"sessionId": "s1"})
        assert otel_hook._session_key(data) == "s1"


class TestGenerationKey:
    def test_from_data(self):
        assert otel_hook._generation_key_from_data({"generation_id": "g1"}) == "g1"

    def test_none_when_missing(self):
        assert otel_hook._generation_key_from_data({}) is None


# ── GenAI operation mapping ───────────────────────────────────────────────


class TestGenAIOperation:
    def test_tool_events(self):
        from otel_hooks.semconv import operation_attributes
        for evt in ("PreToolUse", "PostToolUse", "BeforeShellExecution", "AfterMCPExecution"):
            assert operation_attributes('tool', evt, {'tool_name': 'Read'})['gen_ai.operation.name'] == 'execute_tool'

    def test_agent_events(self):
        from otel_hooks.semconv import operation_attributes
        for role in ('generation', 'subagent'):
            assert operation_attributes(role, 'SubagentStart', {})['gen_ai.operation.name'] == 'invoke_agent'

    def test_callbacks_do_not_claim_model_calls(self):
        from otel_hooks.semconv import operation_attributes
        for event in ('UserPromptSubmit', 'Stop', 'PreCompact', 'PostCompact', 'SessionStart', 'SessionEnd'):
            assert operation_attributes('callback', event, {}) == {}


# ── GenAI messages ────────────────────────────────────────────────────────


class TestGenAIMessages:
    def test_both_present(self):
        inp, out = enrichment._genai_messages("hi", "hello")
        assert json.loads(inp)[0]["role"] == "user"
        assert json.loads(out)[0]["role"] == "assistant"

    def test_none_inputs(self):
        inp, out = enrichment._genai_messages(None, None)
        assert inp is None and out is None


class TestGenAISemconv:
    @staticmethod
    def _attrs(span):
        return {
            args[0]: args[1]
            for args, _kwargs in (call for call in span.set_attribute.call_args_list)
        }

    def test_infers_provider_and_sets_current_attributes(self, monkeypatch):
        monkeypatch.setattr(otel_hook, "_CAPTURE_POLICY", otel_hook.CapturePolicy(mode="full"))
        span = mock.MagicMock()

        enrichment._apply_genai_semconv(span, "SubagentStart", {
            "model": "claude-3-7-sonnet",
            "response_model": "claude-3-7-sonnet",
            "response_format": "json_schema",
            "choice_count": 2,
            "agent_id": "agent-1",
            "agent_resource_id": "hosted-agent-1",
            "agent_name": "planner",
            "agent_version": "2026.03",
            "agent_description": "Plans coding steps",
            "system_prompt": "You are a planner.",
            "usage": {
                "prompt_tokens": 11,
                "completion_tokens": 7,
                "cache_creation_input_tokens": 3,
                "cached_input_tokens": 2,
            },
        }, "claude", capture_policy=otel_hook._CAPTURE_POLICY)

        attrs = self._attrs(span)
        assert attrs["gen_ai.provider.name"] == "anthropic"
        assert "gen_ai.system" not in attrs
        assert attrs["gen_ai.output.type"] == "json"
        assert attrs["gen_ai.request.choice.count"] == 2
        assert attrs["gen_ai.agent.id"] == "hosted-agent-1"
        assert attrs["gen_ai.agent.name"] == "planner"
        assert attrs["gen_ai.agent.version"] == "2026.03"
        assert attrs["gen_ai.agent.description"] == "Plans coding steps"
        assert attrs["gen_ai.usage.input_tokens"] == 11
        assert attrs["gen_ai.usage.output_tokens"] == 7
        assert attrs["gen_ai.usage.cache_write.input_tokens"] == 3
        assert attrs["gen_ai.usage.cache_read.input_tokens"] == 2
        assert json.loads(attrs["gen_ai.system_instructions"]) == [{"type": "text", "content": "You are a planner."}]

    def test_explicit_provider_overrides_model_inference(self):
        span = mock.MagicMock()

        enrichment._apply_genai_semconv(span, "UserPromptSubmit", {
            "provider_name": "openai",
            "model": "claude-3-7-sonnet",
        }, "cursor", capture_policy=otel_hook._CAPTURE_POLICY)

        attrs = self._attrs(span)
        assert attrs["gen_ai.provider.name"] == "openai"
        assert "gen_ai.system" not in attrs

    def test_nested_agent_engine_does_not_become_model_provider(self):
        span = mock.MagicMock()

        enrichment._apply_genai_semconv(
            span,
            "SubagentStop",
            {"o11y.client.name": "gemini", "service.name": "gemini-cli"},
            "claude",
            session_ctx={"agent_engine": "gemini"},
            capture_policy=otel_hook._CAPTURE_POLICY,
        )

        attrs = self._attrs(span)
        assert "gen_ai.system" not in attrs
        assert "gen_ai.provider.name" not in attrs

    def test_unconfirmed_claude_engine_does_not_become_model_provider(self):
        span = mock.MagicMock()

        enrichment._apply_genai_semconv(
            span,
            "PreToolUse",
            {"transcript_path": "/tmp/transcript.jsonl"},
            "cursor",
            session_ctx={"agent_engine": "claude", "agent_engine_confirmed": False},
            capture_policy=otel_hook._CAPTURE_POLICY,
        )

        attrs = self._attrs(span)
        assert "gen_ai.system" not in attrs
        assert "gen_ai.provider.name" not in attrs

    def test_legacy_system_field_is_not_emitted(self):
        span = mock.MagicMock()

        enrichment._apply_genai_semconv(
            span,
            "UserPromptSubmit",
            {"gen_ai.system": "vscode"},
            "cursor",
            session_ctx={},
            capture_policy=otel_hook._CAPTURE_POLICY,
        )

        attrs = self._attrs(span)
        assert "gen_ai.system" not in attrs


class TestClientIdentityAttributes:
    @staticmethod
    def _attrs(span):
        return {
            args[0]: args[1]
            for args, _kwargs in (call for call in span.set_attribute.call_args_list)
        }

    def test_cursor_with_claude_engine_keeps_cursor_as_client_name(self, monkeypatch):
        monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "1")
        span = mock.MagicMock()

        identity._set_client_identity_attributes(
            span,
            "cursor",
            data={"session_id": "sess-1", "transcript_path": "/tmp/transcript.jsonl"},
        )

        attrs = self._attrs(span)
        assert attrs["o11y.client.name"] == "cursor"
        assert "o11y.client.wrapper" not in attrs
        assert "o11y.client.agent_engine" not in attrs

    def test_promotes_cursor_over_misattributed_outer_ide_from_native_payload(self):
        span = mock.MagicMock()

        identity._set_client_identity_attributes(
            span,
            "claude",
            data={"conversation_id": "conv-1", "generation_id": "gen-1"},
        )

        attrs = self._attrs(span)
        assert attrs["o11y.client.name"] == "cursor"
        assert attrs["o11y.client.wrapper"] == "claude"
        assert attrs["o11y.client.agent_engine"] == "cursor"

    def test_omits_agent_engine_when_same_as_outer_ide(self):
        span = mock.MagicMock()

        identity._set_client_identity_attributes(span, "claude", data={"client": "Claude Code"})

        attrs = self._attrs(span)
        assert attrs["o11y.client.name"] == "claude"
        assert "o11y.client.agent_engine" not in attrs

    def test_promotes_gemini_over_outer_claude(self):
        span = mock.MagicMock()

        identity._set_client_identity_attributes(
            span,
            "claude",
            data={"o11y.client.name": "gemini", "service.name": "gemini-cli"},
        )

        attrs = self._attrs(span)
        assert attrs["o11y.client.name"] == "gemini"
        assert attrs["o11y.client.wrapper"] == "claude"
        assert attrs["o11y.client.agent_engine"] == "gemini"

    def test_preserves_outer_agent_when_single_semantic_field_disagrees(self):
        span = mock.MagicMock()

        identity._set_client_identity_attributes(span, "cursor", data={"gen_ai.system": "vscode"})

        attrs = self._attrs(span)
        assert attrs["o11y.client.name"] == "cursor"
        assert "o11y.client.wrapper" not in attrs
        assert "o11y.client.agent_engine" not in attrs

    def test_session_context_engine_promotes_nested_client_identity(self):
        span = mock.MagicMock()

        identity._set_client_identity_attributes(
            span,
            "claude",
            data={"session_id": "sess-1"},
            session_ctx={"agent_engine": "gemini", "agent_engine_confirmed": True},
        )

        attrs = self._attrs(span)
        assert attrs["o11y.client.name"] == "gemini"
        assert attrs["o11y.client.wrapper"] == "claude"
        assert attrs["o11y.client.agent_engine"] == "gemini"

    def test_legacy_session_context_engine_promotes_nested_client_identity(self):
        span = mock.MagicMock()

        identity._set_client_identity_attributes(
            span,
            "claude",
            data={"session_id": "sess-1"},
            session_ctx={"agent_engine": "gemini"},
        )

        attrs = self._attrs(span)
        assert attrs["o11y.client.name"] == "gemini"
        assert attrs["o11y.client.wrapper"] == "claude"
        assert attrs["o11y.client.agent_engine"] == "gemini"

    def test_unconfirmed_session_context_engine_keeps_outer_client_identity(self):
        span = mock.MagicMock()

        identity._set_client_identity_attributes(
            span,
            "claude",
            data={"session_id": "sess-1"},
            session_ctx={"agent_engine": "gemini", "agent_engine_confirmed": False},
        )

        attrs = self._attrs(span)
        assert attrs["o11y.client.name"] == "claude"
        assert "o11y.client.wrapper" not in attrs
        assert "o11y.client.agent_engine" not in attrs

    def test_codex_payload_suppresses_stale_claude_session_engine(self):
        span = mock.MagicMock()

        identity._set_client_identity_attributes(
            span,
            "codex",
            data={
                "hook_event_name": "PostToolUse",
                "session_id": "sess-1",
                "turn_id": "turn-1",
                "tool_name": "Bash",
                "command": "gh pr checks 56",
            },
            session_ctx={"agent_engine": "claude", "agent_engine_confirmed": True},
        )

        attrs = self._attrs(span)
        assert attrs["o11y.client.name"] == "codex"
        assert "o11y.client.wrapper" not in attrs
        assert "o11y.client.agent_engine" not in attrs

    def test_codex_event_suppresses_leaked_claude_env_and_session_engine(self, monkeypatch):
        monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "1")
        span = mock.MagicMock()

        identity._set_client_identity_attributes(
            span,
            "codex",
            data={"hook_event_name": "SessionStart", "session_id": "sess-1"},
            session_ctx={"agent_engine": "claude", "agent_engine_confirmed": True},
        )

        attrs = self._attrs(span)
        assert attrs["o11y.client.name"] == "codex"
        assert "o11y.client.wrapper" not in attrs
        assert "o11y.client.agent_engine" not in attrs


class TestRepositoryEnrichment:
    def test_resolve_repository_context_uses_git_remote(self, monkeypatch, tmp_path):
        repo_root = tmp_path / "repo"
        repo_root.mkdir()
        (repo_root / ".git").mkdir()

        def fake_run(args, **kwargs):
            if args == ["git", "rev-parse", "--show-toplevel"]:
                return mock.Mock(returncode=0, stdout=f"{repo_root}\n")
            if args == ["git", "config", "--get", "remote.origin.url"]:
                return mock.Mock(returncode=0, stdout="git@github.com:o11y-dev/opentelemetry-hooks.git\n")
            if args == ["git", "symbolic-ref", "--quiet", "--short", "HEAD"]:
                return mock.Mock(returncode=0, stdout="agent/test-branch\n")
            raise AssertionError(f"unexpected git command: {args}")

        monkeypatch.setattr(workspace, "_find_repo_root", lambda _cwd: str(repo_root))
        monkeypatch.setattr(workspace.subprocess, "run", fake_run)

        ctx = workspace._resolve_repository_context({"cwd": str(repo_root)})

        assert ctx["repo_root"] == str(repo_root)
        assert ctx["vcs.repository.owner"] == "o11y-dev"
        assert ctx["vcs.repository.name"] == "opentelemetry-hooks"

    def test_resolve_repository_context_reuses_complete_session_context(self, monkeypatch, tmp_path):
        repo_root = tmp_path / "repo"
        session_ctx = {
            "repo_root": str(repo_root),
            "vcs.repository.owner": "o11y-dev",
            "vcs.repository.name": "opentelemetry-hooks",
        }
        monkeypatch.setattr(
            workspace,
            "_find_repo_root",
            mock.Mock(side_effect=AssertionError("unexpected root lookup")),
        )
        monkeypatch.setattr(
            workspace,
            "_git_command_output",
            mock.Mock(side_effect=AssertionError("unexpected git lookup")),
        )

        ctx = workspace._resolve_repository_context({"cwd": str(repo_root)}, session_ctx=session_ctx)

        assert ctx == session_ctx

    def test_resolve_repository_context_skips_vcs_attrs_for_marker_only_project(self, monkeypatch, tmp_path):
        project_root = tmp_path / "project"
        project_root.mkdir()
        (project_root / ".claude").mkdir()

        monkeypatch.setattr(workspace, "_find_repo_root", lambda _cwd: str(project_root))
        monkeypatch.setattr(
            workspace,
            "_git_command_output",
            mock.Mock(side_effect=AssertionError("unexpected git lookup")),
        )

        ctx = workspace._resolve_repository_context({"cwd": str(project_root)})

        assert ctx["repo_root"] == str(project_root)
        assert "vcs.repository.owner" not in ctx
        assert "vcs.repository.name" not in ctx


# ── Log endpoint derivation ───────────────────────────────────────────────


class TestDeriveLogsEndpoint:
    def test_explicit_override(self):
        with mock.patch.dict(otel_hook.environment, {"OTEL_EXPORTER_OTLP_LOGS_ENDPOINT": "http://logs:4317"}):
            assert otel_hook._derive_logs_endpoint() == "http://logs:4317"

    def test_replace_traces_with_logs(self):
        env = {
            "OTEL_EXPORTER_OTLP_ENDPOINT": "https://host.com:443/v1/traces",
        }
        with mock.patch.dict(otel_hook.environment, env, clear=False):
            # Clear the explicit override if set
            otel_hook.environment.pop("OTEL_EXPORTER_OTLP_LOGS_ENDPOINT", None)
            assert otel_hook._derive_logs_endpoint() == "https://host.com:443/v1/logs"

    def test_grpc_passthrough(self):
        env = {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://localhost:4317"}
        with mock.patch.dict(otel_hook.environment, env, clear=False):
            otel_hook.environment.pop("OTEL_EXPORTER_OTLP_LOGS_ENDPOINT", None)
            assert otel_hook._derive_logs_endpoint() == "http://localhost:4317"


# ── Batch buffer I/O ─────────────────────────────────────────────────────


class TestBatchBuffer:
    def test_append_and_load(self, tmp_path):
        with override(otel_hook, "_BATCH_DIR", str(tmp_path)):
            with override(otel_hook, "_LOCK_DIR", str(tmp_path / "locks")):
                otel_hook._append_batch_event("test-gen", "PreToolUse", {"tool_name": "grep"})
                otel_hook._append_batch_event("test-gen", "PostToolUse", {"tool_name": "grep"})
                events = otel_hook._load_batch_events("test-gen")
                assert len(events) == 2
                assert events[0]["event"] == "PreToolUse"
                assert events[1]["event"] == "PostToolUse"

    def test_clear(self, tmp_path):
        with override(otel_hook, "_BATCH_DIR", str(tmp_path)):
            with override(otel_hook, "_LOCK_DIR", str(tmp_path / "locks")):
                otel_hook._append_batch_event("test-gen", "PreToolUse", {})
                otel_hook._clear_batch_events("test-gen")
                assert otel_hook._load_batch_events("test-gen") == []

    def test_load_empty(self, tmp_path):
        with override(otel_hook, "_BATCH_DIR", str(tmp_path)):
            assert otel_hook._load_batch_events("nonexistent") == []


class _RecordingSpan:
    def __init__(self, name):
        self.name = name
        self.attrs = {}
        self.status = None
        self.ended = False

    def set_attribute(self, key, value):
        self.attrs[key] = value

    def set_status(self, status):
        self.status = status

    def get_span_context(self):
        return mock.MagicMock(is_valid=False)

    def end(self, **_kwargs):
        self.ended = True


class _RecordingTracer:
    def __init__(self):
        self.spans = []
        use_emitter(otel_hook, self.emit)

    def start_span(self, name, **_kwargs):
        span = _RecordingSpan(name)
        self.spans.append(span)
        return span

    def emit(self, snapshot, budget):
        from otel_hooks.runtime.emission import DeliveryReceipt

        assert otel_hook._load_otel_modules()
        for record in snapshot.records:
            span = self.start_span(record.name)
            span.attrs.update(record.attributes)
            if record.error:
                span.set_status(otel_hook.Status(otel_hook.StatusCode.ERROR))
            span.end(end_time=record.end_time_ns)
        return DeliveryReceipt(tuple(record.span_id for record in snapshot.records), True, True)


@pytest.fixture
def isolated_hook_state(monkeypatch, tmp_path):
    state_dir = tmp_path / "state"
    monkeypatch.setattr(otel_hook, "_STATE_DIR", str(state_dir))
    monkeypatch.setattr(otel_hook, "_SESSION_DIR", str(state_dir / "sessions"))
    monkeypatch.setattr(otel_hook, "_BATCH_DIR", str(state_dir / "batches"))
    monkeypatch.setattr(otel_hook, "_LOCK_DIR", str(state_dir / "locks"))
    monkeypatch.setattr(otel_hook, "_CLEANUP_MARKER", str(state_dir / "last_cleanup"))
    monkeypatch.setattr(workspace, "_resolve_repository_context", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(otel_hook, "_session_trace_context", lambda _ctx: None)
    monkeypatch.setattr(otel_hook, "_span_context", lambda _span: contextlib.nullcontext())
    monkeypatch.setattr(otel_hook, "_log_with_span", lambda *_args, **_kwargs: None)
    set_trace_delivery(monkeypatch, otel_hook, lambda *_args, **_kwargs: True)
    monkeypatch.setenv("IDE_OTEL_BATCH_ON_STOP", "true")
    return state_dir


class TestMCPIdentityNormalization:
    def test_encoded_name_parser_preserves_double_underscores_in_tool(self):
        assert otel_hook._parse_encoded_mcp_tool_name(
            "mcp__reflect__reflect__context"
        ) == ("reflect", "reflect__context")

    @pytest.mark.parametrize("event_name", ["PreToolUse", "PostToolUse", "PostToolUseFailure"])
    def test_encoded_name_is_explicit_on_tool_events(self, event_name):
        data = otel_hook._normalize_mcp_event_data(
            {"tool_name": "mcp__reflect__reflect_context", "tool_use_id": "tool-1"},
            event_name,
            "claude",
        )
        attrs = enrichment._mcp_observability_attributes(event_name, data, capture_policy=otel_hook._CAPTURE_POLICY)
        assert data["tool_name"] == "mcp__reflect__reflect_context"
        assert attrs["o11y.client.mcp_server"] == "reflect"
        assert attrs["o11y.client.mcp_tool"] == "reflect_context"
        assert attrs["o11y.client.tool_use_id"] == "tool-1"

    def test_cursor_real_server_field_beats_executable_command(self):
        data = otel_hook._normalize_mcp_event_data(
            {
                "mcp_server_name": "reflect",
                "tool_name": "reflect_context",
                "command": "/opt/tools/reflect-mcp",
            },
            "BeforeMCPExecution",
            "cursor",
        )
        assert data["mcp_server"] == "reflect"
        assert data["mcp_tool"] == "reflect_context"

    def test_hook_provenance_uses_distribution_fields_only(self, monkeypatch):
        resolved_version = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
        monkeypatch.setattr(
            otel_hook.importlib.metadata,
            "version",
            lambda _name: resolved_version,
        )
        assert otel_hook._hook_distro_attributes() == {
            "telemetry.distro.name": "opentelemetry-hooks",
            "telemetry.distro.version": resolved_version,
        }



class TestCrossAgentBatchLifecycle:
    def _finalize(self, session_id, ide):
        tracer = _RecordingTracer()
        ctx = otel_hook._load_session_context(session_id)
        assert otel_hook._finalize_session(tracer, session_id, ctx, ide)
        return tracer

    def test_generation_cleanup_uses_trace_authoritative_flush(
        self, monkeypatch, isolated_hook_state
    ):
        session_id = "trace-authoritative-session"
        otel_hook._create_session_context(session_id, {"session_id": session_id}, "cursor")
        decision = otel_hook._buffer_session_event(
            session_id,
            "UserPromptSubmit",
            {"session_id": session_id, "prompt": "sanitized fixture"},
            "cursor",
        )
        calls = []

        def force_flush(**kwargs):
            calls.append(kwargs)
            return kwargs.get("authoritative_signal") == "traces"

        set_trace_delivery(monkeypatch, otel_hook, force_flush)
        tracer = _RecordingTracer()
        ctx = otel_hook._load_session_context(session_id)
        assert otel_hook._flush_generation(
            tracer,
            decision.generation_key,
            ctx,
            "cursor",
        )
        assert calls == [{"authoritative_signal": "traces"}]
        assert otel_hook._load_batch_events(decision.generation_key) == []

    def test_cursor_dedupes_correlates_and_flushes_without_stop(self, isolated_hook_state):
        session_id = "cursor-session"
        tool_use_id = "2a7012d2-df5b-4cc9-9415-bef461a0c506"
        start = {"session_id": session_id, "source_app": "Cursor"}
        first_ctx = otel_hook._create_session_context(session_id, start, "cursor")
        second_ctx = otel_hook._create_session_context(session_id, start, "cursor")
        assert first_ctx["trace_id"] == second_ctx["trace_id"]
        assert first_ctx["phantom_parent_id"] == second_ctx["phantom_parent_id"]

        pre = {
            "session_id": session_id,
            "tool_name": "MCP:reflect_context",
            "tool_use_id": tool_use_id,
        }
        first_pre = otel_hook._buffer_session_event(session_id, "PreToolUse", pre, "cursor")
        duplicate_pre = otel_hook._buffer_session_event(session_id, "PreToolUse", pre, "cursor")
        assert not first_pre.duplicate
        assert duplicate_pre.duplicate

        before = otel_hook._buffer_session_event(
            session_id,
            "BeforeMCPExecution",
            {
                "session_id": session_id,
                "mcp_server_name": "reflect",
                "tool_name": "reflect_context",
                "command": "/opt/tools/reflect-mcp",
            },
            "cursor",
        )
        after = otel_hook._buffer_session_event(
            session_id,
            "AfterMCPExecution",
            {
                "session_id": session_id,
                "mcp_server_name": "reflect",
                "tool_name": "reflect_context",
                "duration": 1979,
                "result_json": {"result": "CURSOR_MCP_OK"},
            },
            "cursor",
        )
        assert before.correlated and before.data["tool_use_id"] == tool_use_id
        assert after.correlated and after.data["tool_use_id"] == tool_use_id

        post = dict(pre)
        first_post = otel_hook._buffer_session_event(session_id, "PostToolUse", post, "cursor")
        duplicate_post = otel_hook._buffer_session_event(session_id, "PostToolUse", post, "cursor")
        assert first_post.data["mcp_server"] == "reflect"
        assert first_post.data["mcp_tool"] == "reflect_context"
        assert duplicate_post.duplicate

        batch = otel_hook._load_batch_events(first_pre.generation_key)
        assert [entry["event"] for entry in batch] == [
            "PreToolUse", "BeforeMCPExecution", "AfterMCPExecution", "PostToolUse",
        ]

        tracer = self._finalize(session_id, "cursor")
        names = [span.name for span in tracer.spans]
        assert names.count("invoke_agent") == 1
        assert names.count("execute_tool reflect_context") == 1
        assert names.count("o11y.client.hook.PostToolUse") == 1
        assert names.count("o11y.client.session") == 1
        tool_spans = [span for span in tracer.spans if ".hook." in span.name]
        assert {span.attrs["o11y.client.tool_use_id"] for span in tool_spans} == {tool_use_id}
        assert {span.attrs["o11y.client.mcp_server"] for span in tool_spans} == {"reflect"}
        assert {span.attrs["o11y.client.mcp_tool"] for span in tool_spans} == {"reflect_context"}
        post_span = next(span for span in tool_spans if span.name.endswith("PostToolUse"))
        assert post_span.attrs["o11y.client.status"] == "success"
        assert post_span.attrs["o11y.client.mcp.duration_ms"] == 1979.0
        assert "o11y.client.mcp.output.sha256" in post_span.attrs
        assert otel_hook._load_session_context(session_id) is None
        assert not list((isolated_hook_state / "batches").glob("*.jsonl"))

        # Repeated SessionEnd/finalization is a no-op and cannot emit another root.
        assert otel_hook._finalize_session(tracer, session_id, None, "cursor")
        assert [span.name for span in tracer.spans].count("o11y.client.session") == 1

    def test_stop_then_session_end_flushes_generation_once(self, isolated_hook_state):
        session_id = "cursor-stop-session"
        otel_hook._create_session_context(session_id, {"session_id": session_id}, "cursor")
        decision = otel_hook._buffer_session_event(
            session_id,
            "PreToolUse",
            {"session_id": session_id, "tool_name": "read", "tool_use_id": "read-1"},
            "cursor",
        )
        stop = otel_hook._buffer_generation_end(
            session_id,
            "Stop",
            {"session_id": session_id},
            "cursor",
        )
        duplicate_stop = otel_hook._buffer_generation_end(
            session_id,
            "Stop",
            {"session_id": session_id},
            "cursor",
        )
        assert stop.generation_key == decision.generation_key
        assert duplicate_stop.duplicate
        assert [
            entry["event"] for entry in otel_hook._load_batch_events(stop.generation_key)
        ].count("Stop") == 1

        tracer = _RecordingTracer()
        ctx = otel_hook._load_session_context(session_id)
        assert otel_hook._flush_generation(tracer, stop.generation_key, ctx, "cursor")
        otel_hook._complete_generation_state(session_id, stop.generation_key, memory=ctx.get("memory"))
        assert otel_hook._load_session_context(session_id) is not None
        assert otel_hook._finalize_session(tracer, session_id, ctx, "cursor")
        names = [span.name for span in tracer.spans]
        assert names.count("invoke_agent") == 1
        assert names.count("o11y.client.session") == 1

    def test_session_end_discovers_unregistered_owned_batch(self, isolated_hook_state):
        session_id = "discovered-batch-session"
        otel_hook._create_session_context(session_id, {"session_id": session_id}, "cursor")
        otel_hook._append_batch_event(
            "external-generation-id",
            "PreToolUse",
            {"session_id": session_id, "tool_name": "read", "tool_use_id": "read-2"},
        )
        tracer = self._finalize(session_id, "cursor")
        assert [span.name for span in tracer.spans].count("invoke_agent") == 1
        assert [span.name for span in tracer.spans].count("o11y.client.session") == 1
        assert not list((isolated_hook_state / "batches").glob("*.jsonl"))

    def test_equal_no_id_mcp_callbacks_remain_distinct(self, isolated_hook_state):
        session_id = "no-id-mcp-session"
        otel_hook._create_session_context(session_id, {"session_id": session_id}, "cursor")
        payload = {
            "session_id": session_id,
            "mcp_server_name": "reflect",
            "tool_name": "reflect_context",
        }
        first = otel_hook._buffer_session_event(
            session_id, "BeforeMCPExecution", payload, "cursor"
        )
        duplicate = otel_hook._buffer_session_event(
            session_id, "BeforeMCPExecution", payload, "cursor"
        )
        assert not first.duplicate
        assert not duplicate.duplicate
        assert len(otel_hook._load_batch_events(first.generation_key)) == 2

    def test_streaming_cursor_spans_correlated_dedicated_evidence(
        self, monkeypatch, isolated_hook_state
    ):
        session_id = "cursor-streaming-session"
        tool_use_id = "cursor-streaming-tool"
        monkeypatch.setenv("IDE_OTEL_BATCH_ON_STOP", "false")
        monkeypatch.setenv("IDE_OTEL_ENABLE_LOGS", "false")
        monkeypatch.setattr(otel_hook, "_LOGS_INITIALIZED", False)
        otel_hook._apply_config_env({"capture": {"mode": "full"}})
        otel_hook._create_session_context(
            session_id,
            {"session_id": session_id, "source_app": "Cursor"},
            "cursor",
        )

        monkeypatch.setattr(otel_hook, "_load_config", lambda: {"capture": {"mode": "full"}})
        monkeypatch.setattr(otel_hook, "_configure_logging", lambda: None)
        monkeypatch.setattr(otel_hook, "_cleanup_state", lambda: None)
        monkeypatch.setattr(otel_hook, "_init_tracing", lambda *_args, **_kwargs: True)
        monkeypatch.setattr(otel_hook, "_local_spans_enabled", lambda: False)
        monkeypatch.setattr(otel_hook, "_flush_stale_sessions", lambda _tracer: None)
        monkeypatch.setattr(otel_hook, "_event_parent_trace_context", lambda *_args: None)
        monkeypatch.setattr(otel_hook, "_emit_stdout_response", lambda *_args, **_kwargs: None)

        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
        from otel_hooks.timing import PersistedIdGenerator

        exporter = InMemorySpanExporter()
        provider = TracerProvider(id_generator=PersistedIdGenerator())
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        use_trace_provider(otel_hook, provider)
        use_tracer(otel_hook, provider.get_tracer('cursor-correlation'))
        emitted = []
        original_prepare = otel_hook._prepare_span_record

        def prepare_record(**fields):
            if fields.get('role', 'callback') == 'callback' and not fields.get('scope_only'):
                emitted.append((fields['event_name'], dict(fields['data'])))
            return original_prepare(**fields)

        monkeypatch.setattr(otel_hook, '_prepare_span_record', prepare_record)

        payloads = [
            {
                "session_id": session_id,
                "source_app": "Cursor",
                "hook_event_name": "preToolUse",
                "tool_name": "MCP:reflect_context",
                "tool_use_id": tool_use_id,
            },
            {
                "session_id": session_id,
                "source_app": "Cursor",
                "hook_event_name": "beforeMCPExecution",
                "mcp_server_name": "reflect",
                "tool_name": "reflect_context",
            },
            {
                "session_id": session_id,
                "source_app": "Cursor",
                "hook_event_name": "beforeMCPExecution",
                "mcp_server_name": "reflect",
                "tool_name": "reflect_context",
            },
            {
                "session_id": session_id,
                "source_app": "Cursor",
                "hook_event_name": "afterMCPExecution",
                "mcp_server_name": "reflect",
                "tool_name": "reflect_context",
                "duration": 1979,
                "result_json": {"result": "CURSOR_MCP_OK"},
            },
            {
                "session_id": session_id,
                "source_app": "Cursor",
                "hook_event_name": "postToolUse",
                "tool_name": "MCP:reflect_context",
                "tool_use_id": tool_use_id,
            },
        ]
        for payload in payloads:
            monkeypatch.setattr(
                "sys.stdin",
                __import__("io").StringIO(json.dumps(payload)),
            )
            assert otel_hook.main() == 0

        assert [event for event, _data in emitted] == [
            "PreToolUse",
            "BeforeMCPExecution",
            "BeforeMCPExecution",
            "AfterMCPExecution",
            "PostToolUse",
        ]
        assert otel_hook.telemetry.logger_provider is None
        assert exporter.get_finished_spans()
        provider.shutdown()
        dedicated = [
            data
            for event, data in emitted
            if event in {"BeforeMCPExecution", "AfterMCPExecution"}
        ]
        assert {data.get("tool_use_id") for data in dedicated} == {tool_use_id, None}
        assert {data["mcp_server"] for data in dedicated} == {"reflect"}
        assert sum(bool(data.get("_mcp_correlated_evidence")) for data in dedicated) == 2
        # Repeated no-ID observations remain visible without inventing parentage.
        post = next(data for event, data in emitted if event == "PostToolUse")
        assert post["tool_use_id"] == tool_use_id
        assert post["mcp_server"] == "reflect"
        assert post["mcp_tool"] == "reflect_context"
        assert post["duration_ms"] == 1979.0
        assert post["status"] == "success"
        assert post["mcp_result_sha256"]

    def test_codex_multi_prompt_permission_and_stale_finalization(self, monkeypatch, isolated_hook_state):
        session_id = "codex-session"
        otel_hook._create_session_context(
            session_id,
            {"session_id": session_id, "source_app": "Codex"},
            "codex",
        )
        tracer = _RecordingTracer()
        for turn, tool_id in (("turn-1", "codex-tool-1"), ("turn-2", "codex-tool-2")):
            prompt = otel_hook._buffer_session_event(
                session_id,
                "UserPromptSubmit",
                {"session_id": session_id, "turn_id": turn},
                "codex",
            )
            pre = otel_hook._buffer_session_event(
                session_id,
                "PreToolUse",
                {
                    "session_id": session_id,
                    "turn_id": turn,
                    "tool_name": "mcp__reflect__reflect_context",
                    "tool_use_id": tool_id,
                },
                "codex",
            )
            permission = otel_hook._buffer_session_event(
                session_id,
                "PermissionRequest",
                {
                    "session_id": session_id,
                    "turn_id": turn,
                    "tool_name": "mcp__reflect__reflect_context",
                },
                "codex",
            )
            assert permission.data["tool_use_id"] == tool_id
            otel_hook._buffer_session_event(
                session_id,
                "PostToolUse",
                {
                    "session_id": session_id,
                    "turn_id": turn,
                    "tool_name": "mcp__reflect__reflect_context",
                    "tool_use_id": tool_id,
                },
                "codex",
            )
            stop = otel_hook._buffer_generation_end(
                session_id,
                "Stop",
                {"session_id": session_id, "turn_id": turn},
                "codex",
            )
            assert stop.generation_key == prompt.generation_key == pre.generation_key
            ctx = otel_hook._load_session_context(session_id)
            assert otel_hook._flush_generation(tracer, stop.generation_key, ctx, "codex")
            otel_hook._complete_generation_state(session_id, stop.generation_key, memory=ctx.get("memory"))
            assert otel_hook._load_session_context(session_id) is not None

        permission_spans = [span for span in tracer.spans if span.name.endswith("PermissionRequest")]
        assert {span.attrs["o11y.client.tool_use_id"] for span in permission_spans} == {
            "codex-tool-1",
            "codex-tool-2",
        }
        assert {span.attrs["o11y.client.mcp_server"] for span in permission_spans} == {"reflect"}

        session_path = Path(otel_hook._session_path(session_id))
        old = time.time() - 10
        os.utime(session_path, (old, old))
        monkeypatch.setenv("IDE_OTEL_STATE_TTL_SECONDS", "1")
        otel_hook._flush_stale_sessions(tracer)
        assert [span.name for span in tracer.spans].count("invoke_agent") == 2
        assert [span.name for span in tracer.spans].count("o11y.client.session") == 1
        assert otel_hook._load_session_context(session_id) is None
        otel_hook._flush_stale_sessions(tracer)
        assert [span.name for span in tracer.spans].count("o11y.client.session") == 1

    def test_codex_ambiguous_permission_does_not_invent_id(self, isolated_hook_state):
        session_id = "codex-ambiguous-session"
        otel_hook._create_session_context(session_id, {"session_id": session_id}, "codex")
        for tool_id in ("ambiguous-1", "ambiguous-2"):
            otel_hook._buffer_session_event(
                session_id,
                "PreToolUse",
                {
                    "session_id": session_id,
                    "turn_id": "turn-1",
                    "tool_name": "mcp__reflect__reflect_context",
                    "tool_use_id": tool_id,
                },
                "codex",
            )
        permission = otel_hook._buffer_session_event(
            session_id,
            "PermissionRequest",
            {
                "session_id": session_id,
                "turn_id": "turn-1",
                "tool_name": "mcp__reflect__reflect_context",
            },
            "codex",
        )
        assert "tool_use_id" not in permission.data

    @pytest.mark.parametrize("with_stop", [True, False])
    def test_claude_failure_dedupe_and_session_order(self, isolated_hook_state, with_stop):
        assert otel_hook._load_otel_modules()
        session_id = f"claude-session-{with_stop}"
        tool_id = f"claude-tool-{with_stop}"
        otel_hook._create_session_context(session_id, {"session_id": session_id}, "claude")
        otel_hook._buffer_session_event(
            session_id,
            "UserPromptSubmit",
            {"session_id": session_id},
            "claude",
        )
        pre_data = {
            "session_id": session_id,
            "tool_name": "mcp__reflect__reflect_context",
            "tool_use_id": tool_id,
        }
        first = otel_hook._buffer_session_event(session_id, "PreToolUse", pre_data, "claude")
        duplicate = otel_hook._buffer_session_event(session_id, "PreToolUse", pre_data, "claude")
        assert not first.duplicate and duplicate.duplicate
        otel_hook._buffer_session_event(
            session_id,
            "PostToolUseFailure",
            {**pre_data, "error": "sanitized failure"},
            "claude",
        )

        tracer = _RecordingTracer()
        if with_stop:
            stop = otel_hook._buffer_generation_end(
                session_id,
                "Stop",
                {"session_id": session_id},
                "claude",
            )
            ctx = otel_hook._load_session_context(session_id)
            assert otel_hook._flush_generation(tracer, stop.generation_key, ctx, "claude")
            otel_hook._complete_generation_state(session_id, stop.generation_key, memory=ctx.get("memory"))

        ctx = otel_hook._load_session_context(session_id)
        assert otel_hook._finalize_session(tracer, session_id, ctx, "claude")
        assert [span.name for span in tracer.spans].count("invoke_agent") == 1
        assert [span.name for span in tracer.spans].count("o11y.client.session") == 1
        failure = next(span for span in tracer.spans if span.name.endswith("PostToolUseFailure"))
        assert failure.attrs["o11y.client.tool_use_id"] == tool_id
        assert failure.attrs["o11y.client.mcp_server"] == "reflect"
        assert failure.attrs["o11y.client.mcp_tool"] == "reflect_context"
        assert failure.attrs["o11y.client.status"] == "error"
        assert failure.status.status_code == otel_hook.StatusCode.ERROR


# ── Local trace persistence ────────────────────────────────────────────────


class TestLocalTracePersistence:
    def _make_mock_span(self, name="invoke_agent", session_key="sess-1", trace_id=0xABCD, span_id=0x1234):
        assert otel_hook._load_otel_modules()
        span = mock.MagicMock()
        span.name = name
        ctx = mock.MagicMock()
        ctx.trace_id = trace_id
        ctx.span_id = span_id
        span.context = ctx
        span.parent = None
        span.start_time = 1_000_000_000
        span.end_time = 2_000_000_000
        span.attributes = {
            "o11y.client.session.key": session_key,
            "o11y.client.session_id": session_key,
        }
        span.resource = mock.MagicMock()
        span.resource.attributes = {
            "telemetry.distro.name": "opentelemetry-hooks",
            "telemetry.distro.version": name,
        }
        span.status = mock.MagicMock()
        span.status.status_code.name = "OK"
        return span

    def test_file_span_exporter_writes_jsonl(self, tmp_path):
        assert otel_hook._load_otel_modules()
        out_file = str(tmp_path / "spans.jsonl")
        exporter = otel_hook._FileSpanExporter(out_file)
        span = self._make_mock_span()
        with override(otel_hook, "_LOCK_DIR", str(tmp_path / "locks")):
            exporter.export([span])
        assert os.path.exists(out_file)
        with open(out_file) as f:
            rec = json.loads(f.read().strip())
        assert rec["name"] == "invoke_agent"
        assert rec["attributes"]["o11y.client.session.key"] == "sess-1"
        assert rec["resource"] == span.resource.attributes
        assert rec["status"] == "OK"

    def test_file_span_exporter_appends_multiple_spans(self, tmp_path):
        assert otel_hook._load_otel_modules()
        out_file = str(tmp_path / "spans.jsonl")
        exporter = otel_hook._FileSpanExporter(out_file)
        with override(otel_hook, "_LOCK_DIR", str(tmp_path / "locks")):
            exporter.export([self._make_mock_span("span-1")])
            exporter.export([self._make_mock_span("span-2")])
        with open(out_file) as f:
            lines = f.read().strip().splitlines()
        assert len(lines) == 2
        assert json.loads(lines[0])["name"] == "span-1"
        assert json.loads(lines[1])["name"] == "span-2"

    def test_file_span_exporter_routes_only_matching_session(self, tmp_path):
        assert otel_hook._load_otel_modules()
        out_file = str(tmp_path / "spans.jsonl")
        exporter = otel_hook._FileSpanExporter(
            out_file,
            expected_session_key="session-1",
        )
        matching = self._make_mock_span("matching", session_key="session-1")
        other = self._make_mock_span("other", session_key="session-2")

        with override(otel_hook, "_LOCK_DIR", str(tmp_path / "locks")):
            exporter.export([matching, other])

        with open(out_file) as f:
            records = [json.loads(line) for line in f if line.strip()]
        assert [record["name"] for record in records] == ["matching"]

    def test_file_span_exporter_shutdown_is_noop(self, tmp_path):
        assert otel_hook._load_otel_modules()
        exporter = otel_hook._FileSpanExporter(str(tmp_path / "spans.jsonl"))
        exporter.shutdown()  # must not raise

    def test_file_span_exporter_force_flush_returns_true(self, tmp_path):
        assert otel_hook._load_otel_modules()
        exporter = otel_hook._FileSpanExporter(str(tmp_path / "spans.jsonl"))
        assert exporter.force_flush() is True

    def test_uses_batch_fallback_when_local_flag_unset(self, monkeypatch):
        assert otel_hook._load_otel_modules()
        monkeypatch.delenv("IDE_OTEL_LOCAL_SPANS", raising=False)
        monkeypatch.delenv("IDE_OTEL_LOCAL_TRACE_SAVING", raising=False)
        monkeypatch.setenv("IDE_OTEL_BATCH_ON_STOP", "true")
        # Local trace saving should still be enabled via the batch fallback mechanism.
        assert otel_hook._local_spans_enabled() is True


# ── Session context persistence ───────────────────────────────────────────


class TestSessionContext:
    def test_create_and_load(self, tmp_path):
        with override(otel_hook, "_SESSION_DIR", str(tmp_path)):
            with override(otel_hook, "_LOCK_DIR", str(tmp_path / "locks")):
                ctx = otel_hook._create_session_context("sess-1", {}, "cursor")
                assert "trace_id" in ctx
                assert len(ctx["trace_id"]) == 32
                assert ctx["session_id"] == "sess-1"
                loaded = otel_hook._load_session_context("sess-1")
                assert loaded["trace_id"] == ctx["trace_id"]

    def test_clear(self, tmp_path):
        with override(otel_hook, "_SESSION_DIR", str(tmp_path)):
            with override(otel_hook, "_LOCK_DIR", str(tmp_path / "locks")):
                otel_hook._create_session_context("sess-2", {}, "cursor")
                otel_hook._clear_session_context("sess-2")
                assert otel_hook._load_session_context("sess-2") is None

    def test_load_missing_returns_none(self):
        assert otel_hook._load_session_context(None) is None
        assert otel_hook._load_session_context("nonexistent-session") is None

    def test_create_uses_upstream_trace_context_when_present(self, tmp_path):
        with override(otel_hook, "_SESSION_DIR", str(tmp_path)):
            with override(otel_hook, "_LOCK_DIR", str(tmp_path / "locks")):
                ctx = otel_hook._create_session_context(
                    "sess-upstream",
                    {"traceparent": f"00-{'a' * 32}-{'b' * 16}-00", "tracestate": "vendor=value"},
                    "cursor",
                )
                assert ctx["trace_id"] == "a" * 32
                assert ctx["upstream_parent_span_id"] == "b" * 16
                assert ctx["trace_flags"] == "00"
                assert ctx["tracestate"] == "vendor=value"
                assert ctx["context_origin"] == "upstream"

    def test_binds_existing_synthetic_session_to_first_upstream_context(self, tmp_path):
        with override(otel_hook, "_SESSION_DIR", str(tmp_path)):
            with override(otel_hook, "_LOCK_DIR", str(tmp_path / "locks")):
                ctx = otel_hook._create_session_context("sess-bind", {}, "cursor")
                assert ctx["context_origin"] == "synthetic"
                updated = otel_hook._maybe_bind_session_to_upstream_context(
                    "sess-bind",
                    ctx,
                    {"trace_id": "d" * 32, "span_id": "e" * 16},
                )
                assert updated["trace_id"] == "d" * 32
                assert updated["upstream_parent_span_id"] == "e" * 16
                assert updated["context_origin"] == "upstream"
                loaded = otel_hook._load_session_context("sess-bind")
                assert loaded["trace_id"] == "d" * 32
                assert loaded["upstream_parent_span_id"] == "e" * 16

    def test_create_session_context_requires_confirmed_nested_engine(self, tmp_path):
        with override(otel_hook, "_SESSION_DIR", str(tmp_path)):
            with override(otel_hook, "_LOCK_DIR", str(tmp_path / "locks")):
                ctx = otel_hook._create_session_context(
                    "sess-engine",
                    {"transcript_path": "/tmp/transcript.jsonl"},
                    "cursor",
                )
                assert "agent_engine" not in ctx


class TestUpstreamTraceContext:
    def test_parses_traceparent_payload(self):
        ctx = otel_hook._resolve_upstream_trace_context({
            "traceparent": f"00-{'1' * 32}-{'2' * 16}-00",
            "tracestate": "vendor=value",
        })
        assert ctx == {
            "trace_id": "1" * 32,
            "parent_span_id": "2" * 16,
            "trace_flags": "00",
            "tracestate": "vendor=value",
        }

    def test_parses_future_version_traceparent_with_extra_fields(self):
        ctx = otel_hook._resolve_upstream_trace_context({
            "traceparent": f"01-{'1' * 32}-{'2' * 16}-00-extra-fields-allowed",
        })
        assert ctx == {
            "trace_id": "1" * 32,
            "parent_span_id": "2" * 16,
            "trace_flags": "00",
        }

    def test_rejects_version_00_traceparent_with_extra_fields(self):
        assert otel_hook._resolve_upstream_trace_context({
            "traceparent": f"00-{'1' * 32}-{'2' * 16}-00-extra-fields-not-allowed",
        }) is None

    def test_explicit_ids_prefer_current_span_id_as_parent(self):
        ctx = otel_hook._resolve_upstream_trace_context({
            "trace_id": "3" * 32,
            "span_id": "4" * 16,
            "parent_span_id": "5" * 16,
            "trace_flags": "01",
        })
        assert ctx == {
            "trace_id": "3" * 32,
            "parent_span_id": "4" * 16,
            "trace_flags": "01",
        }

    def test_reads_trace_context_from_env(self, monkeypatch):
        monkeypatch.setenv("TRACEPARENT", f"00-{'6' * 32}-{'7' * 16}-01")
        monkeypatch.setenv("TRACESTATE", "foo=bar")
        ctx = otel_hook._resolve_upstream_trace_context({})
        assert ctx == {
            "trace_id": "6" * 32,
            "parent_span_id": "7" * 16,
            "trace_flags": "01",
            "tracestate": "foo=bar",
        }

    def test_rejects_zero_trace_context(self):
        assert otel_hook._resolve_upstream_trace_context({
            "trace_id": "0" * 32,
            "span_id": "1" * 16,
        }) is None


class TestTraceContextSelection:
    def test_session_trace_context_prefers_upstream_parent(self, monkeypatch):
        calls = []
        monkeypatch.setattr(
            otel_hook,
            "_make_trace_context",
            lambda tid, sid, flags="01", tracestate=None: calls.append((tid, sid, flags, tracestate)) or "ctx",
        )
        session_ctx = {
            "trace_id": "8" * 32,
            "upstream_parent_span_id": "9" * 16,
            "phantom_parent_id": "a" * 16,
            "trace_flags": "00",
            "tracestate": "vendor=value",
        }
        assert otel_hook._session_trace_context(session_ctx) == "ctx"
        assert calls == [("8" * 32, "9" * 16, "00", "vendor=value")]

    def test_event_context_overrides_session_fallback(self, monkeypatch):
        calls = []
        monkeypatch.setattr(
            otel_hook,
            "_make_trace_context",
            lambda tid, sid, flags="01", tracestate=None: calls.append((tid, sid, flags, tracestate)) or "ctx",
        )
        session_ctx = {
            "trace_id": "b" * 32,
            "upstream_parent_span_id": "c" * 16,
            "phantom_parent_id": "d" * 16,
        }
        assert otel_hook._event_parent_trace_context(
            {"trace_id": "e" * 32, "span_id": "f" * 16, "trace_flags": "00"},
            session_ctx,
        ) == "ctx"
        assert calls == [("e" * 32, "f" * 16, "00", None)]


# ── Generation advance ────────────────────────────────────────────────────


class TestGenerationContext:
    def test_increments_counter(self, tmp_path):
        with override(otel_hook, "_SESSION_DIR", str(tmp_path)):
            with override(otel_hook, "_LOCK_DIR", str(tmp_path / "locks")):
                ctx = otel_hook._create_session_context("sess-adv", {}, "copilot")
                ctx, gen1 = otel_hook._update_session_context(
                    "sess-adv", lambda latest: otel_hook._new_generation_key("sess-adv", latest),
                )
                assert gen1 == "sess-adv_gen_1"
                ctx = otel_hook._load_session_context("sess-adv")
                ctx, gen2 = otel_hook._update_session_context(
                    "sess-adv", lambda latest: otel_hook._new_generation_key("sess-adv", latest),
                )
                assert gen2 == "sess-adv_gen_2"


class _AggregateFakeSpan:
    def __init__(self, name):
        self.name = name
        self.attrs = {}

    def set_attribute(self, key, value):
        self.attrs[key] = value

    def end(self, *args, **kwargs):
        pass


class _AggregateFakeTracer:
    def __init__(self):
        self.spans = []

    def start_span(self, name, **kwargs):
        span = _AggregateFakeSpan(name)
        self.spans.append(span)
        return span


class TestFlushAggregateIdentity:
    def test_generation_span_uses_codex_batch_payload_over_stale_claude_session_engine(self, monkeypatch):
        tracer = _AggregateFakeTracer()
        assert otel_hook._load_otel_modules()
        from otel_hooks.runtime.emission import DeliveryReceipt

        def capture(snapshot, budget):
            for record in snapshot.records:
                span = _AggregateFakeSpan(record.name)
                span.attrs.update(record.attributes)
                tracer.spans.append(span)
            return DeliveryReceipt(tuple(record.span_id for record in snapshot.records), True, True)

        monkeypatch.setattr(otel_hook.telemetry, 'emit', capture)
        batch = [
            {
                "event": "UserPromptSubmit",
                "timestamp_ns": 100,
                "data": {
                    "hook_event_name": "UserPromptSubmit",
                    "session_id": "sess-1",
                    "turn_id": "turn-1",
                    "model": "gpt-5.5",
                },
            },
            {
                "event": "Stop",
                "timestamp_ns": 200,
                "data": {
                    "hook_event_name": "Stop",
                    "session_id": "sess-1",
                    "turn_id": "turn-1",
                },
            },
        ]
        session_ctx = {
            "trace_id": "a" * 32,
            "phantom_parent_id": "b" * 16,
            "agent_engine": "claude",
            "agent_engine_confirmed": True,
        }
        monkeypatch.setattr(otel_hook.store, "load_batch", lambda key: batch)
        monkeypatch.setattr(otel_hook, "_clear_batch_events", lambda key: None)
        monkeypatch.setattr(otel_hook, "_session_trace_context", lambda ctx: None)
        monkeypatch.setattr(otel_hook.trace, "set_span_in_context", lambda span: None)
        monkeypatch.setattr(otel_hook, "_span_context", lambda span: contextlib.nullcontext(span))
        monkeypatch.setattr(otel_hook, "_populate_span", lambda *args, **kwargs: None)

        otel_hook._flush_generation(tracer, "sess-1_gen_1", session_ctx, "codex", flush=False)

        attrs = tracer.spans[0].attrs
        assert attrs["o11y.client.name"] == "codex"
        assert "o11y.client.wrapper" not in attrs
        assert "o11y.client.agent_engine" not in attrs

    def test_session_span_uses_codex_session_payload_over_stale_claude_session_engine(self, monkeypatch):
        tracer = _AggregateFakeTracer()
        assert otel_hook._load_otel_modules()
        from otel_hooks.runtime.emission import DeliveryReceipt

        def capture(snapshot, budget):
            for record in snapshot.records:
                span = _AggregateFakeSpan(record.name)
                span.attrs.update(record.attributes)
                tracer.spans.append(span)
            return DeliveryReceipt(tuple(record.span_id for record in snapshot.records), True, True)

        monkeypatch.setattr(otel_hook.telemetry, 'emit', capture)
        session_batch = [
            {
                "event": "SessionStart",
                "timestamp_ns": 100,
                "data": {
                    "hook_event_name": "SessionStart",
                    "session_id": "sess-1",
                },
            },
        ]
        session_ctx = {
            "trace_id": "a" * 32,
            "phantom_parent_id": "b" * 16,
            "start_time_ns": 100,
            "generation_count": 1,
            "agent_engine": "claude",
            "agent_engine_confirmed": True,
        }
        monkeypatch.setattr(otel_hook.store, "load_batch", lambda key: session_batch)
        monkeypatch.setattr(otel_hook, "_session_trace_context", lambda ctx: None)
        monkeypatch.setattr(otel_hook, "_span_context", lambda span: contextlib.nullcontext(span))

        otel_hook._flush_session(tracer, "sess-1", session_ctx, "codex", flush=False)

        attrs = tracer.spans[0].attrs
        assert attrs["o11y.client.name"] == "codex"
        assert "o11y.client.wrapper" not in attrs
        assert "o11y.client.agent_engine" not in attrs


# ── Flush stale sessions ─────────────────────────────────────────────────


class TestFlushStaleSessions:
    def test_flushes_stale_session_and_removes_file(self, tmp_path):
        """Stale session files should emit ide.session root span and be removed."""
        session_dir = tmp_path / "sessions"
        session_dir.mkdir()
        ctx = {
            "trace_id": "a" * 32,
            "phantom_parent_id": "b" * 16,
            "start_time_ns": 1000000000,
            "ide": "cursor",
            "generation_count": 2,
        }
        sess_file = session_dir / "stale-sess.json"
        sess_file.write_text(json.dumps(ctx))
        # Make file appear old (mtime in the past)
        old_mtime = time.time() - 100_000
        os.utime(str(sess_file), (old_mtime, old_mtime))

        tracer = _RecordingTracer()

        with override(otel_hook, "_SESSION_DIR", str(session_dir)):
            with mock.patch.object(otel_hook, "_force_flush_provider"):
                otel_hook._flush_stale_sessions(tracer)

        # Session span should have been emitted
        assert [span.name for span in tracer.spans] == ["o11y.client.session"]
        # File should be removed
        assert not sess_file.exists()

    def test_skips_recent_sessions(self, tmp_path):
        """Sessions that are not yet stale should not be flushed."""
        session_dir = tmp_path / "sessions"
        session_dir.mkdir()
        ctx = {
            "trace_id": "c" * 32,
            "phantom_parent_id": "d" * 16,
            "start_time_ns": time.time_ns(),
            "ide": "copilot",
            "generation_count": 0,
        }
        sess_file = session_dir / "recent-sess.json"
        sess_file.write_text(json.dumps(ctx))

        tracer = mock.MagicMock()
        with override(otel_hook, "_SESSION_DIR", str(session_dir)):
            otel_hook._flush_stale_sessions(tracer)

        tracer.start_span.assert_not_called()
        assert sess_file.exists()

    def test_no_crash_on_missing_dir(self):
        """Should not crash when session directory does not exist."""
        tracer = mock.MagicMock()
        with override(otel_hook, "_SESSION_DIR", "/nonexistent/path"):
            otel_hook._flush_stale_sessions(tracer)
        tracer.start_span.assert_not_called()

    def test_skips_empty_json(self, tmp_path):
        """Empty JSON files should be removed without emitting a span."""
        session_dir = tmp_path / "sessions"
        session_dir.mkdir()
        sess_file = session_dir / "empty-sess.json"
        sess_file.write_text("{}")
        old_mtime = time.time() - 100_000
        os.utime(str(sess_file), (old_mtime, old_mtime))

        tracer = mock.MagicMock()
        with override(otel_hook, "_SESSION_DIR", str(session_dir)):
            otel_hook._flush_stale_sessions(tracer)

        tracer.start_span.assert_not_called()
        assert not sess_file.exists()

    def test_disabled_when_ttl_zero(self, tmp_path):
        """Should not flush anything when TTL is zero (disabled)."""
        session_dir = tmp_path / "sessions"
        session_dir.mkdir()
        sess_file = session_dir / "sess.json"
        sess_file.write_text(json.dumps({"trace_id": "a" * 32}))
        old_mtime = time.time() - 100_000
        os.utime(str(sess_file), (old_mtime, old_mtime))

        tracer = mock.MagicMock()
        with override(otel_hook, "_SESSION_DIR", str(session_dir)):
            with mock.patch.dict(otel_hook.environment, {"IDE_OTEL_STATE_TTL_SECONDS": "0"}):
                otel_hook._flush_stale_sessions(tracer)

        tracer.start_span.assert_not_called()
        assert sess_file.exists()

    def test_bounds_stale_finalization_to_oldest_session(self, monkeypatch, tmp_path):
        session_dir = tmp_path / "sessions"
        session_dir.mkdir()
        now = time.time()
        for index in range(3):
            path = session_dir / f"stale-{index}.json"
            path.write_text(json.dumps({"trace_id": str(index), "ide": "codex"}))
            mtime = now - 100_000 + index
            os.utime(path, (mtime, mtime))

        finalized = []

        def finalize(_tracer, session_key, _ctx, _ide):
            finalized.append(session_key)
            os.remove(session_dir / f"{session_key}.json")
            return True

        monkeypatch.setenv("IDE_OTEL_STALE_FLUSH_MAX_SESSIONS", "1")
        monkeypatch.setattr(otel_hook, "_finalize_session", finalize)
        monkeypatch.setattr(otel_hook, "_SESSION_DIR", str(session_dir))

        otel_hook._flush_stale_sessions(mock.MagicMock())

        assert finalized == ["stale-0"]
        assert sorted(path.name for path in session_dir.iterdir()) == [
            "stale-1.json",
            "stale-2.json",
        ]


# ── Flatten helper ────────────────────────────────────────────────────────




# ── Main function integration ─────────────────────────────────────────────


class TestMainFlow:
    def test_outputs_continue_true(self, monkeypatch):
        """Main outputs legacy continue response by default."""
        monkeypatch.setattr("sys.stdin", __import__("io").StringIO('{"hook_event_name":"stop"}'))
        # Prevent actual tracing init
        monkeypatch.setattr(otel_hook, "_init_tracing", lambda ide, **kwargs: False)
        monkeypatch.setattr(otel_hook, "_configure_logging", lambda: None)
        monkeypatch.setattr(otel_hook, "_cleanup_state", lambda: None)
        monkeypatch.setattr(otel_hook, "_load_config", lambda: {})
        monkeypatch.delenv("IDE_OTEL_BATCH_ON_STOP", raising=False)
        monkeypatch.delenv("IDE_OTEL_LOCAL_SPANS", raising=False)
        monkeypatch.delenv("IDE_OTEL_LOCAL_TRACE_SAVING", raising=False)

        captured = []
        monkeypatch.setattr("builtins.print", lambda s: captured.append(s))
        result = otel_hook.main()
        assert result == 0
        assert json.loads(captured[0]) == {"continue": True}

    @pytest.mark.parametrize(
        "payload",
        [
            '{"hook_event_name":"SessionStart","session_id":"s1","source_app":"Codex"}',
            '{"hook_event_name":"UserPromptSubmit","session_id":"s1","source_app":"Codex"}',
            '{"hook_event_name":"PreToolUse","session_id":"s1","source_app":"Codex","tool_name":"Bash"}',
            '{"hook_event_name":"PermissionRequest","session_id":"s1","source_app":"Codex","tool_name":"Bash"}',
            '{"hook_event_name":"PostToolUse","session_id":"s1","source_app":"Codex","tool_name":"Bash"}',
        ],
    )
    def test_codex_passive_events_suppress_stdout(self, monkeypatch, payload):
        monkeypatch.setattr("sys.stdin", __import__("io").StringIO(payload))
        monkeypatch.setattr(otel_hook, "_init_tracing", lambda ide, **kwargs: False)
        monkeypatch.setattr(otel_hook, "_configure_logging", lambda: None)
        monkeypatch.setattr(otel_hook, "_cleanup_state", lambda: None)
        monkeypatch.setattr(otel_hook, "_load_config", lambda: {})
        captured = []
        monkeypatch.setattr("builtins.print", lambda s: captured.append(s))

        result = otel_hook.main()

        assert result == 0
        assert captured == []

    def test_codex_stop_keeps_json_stdout(self, monkeypatch):
        monkeypatch.setattr("sys.stdin", __import__("io").StringIO('{"hook_event_name":"Stop","session_id":"s1","source_app":"Codex"}'))
        monkeypatch.setattr(otel_hook, "_init_tracing", lambda ide, **kwargs: False)
        monkeypatch.setattr(otel_hook, "_configure_logging", lambda: None)
        monkeypatch.setattr(otel_hook, "_cleanup_state", lambda: None)
        monkeypatch.setattr(otel_hook, "_load_config", lambda: {})
        monkeypatch.delenv("IDE_OTEL_LOCAL_SPANS", raising=False)
        monkeypatch.delenv("IDE_OTEL_LOCAL_TRACE_SAVING", raising=False)
        monkeypatch.delenv("IDE_OTEL_BATCH_ON_STOP", raising=False)
        captured = []
        monkeypatch.setattr("builtins.print", lambda s: captured.append(s))

        result = otel_hook.main()

        assert result == 0
        assert json.loads(captured[0]) == {"continue": True}

    def test_codex_session_start_governance_uses_adapter_payload(self, monkeypatch):
        monkeypatch.delenv("IDE_OTEL_LOCAL_SPANS", raising=False)
        monkeypatch.delenv("IDE_OTEL_LOCAL_TRACE_SAVING", raising=False)
        monkeypatch.delenv("IDE_OTEL_BATCH_ON_STOP", raising=False)
        response = otel_hook._stdout_response(
            "SessionStart",
            "codex",
            {"session_id": "s1"},
            governance=otel_hook.GovernanceResponse(
                system_message="workspace policy loaded",
                hook_specific_output={
                    "hookEventName": "SessionStart",
                    "additionalContext": "Load repository guardrails before editing.",
                },
            ),
        )

        assert json.loads(response) == {
            "systemMessage": "workspace policy loaded",
            "hookSpecificOutput": {
                "hookEventName": "SessionStart",
                "additionalContext": "Load repository guardrails before editing.",
            },
        }

    def test_codex_stop_ignores_local_spans_flag(self, monkeypatch):
        monkeypatch.setenv("IDE_OTEL_LOCAL_SPANS", "true")
        response = otel_hook._stdout_response("Stop", "codex", {"session_id": "s1"})
        assert json.loads(response) == {"continue": True}

    def test_continue_response_opt_in_local_spans_flag(self, monkeypatch):
        monkeypatch.setenv("IDE_OTEL_LOCAL_SPANS", "true")
        assert json.loads(otel_hook._continue_response_json()) == {
            "continue": True, "local_spans": True
        }

    def test_local_spans_uses_batch_fallback(self, monkeypatch):
        monkeypatch.setenv("IDE_OTEL_BATCH_ON_STOP", "true")
        monkeypatch.delenv("IDE_OTEL_LOCAL_SPANS", raising=False)
        monkeypatch.delenv("IDE_OTEL_LOCAL_TRACE_SAVING", raising=False)
        assert otel_hook._local_spans_enabled() is True

    def test_main_enables_file_exporter_when_local_spans_enabled(self, monkeypatch):
        monkeypatch.setenv("IDE_OTEL_LOCAL_SPANS", "true")
        monkeypatch.setattr("sys.stdin", __import__("io").StringIO('{"hook_event_name":"Stop"}'))
        monkeypatch.setattr(otel_hook, "_configure_logging", lambda: None)
        monkeypatch.setattr(otel_hook, "_cleanup_state", lambda: None)
        monkeypatch.setattr(otel_hook, "_load_config", lambda: {})
        monkeypatch.setattr(otel_hook, "_init_tracing", lambda ide, **kwargs: True)
        monkeypatch.setattr(otel_hook, "_flush_stale_sessions", lambda tracer: None)
        monkeypatch.setattr(otel_hook, "_queue_standalone_observation", lambda *args: None)
        monkeypatch.setattr(otel_hook, "_drain_closed_session_observations", lambda *args: None)
        set_trace_delivery(monkeypatch, otel_hook, lambda **kw: None)
        mock_span_cm = mock.MagicMock()
        mock_span_cm.__enter__ = mock.MagicMock(return_value=mock_span_cm)
        mock_span_cm.__exit__ = mock.MagicMock(return_value=False)
        mock_tracer = mock.MagicMock()
        mock_tracer.start_as_current_span.return_value = mock_span_cm
        mock_trace = mock.MagicMock()
        mock_trace.get_tracer.return_value = mock_tracer
        monkeypatch.setattr(otel_hook, "trace", mock_trace)
        calls = []
        monkeypatch.setattr(
            otel_hook,
            "_enable_file_exporter",
            lambda path, expected_session_key=None, *, standalone_only=False:
                calls.append((path, expected_session_key, standalone_only)),
        )
        captured = []
        monkeypatch.setattr("builtins.print", lambda *a, **kw: captured.append(a[0] if a else ""))
        result = otel_hook.main()
        assert result == 0
        assert calls
        assert set(calls) == {(otel_hook._local_span_path(None), None, True)}

    def test_empty_input(self, monkeypatch):
        """Empty stdin should not crash."""
        monkeypatch.setattr("sys.stdin", __import__("io").StringIO(""))
        monkeypatch.setattr(otel_hook, "_init_tracing", lambda ide, **kwargs: False)
        monkeypatch.setattr(otel_hook, "_configure_logging", lambda: None)
        monkeypatch.setattr(otel_hook, "_cleanup_state", lambda: None)
        monkeypatch.setattr(otel_hook, "_load_config", lambda: {})

        captured = []
        monkeypatch.setattr("builtins.print", lambda s: captured.append(s))
        result = otel_hook.main()
        assert result == 0

    def test_malformed_json(self, monkeypatch):
        """Malformed JSON should not crash."""
        monkeypatch.setattr("sys.stdin", __import__("io").StringIO("{bad json"))
        monkeypatch.setattr(otel_hook, "_init_tracing", lambda ide, **kwargs: False)
        monkeypatch.setattr(otel_hook, "_configure_logging", lambda: None)
        monkeypatch.setattr(otel_hook, "_cleanup_state", lambda: None)
        monkeypatch.setattr(otel_hook, "_load_config", lambda: {})

        captured = []
        monkeypatch.setattr("builtins.print", lambda s: captured.append(s))
        result = otel_hook.main()
        assert result == 0

    def test_batch_buffered_event_skips_tracing_init(self, monkeypatch):
        monkeypatch.setenv("IDE_OTEL_BATCH_ON_STOP", "true")
        monkeypatch.setattr("sys.stdin", __import__("io").StringIO('{"hook_event_name":"preToolUse","session_id":"s1"}'))
        monkeypatch.setattr(otel_hook, "_configure_logging", lambda: None)
        monkeypatch.setattr(otel_hook, "_cleanup_state", lambda: None)
        monkeypatch.setattr(otel_hook, "_load_config", lambda: {})
        otel_hook._apply_config_env({})
        otel_hook._create_session_context("s1", {"session_id": "s1"}, "cursor")
        otel_hook._update_session_context("s1", lambda context: context.update(current_generation="g1"))
        appended = []
        monkeypatch.setattr(otel_hook.store, "append_batch", lambda key, evt, data: appended.append((key, evt)))
        called = {"init": 0}
        monkeypatch.setattr(otel_hook, "_init_tracing", lambda ide, **kwargs: called.__setitem__("init", called["init"] + 1) or True)
        captured = []
        monkeypatch.setattr("builtins.print", lambda s: captured.append(s))
        result = otel_hook.main()
        assert result == 0
        assert appended == [("g1", "PreToolUse")]
        assert called["init"] == 0


class TestFastJsonLoads:
    def test_fast_json_loads_orjson_path(self, monkeypatch):
        class FakeOrjson:
            @staticmethod
            def loads(raw):
                return {"x": 1} if raw == '{"x":1}' else {}

        monkeypatch.setattr(otel_hook, "_ORJSON", FakeOrjson)
        assert otel_hook._fast_json_loads('{"x":1}') == {"x": 1}


# ── Atomic write ──────────────────────────────────────────────────────────


class TestAtomicWrite:
    def test_writes_json_file(self, tmp_path):
        path = str(tmp_path / "test.json")
        otel_hook._atomic_write_json(path, {"key": "value"})
        with open(path) as f:
            assert json.load(f) == {"key": "value"}


# ── Duration formatting ──────────────────────────────────────────────────




# ── File-only TracerProvider mode ────────────────────────────────────────


class TestFileOnlyTracerProvider:
    def test_no_otlp_exporter_when_no_endpoint_and_local_spans(self, monkeypatch):
        """When no OTLP endpoint is set and local spans are enabled,
        _init_sdk_tracer_provider should create a bare provider without OTLP."""
        monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
        monkeypatch.setenv("IDE_OTEL_LOCAL_SPANS", "true")
        set_provider_calls = []
        monkeypatch.setattr(
            "opentelemetry.trace.set_tracer_provider",
            lambda p: set_provider_calls.append(p),
        )
        result = otel_hook._init_sdk_tracer_provider({}, False)
        assert result is True
        assert set_provider_calls == []
        provider = otel_hook.telemetry.tracer_provider
        assert provider is not None
        # No span processors should have been added (no OTLP exporter)
        assert len(provider._active_span_processor._span_processors) == 0
        provider.shutdown()

    def test_otlp_exporter_created_when_endpoint_set(self, monkeypatch):
        """When an OTLP endpoint is configured, the normal exporter path runs."""
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4318")
        monkeypatch.setenv("IDE_OTEL_LOCAL_SPANS", "true")
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_PROTOCOL", "http/protobuf")
        set_provider_calls = []
        monkeypatch.setattr(
            "opentelemetry.trace.set_tracer_provider",
            lambda p: set_provider_calls.append(p),
        )
        result = otel_hook._init_sdk_tracer_provider({}, False)
        assert result is True
        assert set_provider_calls == []
        provider = otel_hook.telemetry.tracer_provider
        assert provider is not None
        # At least one span processor should have been added (OTLP exporter)
        assert len(provider._active_span_processor._span_processors) >= 1
        provider.shutdown()


# ── Hook home resolution ──────────────────────────────────────────────────


class TestResolveHookHome:
    def test_explicit_env_var_takes_precedence(self, tmp_path, monkeypatch):
        """IDE_OTEL_HOOK_HOME overrides every other heuristic."""
        explicit = str(tmp_path / "my-hook-home")
        monkeypatch.setenv("IDE_OTEL_HOOK_HOME", explicit)
        result = bootstrap.resolve_hook_home(otel_hook.__file__)
        assert result == os.path.abspath(explicit)

    def test_explicit_env_var_resolves_to_abspath(self, monkeypatch):
        """Relative IDE_OTEL_HOOK_HOME values are converted to absolute paths."""
        monkeypatch.setenv("IDE_OTEL_HOOK_HOME", "relative/path")
        result = bootstrap.resolve_hook_home(otel_hook.__file__)
        assert os.path.isabs(result)

    def test_site_packages_returns_xdg_data_home(self, monkeypatch, tmp_path):
        """When __file__ lives inside a real site-packages dir, use XDG_DATA_HOME."""
        monkeypatch.delenv("IDE_OTEL_HOOK_HOME", raising=False)
        # Create a fake site-packages directory and put the module "inside" it.
        sp_dir = tmp_path / "lib" / "python3.x" / "site-packages"
        sp_dir.mkdir(parents=True)
        fake_file = str(sp_dir / "otel_hook.py")
        import sysconfig as _sysconfig
        monkeypatch.setattr(_sysconfig, "get_path", lambda name, *a, **kw: str(sp_dir) if name in ("purelib", "platlib") else None)
        xdg = str(tmp_path / "xdg-data")
        monkeypatch.setenv("XDG_DATA_HOME", xdg)
        result = bootstrap.resolve_hook_home(fake_file)
        assert result == os.path.join(xdg, "opentelemetry-hooks")

    def test_site_packages_defaults_to_dotlocal_share(self, monkeypatch, tmp_path):
        """When XDG_DATA_HOME is unset and running from site-packages, use ~/.local/share."""
        monkeypatch.delenv("IDE_OTEL_HOOK_HOME", raising=False)
        monkeypatch.delenv("XDG_DATA_HOME", raising=False)
        sp_dir = tmp_path / "lib" / "site-packages"
        sp_dir.mkdir(parents=True)
        fake_file = str(sp_dir / "otel_hook.py")
        import sysconfig as _sysconfig
        monkeypatch.setattr(_sysconfig, "get_path", lambda name, *a, **kw: str(sp_dir) if name in ("purelib", "platlib") else None)
        expected = os.path.join(os.path.expanduser("~"), ".local", "share", "opentelemetry-hooks")
        result = bootstrap.resolve_hook_home(fake_file)
        assert result == expected

    def test_non_installed_returns_script_directory(self, monkeypatch, tmp_path):
        """When not in site-packages (source checkout), return __file__'s directory."""
        monkeypatch.delenv("IDE_OTEL_HOOK_HOME", raising=False)
        script_dir = tmp_path / "hooks" / "opentelemetry-hook"
        script_dir.mkdir(parents=True)
        fake_file = str(script_dir / "otel_hook.py")
        import sysconfig as _sysconfig
        # Report a completely different directory as site-packages.
        other_sp = str(tmp_path / "other" / "site-packages")
        monkeypatch.setattr(_sysconfig, "get_path", lambda name, *a, **kw: other_sp if name in ("purelib", "platlib") else None)
        result = bootstrap.resolve_hook_home(fake_file)
        assert result == str(script_dir)


class TestBootstrapVenvSelection:
    def test_reuses_legacy_venv_only_when_python_abi_matches(self, tmp_path):
        legacy = tmp_path / ".venv"
        expected = Path(bootstrap.venv_site_packages_path(str(legacy)))
        expected.mkdir(parents=True)

        assert bootstrap.select_bootstrap_venv_dir(str(tmp_path)) == str(legacy)

    def test_uses_versioned_venv_when_legacy_python_abi_differs(self, tmp_path):
        incompatible = tmp_path / ".venv" / "lib" / "python9.9" / "site-packages"
        incompatible.mkdir(parents=True)

        selected = bootstrap.select_bootstrap_venv_dir(str(tmp_path))

        expected_suffix = f".venv-py{sys.version_info.major}.{sys.version_info.minor}"
        assert selected == str(tmp_path / expected_suffix)


class TestFindExampleConfig:
    def test_finds_file_next_to_module(self, monkeypatch, tmp_path):
        """When otel_config.example.json is next to __file__, it is returned."""
        example = tmp_path / "otel_config.example.json"
        example.write_text("{}")
        monkeypatch.setattr(otel_hook, "source_file", str(tmp_path / "otel_hook.py"))
        result = otel_hook._find_example_config()
        assert result == str(example)

    def test_finds_file_in_sys_prefix_share(self, monkeypatch, tmp_path):
        """Falls back to {sys.prefix}/share/opentelemetry-hooks/ when not beside __file__."""
        # Point __file__ to a directory that has NO example config beside it.
        monkeypatch.setattr(otel_hook, "source_file", str(tmp_path / "no_example" / "otel_hook.py"))
        share_dir = tmp_path / "share" / "opentelemetry-hooks"
        share_dir.mkdir(parents=True)
        example = share_dir / "otel_config.example.json"
        example.write_text("{}")
        monkeypatch.setattr(sys, "prefix", str(tmp_path))
        monkeypatch.setattr(sys, "exec_prefix", str(tmp_path))
        result = otel_hook._find_example_config()
        assert result == str(example)

    def test_returns_empty_when_not_found(self, monkeypatch, tmp_path):
        """Returns '' when the example config cannot be located anywhere."""
        monkeypatch.setattr(otel_hook, "source_file", str(tmp_path / "no_example" / "otel_hook.py"))
        monkeypatch.setattr(sys, "prefix", str(tmp_path / "fake_prefix"))
        monkeypatch.setattr(sys, "exec_prefix", str(tmp_path / "fake_exec_prefix"))
        result = otel_hook._find_example_config()
        assert result == ""


class TestLoadConfigWithFindExampleConfig:
    def test_copies_example_and_creates_dirs_when_missing(self, monkeypatch, tmp_path):
        """_load_config copies example config when the target config is absent."""
        example = tmp_path / "otel_config.example.json"
        example.write_text(json.dumps({"OTEL_SERVICE_NAME": "example-svc"}))
        config_path = tmp_path / "subdir" / "otel_config.json"

        monkeypatch.setattr(otel_hook, "_HOOK_DIR", str(config_path.parent))
        monkeypatch.setattr(otel_hook, "_find_example_config", lambda: str(example))
        monkeypatch.setattr(otel_hook, "_load_mdm_config", lambda: {})
        monkeypatch.delenv("IDE_OTEL_CONFIG", raising=False)

        result = otel_hook._load_config()
        assert result.get("OTEL_SERVICE_NAME") == "example-svc"
        assert config_path.exists()

    def test_missing_example_returns_empty_config(self, monkeypatch, tmp_path):
        """When no example config can be found, _load_config returns {}."""
        config_path = tmp_path / "otel_config.json"

        monkeypatch.setattr(otel_hook, "_HOOK_DIR", str(config_path.parent))
        monkeypatch.setattr(otel_hook, "_find_example_config", lambda: "")
        monkeypatch.setattr(otel_hook, "_load_mdm_config", lambda: {})
        monkeypatch.delenv("IDE_OTEL_CONFIG", raising=False)

        result = otel_hook._load_config()
        assert result == {}


# ── OS / host detection ──────────────────────────────────────────────────


class TestGetOsInfo:
    def test_returns_all_keys(self):
        identity._OS_INFO = None  # reset cache
        info = identity._get_os_info()
        assert "os.type" in info
        assert "os.name" in info
        assert "os.version" in info
        assert "host.arch" in info

    def test_os_type_is_lowercase(self):
        identity._OS_INFO = None
        info = identity._get_os_info()
        assert info["os.type"] == info["os.type"].lower()

    def test_cached_after_first_call(self):
        identity._OS_INFO = None
        first = identity._get_os_info()
        second = identity._get_os_info()
        assert first is second

    def test_darwin_shows_macos(self):
        identity._OS_INFO = None
        with mock.patch("otel_hooks.identity.platform") as mp:
            mp.system.return_value = "Darwin"
            mp.release.return_value = "25.3.0"
            mp.machine.return_value = "arm64"
            info = identity._get_os_info()
            assert info["os.type"] == "darwin"
            assert info["os.name"] == "macOS"
        identity._OS_INFO = None  # reset


# ── Client version detection ─────────────────────────────────────────────


class TestDetectClientVersion:
    def test_from_payload(self):
        assert identity._detect_client_version({"client_version": "1.2.3"}, "claude") == "1.2.3"

    def test_from_ide_version_alias(self):
        assert identity._detect_client_version({"ide_version": "0.9.0"}, "cursor") == "0.9.0"

    def test_from_claude_env(self, monkeypatch):
        monkeypatch.setenv("CLAUDE_CODE_VERSION", "1.0.42")
        assert identity._detect_client_version({}, "claude") == "1.0.42"

    def test_from_cursor_env(self, monkeypatch):
        monkeypatch.setenv("CURSOR_VERSION", "0.45.0")
        assert identity._detect_client_version({}, "cursor") == "0.45.0"

    def test_from_generic_env(self, monkeypatch):
        monkeypatch.setenv("IDE_OTEL_CLIENT_VERSION", "2.0.0")
        assert identity._detect_client_version({}, "opencode") == "2.0.0"

    def test_payload_takes_precedence_over_env(self, monkeypatch):
        monkeypatch.setenv("CLAUDE_CODE_VERSION", "1.0.42")
        assert identity._detect_client_version({"client_version": "2.0.0"}, "claude") == "2.0.0"

    def test_returns_none_when_unavailable(self, monkeypatch):
        monkeypatch.delenv("CLAUDE_CODE_VERSION", raising=False)
        monkeypatch.delenv("IDE_OTEL_CLIENT_VERSION", raising=False)
        assert identity._detect_client_version({}, "claude") is None

    def test_codex_from_env(self, monkeypatch):
        monkeypatch.setenv("CODEX_VERSION", "1.5.0")
        monkeypatch.setattr(identity, "_CODEX_VERSION_DETECTED", False)
        monkeypatch.setattr(identity, "_CODEX_VERSION_CACHE", None)
        assert identity._detect_client_version({}, "codex") == "1.5.0"

    def test_codex_subprocess_cached(self, monkeypatch):
        """codex --version subprocess must only be called once per process."""
        monkeypatch.delenv("CODEX_VERSION", raising=False)
        monkeypatch.delenv("IDE_OTEL_CLIENT_VERSION", raising=False)
        monkeypatch.setattr(identity, "_CODEX_VERSION_DETECTED", False)
        monkeypatch.setattr(identity, "_CODEX_VERSION_CACHE", None)
        call_count = []

        import subprocess as _sp
        real_run = _sp.run

        def fake_run(args, **kwargs):
            if args == ["codex", "--version"]:
                call_count.append(1)
                class R:
                    returncode = 0
                    stdout = "2.0.0\n"
                return R()
            return real_run(args, **kwargs)

        monkeypatch.setattr(_sp, "run", fake_run)
        assert identity._detect_client_version({}, "codex") == "2.0.0"
        assert identity._detect_client_version({}, "codex") == "2.0.0"
        assert len(call_count) == 1, "subprocess must only be invoked once"


class _FakeSpan:
    """Minimal span stub for testing attribute helpers."""
    def __init__(self):
        self.attrs = {}

    def set_attribute(self, key, value):
        self.attrs[key] = value


class TestToolPayloadAttributes:
    def test_large_response_is_bounded_before_buffering(self, monkeypatch):
        monkeypatch.setenv("IDE_OTEL_TEXT_MAX_CHARS", "64")
        monkeypatch.setattr(otel_hook, "_CAPTURE_POLICY", otel_hook.CapturePolicy(mode="full"))
        original = {"output": "x" * 10_000}
        event = otel_hook._event_adapter_for("codex").normalize(
            "PostToolUse",
            None,
            {
                "hook_event_name": "PostToolUse",
                "session_id": "bounded-response",
                "tool_name": "mcp__reflect__reflect_context",
                "toolResponse": original,
            },
        )
        data = event.to_lifecycle_data()

        original_text = otel_hook._stringify(original)
        assert data["tool_response"] == original_text[:64]
        assert data["tool_response_length"] == len(original_text)
        assert data["tool_response_sha256"] == hashlib.sha256(original_text.encode()).hexdigest()
        assert data["tool_response_truncated"] is True
        assert "toolResponse" not in data

        span = _FakeSpan()
        enrichment._set_tool_payload_attributes(span, "PostToolUse", data)
        assert span.attrs["o11y.client.tool.response.length"] == len(original_text)
        assert span.attrs["o11y.client.tool.response.sha256"] == hashlib.sha256(
            original_text.encode()
        ).hexdigest()

    def test_default_emits_digest_not_content(self, monkeypatch):
        monkeypatch.delenv("IDE_OTEL_CAPTURE_TOOL_INPUT_CONTENT", raising=False)
        span = _FakeSpan()
        data = {"tool_input": {"command": "ls", "path": "/tmp"}, "tool_response": {"output": "file.txt"}}
        enrichment._set_tool_payload_attributes(span, "PreToolUse", data)
        # This helper receives fields already permitted by capture policy.
        assert span.attrs.get("o11y.client.command") == "ls"
        # content should NOT be flattened by default
        assert "o11y.client.tool.input.command" not in span.attrs
        assert "o11y.client.tool.response.output" not in span.attrs
        # length + digest should be present
        assert "o11y.client.tool.input.length" in span.attrs
        assert "o11y.client.tool.input.sha256" in span.attrs
        assert "o11y.client.tool.response.length" in span.attrs
        assert "o11y.client.tool.response.sha256" in span.attrs


    def test_permission_request_handled(self, monkeypatch):
        monkeypatch.delenv("IDE_OTEL_CAPTURE_TOOL_INPUT_CONTENT", raising=False)
        span = _FakeSpan()
        data = {"tool_input": {"description": "need access"}}
        enrichment._set_tool_payload_attributes(span, "PermissionRequest", data)
        assert span.attrs.get("o11y.client.approval.description") == "need access"

    def test_non_dict_response_does_not_emit_text_when_evidence_present(self, monkeypatch):
        monkeypatch.setenv("IDE_OTEL_CAPTURE_TEXT", "1")
        span = _FakeSpan()
        data = {
            "tool_response": "sensitive response",
            "tool_response_length": 18,
            "tool_response_sha256": "abc123",
        }
        enrichment._set_tool_payload_attributes(span, "PostToolUse", data)
        assert "o11y.client.tool_response.text" not in span.attrs
        assert span.attrs["o11y.client.tool.response.length"] == 18
        assert span.attrs["o11y.client.tool.response.sha256"] == "abc123"



class TestEventEnrichmentAttributes:
    def test_user_identity_capture_is_opt_in(self, monkeypatch):
        monkeypatch.delenv("IDE_OTEL_CAPTURE_USER_IDENTITY", raising=False)
        attrs = enrichment._collect_event_enrichment_attributes({
            "user_id": "user-1",
            "user_email": "user@example.com",
        })
        assert "user.id" not in attrs
        assert "user.email" not in attrs

    def test_collects_user_and_governance_attributes(self, monkeypatch):
        monkeypatch.setenv("IDE_OTEL_CAPTURE_USER_IDENTITY", "1")
        attrs = enrichment._collect_event_enrichment_attributes({
            "user": {"id": "user-1", "email": "user@example.com"},
            "permission_mode": "acceptEdits",
            "permission_decision": "approved",
            "approval_policy": "manual",
            "approval_required": True,
            "sandbox_mode": "workspace-write",
            "sandbox_policy": "strict",
            "tool_choice": "required",
            "tool_decision": "auto",
        }, capture_policy=otel_hook.CapturePolicy(user_identity=True))
        assert attrs["user.id"] == "user-1"
        assert attrs["user.email"] == "user@example.com"
        assert attrs["o11y.client.permission_mode"] == "acceptEdits"
        assert attrs["o11y.client.approval.decision"] == "approved"
        assert attrs["o11y.client.approval.policy"] == "manual"
        assert attrs["o11y.client.approval.required"] is True
        assert attrs["o11y.client.sandbox.mode"] == "workspace-write"
        assert attrs["o11y.client.sandbox.policy"] == "strict"
        assert attrs["o11y.client.tool_choice"] == "required"
        assert attrs["o11y.client.tool_decision"] == "auto"

    def test_nested_user_id_wins_over_top_level_object_id(self, monkeypatch):
        monkeypatch.setenv("IDE_OTEL_CAPTURE_USER_IDENTITY", "1")
        attrs = enrichment._collect_event_enrichment_attributes({
            "id": "response-123",
            "user": {"id": "user-1", "email": "user@example.com"},
        }, capture_policy=otel_hook.CapturePolicy(user_identity=True))
        assert attrs["user.id"] == "user-1"
        assert attrs["user.email"] == "user@example.com"

    def test_spans_include_enrichment_attributes(self, monkeypatch):
        monkeypatch.setenv("IDE_OTEL_CAPTURE_USER_IDENTITY", "1")
        span = _FakeSpan()
        enrichment._apply_enrichment_attributes(
            span,
            {
                "tool_name": "bash",
                "user_id": "user-1",
                "permission_mode": "acceptEdits",
                "sandbox_mode": "workspace-write",
            },
            session_ctx={"vcs.repository.name": "opentelemetry-hooks"},
         capture_policy=otel_hook.CapturePolicy(user_identity=True))
        assert span.attrs["user.id"] == "user-1"
        assert span.attrs["o11y.client.permission_mode"] == "acceptEdits"
        assert span.attrs["o11y.client.sandbox.mode"] == "workspace-write"
        assert span.attrs["vcs.repository.name"] == "opentelemetry-hooks"


# ── New IDE name aliases ─────────────────────────────────────────────────


class TestNewIdeAliases:
    def test_windsurf(self):
        assert identity._normalize_ide_name("windsurf") == "windsurf"
        assert identity._normalize_ide_name("Windsurf IDE") == "windsurf"

    def test_vscode(self):
        assert identity._normalize_ide_name("vscode") == "vscode"
        assert identity._normalize_ide_name("Visual Studio Code") == "vscode"

    def test_zed(self):
        assert identity._normalize_ide_name("zed") == "zed"
        assert identity._normalize_ide_name("Zed Editor") == "zed"

    def test_claude_cli_alias(self):
        assert identity._normalize_ide_name("Claude CLI") == "claude"


# ── Exporter deduplication guards ────────────────────────────────────────────


class TestEnableFileExporterIdempotency:
    """_enable_file_exporter must attach the processor only once per path."""

    def test_first_call_registers_and_subsequent_calls_skip(self, monkeypatch, tmp_path):
        path = str(tmp_path / "spans.jsonl")
        monkeypatch.setattr(otel_hook, "_FILE_EXPORTER_PATHS", set())

        try:
            from opentelemetry.sdk.trace import TracerProvider
        except ImportError:
            pytest.skip("opentelemetry SDK not available")

        mock_provider = mock.MagicMock(spec=TracerProvider)
        monkeypatch.setattr(otel_hook.telemetry, "tracer_provider", mock_provider)

        otel_hook._enable_file_exporter(path)
        otel_hook._enable_file_exporter(path)
        otel_hook._enable_file_exporter(path)

        assert mock_provider.add_span_processor.call_count == 1
        assert path in otel_hook._FILE_EXPORTER_PATHS

    def test_different_paths_each_get_one_exporter(self, monkeypatch, tmp_path):
        path_a = str(tmp_path / "a.jsonl")
        path_b = str(tmp_path / "b.jsonl")
        monkeypatch.setattr(otel_hook, "_FILE_EXPORTER_PATHS", set())

        try:
            from opentelemetry.sdk.trace import TracerProvider
        except ImportError:
            pytest.skip("opentelemetry SDK not available")

        mock_provider = mock.MagicMock(spec=TracerProvider)
        monkeypatch.setattr(otel_hook.telemetry, "tracer_provider", mock_provider)

        otel_hook._enable_file_exporter(path_a)
        otel_hook._enable_file_exporter(path_a)
        otel_hook._enable_file_exporter(path_b)
        otel_hook._enable_file_exporter(path_b)

        assert mock_provider.add_span_processor.call_count == 2
        assert path_a in otel_hook._FILE_EXPORTER_PATHS
        assert path_b in otel_hook._FILE_EXPORTER_PATHS


class TestEnableConsoleExporterIdempotency:
    """_enable_console_exporter must attach the processor only once."""

    def test_first_call_registers_and_subsequent_calls_skip(self, monkeypatch):
        monkeypatch.setattr(otel_hook, "_CONSOLE_EXPORTER_REGISTERED", False)

        try:
            from opentelemetry.sdk.trace import TracerProvider
        except ImportError:
            pytest.skip("opentelemetry SDK not available")

        mock_provider = mock.MagicMock(spec=TracerProvider)
        monkeypatch.setattr(otel_hook.telemetry, "tracer_provider", mock_provider)

        otel_hook._enable_console_exporter()
        otel_hook._enable_console_exporter()
        otel_hook._enable_console_exporter()

        assert mock_provider.add_span_processor.call_count == 1
        assert otel_hook._CONSOLE_EXPORTER_REGISTERED is True


class TestModelAttributionFallback:
    """Tests for the model attribution fallback chain in _apply_genai_semconv.

    Priority: data["model"] → session_ctx["last_known_model"] → batch_model → env vars.
    """

    @staticmethod
    def _attrs(span):
        return {
            args[0]: args[1]
            for args, _kwargs in (call for call in span.set_attribute.call_args_list)
        }

    def test_model_from_data_field(self):
        """Model is taken directly from the event data when present."""
        span = mock.MagicMock()
        enrichment._apply_genai_semconv(span, "SubagentStop", {"model": "claude-3-7-sonnet"}, "claude", capture_policy=otel_hook._CAPTURE_POLICY, configured_model=otel_hook.models.configured_model)
        attrs = self._attrs(span)
        assert attrs.get("gen_ai.request.model") == "claude-3-7-sonnet"

    def test_model_falls_back_to_last_known_model(self):
        """When event data has no model, fall back to session_ctx['last_known_model']."""
        span = mock.MagicMock()
        session_ctx = {"last_known_model": "claude-3-5-haiku"}
        enrichment._apply_genai_semconv(span, "SubagentStop", {}, "claude", session_ctx=session_ctx, capture_policy=otel_hook._CAPTURE_POLICY, configured_model=otel_hook.models.configured_model)
        attrs = self._attrs(span)
        assert attrs.get("gen_ai.request.model") == "claude-3-5-haiku"

    def test_model_falls_back_to_batch_model(self):
        """When neither data nor session_ctx has a model, fall back to batch_model."""
        span = mock.MagicMock()
        enrichment._apply_genai_semconv(span, "SubagentStop", {}, "claude",
                                       session_ctx={}, batch_model="claude-opus-4", capture_policy=otel_hook._CAPTURE_POLICY, configured_model=otel_hook.models.configured_model)
        attrs = self._attrs(span)
        assert attrs.get("gen_ai.request.model") == "claude-opus-4"

    def test_model_falls_back_to_claude_env(self, monkeypatch):
        """When all other sources are absent, fall back to CLAUDE_MODEL env var."""
        monkeypatch.setenv("CLAUDE_MODEL", "claude-3-haiku-20240307")
        monkeypatch.delenv("ANTHROPIC_MODEL", raising=False)
        span = mock.MagicMock()
        enrichment._apply_genai_semconv(span, "SubagentStop", {}, "claude", session_ctx={}, capture_policy=otel_hook._CAPTURE_POLICY, configured_model=otel_hook.models.configured_model)
        attrs = self._attrs(span)
        assert attrs.get("gen_ai.request.model") == "claude-3-haiku-20240307"

    def test_model_falls_back_to_anthropic_env(self, monkeypatch):
        """When CLAUDE_MODEL is absent, fall back to ANTHROPIC_MODEL env var."""
        monkeypatch.delenv("CLAUDE_MODEL", raising=False)
        monkeypatch.setenv("ANTHROPIC_MODEL", "claude-3-sonnet-20240229")
        span = mock.MagicMock()
        enrichment._apply_genai_semconv(span, "SubagentStop", {}, "claude", session_ctx={}, capture_policy=otel_hook._CAPTURE_POLICY, configured_model=otel_hook.models.configured_model)
        attrs = self._attrs(span)
        assert attrs.get("gen_ai.request.model") == "claude-3-sonnet-20240229"

    def test_data_model_overrides_session_ctx(self):
        """Model in data takes precedence over session_ctx['last_known_model']."""
        span = mock.MagicMock()
        session_ctx = {"last_known_model": "old-model"}
        enrichment._apply_genai_semconv(span, "SubagentStop", {"model": "new-model"}, "claude",
                                       session_ctx=session_ctx, capture_policy=otel_hook._CAPTURE_POLICY, configured_model=otel_hook.models.configured_model)
        attrs = self._attrs(span)
        assert attrs.get("gen_ai.request.model") == "new-model"

    def test_session_ctx_overrides_batch_model(self):
        """session_ctx['last_known_model'] takes precedence over batch_model."""
        span = mock.MagicMock()
        session_ctx = {"last_known_model": "session-model"}
        enrichment._apply_genai_semconv(span, "SubagentStop", {}, "claude",
                                       session_ctx=session_ctx, batch_model="batch-model", capture_policy=otel_hook._CAPTURE_POLICY, configured_model=otel_hook.models.configured_model)
        attrs = self._attrs(span)
        assert attrs.get("gen_ai.request.model") == "session-model"

    def test_no_model_attribute_when_all_sources_absent(self, monkeypatch):
        """When all fallback sources are absent, gen_ai.request.model must not be set."""
        monkeypatch.delenv("CLAUDE_MODEL", raising=False)
        monkeypatch.delenv("ANTHROPIC_MODEL", raising=False)
        span = mock.MagicMock()
        enrichment._apply_genai_semconv(span, "SubagentStop", {}, "claude", session_ctx={}, capture_policy=otel_hook._CAPTURE_POLICY, configured_model=otel_hook.models.configured_model)
        attrs = self._attrs(span)
        assert "gen_ai.request.model" not in attrs

    def test_claude_event_without_model_uses_last_known(self):
        """Simulates a Claude payload (no model in event) resolved via last_known_model."""
        span = mock.MagicMock()
        # Simulate a SessionEnd payload that has no model field
        session_ctx = {
            "session_id": "sess-abc",
            "last_known_model": "claude-3-7-sonnet-20250219",
        }
        enrichment._apply_genai_semconv(
            span,
            "SessionEnd",
            {"session_id": "sess-abc", "duration_ms": 5000},
             "claude",
            session_ctx=session_ctx,
            capture_policy=otel_hook._CAPTURE_POLICY,
         configured_model=otel_hook.models.configured_model)
        attrs = self._attrs(span)
        assert attrs.get("gen_ai.request.model") == "claude-3-7-sonnet-20250219"


# ---------------------------------------------------------------------------
# setup_opencode
# ---------------------------------------------------------------------------

class TestSetupOpencode:
    """Tests for setup_opencode() — installs the TypeScript plugin file."""

    def _plugin_source(self):
        """Return the path to the real plugin/opencode.ts source file."""
        return os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "plugin", hook_cli._OPENCODE_PLUGIN_SOURCE_FILENAME,
        )

    def test_global_install_creates_plugin_file(self, tmp_path, monkeypatch):
        config_dir = tmp_path / ".config" / "opencode" / "plugins"
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setattr(hook_cli, "_find_opencode_plugin_source", self._plugin_source)
        hook_cli.setup_opencode(global_=True)
        dest = config_dir / "otel-hook.ts"
        assert dest.is_file()
        assert dest.read_text() == Path(self._plugin_source()).read_text()

    def test_project_install_creates_plugin_in_opencode_dir(self, tmp_path, monkeypatch):
        # Set up a fake git repo root
        (tmp_path / ".git").mkdir()
        plugins_dir = tmp_path / ".opencode" / "plugins"
        monkeypatch.setattr(hook_cli, "_find_opencode_plugin_source", self._plugin_source)
        hook_cli.setup_opencode(global_=False, cwd=str(tmp_path))
        dest = plugins_dir / "otel-hook.ts"
        assert dest.is_file()

    def test_idempotent_when_content_matches(self, tmp_path, monkeypatch, capsys):
        config_dir = tmp_path / ".config" / "opencode" / "plugins"
        config_dir.mkdir(parents=True)
        src = self._plugin_source()
        dest = config_dir / "otel-hook.ts"
        import shutil as _shutil
        _shutil.copy2(src, dest)
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setattr(hook_cli, "_find_opencode_plugin_source", lambda: src)
        hook_cli.setup_opencode(global_=True)
        captured = capsys.readouterr()
        assert "Already up to date" in captured.out

    def test_updates_when_content_differs(self, tmp_path, monkeypatch, capsys):
        config_dir = tmp_path / ".config" / "opencode" / "plugins"
        config_dir.mkdir(parents=True)
        dest = config_dir / "otel-hook.ts"
        dest.write_text("// old content")
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setattr(hook_cli, "_find_opencode_plugin_source", self._plugin_source)
        hook_cli.setup_opencode(global_=True)
        assert dest.read_text() == Path(self._plugin_source()).read_text()
        captured = capsys.readouterr()
        assert "Updated" in captured.out

    def test_raises_when_source_not_found(self, monkeypatch):
        monkeypatch.setattr(hook_cli, "_find_opencode_plugin_source", lambda: None)
        import click
        with pytest.raises(click.ClickException, match="plugin/opencode.ts"):
            hook_cli.setup_opencode(global_=True)

    def test_detect_available_agents_includes_opencode_when_config_exists(self, tmp_path, monkeypatch):
        config_dir = tmp_path / ".config" / "opencode"
        config_dir.mkdir(parents=True)
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setattr(hook_cli.shutil, "which", lambda cmd: None)
        found = hook_cli._detect_available_agents()
        assert "opencode" in found

    def test_detect_available_agents_includes_opencode_when_binary_exists(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setattr(hook_cli.shutil, "which", lambda cmd: "/usr/local/bin/opencode" if cmd == "opencode" else None)
        found = hook_cli._detect_available_agents()
        assert "opencode" in found

    def test_setup_agent_dispatches_to_opencode(self, tmp_path, monkeypatch):
        called = []
        monkeypatch.setattr(hook_cli, "setup_opencode", lambda global_, cwd: called.append((global_, cwd)))
        hook_cli.setup_agent("opencode", global_=True, cwd="/tmp")
        assert called == [(True, "/tmp")]


# ---------------------------------------------------------------------------
# setup_codex
# ---------------------------------------------------------------------------

class TestSetupCodex:
    def test_project_install_creates_hooks_and_config(self, tmp_path, monkeypatch):
        (tmp_path / ".git").mkdir()
        monkeypatch.setattr(hook_cli, "_resolve_hook_cmd", lambda: "otel-hook")
        hook_cli.setup_codex(global_=False, cwd=str(tmp_path))
        hooks_path = tmp_path / ".codex" / "hooks.json"
        config_path = tmp_path / ".codex" / "config.toml"
        assert hooks_path.is_file()
        assert config_path.is_file()
        doc = json.loads(hooks_path.read_text())
        assert set(hook_cli._CODEX_EVENTS).issubset(doc["hooks"])
        hook = doc["hooks"]["PostToolUse"][0]["hooks"][0]
        assert hook["command"] == "otel-hook --codex"
        assert "env" not in hook
        text = config_path.read_text()
        assert "hooks = true" in text
        assert "codex_hooks" not in text

    def test_global_install_uses_home(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setattr(hook_cli, "_resolve_hook_cmd", lambda: "otel-hook")
        hook_cli.setup_codex(global_=True)
        assert (tmp_path / ".codex" / "hooks.json").is_file()

    def test_detect_available_agents_includes_codex_when_config_exists(self, tmp_path, monkeypatch):
        (tmp_path / ".codex").mkdir()
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setattr(hook_cli.shutil, "which", lambda cmd: None)
        found = hook_cli._detect_available_agents()
        assert "codex" in found

    def test_setup_agent_dispatches_to_codex(self, monkeypatch):
        called = []
        monkeypatch.setattr(hook_cli, "setup_codex", lambda global_, cwd: called.append((global_, cwd)))
        hook_cli.setup_agent("codex", global_=False, cwd="/tmp/project")
        assert called == [(False, "/tmp/project")]
