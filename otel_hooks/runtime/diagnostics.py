"""Build sanitized diagnostic facts from resolved settings and state metadata."""

import glob
import importlib.metadata
import os
import re
from typing import Mapping
from urllib.parse import urlsplit

from ..enrichment import _HOOK_SCHEMA_VERSION
from ..parsers.common import _safe_bool
from .context import RuntimePaths, RuntimeSettings, RuntimeSnapshot


def sanitized_endpoint(value) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    value = value.strip()
    parsed = urlsplit(value if "://" in value else "grpc://" + value)
    if not parsed.hostname:
        return None
    host = "[" + parsed.hostname + "]" if ":" in parsed.hostname else parsed.hostname
    try:
        authority = host + (":" + str(parsed.port) if parsed.port else "")
    except ValueError:
        return None
    return f"{parsed.scheme}://{authority}"


def _executable(environment: Mapping[str, str]) -> str | None:
    path = environment.get("PATH", os.defpath)
    if not path:
        return None
    directories = path.split(os.pathsep)
    names = ["otel-hook"]
    if os.name == "nt":
        suffixes = environment.get("PATHEXT") or ".COM;.EXE;.BAT;.CMD"
        names = ["otel-hook" + suffix for suffix in suffixes.split(os.pathsep)]
        if not (environment.get("NoDefaultCurrentDirectoryInExePath") or environment.get("NODEFAULTCURRENTDIRECTORYINEXEPATH")):
            directories.insert(0, os.curdir)
    for directory in directories:
        for name in names:
            candidate = os.path.join(directory, name)
            if os.path.isfile(candidate) and os.access(candidate, os.F_OK | os.X_OK):
                return candidate
    return None


def _package(environment: Mapping[str, str]) -> dict:
    try:
        version = importlib.metadata.version("opentelemetry-hooks")
    except importlib.metadata.PackageNotFoundError:
        version = "source-checkout"
    return {"name": "opentelemetry-hooks", "version": version, "executable": _executable(environment)}


def _pending_state(paths: RuntimePaths, now: float) -> dict:
    def files(directory, pattern):
        return glob.glob(os.path.join(directory, pattern)) if os.path.isdir(directory) else []

    sessions = files(paths.session_dir, "*.json")
    batches = files(paths.batch_dir, "*.jsonl")
    callbacks = files(os.path.join(os.path.dirname(paths.session_dir), "closed-events"), "*.json")
    locks = files(paths.lock_dir, "*.lock") + files(os.path.join(paths.lock_dir, "batches"), "*.lock")
    modified = []
    for path in sessions + batches + callbacks:
        try:
            modified.append(os.path.getmtime(path))
        except OSError:
            continue
    writable = paths.state_dir if os.path.exists(paths.state_dir) else paths.hook_dir
    return {
        "sessions": len(sessions),
        "batches": len(batches),
        "callbacks": len(callbacks),
        "locks": len(locks),
        "oldest_pending_age_seconds": max(0, int(now - min(modified))) if modified else 0,
        "state_directory_writable": os.access(writable, os.W_OK),
    }


def _timestamp(value) -> int:
    return value if type(value) is int and value >= 0 else 0


def _error(value) -> dict | None:
    if not isinstance(value, dict):
        return None
    result = {}
    kind = value.get("type")
    if isinstance(kind, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]{0,127}", kind):
        result["type"] = kind
    length, digest = value.get("message_length"), value.get("message_sha256")
    if type(length) is int and length >= 0:
        result["message_length"] = length
    if isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest):
        result["message_sha256"] = digest
    return result or None


def _sources(value: Mapping) -> dict:
    result = {key: value[key] for key in ("managed", "export_enforced") if type(value.get(key)) is bool}
    paths = value.get("claude_settings")
    if isinstance(paths, (list, tuple)):
        result["claude_settings"] = [path for path in paths if isinstance(path, str) and os.path.isabs(path)]
    return result


def build_snapshot(
    settings: RuntimeSettings,
    paths: RuntimePaths,
    *,
    detected_agent: str | None,
    now: float,
    delivery_health: Mapping | None = None,
) -> RuntimeSnapshot:
    """Accept resolved configuration; raw header/error values never enter the snapshot."""
    policy, environment = settings.capture_policy, settings.environment
    health = delivery_health if isinstance(delivery_health, Mapping) else {}
    signals = health.get("signals", {})
    signals = signals if isinstance(signals, Mapping) else {}

    def record(signal):
        value = signals.get(signal, {})
        return value if isinstance(value, Mapping) else {}

    def failed(signal):
        value = record(signal)
        failure = _timestamp(value.get("last_failure_at_ns"))
        return bool(failure and failure >= _timestamp(value.get("last_success_at_ns")))

    endpoint = settings.getenv("OTEL_EXPORTER_OTLP_ENDPOINT")
    status = "disabled"
    if endpoint:
        status = "configured_unknown"
        if failed("traces") or policy.logs_enabled and failed("logs"):
            status = "failing_recent"
        elif _timestamp(record("traces").get("last_success_at_ns")):
            status = "healthy_recent"
    else:
        local = settings.getenv("IDE_OTEL_LOCAL_SPANS") or settings.getenv("IDE_OTEL_LOCAL_TRACE_SAVING")
        if _safe_bool(local if local else settings.getenv("IDE_OTEL_BATCH_ON_STOP", "")):
            status = "local_only"

    failures = tuple(
        {
            "signal": signal,
            "at_ns": _timestamp(record(signal).get("last_failure_at_ns")),
            "endpoint": sanitized_endpoint(record(signal).get("endpoint")),
            "error": _error(record(signal).get("last_error")),
        }
        for signal in ("traces", "logs")
        if failed(signal)
    )
    protocol = (settings.getenv("OTEL_EXPORTER_OTLP_PROTOCOL") or "grpc").lower()
    if protocol not in {"grpc", "http/protobuf", "http/json"}:
        protocol = "unknown"
    return RuntimeSnapshot(
        package=_package(environment),
        privacy={
            "capture_mode": policy.mode,
            "hook_log_body": policy.mode if policy.logs_enabled else "disabled",
            "conversation_content": policy.content_enabled,
            "tool_input_content": policy.content_enabled,
            "user_identity": policy.user_identity,
            "masking": policy.mask,
        },
        exporter={
            "status": status,
            "protocol": protocol,
            "endpoint": sanitized_endpoint(endpoint),
            "logs_enabled": policy.logs_enabled,
            "headers_present": bool(settings.getenv("OTEL_EXPORTER_OTLP_HEADERS")),
        },
        state=_pending_state(paths, now),
        policy_sources=_sources(settings.policy_sources),
        detected_agent=detected_agent,
        hook_schema_version=_HOOK_SCHEMA_VERSION,
        recent_delivery_failures=failures,
    )
