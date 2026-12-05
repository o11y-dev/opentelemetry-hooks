"""Test adapters for application-owned runtime configuration and dependencies."""
from dataclasses import replace
import os
import sys

import pytest

from otel_hooks.runtime.application import RuntimeApplication
from otel_hooks.runtime.context import preview_limit
from tests import runtime_support


@pytest.fixture(autouse=True)
def runtime_app(monkeypatch, tmp_path):
    """Provide one isolated application to the runtime contract fixtures per test.

    Runtime tests import this fixture's application rather than patching the
    compatibility module. Environment edits are explicit inputs to that test
    application; configuration resolved by it never writes process settings.
    """
    environment = {**os.environ, 'IDE_OTEL_HOOK_HOME': str(tmp_path / 'hook-home')}
    current = RuntimeApplication(source_file=runtime_support.SOURCE_FILE, environment=environment)
    current.__file__ = runtime_support.SOURCE_FILE
    monkeypatch.setattr(runtime_support, 'app', current)
    for name, module in tuple(sys.modules.items()):
        if not name.startswith('tests.') or module is None:
            continue
        for alias in ('hook', 'otel_hook'):
            if isinstance(vars(module).get(alias), RuntimeApplication):
                monkeypatch.setattr(module, alias, current)

    def settings_from_environment():
        current._input_environment = dict(current.environment)
        current.context = replace(current.context, settings=replace(
            current.context.settings, environment=current.environment,
            text_preview_max_chars=preview_limit(current.environment),
        ))

    original_setenv, original_delenv = monkeypatch.setenv, monkeypatch.delenv

    def setenv(name, value, prepend=None):
        original_setenv(name, value, prepend)
        current.environment[name] = os.environ[name]
        settings_from_environment()

    def delenv(name, raising=True):
        original_delenv(name, raising)
        current.environment.pop(name, None)
        settings_from_environment()

    monkeypatch.setattr(monkeypatch, 'setenv', setenv)
    monkeypatch.setattr(monkeypatch, 'delenv', delenv)

    original_main = current.main

    def main():
        # Tests using patch.dict provide a fresh invocation environment too.
        current.environment = dict(os.environ)
        current.environment.setdefault('IDE_OTEL_HOOK_HOME', current._HOOK_DIR)
        settings_from_environment()
        return original_main()

    monkeypatch.setattr(current, 'main', main)
    return current
