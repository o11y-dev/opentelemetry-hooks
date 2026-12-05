"""Injected application used by runtime unit tests instead of facade globals."""
from pathlib import Path
from contextlib import contextmanager

from otel_hooks.runtime.application import RuntimeApplication


SOURCE_FILE = str(Path(__file__).resolve().parents[1] / 'otel_hook.py')
# Collection-time placeholder; the fixture supplies an owned instance per test.
app = RuntimeApplication(source_file=SOURCE_FILE, environment={})


@contextmanager
def override(application, name, value):
    """Temporarily change an application property, restoring through its setter."""
    original = getattr(application, name)
    setattr(application, name, value)
    try:
        yield value
    finally:
        setattr(application, name, original)
