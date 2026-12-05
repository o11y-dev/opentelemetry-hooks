"""Registration lifecycle covers every supported provider and configuration scope."""

import json
import os
from pathlib import Path
import subprocess
import sys

from click.testing import CliRunner
import pytest

from otel_hooks import cli as hook_cli


def registered_events(agent, path):
    context = hook_cli._registration_context(False, ".")
    return list(hook_cli.registration_backend(agent, context, path=path).inspect().enabled_events)


@pytest.fixture
def registration_root(tmp_path, monkeypatch):
    home, project = tmp_path / "home", tmp_path / "project"
    home.mkdir()
    project.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("COPILOT_HOME", str(home / "copilot-custom"))
    monkeypatch.setattr(hook_cli, "_find_repo_root", lambda _: str(project))
    monkeypatch.setattr(hook_cli, "_resolve_hook_cmd", lambda: "/fixture/bin/otel-hook")
    return project


@pytest.mark.parametrize("active_devin", [False, True])
def test_windsurf_uninstall_removes_owned_hooks_from_selected_path(registration_root, active_devin):
    project = registration_root
    selected = project / (".devin" if active_devin else ".windsurf") / "hooks.json"
    selected.parent.mkdir()
    selected.write_text(json.dumps({"hooks": {"pre_user_prompt": [{"command": "other-observer"}]}, "other": [1]}))
    hook_cli.setup_windsurf(global_=False, cwd=str(project))
    assert registered_events("windsurf", str(selected))
    result = CliRunner().invoke(
        hook_cli.cli, ["uninstall", "--agent", "windsurf", "--no-global", "--cwd", str(project)]
    )
    assert result.exit_code == 0, result.output
    assert registered_events("windsurf", str(selected)) == []
    assert json.loads(selected.read_text()) == {
        "hooks": {"pre_user_prompt": [{"command": "other-observer"}]},
        "other": [1],
    }


@pytest.mark.parametrize("global_", [False, True], ids=["project", "user"])
@pytest.mark.parametrize("agent", hook_cli.SUPPORTED_AGENTS)
def test_all_providers_complete_registration_lifecycle(registration_root, agent, global_):
    project = registration_root
    context = hook_cli._registration_context(global_, str(project))
    path = Path(hook_cli._agent_config_paths(context)[agent])
    if agent != "opencode":
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"unrelated": {"value": "preserved"}}))
    hook_cli.setup_agent(agent, global_=global_, cwd=str(project))
    assert registered_events(agent, str(path))
    installed = path.read_bytes()
    hook_cli.setup_agent(agent, global_=global_, cwd=str(project))
    assert path.read_bytes() == installed
    args = ["uninstall", "--agent", agent, "--global" if global_ else "--no-global", "--cwd", str(project)]
    first = CliRunner().invoke(hook_cli.cli, args)
    assert first.exit_code == 0, first.output
    assert registered_events(agent, str(path)) == []
    remaining = path.read_bytes() if path.exists() else None
    second = CliRunner().invoke(hook_cli.cli, args)
    assert second.exit_code == 0, second.output
    assert (path.read_bytes() if path.exists() else None) == remaining
    if agent != "opencode":
        assert json.loads(path.read_text())["unrelated"] == {"value": "preserved"}


@pytest.mark.parametrize("agent", ["claude", "gemini", "codex"])
def test_uninstall_retains_unrelated_handler_in_shared_matcher(registration_root, agent):
    project = registration_root
    context = hook_cli._registration_context(False, str(project))
    path = Path(hook_cli._agent_config_paths(context)[agent])
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": "*",
                            "hooks": [
                                {"type": "command", "command": "otel-hook --" + agent},
                                {"type": "command", "command": "other-observer"},
                            ],
                        }
                    ]
                }
            }
        )
    )
    result = CliRunner().invoke(hook_cli.cli, ["uninstall", "--agent", agent, "--no-global", "--cwd", str(project)])
    assert result.exit_code == 0, result.output
    assert json.loads(path.read_text())["hooks"]["PreToolUse"] == [
        {
            "matcher": "*",
            "hooks": [
                {"type": "command", "command": "other-observer"},
            ],
        }
    ]


