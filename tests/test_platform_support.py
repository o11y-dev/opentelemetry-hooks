"""Platform contracts plus installed-command replay on native CI runners."""
from tests.runtime_support import set_paths

import io
import json
import os
import shutil
import subprocess
import sys
from unittest.mock import Mock

import pytest
from click.testing import CliRunner

from tests.runtime_support import app as otel_hook
from otel_hooks import cli as hook_cli
from otel_hooks import bootstrap

from otel_hooks.events import _COPILOT_EVENTS
from otel_hooks.redaction import mask_text


def test_windows_home_and_venv_layout(monkeypatch, tmp_path):
    import sysconfig
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.delenv("IDE_OTEL_HOOK_HOME", raising=False)
    module_file = str(tmp_path / "site-packages" / "otel_hook.py")
    monkeypatch.setattr(sysconfig, "get_path", lambda *a, **kw: str(tmp_path / "site-packages"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local Data"))
    assert bootstrap.resolve_hook_home(module_file) == str(tmp_path / "Local Data" / "opentelemetry-hooks")
    monkeypatch.delenv("LOCALAPPDATA")
    assert bootstrap.resolve_hook_home(module_file) == os.path.join(os.path.expanduser("~"), "AppData", "Local", "opentelemetry-hooks")
    assert bootstrap.venv_site_packages_path(str(tmp_path)) == str(tmp_path / "Lib" / "site-packages")
    assert bootstrap.venv_python(str(tmp_path)) == str(tmp_path / "Scripts" / "python.exe")
    (tmp_path / ".venv" / "Lib" / "site-packages").mkdir(parents=True)
    assert bootstrap.select_bootstrap_venv_dir(str(tmp_path)).endswith(
        f".venv-py{sys.version_info.major}.{sys.version_info.minor}"
    )


@pytest.mark.parametrize("failure", [None, "venv", "pip"])
def test_bootstrap_uses_argv_and_always_releases_lock(monkeypatch, tmp_path, failure):
    venv = tmp_path / "env with spaces & unicode-é"
    venv.mkdir()
    marker = venv / bootstrap.READY_MARKER
    marker.touch()
    lock = tmp_path / "setup.lock"
    lock.touch()
    error = subprocess.CalledProcessError(1, "fixture")
    run = Mock(side_effect=[error] if failure == "venv" else [None, error] if failure == "pip" else None)
    monkeypatch.setattr(bootstrap.subprocess, "run", run)
    if failure:
        with pytest.raises(subprocess.CalledProcessError):
            bootstrap.provision(str(venv), str(lock))
    else:
        bootstrap.provision(str(venv), str(lock))
        assert run.call_args_list[1].args[0][:4] == [bootstrap.venv_python(str(venv)), "-m", "pip", "install"]
    assert run.call_args_list[0].args[0] == [sys.executable, "-m", "venv", str(venv)]
    assert not lock.exists()
    assert marker.exists() is (failure is None)


def test_partial_bootstrap_retries_then_reuses_success(monkeypatch, tmp_path):
    venv = tmp_path / "venv"
    python = venv / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    python.parent.mkdir(parents=True)
    python.touch()  # venv creation completed, but dependency installation did not.
    lock = tmp_path / "setup.lock"
    launch = Mock()
    monkeypatch.setattr(subprocess, "Popen", launch)
    bootstrap.auto_provision_venv(str(venv), str(lock))
    launch.assert_called_once()
    assert launch.call_args.args[0] == [sys.executable, bootstrap.__file__, str(venv), str(lock)]
    assert lock.exists()
    bootstrap.auto_provision_venv(str(venv), str(lock))
    launch.assert_called_once()  # A second callback does not race the active worker.
    monkeypatch.setattr(subprocess, "run", Mock())
    bootstrap.provision(str(venv), str(lock))
    assert not lock.exists()
    bootstrap.auto_provision_venv(str(venv), str(lock))
    launch.assert_called_once()  # Successful provisioning is reused.


def test_doctor_detects_powershell_only_copilot_hooks(monkeypatch, tmp_path):
    monkeypatch.setattr(hook_cli, "_find_repo_root", lambda _: str(tmp_path))
    monkeypatch.setattr(hook_cli, "_resolve_hook_cmd", lambda: r"C:\fixture\otel-hook.exe")
    with monkeypatch.context() as windows:
        windows.setattr(sys, "platform", "win32")
        hook_cli.setup_copilot(str(tmp_path))
    result = CliRunner().invoke(hook_cli.cli, [
        "doctor", "--agent", "copilot", "--no-global", "--cwd", str(tmp_path), "--json",
    ], obj=otel_hook)
    # Unconfigured exporters may report degraded health independently of hooks.
    assert result.exit_code in (0, 1), result.output
    registration = json.loads(result.output)["registrations"][0]
    assert registration["enabled_events"] == sorted(_COPILOT_EVENTS)


def test_windows_skips_unix_process_probe_and_reads_utf8(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    probe = Mock(side_effect=AssertionError("Windows must not invoke ps"))
    monkeypatch.setattr(subprocess, "check_output", probe)
    assert otel_hook._detect_ide_from_process_tree() is None
    raw = json.dumps({"prompt": "résumé 日本語"}, ensure_ascii=False).encode("utf-8-sig")
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(raw), encoding="cp1252"))
    assert otel_hook._load_input() == {"prompt": "résumé 日本語"}


def test_windows_registrations_upgrade_and_uninstall(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "win32")
    executable = r"C:\Users\Fixture O'Brien\Scripts\otel-hook.exe"
    monkeypatch.setattr(hook_cli, "_resolve_hook_cmd", lambda: executable)
    monkeypatch.setattr(hook_cli, "_find_repo_root", lambda _: str(tmp_path))
    copilot_path = tmp_path / ".github" / "hooks" / "otel-hooks.json"
    hook_cli._write_json_file(str(copilot_path), {"hooks": {"sessionStart": [
        {"type": "command", "bash": "otel-hook --copilot"},
        {"type": "command", "powershell": "Write-Output unrelated"},
    ]}})
    hook_cli.setup_copilot(str(tmp_path))
    first = copilot_path.read_bytes()
    hook_cli.setup_copilot(str(tmp_path))
    assert copilot_path.read_bytes() == first
    entries = json.loads(first)["hooks"]["sessionStart"]
    assert len(entries) == 2
    assert entries[0]["powershell"] == "& 'C:\\Users\\Fixture O''Brien\\Scripts\\otel-hook.exe' --copilot --event sessionStart"
    assert entries[0]["bash"] == "otel-hook --copilot"
    result = CliRunner().invoke(hook_cli.cli, ["diagnose", "--agent", "copilot", "--no-global", "--cwd", str(tmp_path)], obj=otel_hook)
    assert result.exit_code == 0, result.output
    assert "events registered" in result.output
    result = CliRunner().invoke(hook_cli.cli, ["uninstall", "--agent", "copilot", "--no-global", "--cwd", str(tmp_path)], obj=otel_hook)
    assert result.exit_code == 0, result.output
    assert json.loads(copilot_path.read_bytes())["hooks"] == {"sessionStart": [entries[1]]}

    hook_cli.setup_claude(global_=False, cwd=str(tmp_path))
    settings_path = tmp_path / ".claude" / "settings.json"
    first = settings_path.read_bytes()
    hook_cli.setup_claude(global_=False, cwd=str(tmp_path))
    assert settings_path.read_bytes() == first
    for entries in json.loads(first)["hooks"].values():
        for entry in entries:
            for hook in entry["hooks"]:
                assert hook["command"] == executable
                assert hook["args"] == ["--claude"]
    hook_cli.setup_codex(global_=False, cwd=str(tmp_path))
    config = json.loads((tmp_path / ".codex" / "hooks.json").read_bytes())
    for entries in config["hooks"].values():
        for entry in entries:
            for hook in entry["hooks"]:
                assert hook["commandWindows"] == f'"{executable}" --codex'


def test_posix_executable_is_shell_quoted(monkeypatch):
    import shlex
    monkeypatch.setattr(sys, "platform", "linux")
    path = "/fixture user's tools/otel-hook"
    monkeypatch.setattr(hook_cli, "_resolve_hook_cmd", lambda: path)
    assert shlex.split(hook_cli._hook_cmd_for_agent("cursor")) == [path, "--cursor"]


@pytest.mark.parametrize("path", [r"C:\Users\Fixture User\repo\file.py", "C:/Users/Fixture User/repo/file.py"])
def test_windows_username_masking(path):
    assert "Fixture" not in mask_text(path)
    assert "User/" not in mask_text(path)
    assert "User\\" not in mask_text(path)
    assert "[REDACTED]" in mask_text(path)


def test_cli_entrypoint_handles_legacy_output_encoding():
    result = subprocess.run([
        sys.executable, "-c",
        "from otel_hooks import cli as hook_cli; import sys; sys.platform = 'win32'; hook_cli.run_cli()", "--help",
    ], env={**os.environ, "PYTHONIOENCODING": "cp1252"}, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert "→" in result.stdout.decode("utf-8")


def test_installed_cli_replays_unicode_session_outside_checkout(tmp_path):
    command = shutil.which("otel-hook")
    assert command, "Install the package before running platform tests"
    env = {k: v for k, v in os.environ.items() if not k.startswith(("OTEL_", "IDE_OTEL_", "CODEX_"))}
    home = tmp_path / "hook home é"
    home.mkdir()
    config = home / "config.json"
    config.write_text("{}", encoding="utf-8")
    env.update(IDE_OTEL_HOOK_HOME=str(home), IDE_OTEL_CONFIG=str(config),
               IDE_OTEL_LOCAL_SPANS="true", IDE_OTEL_BATCH_ON_STOP="true",
               IDE_OTEL_ENABLE_LOGS="false")
    for name, fields in [
        ("SessionStart", {}), ("UserPromptSubmit", {"prompt": "résumé 日本語"}),
        ("Stop", {}), ("SessionEnd", {}),
    ]:
        result = subprocess.run(
            [command, "--claude"], cwd=tmp_path, env=env, capture_output=True, timeout=15,
            input=json.dumps({"hook_event_name": name, "session_id": "fixture", **fields}, ensure_ascii=False).encode("utf-8"),
        )
        assert result.returncode == 0, result.stderr.decode("utf-8", errors="replace")
        assert json.loads(result.stdout)["continue"] is True
    spans = [json.loads(line) for path in (home / ".state" / "local_spans").glob("*.jsonl")
             for line in path.read_text(encoding="utf-8").splitlines()]
    assert spans, "Installed CLI must persist real spans"
    assert len({span["trace_id"] for span in spans}) == 1
    assert all(not any(key.startswith('gen_ai.') for key in span['resource']) for span in spans)
    assert all(span['resource']['o11y.client.hook_schema_version'] == '3' for span in spans)
    assert "résumé" not in json.dumps(spans, ensure_ascii=False)


def test_equal_session_and_generation_ids_allow_batch_append_and_ack(tmp_path, monkeypatch):
    set_paths(monkeypatch, otel_hook, lock_dir=str(tmp_path / 'locks'))
    set_paths(monkeypatch, otel_hook, batch_dir=str(tmp_path / 'batches'))
    identity = "shared-native-id"
    payload = {"session_id": identity, "generation_id": identity, "tool_use_id": "fixture-call"}
    with otel_hook._acquire_lock(otel_hook._session_lock_path(identity)):
        otel_hook._append_batch_event(identity, "PreToolUse", payload)
        records = otel_hook._load_batch_events(identity)
        assert len(records) == 1 and records[0]["data"] == payload
        otel_hook._ack_batch_snapshot(identity, {otel_hook._batch_record_key(records[0])})
    assert otel_hook._load_batch_events(identity) == []


@pytest.mark.skipif(sys.platform != "win32", reason="Executes native Windows shells")
@pytest.mark.parametrize("agent,shell", [("copilot", "powershell.exe"), ("codex", "cmd.exe")])
def test_native_windows_shell_executes_registered_command(agent, shell, tmp_path):
    command = hook_cli._hook_cmd_for_agent(agent) + " --help"
    # cmd takes a raw command line; list2cmdline would backslash-escape its quotes.
    args = f'cmd.exe /d /s /c "{command}"' if shell == "cmd.exe" else [shell, "-NoProfile", "-Command", command]
    result = subprocess.run(args, cwd=tmp_path, capture_output=True, timeout=15)
    assert result.returncode == 0, result.stderr
    assert b"Usage:" in result.stdout
