"""Diagnostic snapshots retain useful facts without carrying exporter credentials."""

import json

import pytest

from otel_hooks.capture import CapturePolicy
from otel_hooks.runtime.context import RuntimePaths, RuntimeSettings


def settings_and_paths(tmp_path, **environment):
    settings = RuntimeSettings(environment)
    paths = RuntimePaths.resolve(__file__, {"IDE_OTEL_HOOK_HOME": str(tmp_path)})
    return settings, paths


def test_snapshot_sanitizes_exporter_and_delivery_failures(tmp_path):
    from otel_hooks.runtime.diagnostics import build_snapshot

    settings, paths = settings_and_paths(
        tmp_path,
        OTEL_EXPORTER_OTLP_ENDPOINT="https://user:private-value@collector.example:4318/traces?token=private-value",
        OTEL_EXPORTER_OTLP_PROTOCOL="http/protobuf",
        OTEL_EXPORTER_OTLP_HEADERS="Authorization=private-value",
    )
    settings = RuntimeSettings(settings.environment, capture_policy=CapturePolicy(logs_enabled=True))
    health = {
        "signals": {
            "traces": {"last_success_at_ns": 10},
            "logs": {
                "last_failure_at_ns": 20,
                "endpoint": "https://user:private-value@collector.example:4318/logs?token=private-value",
                "last_error": {
                    "type": "ConnectionError",
                    "message": "private-value",
                    "message_length": 13,
                    "message_sha256": "a" * 64,
                    "extra": "private-value",
                },
            },
            "private-value": {"last_failure_at_ns": 30},
        }
    }
    result = build_snapshot(settings, paths, detected_agent="claude", now=100, delivery_health=health)
    assert result.exporter == {
        "status": "failing_recent",
        "protocol": "http/protobuf",
        "endpoint": "https://collector.example:4318",
        "logs_enabled": True,
        "headers_present": True,
    }
    assert result.recent_delivery_failures == (
        {
            "signal": "logs",
            "at_ns": 20,
            "endpoint": "https://collector.example:4318",
            "error": {
                "type": "ConnectionError",
                "message_length": 13,
                "message_sha256": "a" * 64,
            },
        },
    )
    assert "private-value" not in json.dumps(result.to_dict())


@pytest.mark.parametrize("logs_enabled,expected", [(False, "healthy_recent"), (True, "failing_recent")])
def test_disabled_log_failure_does_not_degrade_trace_exporter(tmp_path, logs_enabled, expected):
    from otel_hooks.runtime.diagnostics import build_snapshot

    settings, paths = settings_and_paths(tmp_path, OTEL_EXPORTER_OTLP_ENDPOINT="http://collector.example")
    settings = RuntimeSettings(settings.environment, capture_policy=CapturePolicy(logs_enabled=logs_enabled))
    value = build_snapshot(
        settings,
        paths,
        detected_agent="cursor",
        now=100,
        delivery_health={
            "signals": {
                "traces": {"last_success_at_ns": 50},
                "logs": {"last_failure_at_ns": 60},
            }
        },
    )
    assert value.exporter["status"] == expected


def test_snapshot_uses_resolved_policy_and_counts_only_pending_records(tmp_path):
    from otel_hooks.runtime.diagnostics import build_snapshot

    policy = CapturePolicy(mode="selected_content", mask=True, user_identity=True)
    settings = RuntimeSettings(
        {"IDE_OTEL_BATCH_ON_STOP": "true"},
        capture_policy=policy,
        policy_sources={"managed": True, "unrecognized": "private-value"},
    )
    _, paths = settings_and_paths(tmp_path)
    for directory in (paths.session_dir, paths.batch_dir, paths.lock_dir):
        from pathlib import Path

        Path(directory).mkdir(parents=True, exist_ok=True)
    from pathlib import Path

    (Path(paths.session_dir) / "s.json").write_text("{}")
    (Path(paths.batch_dir) / "g.jsonl").write_text("{}\n")
    (Path(paths.batch_dir) / "g.identity.json").write_text("{}")
    (Path(paths.lock_dir) / "s.lock").touch()
    result = build_snapshot(settings, paths, detected_agent="codex", now=10**12)
    assert result.state["sessions"] == 1
    assert result.state["batches"] == 1
    assert result.state["locks"] == 1
    assert result.state["oldest_pending_age_seconds"] > 0
    assert result.privacy == {
        "capture_mode": "selected_content",
        "hook_log_body": "disabled",
        "conversation_content": True,
        "tool_input_content": True,
        "user_identity": True,
        "masking": True,
    }
    assert result.exporter["status"] == "local_only"
    assert result.policy_sources == {"managed": True}


def test_snapshot_builder_does_not_read_process_configuration(tmp_path, monkeypatch):
    from otel_hooks.runtime.diagnostics import build_snapshot

    settings, paths = settings_and_paths(tmp_path)

    def forbidden(*_args, **_kwargs):
        raise AssertionError("snapshot builder read process configuration")

    monkeypatch.setattr("os.getenv", forbidden)
    result = build_snapshot(settings, paths, detected_agent="cursor", now=100)
    assert result.exporter["status"] == "disabled"
    assert result.exporter["headers_present"] is False
