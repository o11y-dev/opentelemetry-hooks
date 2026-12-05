"""CLI runtime execution uses invocation values and sanitized diagnostic facts."""

import json

from click.testing import CliRunner
import pytest

from otel_hooks import cli as hook_cli
from otel_hooks.runtime.context import HookInvocation, RuntimeSnapshot


@pytest.fixture(autouse=True)
def no_external_managed_registration(monkeypatch):
    from otel_hooks import managed

    monkeypatch.setattr(managed, "active", lambda *_args, **_kwargs: False)


def snapshot(*, exporter_status="configured_unknown", writable=True):
    return RuntimeSnapshot(
        {"name": "opentelemetry-hooks", "version": "fixture", "executable": None},
        {
            "capture_mode": "metadata_only",
            "hook_log_body": "disabled",
            "conversation_content": False,
            "tool_input_content": False,
            "user_identity": False,
            "masking": False,
        },
        {
            "status": exporter_status,
            "protocol": "grpc",
            "endpoint": "https://collector.example",
            "logs_enabled": False,
            "headers_present": False,
        },
        {
            "sessions": 0,
            "batches": 0,
            "callbacks": 0,
            "locks": 0,
            "oldest_pending_age_seconds": 0,
            "state_directory_writable": writable,
        },
        {},
        "claude",
    )


class RuntimeFake:
    __slots__ = ("runs", "inspections", "snapshot")

    def __init__(self, value=None):
        self.runs, self.inspections = [], []
        self.snapshot = value or snapshot()

    def run(self, invocation):
        self.runs.append(invocation)
        return 0

    def diagnostics(self, invocation):
        self.inspections.append(invocation)
        return self.snapshot


def test_runtime_receives_immutable_options_without_cross_invocation_leakage():
    runtime = RuntimeFake()
    runner = CliRunner()
    first = runner.invoke(hook_cli.cli, ["--copilot", "--event", "preToolUse", "--managed"], obj=runtime, input="{}")
    second = runner.invoke(hook_cli.cli, [], obj=runtime, input="{}")
    assert first.exit_code == second.exit_code == 0
    assert runtime.runs == [HookInvocation("copilot", "preToolUse", "machine"), HookInvocation()]


def test_runtime_factory_is_lazy_and_resolved_once_for_hook_execution():
    runtime, calls = RuntimeFake(), []

    def factory():
        calls.append(True)
        return runtime

    result = CliRunner().invoke(hook_cli.cli, ["--claude", "--registration-scope", "user"], obj=factory, input="{}")
    assert result.exit_code == 0, result.output
    assert calls == [True]
    assert runtime.runs == [HookInvocation("claude", None, "user")]


def test_callable_runtime_instance_is_not_mistaken_for_factory():
    class CallableRuntime(RuntimeFake):
        def __call__(self):
            raise AssertionError("runtime instance was called as a factory")

    runtime = CallableRuntime()
    result = CliRunner().invoke(hook_cli.cli, ["--cursor"], obj=runtime, input="{}")
    assert result.exit_code == 0, result.output
    assert runtime.runs == [HookInvocation(source="cursor")]


@pytest.mark.parametrize("command", ["help", "setup", "diagnose", "uninstall"])
def test_management_commands_do_not_resolve_runtime_factory(tmp_path, monkeypatch, command):
    monkeypatch.setattr(hook_cli, "_find_repo_root", lambda _: str(tmp_path))

    def forbidden_factory():
        raise AssertionError("management command resolved runtime")

    args = ["--help"] if command == "help" else [command, "--agent", "cursor", "--no-global", "--cwd", str(tmp_path)]
    result = CliRunner().invoke(hook_cli.cli, args, obj=forbidden_factory)
    assert result.exit_code == 0, result.output


def test_doctor_consumes_snapshot_and_invocation_without_environment_translation(tmp_path, monkeypatch):
    runtime = RuntimeFake()
    monkeypatch.setattr(hook_cli, "_find_repo_root", lambda _: str(tmp_path))
    monkeypatch.setenv("IDE_OTEL_ENABLE_LOGS", "true")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "https://user:private@wrong.example?token=private")
    monkeypatch.setenv("IDE_OTEL_MASK_PROMPTS", "true")
    path = tmp_path / ".claude" / "settings.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"hooks": {"SessionStart": [{"hooks": [{"command": "otel-hook --claude"}]}]}}))
    result = CliRunner().invoke(
        hook_cli.cli,
        [
            "--codex",
            "doctor",
            "--agent",
            "claude",
            "--no-global",
            "--cwd",
            str(tmp_path),
            "--json",
        ],
        obj=runtime,
    )
    assert result.exit_code == 0, result.output
    report = json.loads(result.output)
    assert runtime.inspections == [HookInvocation(source="codex")]
    assert report["schema_version"] == 1
    assert report["hook_schema_version"] == 3
    assert report["privacy"] == dict(runtime.snapshot.privacy)
    assert report["exporter"] == dict(runtime.snapshot.exporter)
    assert report["configuration_sources"] == dict(runtime.snapshot.policy_sources)
    assert "policy_sources" not in report
    assert report["registrations"][0]["enabled_events"] == ["SessionStart"]
    assert "private" not in result.output


@pytest.mark.parametrize("status,writable", [("disabled", True), ("failing_recent", True), ("local_only", False)])
def test_doctor_retains_degraded_exit_for_snapshot_health(tmp_path, monkeypatch, status, writable):
    monkeypatch.setattr(hook_cli, "_find_repo_root", lambda _: str(tmp_path))
    result = CliRunner().invoke(
        hook_cli.cli,
        [
            "doctor",
            "--agent",
            "cursor",
            "--no-global",
            "--cwd",
            str(tmp_path),
            "--json",
        ],
        obj=RuntimeFake(snapshot(exporter_status=status, writable=writable)),
    )
    assert result.exit_code == 1, result.output
    assert json.loads(result.output)["status"] == "degraded"


def test_selected_doctor_ignores_unrelated_invalid_registration(tmp_path, monkeypatch):
    monkeypatch.setattr(hook_cli, "_find_repo_root", lambda _: str(tmp_path))
    invalid = tmp_path / ".devin" / "hooks.json"
    invalid.parent.mkdir()
    invalid.write_text("{invalid")
    hook_cli.setup_cursor(global_=False, cwd=str(tmp_path))
    result = CliRunner().invoke(
        hook_cli.cli,
        [
            "doctor",
            "--agent",
            "cursor",
            "--no-global",
            "--cwd",
            str(tmp_path),
            "--json",
        ],
        obj=RuntimeFake(),
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["registrations"][0]["agent"] == "cursor"
    assert invalid.read_text() == "{invalid"
