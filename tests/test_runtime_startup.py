"""Cold streaming paths defer the generation-only batch planner."""
import os
import subprocess
import sys


def test_streaming_application_import_does_not_load_batch_planner(tmp_path):
    script = """
import sys
from otel_hooks.runtime.application import RuntimeApplication
assert 'otel_hooks.runtime.batching' not in sys.modules
app = RuntimeApplication(environment={'IDE_OTEL_HOOK_HOME': sys.argv[1], 'IDE_OTEL_BATCH_ON_STOP': 'false'})
app._snapshot_generation = lambda *args: []
app._ack_batch_snapshot = lambda *args, **kwargs: True
assert app._flush_generation_unlocked(None, 'empty', {}, 'claude')
assert 'otel_hooks.runtime.batching' not in sys.modules
"""
    environment = {key: value for key, value in os.environ.items()
                   if key in {'PATH', 'LANG', 'LC_ALL', 'TERM'}}
    result = subprocess.run([sys.executable, '-c', script, str(tmp_path / 'home')],
                            env=environment, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert not (tmp_path / 'home').exists()
