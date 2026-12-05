"""Dependency setup and path resolution follow the invocation that needs them."""
import json
import os
from pathlib import Path
import subprocess
import sys
import textwrap

import pytest

from otel_hooks import bootstrap
from otel_hooks.runtime.application import RuntimeApplication
from otel_hooks.runtime.context import HookInvocation, RuntimeContext


def test_explicit_context_does_not_inherit_ambient_hook_home(tmp_path, monkeypatch):
    source_file = str(tmp_path / 'source' / 'otel_hook.py')
    monkeypatch.setenv('IDE_OTEL_HOOK_HOME', str(tmp_path / 'ambient-first'))
    first = RuntimeContext.create(source_file, environment={})
    monkeypatch.setenv('IDE_OTEL_HOOK_HOME', str(tmp_path / 'ambient-second'))
    second = RuntimeContext.create(source_file, environment={})
    assert first.paths == second.paths
    assert first.paths.hook_dir == str(tmp_path / 'source')


@pytest.mark.parametrize(('platform', 'variable'), [('linux', 'XDG_DATA_HOME'), ('win32', 'LOCALAPPDATA')])
def test_installed_context_uses_snapshot_data_directory(tmp_path, monkeypatch, platform, variable):
    import sysconfig

    site = tmp_path / 'site-packages'
    monkeypatch.setattr(sysconfig, 'get_path', lambda name, **kw: str(site))
    monkeypatch.setattr(bootstrap.sys, 'platform', platform)
    monkeypatch.delenv('IDE_OTEL_HOOK_HOME', raising=False)
    monkeypatch.setenv(variable, str(tmp_path / 'ambient'))
    explicit = RuntimeContext.create(str(site / 'otel_hook.py'), environment={variable: str(tmp_path / 'snapshot')})
    default = RuntimeContext.create(str(site / 'otel_hook.py'), environment={})
    assert explicit.paths.hook_dir == str(tmp_path / 'snapshot' / 'opentelemetry-hooks')
    expected = ('AppData', 'Local') if platform == 'win32' else ('.local', 'share')
    assert default.paths.hook_dir == os.path.join(os.path.expanduser('~'), *expected, 'opentelemetry-hooks')


def test_snapshot_explicit_home_keeps_public_path_normalization(tmp_path):
    context = RuntimeContext.create(str(tmp_path / 'otel_hook.py'), environment={'IDE_OTEL_HOOK_HOME': ' relative/home '})
    assert context.paths.hook_dir == os.path.abspath('relative/home')


def test_reused_application_rechecks_incomplete_background_dependencies(tmp_path, monkeypatch):
    app = RuntimeApplication(environment={'IDE_OTEL_HOOK_HOME': str(tmp_path / 'home')})
    monkeypatch.setattr(sys, 'path', list(sys.path))
    calls = []
    monkeypatch.setattr(bootstrap, 'runtime_has_otel_dependencies', lambda: False)
    monkeypatch.setattr(bootstrap, 'auto_provision_venv', lambda *args: calls.append(args))
    site = Path(bootstrap.venv_site_packages_path(app._VENV_DIR))
    app._bootstrap()
    assert str(site) not in sys.path
    site.mkdir(parents=True)
    app._bootstrap()
    assert str(site) in sys.path
    assert len(calls) == 2


def test_buffered_metadata_callbacks_do_not_import_sdk_or_provision(tmp_path):
    config = tmp_path / 'config.json'
    config.write_text(json.dumps({'capture': {'mode': 'metadata_only'}}))
    child = textwrap.dedent('''
        import importlib.abc
        import io
        import json
        from pathlib import Path
        import sys

        class NoTelemetrySdk(importlib.abc.MetaPathFinder):
            def find_spec(self, fullname, path=None, target=None):
                if fullname.startswith(('opentelemetry.sdk', 'opentelemetry.exporter')):
                    raise AssertionError('buffered callback imported ' + fullname)

        sys.meta_path.insert(0, NoTelemetrySdk())
        from otel_hooks import bootstrap
        from otel_hooks.runtime.application import RuntimeApplication
        from otel_hooks.runtime.context import HookInvocation

        def no_provision(*args):
            raise AssertionError('buffered callback provisioned dependencies')
        bootstrap.auto_provision_venv = no_provision
        app = RuntimeApplication(environment={
            'IDE_OTEL_HOOK_HOME': sys.argv[1], 'IDE_OTEL_CONFIG': sys.argv[2],
            'IDE_OTEL_BATCH_ON_STOP': 'true', 'IDE_OTEL_SKIP_MDM': 'true',
        })
        for event in ('SessionStart', 'UserPromptSubmit', 'PreToolUse'):
            sys.stdin = io.StringIO(json.dumps({
                'hook_event_name': event, 'session_id': 'buffered',
                'tool_name': 'Read', 'tool_use_id': 'call-1',
            }))
            assert app.run(HookInvocation(source='claude')) == 0
        batches = list(Path(app.context.paths.batch_dir).glob('*.jsonl'))
        assert batches
        records = [json.loads(line) for batch in batches for line in batch.read_text().splitlines()]
        assert [record['event'] for record in sorted(records, key=lambda record: record['timestamp_ns'])] == [
            'SessionStart', 'UserPromptSubmit', 'PreToolUse']
        assert not any(name.startswith(('opentelemetry.sdk', 'opentelemetry.exporter')) for name in sys.modules)
    ''')
    result = subprocess.run([sys.executable, '-c', child, str(tmp_path / 'home'), str(config)],
                            cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True,
                            timeout=20, env={'PATH': os.environ.get('PATH', '')})
    assert result.returncode == 0, result.stderr


def test_terminal_callback_provisions_then_preserves_pending_events_when_sdk_unavailable(tmp_path, monkeypatch):
    config = tmp_path / 'config.json'
    config.write_text('{}')
    app = RuntimeApplication(environment={
        'IDE_OTEL_HOOK_HOME': str(tmp_path / 'home'), 'IDE_OTEL_CONFIG': str(config),
        'IDE_OTEL_BATCH_ON_STOP': 'true', 'IDE_OTEL_SKIP_MDM': 'true',
    })
    setup = []
    monkeypatch.setattr(bootstrap, 'runtime_has_otel_dependencies', lambda: setup.append('probe') or False)
    monkeypatch.setattr(bootstrap, 'auto_provision_venv', lambda *args: setup.append('provision'))
    monkeypatch.setattr(app, '_load_otel_modules', lambda: setup.append('load') or False)
    for event in ('SessionStart', 'UserPromptSubmit'):
        monkeypatch.setattr(app, '_load_input', lambda event=event: {'hook_event_name': event, 'session_id': 'pending'})
        assert app.run(HookInvocation(source='claude')) == 0
    assert setup == []
    monkeypatch.setattr(app, '_load_input', lambda: {'hook_event_name': 'Stop', 'session_id': 'pending'})
    assert app.run(HookInvocation(source='claude')) == 0
    assert setup == ['probe', 'provision', 'load']
    state = app._load_session_context('pending')
    assert state
    batches = list(Path(app.context.paths.batch_dir).glob('*.jsonl'))
    records = [json.loads(line) for batch in batches for line in batch.read_text().splitlines()]
    assert [record['event'] for record in sorted(records, key=lambda record: record['timestamp_ns'])] == [
        'SessionStart', 'UserPromptSubmit', 'Stop']