def test_inspection_preserves_event_and_handler_counts(registration_root):
    path = registration_root / ".cursor" / "hooks.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"hooks": {"sessionStart": [{"command": "otel-hook"}, {"command": "otel-hook"}]}}))
    assert registered_events("cursor", str(path)) == ["sessionStart"]
    result = CliRunner().invoke(
        hook_cli.cli, ["diagnose", "--agent", "cursor", "--no-global", "--cwd", str(registration_root)]
    )
    assert result.exit_code == 0, result.output
    assert "2 events registered" in result.output


def test_setup_preserves_destination_mode_and_atomic_failure(registration_root, monkeypatch):
    import os
    from otel_hooks.registration import storage

    path = registration_root / ".cursor" / "hooks.json"
    path.parent.mkdir()
    original = '{"unrelated": true}\n'
    path.write_text(original)
    path.chmod(0o600)
    hook_cli.setup_cursor(global_=False, cwd=str(registration_root))
    if os.name != "nt":
        assert path.stat().st_mode & 0o777 == 0o600
    installed = path.read_bytes()

    def fail_replace(*_args):
        raise OSError("fixture")

    monkeypatch.setattr(storage.os, "replace", fail_replace)
    with pytest.raises(OSError):
        hook_cli.setup_cursor(global_=False, cwd=str(registration_root))
    assert path.read_bytes() == installed
    assert sorted(p.name for p in path.parent.iterdir()) == ["hooks.json"]


def test_registration_catalog_and_managed_import_without_cli_or_sdk():
    script = """
import sys
class ImportBoundary:
    def find_spec(self, fullname, path=None, target=None):
        assert fullname != "click" and fullname != "otel_hook" and fullname != "otel_hooks.cli"
        assert not fullname.startswith("opentelemetry")
sys.meta_path.insert(0, ImportBoundary())
from otel_hooks.registration.catalog import PROVIDERS
from otel_hooks import managed
assert tuple(PROVIDERS) == ("cursor", "windsurf", "claude", "copilot", "gemini", "codex", "opencode", "antigravity")
assert managed._events("claude") == list(PROVIDERS["claude"].events)
"""
    result = subprocess.run([sys.executable, "-S", "-c", script], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr


def test_setup_preserves_symlinked_configuration(registration_root):
    target = registration_root / "shared-hooks.json"
    target.write_text(json.dumps({"unrelated": True}))
    link = registration_root / ".cursor" / "hooks.json"
    link.parent.mkdir()
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("Creating a symlink requires platform privileges")
    hook_cli.setup_cursor(global_=False, cwd=str(registration_root))
    assert link.is_symlink()
    assert json.loads(target.read_text())["unrelated"] is True
    assert "sessionStart" in json.loads(target.read_text())["hooks"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX umask contract")
def test_new_setup_configuration_honors_restrictive_umask(registration_root):
    original = os.umask(0o077)
    try:
        hook_cli.setup_cursor(global_=False, cwd=str(registration_root))
    finally:
        os.umask(original)
    path = registration_root / ".cursor" / "hooks.json"
    assert path.stat().st_mode & 0o777 == 0o600


def test_selected_uninstall_ignores_unrelated_invalid_configuration(registration_root):
    invalid = registration_root / ".devin" / "hooks.json"
    invalid.parent.mkdir()
    invalid.write_text("{invalid")
    hook_cli.setup_cursor(global_=False, cwd=str(registration_root))
    result = CliRunner().invoke(hook_cli.cli, [
        "uninstall", "--agent", "cursor", "--no-global", "--cwd", str(registration_root),
    ])
    assert result.exit_code == 0, result.output
    path = registration_root / ".cursor" / "hooks.json"
    assert registered_events("cursor", str(path)) == []
    assert invalid.read_text() == "{invalid"


@pytest.mark.skipif(os.name == "nt", reason="POSIX umask contract")
def test_new_managed_configuration_retains_explicit_mode(registration_root, monkeypatch):
    from otel_hooks import managed
    path = registration_root / "managed-hooks.json"
    executable = registration_root / "otel-hook"
    executable.touch()
    monkeypatch.setattr(managed, "registration_path", lambda _agent, _scope: str(path))
    original = os.umask(0o077)
    try:
        managed.register("cursor", "machine", str(executable))
    finally:
        os.umask(original)
    assert path.stat().st_mode & 0o777 == 0o644
