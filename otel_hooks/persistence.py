"""Shared atomic replacement without imposing a serialization or retention policy."""
import os
from pathlib import Path
import tempfile


def atomic_replace(path, write, *, binary=False, temporary=None, unique_prefix=None, cleanup=True):
    """Write an owned temporary file, then replace its destination atomically."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if unique_prefix is not None:
        descriptor, name = tempfile.mkstemp(prefix=unique_prefix, suffix='.tmp', dir=path.parent)
        temporary = Path(name)
        stream = os.fdopen(descriptor, 'wb' if binary else 'w', **({} if binary else {'encoding': 'utf-8'}))
    else:
        temporary = Path(temporary or f'{path}.{os.getpid()}.tmp')
        stream = temporary.open('wb' if binary else 'w', **({} if binary else {'encoding': 'utf-8'}))
    try:
        with stream:
            write(stream)
        os.replace(temporary, path)
    finally:
        if cleanup:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass
