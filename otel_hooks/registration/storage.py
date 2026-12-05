"""Atomic JSON registration persistence with destination permissions retained."""

import json
import os
from pathlib import Path
import tempfile


def write_json(path: str, document: dict, *, ensure_ascii: bool = True) -> None:
    target = Path(path)
    # Setup historically followed a user's configuration symlink. Replace the
    # resolved destination atomically while retaining that link itself.
    if target.is_symlink():
        target = target.resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    mode = target.stat().st_mode & 0o777 if target.exists() else 0o644
    descriptor, temporary = tempfile.mkstemp(prefix=".otel-hook-", dir=target.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(document, stream, indent=2, ensure_ascii=ensure_ascii)
            stream.write("\n")
        os.chmod(temporary, mode)
        os.replace(temporary, target)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
